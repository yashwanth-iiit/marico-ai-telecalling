"""Durable queues with short, expiring claims and fenced completion."""

import json
from uuid import uuid4

from .data import connection, db_time, encode, postgres_row_lock

MAX_ATTEMPTS = 5
LEASE_SECONDS = 30


def enqueue(conn, key, kind, distributor, payload, *, priority=0, available=None):
    result = conn.execute("""
        INSERT INTO jobs(id,kind,distributor,payload,state,priority,available)
        VALUES(?,?,?,?,'queued',?,?) ON CONFLICT(id) DO NOTHING
        """, (key, kind, distributor, encode(payload), priority, db_time(conn) if available is None else available))
    return result.rowcount == 1


def enqueue_dials(conn, entries, available):
    if not entries:
        return 0
    values = ",".join("(?, 'dial', ?, ?, 'queued', ?, ?)" for _ in entries)
    parameters = [value for key, distributor, payload, priority in entries
                  for value in (key, distributor, encode(payload), priority, available)]
    return conn.execute(
        "INSERT INTO jobs(id,kind,distributor,payload,state,priority,available) VALUES "
        + values + " ON CONFLICT(id) DO NOTHING", parameters,
    ).rowcount


def claim(database, kind, *, distributor=None):
    with connection(database, write=True) as conn:
        now = db_time(conn)
        criteria = "kind=?"
        parameters = [kind]
        if distributor:
            criteria += " AND distributor=?"
            parameters.append(distributor)
        while True:
            row = conn.execute(
                f"""SELECT * FROM jobs WHERE {criteria}
                    AND ((state='queued' AND available<=?) OR (state='leased' AND expires<=?))
                    ORDER BY priority DESC,available,id LIMIT 1"""
                + postgres_row_lock(conn, "FOR UPDATE SKIP LOCKED"), (*parameters, now, now),
            ).fetchone()
            if not row:
                return None
            if row["attempts"] < MAX_ATTEMPTS:
                break
            conn.execute("UPDATE jobs SET state='dead',token=NULL,expires=NULL,result=? WHERE id=?",
                         (encode({"error": "retry_limit"}), row["id"]))
        token = uuid4().hex
        conn.execute("UPDATE jobs SET state='leased',attempts=attempts+1,token=?,expires=? WHERE id=?",
                     (token, now + LEASE_SECONDS, row["id"]))
        return dict(row) | {"token": token, "attempts": row["attempts"] + 1, "payload": json.loads(row["payload"])}


def complete(conn, job, result, *, error=None, retry=False):
    now = db_time(conn)
    if error is None:
        state, available, payload = "done", now, result
    else:
        state = "queued" if retry and job["attempts"] < MAX_ATTEMPTS else "dead"
        available = now + min(60, 2 ** job["attempts"]) if state == "queued" else now
        payload = {"error": error}
    return conn.execute(
        """UPDATE jobs SET state=?,available=?,token=NULL,expires=NULL,result=?
           WHERE id=? AND state='leased' AND token=? AND expires>?""",
        (state, available, encode(payload), job["id"], job["token"], now),
    ).rowcount == 1


def deliver_simulated_order(database, job):
    """Store one synthetic OMS acknowledgement with the queue transition."""
    order_id = job["payload"]["order_id"]
    receipt = "SIM-" + order_id
    with connection(database, write=True) as conn:
        if not complete(conn, job, {"order_id": order_id, "acknowledgement": receipt}):
            return False
        conn.execute("""
            INSERT INTO order_receipts VALUES(?,?,?) ON CONFLICT(order_id) DO NOTHING
            """, (order_id, receipt, db_time(conn)))
    return True
