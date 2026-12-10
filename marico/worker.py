"""Run synthetic dial dispatch and simulated distributor delivery separately."""

import argparse
import json
import logging
import os
import signal
from datetime import date, timedelta
from threading import Event

from .agent import Agent, ApiError, time_field
from .data import ROOT, connection, db_time, initialize, parse_window
from .jobs import claim, complete, deliver_simulated_order, enqueue_dials
from .provider import OpenRouter, settings

LOG = logging.getLogger("marico.worker")


def enqueue_due(database, at, channel, *, batch_size=500):
    """Walk indexed outlet IDs in bounded transactions and deduplicate by day."""
    cursor = ""
    created = 0
    while True:
        with connection(database) as conn:
            batch = conn.execute("""
                SELECT r.id,r.distributor,r."window",r.frequency,
                       (SELECT MAX(h.ordered) FROM history h WHERE h.retailer=r.id) AS latest,
                       EXISTS(SELECT 1 FROM followups f WHERE f.retailer=r.id AND f.kind='callback'
                              AND f.status='pending' AND f.due<=?) AS callback
                  FROM retailers r
                 WHERE r.id>? AND r.dnc=0 AND NOT EXISTS(SELECT 1 FROM opt_outs o WHERE o.retailer=r.id)
                 ORDER BY r.id LIMIT ?
                """, (at.isoformat(), cursor, batch_size)).fetchall()
        if not batch:
            return created
        with connection(database, write=True) as conn:
            now = db_time(conn)
            entries = []
            for row in batch:
                if not row["callback"]:
                    start, end = parse_window(row["window"])
                    if not start <= at.time() < end:
                        continue
                    if row["latest"] and at.date() < date.fromisoformat(row["latest"]) + timedelta(days=row["frequency"]):
                        continue
                key = f"dial:{at.date().isoformat()}:{row['id']}"
                payload = {"request_id": key, "retailer_id": row["id"], "effective_at": at.isoformat(),
                           "mode": "scheduled", "channel": channel}
                entries.append((key, row["distributor"], payload, int(row["callback"])))
            created += enqueue_dials(conn, entries, now)
        cursor = batch[-1]["id"]


def work_one(agent, kind, *, distributor=None):
    job = claim(agent.path, kind, distributor=distributor)
    if job is None:
        return False
    try:
        if kind == "order":
            deliver_simulated_order(agent.path, job)
        else:
            # start() repeats eligibility and suppression checks inside its
            # transaction. The request ID stays stable across retries.
            call = agent.start(job["payload"])
            with connection(agent.path, write=True) as conn:
                complete(conn, job, {"call_id": call["id"]})
    except ApiError as failure:
        with connection(agent.path, write=True) as conn:
            complete(conn, job, None, error=failure.data["code"], retry=failure.data.get("retryable", False))
    return True


def main():
    parser = argparse.ArgumentParser(description="Marico synthetic worker")
    parser.add_argument("--database", default=os.environ.get("MARICO_DATABASE_URL")
                        or os.environ.get("DATABASE_PATH", str(ROOT / ".runtime" / "demo.sqlite3")))
    commands = parser.add_subparsers(dest="command", required=True)
    schedule = commands.add_parser("enqueue", help="Schedule eligible outlets at a simulated IST timestamp")
    schedule.add_argument("--at", required=True)
    schedule.add_argument("--channel", choices=("text", "voice"), default="text")
    run = commands.add_parser("run", help="Consume one durable queue")
    run.add_argument("--kind", choices=("dial", "order"), required=True)
    run.add_argument("--distributor")
    run.add_argument("--once", action="store_true")
    commands.add_parser("status", help="Show job counts and synthetic OMS receipt count")
    args = parser.parse_args()
    initialize(args.database)
    if args.command == "enqueue":
        try:
            at = time_field(args.at)
        except ApiError as error:
            parser.error(str(error))
        print(f"Queued {enqueue_due(args.database, at, args.channel)} synthetic calls.", flush=True)
    elif args.command == "status":
        with connection(args.database) as conn:
            groups = [dict(row) for row in conn.execute(
                "SELECT kind,state,COUNT(*) AS count FROM jobs GROUP BY kind,state ORDER BY kind,state")]
            count = conn.execute("SELECT COUNT(*) FROM order_receipts").fetchone()[0]
        print(json.dumps({"jobs": groups, "simulated_oms_receipts": count}, indent=2))
    else:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        agent = Agent(args.database, OpenRouter(settings()))
        stop = Event()
        signal.signal(signal.SIGTERM, lambda _signum, _frame: stop.set())
        while not stop.is_set():
            try:
                busy = work_one(agent, args.kind, distributor=args.distributor)
            except Exception:
                if args.once:
                    raise
                # Leave an interrupted claim leased for bounded recovery.
                LOG.error("Worker attempt failed. A claimed job will be recovered after its lease expires.")
                busy = False
            if args.once:
                return
            if not busy:
                stop.wait(0.5)


if __name__ == "__main__":
    main()
