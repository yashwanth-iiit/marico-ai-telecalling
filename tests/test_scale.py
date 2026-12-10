import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from marico.agent import Agent, ApiError, time_field
from marico.data import connection, initialize
from marico.jobs import claim, complete, deliver_simulated_order, enqueue
from marico.language import act
from marico.provider import OpenRouter
from marico.worker import enqueue_due, work_one


def start(agent, retailer="R002", request_id=None):
    row = next(outlet for outlet in agent.retailers() if outlet["id"] == retailer)
    return agent.start({"retailer_id": retailer, "request_id": request_id or uuid4().hex,
                        "effective_at": row["suggested_at"], "language": "en", "channel": "text"})


def packet(call, utterance):
    return {"turn_id": uuid4().hex, "expected_version": call["version"], "utterance": utterance,
            "active_review_id": (call["review"] or {}).get("id")}


def turn(agent, call, utterance):
    return agent.turn(call["id"], packet(call, utterance))


class ScaleCases:
    def setUp(self):
        self.database = self.make_database()
        initialize(self.database)
        self.api_a = Agent(self.database, OpenRouter({}))
        self.api_b = Agent(self.database, OpenRouter({}))

    def reviewed(self, agent, retailer, item):
        call = start(agent, retailer)
        for utterance in ("yes", "yes", item, "review"):
            call = turn(agent, call, utterance)
        return call

    def test_replicas_share_start_idempotency_and_turn_state(self):
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(lambda replica: start(replica, request_id="shared"), (self.api_a, self.api_b))
        self.assertEqual(first["id"], second["id"])
        advanced = turn(self.api_b, first, "yes")
        self.assertEqual(self.api_a.get(first["id"])["version"], advanced["version"])

    def test_distributed_turn_lease_avoids_concurrent_model_calls(self):
        entered, leave = Event(), Event()

        class SlowProvider(OpenRouter):
            def interpret(self, utterance, context):
                entered.set()
                if not leave.wait(5):
                    raise RuntimeError("Test worker never released")
                return {"actions": [act("verify")], "language": None}, {}

        self.api_a.provider = SlowProvider({"OPENROUTER_API_KEY": "fixture-only"})
        call = start(self.api_a)
        request = packet(call, "This is our store")
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.api_a.turn, call["id"], request)
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaises(ApiError) as error:
                    self.api_b.turn(call["id"], request)
                self.assertEqual(error.exception.data["code"], "turn_processing")
            finally:
                leave.set()
            applied = future.result(timeout=5)
        self.assertEqual(self.api_b.turn(call["id"], request), applied)

    def test_stock_is_allocated_once_and_outbox_is_delivered_once(self):
        call_a = self.reviewed(self.api_a, "R002", "send 6 packs of P008")
        call_b = self.reviewed(self.api_b, "R003", "send 6 packs of P008")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(turn, self.api_a, call_a, "yes"),
                       pool.submit(turn, self.api_b, call_b, "yes")]
            calls = [future.result(timeout=6) for future in results]
        [saved] = [call for call in calls if call["order_id"]]
        rejected = next(call for call in calls if not call["order_id"])
        self.assertIn("Stock or price changed", rejected["reply"]["text"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            delivered = list(pool.map(lambda api: work_one(api, "order"), (self.api_a, self.api_b)))
        self.assertEqual(sum(delivered), 1)
        order = self.api_b.order(saved["order_id"])
        self.assertEqual(order["simulated_distributor_acknowledgement"], "SIM-" + saved["order_id"])
        with connection(self.database) as conn:
            stock = conn.execute("SELECT remaining FROM stock WHERE distributor='D001' AND sku='P008'").fetchone()[0]
            counts = [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                      for table in ("orders", "movements", "order_receipts")]
        self.assertEqual(stock, 0)
        self.assertEqual(counts, [1, 1, 1])

    def test_abandoned_claim_is_fenced_and_recoverable(self):
        call = self.reviewed(self.api_a, "R002", "send 2 pieces of P002")
        saved = turn(self.api_b, call, "yes")
        first = claim(self.database, "order")
        with connection(self.database, write=True) as conn:
            conn.execute("UPDATE jobs SET expires=0 WHERE id=?", (first["id"],))
        second = claim(self.database, "order")
        self.assertEqual(second["attempts"], 2)
        self.assertNotEqual(first["token"], second["token"])
        self.assertFalse(deliver_simulated_order(self.database, first))
        self.assertTrue(deliver_simulated_order(self.database, second))
        self.assertIsNone(claim(self.database, "order"))
        self.assertIn("simulated_distributor_acknowledgement", self.api_a.order(saved["order_id"]))

    def test_scheduler_deduplicates_and_dispatch_rechecks_opt_out(self):
        at = time_field("2026-12-09T17:10+05:30")
        self.assertGreater(enqueue_due(self.database, at, "text", batch_size=7), 0)
        self.assertEqual(enqueue_due(self.database, at, "text", batch_size=11), 0)
        call = start(self.api_a)
        turn(self.api_a, call, "do not call again")
        job_id = "dial:2026-12-09:R002"
        with connection(self.database, write=True) as conn:
            conn.execute("UPDATE jobs SET priority=99 WHERE id=?", (job_id,))
        self.assertTrue(work_one(self.api_b, "dial"))
        with connection(self.database) as conn:
            job = conn.execute("SELECT state,result FROM jobs WHERE id=?", (job_id,)).fetchone()
        self.assertEqual(job["state"], "dead")
        self.assertIn("do_not_call", job["result"])

    def test_worker_recovers_dial_created_before_acknowledgement(self):
        key = "dial:recovered"
        with connection(self.database, write=True) as conn:
            enqueue(conn, key, "dial", "D001", {"request_id": key, "retailer_id": "R002",
                    "effective_at": "2026-12-09T17:10+05:30", "mode": "scheduled", "channel": "text"})
        first = claim(self.database, "dial")
        made = self.api_a.start(first["payload"])
        with connection(self.database, write=True) as conn:
            conn.execute("UPDATE jobs SET expires=0 WHERE id=?", (key,))
            self.assertFalse(complete(conn, first, {"call_id": made["id"]}))
        self.assertTrue(work_one(self.api_b, "dial"))
        with connection(self.database) as conn:
            row = conn.execute("SELECT state,result FROM jobs WHERE id=?", (key,)).fetchone()
            count = conn.execute("SELECT COUNT(*) FROM calls WHERE request_id=?", (key,)).fetchone()[0]
        self.assertEqual((row["state"], count), ("done", 1))
        self.assertIn(made["id"], row["result"])


class SQLiteScaleTests(ScaleCases, unittest.TestCase):
    def make_database(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return Path(folder.name) / "test.sqlite3"



@unittest.skipUnless(os.environ.get("MARICO_TEST_POSTGRES_URL"), "requires a PostgreSQL test database")
class PostgresScaleTests(ScaleCases, unittest.TestCase):
    def make_database(self):
        import psycopg
        from psycopg import sql
        from marico.postgres import pool_for

        base = os.environ["MARICO_TEST_POSTGRES_URL"]
        schema = "marico_test_" + uuid4().hex
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        parts = urlsplit(base)
        query = dict(parse_qsl(parts.query))
        query["options"] = (query.get("options", "") + f" -c search_path={schema}").strip()
        dsn = urlunsplit(parts._replace(query=urlencode(query, quote_via=quote)))

        def tidy():
            pool_for(dsn).close()
            with psycopg.connect(base, autocommit=True) as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        self.addCleanup(tidy)
        return dsn


if __name__ == "__main__":
    unittest.main()
