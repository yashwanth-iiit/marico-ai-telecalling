import argparse
import json
import logging
import os
import re
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .agent import Agent, ApiError
from .data import ROOT, connection, encode, initialize, is_postgres_url
from .provider import OpenRouter, ProviderError, settings

ASSETS = ROOT / "marico" / "static"
CONTENT_TYPES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
LOG = logging.getLogger("marico")


class BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, request_handler, max_requests):
        self.admission = threading.BoundedSemaphore(max_requests)
        super().__init__(address, request_handler)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(30)
        return request, address

    def process_request(self, request, address):
        if not self.admission.acquire(blocking=False):
            try:
                request.settimeout(1)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                                b"Connection: close\r\nRetry-After: 1\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.admission.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.admission.release()


def handler(agent):
    public_origin = os.environ.get("MARICO_PUBLIC_ORIGIN")

    class Handler(BaseHTTPRequestHandler):
        def send(self, status, content, data, *, download=None):
            self.send_response(status)
            self.send_header("Content-Type", content)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; media-src 'self' blob:; object-src 'none'; frame-ancestors 'none'")
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            self.end_headers()
            self.wfile.write(data)

        def json(self, payload, status=200, **options):
            self.send(status, "application/json; charset=utf-8", encode(payload).encode(), **options)

        def request_json(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                size = 0
            if size <= 0 or size > 3_100_000:
                raise ApiError(422, "invalid_request_size", "The request is empty or too large.")
            if self.headers.get_content_type() != "application/json":
                raise ApiError(415, "invalid_content_type", "Send an application/json request.")
            try:
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError
                return payload
            except (ValueError, UnicodeError):
                raise ApiError(422, "invalid_json", "Send a valid JSON object.") from None

        def serve_request(self, route):
            started = time.monotonic()
            try:
                route()
            except ApiError as err:
                self.json(err.data, err.status)
            except ProviderError as err:
                self.json({"code": "provider_error", "message": str(err), "retryable": err.transient}, 503)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                LOG.exception("Unexpected application error")
                try:
                    self.json({"code": "server_error", "message": "An unexpected error occurred."}, 500)
                except OSError:
                    pass
            finally:
                LOG.info("%s %s %.0f ms", self.command, urlsplit(self.path).path,
                         (time.monotonic() - started) * 1000)

        def do_GET(self):
            self.serve_request(self.route_get)

        def do_POST(self):
            origin = self.headers.get("Origin")
            expected = public_origin or ("http://" + self.headers.get("Host", ""))
            if origin and origin != expected:
                self.json({"code": "origin_denied", "message": "Use the local app origin."}, 403)
                return
            self.serve_request(self.route_post)

        def route_get(self):
            url = urlsplit(self.path)
            path = url.path
            if path in CONTENT_TYPES:
                name, mime = CONTENT_TYPES[path]
                self.send(200, mime, (ASSETS / name).read_bytes())
            elif path == "/api/health":
                with connection(agent.path) as conn:
                    conn.execute("SELECT 1").fetchone()
                self.json({"ready": True, "voice_configured": bool(agent.provider.key),
                           "mode": "openrouter" if agent.provider.key else "local-text",
                           "storage": "postgresql" if is_postgres_url(agent.path) else "sqlite",
                           "speech_recognition": "sarvam" if agent.provider.sarvam_key else "openrouter"})
            elif path == "/api/retailers":
                self.json(agent.retailers())
            elif path == "/api/candidates":
                at = parse_qs(url.query).get("at", [None])[0]
                if not at:
                    raise ApiError(422, "invalid_time", "Supply a candidate time.")
                self.json(agent.retailers(at))
            elif path == "/api/scenarios":
                self.json(agent.scenarios())
            elif path == "/api/followups":
                self.json(agent.followups())
            elif match := re.fullmatch(r"/api/calls/([a-f0-9]+)/speech/([a-f0-9]+)", path):
                audio, content = agent.speech(*match.groups())
                self.send(200, content, audio)
            elif match := re.fullmatch(r"/api/calls/([a-f0-9]+)", path):
                self.json(agent.get(match[1]))
            elif match := re.fullmatch(r"/api/orders/([a-f0-9]+)", path):
                download = f"order-{match[1]}.json" if parse_qs(url.query).get("download") else None
                self.json(agent.order(match[1]), download=download)
            else:
                raise ApiError(404, "not_found", "Route not found.")

        def route_post(self):
            path = urlsplit(self.path).path
            body = self.request_json()
            if path == "/api/calls":
                self.json(agent.start(body), 201)
            elif match := re.fullmatch(r"/api/calls/([a-f0-9]+)/(turns|playback|end)", path):
                call_id, name = match.groups()
                if name == "turns":
                    self.json(agent.turn(call_id, body))
                elif name == "playback":
                    self.json(agent.playback(call_id, body))
                else:
                    self.json(agent.end(call_id, body.get("outcome") == "no_answer"))
            else:
                raise ApiError(404, "not_found", "Route not found.")

        def log_message(self, format_, *args):
            pass

    return Handler


def main():
    parser = argparse.ArgumentParser(description="Marico simulated telecalling")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--max-requests", type=int, default=32)
    parser.add_argument("--database", default=os.environ.get("MARICO_DATABASE_URL")
                        or os.environ.get("DATABASE_PATH", str(ROOT / ".runtime" / "demo.sqlite3")))
    args = parser.parse_args()
    if args.max_requests <= 0:
        parser.error("--max-requests must be positive")
    initialize(args.database)
    agent = Agent(args.database, OpenRouter(settings()))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    def shutdown(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, shutdown)
    with BoundedHTTPServer((args.host, args.port), handler(agent), args.max_requests) as server:
        print(f"Marico simulator running at http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
