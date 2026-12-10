import base64
import binascii
import hashlib
import json
import re
import threading
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, time as clock_time, timedelta, timezone
from uuid import uuid4

from .catalog import (
    PACK, label, larger_pack, match_products, names_product, normalized_product, recommendations,
    rupees, skus, substitute, units,
)
from .data import LANGUAGES, advisory_lock, connection, db_time, eligible, encode, postgres_row_lock
from .jobs import enqueue
from .language import act, affirmative, exact_intent, local_intents, normalize
from .provider import ProviderError
from .replies import message

IST = timezone(timedelta(hours=5, minutes=30))
ACTIVE = {"VERIFYING", "DISCOVERY", "CART", "REVIEW", "CALLBACK_REVIEW"}
FORMATS = {"wav", "webm", "ogg", "mp4", "mp3"}
CALL_TIMEOUT = 45 * 60
TURN_LEASE_SECONDS = 60
MAX_AUDIO = 1_500_000


def uid():
    return uuid4().hex


class ApiError(Exception):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status = status
        self.data = {"code": code, "message": message, **details}


def text_field(data, key, *, max_length=100, default=None):
    value = data.get(key, default)
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise ApiError(422, "invalid_input", f"Invalid {key}.")
    return value.strip()


def time_field(value):
    try:
        result = datetime.fromisoformat(value)
        if result.tzinfo is None:
            raise ValueError
        return result.astimezone(IST)
    except (TypeError, ValueError, OverflowError):
        raise ApiError(422, "invalid_time", "Use an ISO date and time with an offset.") from None


def load_call(conn, call_id, *, lock=False):
    suffix = postgres_row_lock(conn, "FOR NO KEY UPDATE") if lock else ""
    row = conn.execute("SELECT data FROM calls WHERE id=?" + suffix, (call_id,)).fetchone()
    if not row:
        raise ApiError(404, "call_not_found", "Call not found.")
    return json.loads(row["data"])


def save_call(conn, call):
    conn.execute("UPDATE calls SET active=?,version=?,updated=?,data=? WHERE id=?", (
        int(call["state"] in ACTIVE), call["version"], db_time(conn), encode(call), call["id"],
    ))


def outlet(conn, retailer, *, lock=False):
    suffix = postgres_row_lock(conn, "FOR NO KEY UPDATE") if lock else ""
    row = conn.execute("SELECT * FROM retailers WHERE id=?" + suffix, (retailer,)).fetchone()
    if not row:
        raise ApiError(404, "retailer_not_found", "Retailer not found.")
    return dict(row)


def current_view(call):
    return {k: v for k, v in call.items() if k not in (
        "verified", "cross_offered", "unclear_count", "provider_turns", "focus", "callback_claim", "start_hash",
    )}


def item_line(p, quantity):
    price = p["billing"]
    return dict(sku_id=p["id"], product=p["name"], pack_size=p["pack"], selling_unit=p["unit"],
                quantity=quantity, unit_billing_price_paise=price, line_total_paise=quantity * price)


def display_items(items, language):
    joiner = {"hi": " और ", "kn": " ಮತ್ತು "}.get(language, " and ")
    line_text = []
    for line in items:
        if language == "hi":
            text = f"{line['product']} {line['pack_size']} के {line['quantity']} {line['selling_unit']}"
        elif language == "kn":
            text = f"{line['product']} {line['pack_size']}, {line['quantity']} ಪೀಸ್"
        else:
            text = f"{line['quantity']} × {line['product']} {line['pack_size']}"
        line_text.append(text)
    return ", ".join(line_text[:-1]) + joiner + line_text[-1] if len(line_text) > 1 else "".join(line_text)


def callback_time(detail, at):
    spoken = normalize(detail or "")
    if re.search(r"\bafter\b|\bबाद\b", spoken):
        return None
    date_match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", spoken)
    if date_match:
        try:
            day = datetime.strptime(date_match[0], "%Y-%m-%d").date()
        except ValueError:
            return None
        spoken = spoken.replace(date_match[0], "")
    elif "tomorrow" in spoken or "कल" in spoken:
        day = at.date() + timedelta(days=1)
    elif "today" in spoken or "आज" in spoken:
        day = at.date()
    else:
        return None
    spoken = re.sub(r"\bfive\b", "5", spoken)
    clock = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?\b", spoken)
    if not clock:
        return None
    hour, minute, half = clock.groups()
    hour, minute = int(hour), int(minute or 0)
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half.startswith("p") else 0)
    elif hour < 13 and not re.search(r"\d{1,2}:\d{2}", spoken):
        return None
    if not 9 <= hour < 20 or not 0 <= minute < 60:
        return None
    due = datetime.combine(day, clock_time(hour, minute), IST)
    return due if due > at else None


class Agent:
    def __init__(self, path, provider):
        self.path = path
        self.provider = provider
        self._lock = threading.Lock()
        self._audio = OrderedDict()
        self._speaking = set()

    @contextmanager
    def _exclusive(self, call_id):
        token = uid()
        with connection(self.path, write=True) as conn:
            if not conn.execute("SELECT id FROM calls WHERE id=?", (call_id,)).fetchone():
                raise ApiError(404, "call_not_found", "Call not found.")
            now = db_time(conn)
            acquired = conn.execute("""
                INSERT INTO turn_leases VALUES (?,?,?)
                ON CONFLICT(call_id) DO UPDATE SET token=excluded.token,expires=excluded.expires
                WHERE turn_leases.expires <= ?
                """, (call_id, token, now + TURN_LEASE_SECONDS, now))
            if acquired.rowcount != 1:
                raise ApiError(409, "turn_processing", "The previous turn is still processing.", retryable=True)
        try:
            yield token
        finally:
            with connection(self.path, write=True) as conn:
                conn.execute("DELETE FROM turn_leases WHERE call_id=? AND token=?", (call_id, token))

    def retailers(self, at=None):
        with connection(self.path) as conn:
            baseline = conn.execute("SELECT as_of FROM dataset").fetchone()[0]
            items = []
            for row in conn.execute("SELECT * FROM retailers ORDER BY id"):
                item = dict(row)
                effective = time_field(at) if at else time_field(f"{baseline}T{item['window'][:5]}:00+05:30")
                reason, callback = eligible(conn, item, effective, "scheduled" if at else "manual")
                items.append({k: item[k] for k in ("id", "name", "city", "language", "window", "distributor")}
                             | {"blocked": reason, "callback_id": callback, "suggested_at": effective.isoformat()})
                if at:
                    latest = conn.execute("SELECT MAX(ordered) FROM history WHERE retailer=?", (item["id"],)).fetchone()[0]
                    items[-1]["overdue_days"] = ((effective.date() - datetime.fromisoformat(latest).date()).days
                                                - item["frequency"] if latest else 0)
            if at:
                items = [item for item in items if not item["blocked"]]
                items.sort(key=lambda item: (not item["callback_id"], -item["overdue_days"], item["id"]))
            return items

    def start(self, payload):
        retailer = text_field(payload, "retailer_id")
        request_id = text_field(payload, "request_id")
        at = time_field(payload.get("effective_at"))
        mode = payload.get("mode", "manual")
        if mode not in ("manual", "scheduled"):
            raise ApiError(422, "invalid_mode", "Choose manual or scheduled mode.")
        language = payload.get("language")
        if language is not None and language not in LANGUAGES.values():
            raise ApiError(422, "invalid_language", "Choose a supported language.")
        channel = payload.get("channel", "voice" if self.provider.key else "text")
        if channel not in ("voice", "text"):
            raise ApiError(422, "invalid_channel", "Choose voice or text.")
        if channel == "voice" and not self.provider.key:
            raise ApiError(422, "voice_unavailable", "Configure the OpenRouter key or choose typed mode.")
        request_hash = hashlib.sha256(encode([retailer, at.isoformat(), mode, language, channel]).encode()).hexdigest()
        with connection(self.path, write=True) as conn:
            advisory_lock(conn, "start:" + request_id)
            out = outlet(conn, retailer, lock=True)
            row = conn.execute("SELECT data FROM calls WHERE request_id=?", (request_id,)).fetchone()
            if row:
                prior = json.loads(row["data"])
                if prior["start_hash"] != request_hash:
                    raise ApiError(409, "start_conflict", "The start request ID already has different parameters.")
                return current_view(prior)
            reason, callback_id = eligible(conn, out, at, mode)
            if reason:
                raise ApiError(409, reason, reason.replace("_", " ").capitalize() + ".")
            active = conn.execute("SELECT id,updated FROM calls WHERE retailer=? AND active=1"
                                  + postgres_row_lock(conn, "FOR NO KEY UPDATE"), (retailer,)).fetchone()
            now = db_time(conn)
            if active:
                if now - active["updated"] <= CALL_TIMEOUT:
                    raise ApiError(409, "active_call", "This outlet already has a simulated call.", call_id=active["id"])
                expired = load_call(conn, active["id"])
                self._close(conn, expired, "abandoned")
                expired["version"] += 1
                save_call(conn, expired)
            call = {
                "id": uid(), "retailer_id": retailer, "retailer_name": out["name"], "distributor_id": out["distributor"],
                "business_time": at.isoformat(), "language": language or out["language"],
                "channel": channel, "state": "VERIFYING", "verified": False, "version": 0, "cart_version": 0,
                "cart": [], "review": None, "pending": None, "focus": None, "outcome": None, "order_id": None,
                "followup_id": None, "cross_offered": False, "unclear_count": 0, "provider_turns": 0,
                "turns": [], "start_hash": request_hash, "callback_claim": callback_id,
            }
            self._reply(call, message("open", call["language"], name=out["name"]))
            conn.execute("INSERT INTO calls VALUES (?,?,?,?,?,?,?,?)", (
                call["id"], retailer, out["distributor"], 1, 0, now, request_id, encode(call)))
            if callback_id:
                conn.execute("UPDATE followups SET status='claimed' WHERE id=?", (callback_id,))
        return current_view(call)

    def _reply(self, call, text, transcript=None):
        reply = {"id": uid(), "text": text, "language": call["language"]}
        call["reply"] = reply
        if call["review"] and not call["review"].get("reply_id"):
            call["review"]["reply_id"] = reply["id"]
        call["turns"] = (call["turns"] + [{"transcript": transcript, "reply": reply}])[-40:]

    def _close(self, conn, call, outcome):
        claim = call["callback_claim"]
        if claim:
            conn.execute("UPDATE followups SET status=? WHERE id=? AND status='claimed'",
                         ("pending" if outcome in ("no_answer", "abandoned", "technical_failure") else "completed", claim))
        call.update(state="CLOSED", outcome=outcome, review=None, pending=None)

    def get(self, call_id):
        with connection(self.path) as conn:
            return current_view(load_call(conn, call_id))

    def end(self, call_id, no_answer=False):
        with connection(self.path, write=True) as conn:
            call = load_call(conn, call_id, lock=True)
            if call["state"] in ACTIVE:
                self._close(conn, call, "no_answer" if no_answer and not call["verified"] else "abandoned")
                self._reply(call, message("closed", call["language"]))
                call["version"] += 1
                save_call(conn, call)
            return current_view(call)

    def playback(self, call_id, payload):
        with connection(self.path, write=True) as conn:
            call = load_call(conn, call_id, lock=True)
            review = call["review"]
            if not review or review["id"] != payload.get("review_id") or review["reply_id"] != payload.get("reply_id"):
                raise ApiError(409, "stale_review", "This read-back has been superseded.")
            if not review["presented"]:
                review["presented"] = True
                save_call(conn, call)
            return current_view(call)

    def turn(self, call_id, payload):
        turn_id = text_field(payload, "turn_id")
        version = payload.get("expected_version")
        if type(version) is not int or version < 0:
            raise ApiError(422, "invalid_version", "A nonnegative session version is required.")
        spoken = payload.get("audio") is not None
        review_id = payload.get("active_review_id")
        if review_id is not None and (not isinstance(review_id, str) or len(review_id) > 100):
            raise ApiError(422, "invalid_review", "Invalid review ID.")
        if spoken:
            if payload.get("utterance") is not None:
                raise ApiError(422, "invalid_input", "Send either audio or text.")
            format_ = text_field(payload, "format")
            try:
                data = base64.b64decode(text_field(payload, "audio", max_length=2 * MAX_AUDIO), validate=True)
            except (ValueError, binascii.Error):
                raise ApiError(422, "invalid_audio", "Invalid audio encoding.") from None
            if format_ not in FORMATS or len(data) > MAX_AUDIO or len(data) < 32:
                raise ApiError(422, "invalid_audio", "Unsupported recording or size.")
            digest = hashlib.sha256(data).hexdigest()
        else:
            text = text_field(payload, "utterance", max_length=2000)
            digest = text
        request_hash = hashlib.sha256(encode([digest, spoken, format_ if spoken else None, version, review_id]).encode()).hexdigest()
        with self._exclusive(call_id) as token:
            with connection(self.path) as conn:
                previous = conn.execute("SELECT request_hash,result FROM turns WHERE call_id=? AND id=?",
                                        (call_id, turn_id)).fetchone()
                if previous:
                    if previous["request_hash"] != request_hash:
                        raise ApiError(409, "turn_id_conflict", "Turn ID already used for a different request.")
                    return json.loads(previous["result"])
                call = load_call(conn, call_id)
                if call["state"] not in ACTIVE or call["version"] != version:
                    raise ApiError(409, "stale_call", "The call changed. Refresh its state.", current_version=call["version"])
                if call["provider_turns"] >= 30 and (spoken or self.provider.key):
                    raise ApiError(409, "turn_limit", "The demo call has reached its provider turn limit.")
                catalog = skus(conn, call["distributor_id"])
                context = self._context(call, catalog)
            if spoken:
                text = self.provider.transcribe(data, format_, language=call["language"])
            exact = exact_intent(text, call["state"], call["language"])
            usage = {}
            if exact:
                actions, language = [exact], None
            elif text and self.provider.key:
                parsed, usage = self.provider.interpret(text, context)
                actions, language = parsed["actions"], parsed["language"]
            else:
                actions = local_intents(text, call["state"], call["language"], call["pending"])
                language = None
            with connection(self.path, write=True) as conn:
                if any(action["kind"] == "opt_out" for action in actions):
                    outlet(conn, call["retailer_id"], lock=True)
                call = load_call(conn, call_id, lock=True)
                if call["state"] not in ACTIVE or call["version"] != version:
                    raise ApiError(409, "stale_call", "The call changed while processing.", current_version=call["version"])
                owned = conn.execute("SELECT expires FROM turn_leases WHERE call_id=? AND token=?"
                                     + postgres_row_lock(conn), (call_id, token)).fetchone()
                if not owned or owned["expires"] <= db_time(conn):
                    raise ApiError(409, "turn_expired", "The processing lease expired. Please retry.", retryable=True)
                if spoken or usage:
                    call["provider_turns"] += 1
                explicit_switch = any(action["kind"] == "language" for action in actions)
                if language and not exact and (call["language"] != "kn" or explicit_switch):
                    call["language"] = language
                reply = self._apply(conn, call, actions, text, spoken, review_id, turn_id)
                self._reply(call, reply, text)
                if usage:
                    call["turns"][-1]["model_usage"] = {k: v for k, v in usage.items()
                                                      if k in ("prompt_tokens", "completion_tokens", "cost")}
                call["version"] += 1
                result = current_view(call)
                conn.execute("INSERT INTO turns VALUES (?,?,?,?)", (call_id, turn_id, request_hash, encode(result)))
                save_call(conn, call)
                return result

    def _context(self, call, products):
        data = {
            "phase": call["state"], "language": call["language"], "verified": call["verified"],
            "cart": [(line["sku_id"], line["quantity"]) for line in call["cart"]],
            "focus": call["focus"], "pending": call["pending"],
            "recent_retailer_turns": [t["transcript"] for t in call["turns"][-3:] if t["transcript"]],
            "catalogue": [[p["id"], p["name"], p["pack"]] for p in products] if call["verified"] else [],
        }
        return data

    def _followup(self, conn, call, kind, text, due=None):
        key = uid()
        conn.execute("INSERT INTO followups VALUES (?,?,?,?,?,?,?,?)", (
            key, call["id"], call["retailer_id"], kind, due, "pending", text[:350], call["language"]))
        call["followup_id"] = key

    def _finish_callback(self, conn, call, actions, text):
        if affirmative(text, call["language"]):
            self._followup(conn, call, "callback", "Retailer agreed to a callback.", call["pending"]["due"])
            self._close(conn, call, "callback_scheduled")
            return message("callback_saved", call["language"])
        when = callback_time(text, time_field(call["business_time"]))
        if when:
            return self._callback(conn, call, text)
        return message("callback_time", call["language"])

    def _callback(self, conn, call, detail):
        when = callback_time(detail, time_field(call["business_time"]))
        call.update(review=None, pending={"kind": "callback"}, state="DISCOVERY" if call["verified"] else "VERIFYING")
        if not when:
            return message("callback_time", call["language"])
        call.update(state="CALLBACK_REVIEW", pending={"kind": "callback", "due": when.isoformat()})
        readable = when.strftime("%d %B at %I:%M %p")
        return message("callback_review", call["language"], when=readable)

    def _review(self, conn, call, prepend=""):
        lang = call["language"]
        if not call["cart"]:
            call.update(state="DISCOVERY", review=None, pending=None)
            return message("empty", lang)
        products = {p["id"]: p for p in skus(conn, call["distributor_id"])}
        lines = []
        for line in call["cart"]:
            p = products[line["sku_id"]]
            if line["quantity"] > p["available"] or p["billing"] != line["unit_billing_price_paise"]:
                call.update(state="CART", review=None)
                return message("changed", lang)
            lines.append(item_line(p, line["quantity"]))
        total = sum(line["line_total_paise"] for line in lines)
        call.update(state="REVIEW", pending=None,
                    review={"id": uid(), "cart_version": call["cart_version"], "items": lines,
                            "total_paise": total, "presented": False, "reply_id": None})
        return prepend + message("review", lang, items=display_items(lines, lang), total=rupees(total))

    def _commit(self, conn, call, spoken, review_id, turn_id):
        lang = call["language"]
        quote = call["review"]
        if (not quote or review_id != quote["id"] or quote["cart_version"] != call["cart_version"]
                or (call["channel"] == "voice" and (not quote["presented"] or not spoken))):
            return self._review(conn, call, message("approve", lang) + " ")
        # Acquire stock locks in SKU order so competing multi-line orders
        # cannot allocate the same stock or deadlock on reversed cart order.
        for line in sorted(quote["items"], key=lambda item: item["sku_id"]):
            params = (call["distributor_id"], line["sku_id"])
            conn.execute("SELECT remaining FROM stock WHERE distributor=? AND sku=?"
                         + postgres_row_lock(conn), params).fetchone()
            conn.execute("SELECT billing FROM products WHERE id=?"
                         + postgres_row_lock(conn, "FOR SHARE"), (line["sku_id"],)).fetchone()
        current = {p["id"]: p for p in skus(conn, call["distributor_id"])}
        for line in quote["items"]:
            p = current[line["sku_id"]]
            if (p["billing"] != line["unit_billing_price_paise"] or
                    not p["minimum"] <= line["quantity"] <= p["available"]):
                call.update(state="CART", review=None)
                return message("changed", lang)
        key = uid()
        order = {
            "schema_version": "1.0", "order_id": key, "call_id": call["id"], "retailer_id": call["retailer_id"],
            "distributor_id": call["distributor_id"], "currency": "INR", "items": quote["items"],
            "order_total_paise": quote["total_paise"], "confirmation_status": "confirmed",
            "confirmed_at": datetime.now(IST).isoformat(timespec="seconds"),
            "business_time": call["business_time"], "confirmed_cart_version": quote["cart_version"],
            "confirmation_turn_id": turn_id, "fulfilment_status": "simulated",
        }
        conn.execute("INSERT INTO orders VALUES (?,?,?,?)", (key, call["id"], quote["id"], encode(order)))
        for line in quote["items"]:
            qty, sku, dist = line["quantity"], line["sku_id"], call["distributor_id"]
            update = conn.execute("UPDATE stock SET remaining=remaining-? WHERE distributor=? AND sku=? AND remaining>=?",
                                  (qty, dist, sku, qty))
            if update.rowcount != 1:
                raise ApiError(409, "stock_changed", "Stock changed before order allocation.")
            conn.execute("INSERT INTO movements VALUES (?,?,?,?)", (key, dist, sku, qty))
        enqueue(conn, "order:" + key, "order", call["distributor_id"], {"order_id": key})
        call["order_id"] = key
        self._close(conn, call, "confirmed_order")
        return message("saved", lang)

    def _apply(self, conn, call, actions, text, spoken, review_id, turn_id):
        lang = call["language"]
        kinds = {a["kind"] for a in actions}
        if "opt_out" in kinds:
            conn.execute("INSERT INTO opt_outs VALUES (?,?,?) ON CONFLICT(retailer) DO NOTHING",
                         (call["retailer_id"], call["id"], datetime.now(IST).isoformat()))
            conn.execute("UPDATE followups SET status='cancelled' WHERE retailer=? AND kind='callback' AND status IN ('pending','claimed')",
                         (call["retailer_id"],))
            self._close(conn, call, "opted_out")
            return message("opt_out", lang)
        if "wrong_party" in kinds:
            self._close(conn, call, "wrong_party")
            return message("wrong", lang)
        if "language" in kinds:
            name = next((a["detail"] for a in actions if a["kind"] == "language"), None)
            if name in LANGUAGES.values():
                call["language"] = lang = name
        for kind, outcome in (("complaint", "complaint_logged"), ("human", "human_handoff"), ("insight", "no_order")):
            if kind in kinds:
                self._followup(conn, call, kind, text)
                self._close(conn, call, outcome)
                return message(kind, lang)
        if call["state"] == "CALLBACK_REVIEW" and not kinds & {"callback", "busy", "decline"}:
            return self._finish_callback(conn, call, actions, text)
        if "callback" in kinds or "busy" in kinds or (call["pending"] or {}).get("kind") == "callback" and "decline" not in kinds:
            return self._callback(conn, call, text)
        if "decline" in kinds:
            if (call["pending"] or {}).get("kind") == "offer" and call["cart"]:
                call["pending"] = None
                return self._review(conn, call)
            self._close(conn, call, "declined")
            return message("decline", lang)
        if call["state"] == "VERIFYING":
            if "verify" in kinds or call["verified"] and affirmative(text, lang):
                was_verified = call["verified"]
                call["verified"] = True
                if was_verified:
                    call["state"] = "DISCOVERY"
                    return message("discover", lang)
                return message("time", lang)
            return message("time", lang) if call["verified"] else message("identity", lang, name=call["retailer_name"])
        if not text:
            response = self._unclear(call)
            return self._review(conn, call, response + " ") if call["review"] else response
        # A free-form classifier cannot create a confirmation.
        if call["state"] == "REVIEW" and affirmative(text, lang):
            return self._commit(conn, call, spoken, review_id, turn_id)
        if kinds == {"language"}:
            return self._review(conn, call) if call["review"] else message("added", lang, items=display_items(call["cart"], lang)) if call["cart"] else message("discover", lang)
        products = skus(conn, call["distributor_id"])
        out = outlet(conn, call["retailer_id"])
        draft_was_reviewed = call["state"] == "REVIEW"
        edits = [a for a in actions if a["kind"] in ("set", "add", "remove")]
        # Preserve an explicit pack even when interpretation returns only a brand.
        if len(edits) == 1 and edits[0]["kind"] != "remove" and names_product(text) and PACK.search(normalized_product(text)):
            heard = {p["id"] for p in match_products(products, text)}
            interpreted = {p["id"] for p in match_products(products, edits[0]["product"])}
            if heard and (not interpreted or not interpreted <= heard):
                edits = [edits[0] | {"product": text}]
        pending = call["pending"] or {}
        if pending.get("purpose") in ("price", "stock", "need") and kinds <= {"clarify", "unknown"}:
            matches = match_products(products, text, pending["candidates"])
            if len(matches) == 1:
                call["pending"] = None
                request = act(pending["purpose"], matches[0]["id"], detail="mrp" if pending["mrp"] else None)
                return self._product_question(conn, call, out, products, request)
        if pending.get("kind") == "offer" and affirmative(text, lang):
            edits = [act("set", pending["sku"], pending["quantity"], "units")]
        if edits or "clarify" in kinds and pending.get("kind") in ("item", "quantity"):
            if not edits:
                edits = [act("set", text, pending.get("quantity"), pending.get("unit"))]
            if draft_was_reviewed:
                call.update(state="CART", review=None)
            response = self._edits(call, products, edits)
            if response:
                return response
            if draft_was_reviewed or "review" in kinds or pending.get("kind") == "offer":
                return self._review(conn, call)
            if not call["cart"]:
                return message("empty", lang)
            cross = self._offer(conn, call, out, products)
            return message("added", lang, items=display_items(call["cart"], lang)) if not cross else cross
        if "review" in kinds:
            return self._review(conn, call)
        if "confirm" in kinds:
            return self._review(conn, call, (message("approve", lang) + " ") if draft_was_reviewed else "")
        if "discount" in kinds:
            response = message("discount", lang)
        elif kinds & {"need", "price", "stock", "recommend"}:
            requested = next(a for a in actions if a["kind"] in ("need", "price", "stock", "recommend"))
            response = self._product_question(conn, call, out, products, requested)
        elif "clarify" in kinds and any(a["detail"] == "quantity" for a in actions):
            if call["focus"]:
                call["pending"] = {"kind": "quantity", "candidates": [call["focus"]]}
            response = message("quantity", lang, product="that product")
        else:
            response = self._unclear(call)
        if draft_was_reviewed:
            if call["pending"]:
                call.update(state="CART", review=None)
            else:
                return self._review(conn, call, response + " ")
        return response

    def _unclear(self, call):
        call["unclear_count"] += 1
        key = "help" if call["unclear_count"] >= 2 else "unclear"
        return message(key, call["language"])

    def _edits(self, call, products, edits):
        lang = call["language"]
        cart = {line["sku_id"]: line for line in call["cart"]}
        original = dict(cart)
        pending = call["pending"] or {}
        scope = pending.get("candidates") if pending.get("kind") != "offer" else None
        focus = call["focus"]
        for edit in edits:
            phrase = edit["product"]
            current = match_products(products, phrase) if phrase else []
            if scope:
                scoped = match_products(products, phrase, scope)
                if not names_product(phrase):
                    if phrase and not scoped:
                        return message("missing", lang)
                    current = scoped
                elif scoped and len(current) != 1:
                    current = scoped
            if not current and not phrase:
                if focus:
                    current = match_products(products, focus)
                elif len(cart) == 1:
                    current = match_products(products, next(iter(cart)))
            if len(current) != 1:
                if current:
                    call["pending"] = {"kind": "item", "candidates": [p["id"] for p in current],
                                       "quantity": edit["quantity"], "unit": edit["unit"]}
                    return message("ambiguous", lang, options=", ".join(label(p) for p in current[:3]))
                return message("missing", lang)
            p = current[0]
            sku = p["id"]
            if edit["kind"] == "remove":
                cart.pop(sku, None)
                continue
            quantity = edit["quantity"]
            unit = edit["unit"]
            if quantity is None and pending.get("kind") == "item" and sku in (scope or []):
                quantity, unit = pending.get("quantity"), pending.get("unit")
            if unit == "boxes":
                call["pending"] = {"kind": "quantity", "candidates": [sku]}
                return message("case", lang)
            if not p["available"]:
                call["pending"] = None
                return self._stockout(call, products, p)
            count = units(quantity, unit, p)
            if count is None:
                call["pending"] = {"kind": "quantity", "candidates": [sku]}
                return message("quantity", lang, product=label(p))
            if edit["kind"] == "add" and sku in cart:
                count += cart[sku]["quantity"]
            if count > p["available"]:
                call["pending"] = {"kind": "quantity", "candidates": [sku]}
                return message("shortage", lang, product=label(p), maximum=p["available"])
            if count < p["minimum"]:
                call["pending"] = {"kind": "quantity", "candidates": [sku]}
                return message("minimum", lang, product=label(p), minimum=p["minimum"])
            cart[sku] = item_line(p, count)
            focus = sku
        if original != cart:
            call["cart_version"] += 1
        if focus not in cart:
            focus = next(reversed(cart)) if cart else None
        call.update(cart=list(cart.values()), focus=focus, pending=None, review=None,
                    state="CART" if cart else "DISCOVERY", unclear_count=0)
        return None

    def _stockout(self, call, products, p):
        lang = call["language"]
        response = message("stockout", lang, product=label(p))
        similar = substitute(products, p)
        if similar:
            call["pending"] = {"kind": "quantity", "candidates": [similar["id"]]}
            response += " " + message("alternative", lang, product=label(similar))
        return response

    def _product_question(self, conn, call, out, products, request):
        lang = call["language"]
        matches = match_products(products, request["product"])
        at = time_field(call["business_time"])
        kind = request["kind"]
        if kind == "recommend" and request.get("detail") == "larger_pack":
            option = larger_pack(products, request["product"], call["focus"])
            if option is None:
                return message("no_upsell", lang)
            call["pending"] = {"kind": "offer", "sku": option["id"], "quantity": option["minimum"],
                               "candidates": [option["id"]]}
            return message("upsell", lang, product=label(option), price=rupees(option["billing"]))
        if kind == "recommend" or (kind == "need" and not matches):
            ranked = recommendations(conn, out, products, at, exclude=[line["sku_id"] for line in call["cart"]])
            if not ranked:
                return message("discover", lang)
            p, qty, past = ranked[0]
            call["pending"] = {"kind": "offer", "sku": p["id"], "quantity": qty, "candidates": [p["id"]]}
            return message("recommend", lang, last=past["last"], product=label(p), quantity=qty)
        if len(matches) > 1:
            call["pending"] = {"kind": "item", "candidates": [p["id"] for p in matches], "purpose": kind,
                               "mrp": request.get("detail") == "mrp"}
            return message("ambiguous", lang, options=", ".join(label(p) for p in matches[:3]))
        if not matches:
            return message("missing", lang)
        p = matches[0]
        if kind == "price":
            if request.get("detail") == "mrp":
                return message("mrp", lang, product=label(p), price=rupees(p["mrp"]))
            return message("price", lang, product=label(p), price=rupees(p["billing"]), unit=p["unit"])
        if not p["available"]:
            return self._stockout(call, products, p)
        if kind == "stock":
            return message("stock", lang, product=label(p), maximum=p["available"])
        ranked = recommendations(conn, out, [p], at)
        if ranked:
            _, qty, past = ranked[0]
            call["pending"] = {"kind": "offer", "sku": p["id"], "quantity": qty, "candidates": [p["id"]]}
            return message("recommend", lang, last=past["last"], product=label(p), quantity=qty)
        call["pending"] = {"kind": "quantity", "candidates": [p["id"]]}
        return message("quantity", lang, product=label(p))

    def _offer(self, conn, call, out, products):
        if call["cross_offered"]:
            return None
        call["cross_offered"] = True
        chosen = {line["sku_id"] for line in call["cart"]}
        current = [p for p in products if p["id"] in chosen]
        primary = {p["category"] for p in current}
        brands = {p["brand"] for p in current}
        names = {p["name"] for p in current}
        potential = [p for p in products if p["category"] not in primary or p["name"] in names]
        ranked = recommendations(conn, out, potential, time_field(call["business_time"]), exclude=chosen, cross=True)
        if not ranked:
            return None
        complement = [row for row in ranked if row[0]["category"] not in primary and row[0]["brand"] not in brands]
        p, qty, past = (complement or ranked)[0]
        call["pending"] = {"kind": "offer", "sku": p["id"], "quantity": qty, "candidates": [p["id"]]}
        lang = call["language"]
        boundary = {"hi": "। कुछ और", "kn": ". ಇನ್ನೇನಾದರೂ"}.get(lang, ". Anything else")
        intro = message("added", lang, items=display_items(call["cart"], lang)).split(boundary, 1)[0]
        offer = message("cross" if past else "new_cross", lang, product=label(p), quantity=qty)
        return intro + ("। " if lang == "hi" else ". ") + offer

    def order(self, order_id):
        with connection(self.path) as conn:
            row = conn.execute("SELECT data FROM orders WHERE id=?", (order_id,)).fetchone()
            if not row:
                raise ApiError(404, "order_not_found", "Order not found.")
            order = json.loads(row["data"])
            receipt = conn.execute("SELECT acknowledgement FROM order_receipts WHERE order_id=?", (order_id,)).fetchone()
            if receipt:
                order["simulated_distributor_acknowledgement"] = receipt["acknowledgement"]
            return order

    def followups(self):
        with connection(self.path) as conn:
            return [dict(row) for row in conn.execute(
                "SELECT f.* FROM followups f JOIN calls c ON c.id=f.call_id ORDER BY c.updated DESC,f.id LIMIT 100")]

    def scenarios(self):
        with connection(self.path) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM scenarios ORDER BY id")]

    def speech(self, call_id, reply_id):
        with connection(self.path) as conn:
            call = load_call(conn, call_id)
            reply = next((t["reply"] for t in reversed(call["turns"]) if t["reply"]["id"] == reply_id), None)
            if not reply:
                raise ApiError(404, "reply_not_found", "Reply not found.")
            terms = [label(p) for p in skus(conn, call["distributor_id"])] + [call["retailer_name"]]
        key = (reply_id, self.provider.tts_model, self.provider.voice)
        with self._lock:
            if key in self._audio:
                self._audio.move_to_end(key)
                return self._audio[key]
            if key in self._speaking:
                raise ApiError(409, "speech_processing", "This reply is still being synthesized.", retryable=True)
            self._speaking.add(key)
        try:
            text = reply["text"]
            if reply["language"] not in ("hi", "en", "kn"):
                text = self._translate_reply(text, reply["language"], terms)
            audio = self.provider.speak(text)
            with self._lock:
                self._audio[key] = audio
                while len(self._audio) > 24 or sum(len(entry[0]) for entry in self._audio.values()) > 16_000_000:
                    self._audio.popitem(last=False)
            return audio
        finally:
            with self._lock:
                self._speaking.remove(key)

    def _translate_reply(self, text, language, terms):
        protected = []
        names = "|".join(re.escape(term) for term in sorted(terms, key=len, reverse=True))

        def replace(match):
            protected.append(match[0])
            return f"[[{len(protected) - 1}]]"

        template = re.sub(f"{names}|₹?\\d+(?:\\.\\d+)?", replace, text)
        localized = self.provider.translate(template, language)
        tags = re.findall(r"\[\[(\d+)\]\]", localized)
        if sorted(tags) != sorted(map(str, range(len(protected)))):
            raise ProviderError("The regional-language reply did not preserve the product and price values.")
        return re.sub(r"\[\[(\d+)\]\]", lambda match: protected[int(match[1])], localized)
