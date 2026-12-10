import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from .postgres import PostgresConnection, pool_for

ROOT = Path(__file__).resolve().parent.parent
WORKBOOK = ROOT / "Marico_Synthetic_Data.xlsx"
LANGUAGES = {
    "Hindi": "hi", "English": "en", "Tamil": "ta", "Gujarati": "gu",
    "Marathi": "mr", "Telugu": "te", "Kannada": "kn", "Malayalam": "ml",
    "Bengali": "bn", "Odia": "or", "Assamese": "as",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS dataset (fingerprint TEXT PRIMARY KEY, as_of TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS retailers (
    id TEXT PRIMARY KEY, distributor TEXT NOT NULL, contact TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL, city TEXT NOT NULL, type TEXT NOT NULL, segment TEXT NOT NULL,
    language TEXT NOT NULL, "window" TEXT NOT NULL, brands TEXT NOT NULL,
    frequency INTEGER NOT NULL CHECK(frequency > 0), typical INTEGER NOT NULL,
    cross_sell TEXT NOT NULL, dnc INTEGER NOT NULL CHECK(dnc IN (0,1))
);
CREATE TABLE IF NOT EXISTS products (
    id TEXT PRIMARY KEY, brand TEXT NOT NULL, name TEXT NOT NULL, pack TEXT NOT NULL,
    category TEXT NOT NULL, unit TEXT NOT NULL, minimum INTEGER NOT NULL CHECK(minimum > 0),
    billing INTEGER NOT NULL CHECK(billing > 0), mrp INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS stock (
    distributor TEXT NOT NULL, sku TEXT REFERENCES products(id), as_of TEXT NOT NULL,
    baseline INTEGER NOT NULL CHECK(baseline >= 0),
    remaining INTEGER NOT NULL CHECK(remaining >= 0 AND remaining <= baseline),
    PRIMARY KEY(distributor, sku)
);
CREATE TABLE IF NOT EXISTS history (
    id TEXT PRIMARY KEY, retailer TEXT REFERENCES retailers(id), sku TEXT REFERENCES products(id),
    ordered TEXT NOT NULL, last INTEGER NOT NULL, previous INTEGER NOT NULL,
    monthly REAL NOT NULL, days INTEGER NOT NULL, UNIQUE(retailer,sku)
);
CREATE TABLE IF NOT EXISTS scenarios (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, setup TEXT NOT NULL,
    expected TEXT NOT NULL, criteria TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY, retailer TEXT REFERENCES retailers(id), distributor TEXT NOT NULL,
    active INTEGER NOT NULL, version INTEGER NOT NULL, updated DOUBLE PRECISION NOT NULL,
    request_id TEXT UNIQUE NOT NULL, data TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_call ON calls(retailer) WHERE active = 1;
CREATE TABLE IF NOT EXISTS turns (
    call_id TEXT REFERENCES calls(id), id TEXT NOT NULL, request_hash TEXT NOT NULL,
    result TEXT NOT NULL, PRIMARY KEY(call_id,id)
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, call_id TEXT UNIQUE REFERENCES calls(id), review_id TEXT UNIQUE NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS movements (
    order_id TEXT REFERENCES orders(id), distributor TEXT, sku TEXT, quantity INTEGER CHECK(quantity > 0),
    PRIMARY KEY(order_id,sku), FOREIGN KEY(distributor,sku) REFERENCES stock(distributor,sku)
);
CREATE TABLE IF NOT EXISTS followups (
    id TEXT PRIMARY KEY, call_id TEXT REFERENCES calls(id), retailer TEXT REFERENCES retailers(id),
    kind TEXT NOT NULL, due TEXT, status TEXT NOT NULL, reason TEXT NOT NULL, language TEXT NOT NULL,
    UNIQUE(call_id,kind)
);
CREATE INDEX IF NOT EXISTS followups_due ON followups(status,due);
CREATE TABLE IF NOT EXISTS opt_outs (
    retailer TEXT PRIMARY KEY REFERENCES retailers(id), call_id TEXT REFERENCES calls(id), at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS history_retailer_date ON history(retailer, ordered);
CREATE INDEX IF NOT EXISTS followups_retailer_due ON followups(retailer, kind, status, due);
CREATE TABLE IF NOT EXISTS turn_leases (
    call_id TEXT PRIMARY KEY REFERENCES calls(id), token TEXT NOT NULL, expires DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('dial','order')),
    distributor TEXT NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','leased','done','dead')),
    priority INTEGER NOT NULL, available DOUBLE PRECISION NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, token TEXT, expires DOUBLE PRECISION,
    result TEXT
);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(kind, priority, available, id) WHERE state = 'queued';
CREATE INDEX IF NOT EXISTS jobs_expired ON jobs(kind, expires) WHERE state = 'leased';
CREATE TABLE IF NOT EXISTS order_receipts (
    order_id TEXT PRIMARY KEY REFERENCES orders(id), acknowledgement TEXT UNIQUE NOT NULL,
    received DOUBLE PRECISION NOT NULL
);
"""


def read_workbook(path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheets = {}
        for name in ("Retailer_Master", "Retailer_Preferences", "Product_Master",
                     "Distributor_Inventory", "Purchase_History", "Call_Scenarios"):
            rows = iter(workbook[name].values)
            headings = next(rows)
            sheets[name] = [dict(zip(headings, row)) for row in rows if any(v is not None for v in row)]
        return sheets
    finally:
        workbook.close()


def paise(value):
    amount = Decimal(str(value)) * 100
    if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
        raise ValueError(f"Invalid price {value!r}")
    return int(amount)


def whole(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"Invalid whole number {value!r}")
    return value


def import_data(conn, path):
    fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
    current = conn.execute("SELECT fingerprint FROM dataset").fetchone()
    if current:
        if current[0] == fingerprint:
            return
        raise ValueError("This database already contains another workbook. Choose a new database path.")
    sheets = read_workbook(path)
    prefs = {}
    for pref in sheets["Retailer_Preferences"]:
        retailer = pref["Retailer_ID"]
        if retailer in prefs:
            raise ValueError(f"Duplicate preference for {retailer}")
        prefs[retailer] = pref
    distributors = set()
    for outlet in sheets["Retailer_Master"]:
        key = outlet["Retailer_ID"]
        pref = prefs.pop(key)
        language = LANGUAGES[pref["Preferred_Language"]]
        window = pref["Preferred_Calling_Window"]
        start, end = parse_window(window)
        if start >= end:
            raise ValueError(f"Invalid calling window for {key}")
        distributor = outlet["Distributor_ID"]
        distributors.add(distributor)
        conn.execute("INSERT INTO retailers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            key, distributor, outlet["Synthetic_Contact_ID"], outlet["Retailer_Name"],
            outlet["City"], outlet["Outlet_Type"], outlet["Retailer_Segment"], language, window,
            pref["Preferred_Brands"], whole(pref["Purchase_Frequency_Days"], 1),
            paise(pref["Typical_Order_Value_INR"]), pref["Cross_Sell_Opportunity"],
            int(pref["Do_Not_Call_Flag"] != "No"),
        ))
    if prefs:
        raise ValueError("Workbook contains preferences with no retailer")
    for sku in sheets["Product_Master"]:
        conn.execute("INSERT INTO products VALUES (?,?,?,?,?,?,?,?,?)", (
            sku["SKU_ID"], sku["Brand"], sku["Product_Name"], sku["Pack_Size"], sku["Category"],
            sku["Selling_Unit"], whole(sku["MOQ_Units"], 1), paise(sku["Distributor_Billing_Price_INR"]),
            paise(sku["MRP_INR"]),
        ))
    inventory_dates = set()
    for stock in sheets["Distributor_Inventory"]:
        if stock["Distributor_ID"] not in distributors:
            raise ValueError("Unknown inventory distributor")
        stamp = date.fromisoformat(stock["Last_Updated"])
        inventory_dates.add(stamp)
        qty = whole(stock["Available_Stock_Units"])
        conn.execute("INSERT INTO stock VALUES (?,?,?,?,?)",
                     (stock["Distributor_ID"], stock["SKU_ID"], stamp.isoformat(), qty, qty))
    if len(inventory_dates) != 1:
        raise ValueError("Expected one inventory snapshot date")
    as_of = next(iter(inventory_dates))
    product_count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    if conn.execute("SELECT COUNT(*) FROM stock").fetchone()[0] != product_count * len(distributors):
        raise ValueError("Missing distributor/SKU stock rows")
    for row in sheets["Purchase_History"]:
        ordered = date.fromisoformat(row["Order_Date"])
        days = whole(row["Days_Since_Last_Order"])
        if days != (as_of - ordered).days:
            raise ValueError(f"Inconsistent purchase recency for {row['Transaction_ID']}")
        monthly = float(row["Average_Monthly_Quantity_Units"])
        if not 0 <= monthly < 1_000_000:
            raise ValueError("Invalid monthly quantity")
        conn.execute("INSERT INTO history VALUES (?,?,?,?,?,?,?,?)", (
            row["Transaction_ID"], row["Retailer_ID"], row["SKU_ID"], ordered.isoformat(),
            whole(row["Last_Order_Quantity_Units"]), whole(row["Previous_Order_Quantity_Units"]),
            monthly, days,
        ))
    for item in sheets["Call_Scenarios"]:
        conn.execute("INSERT INTO scenarios VALUES (?,?,?,?,?)", (
            item["Scenario_ID"], item["Scenario_Name"], item["Retailer_Statement_or_Setup"],
            item["Expected_Agent_Behaviour"], item["Pass_Criteria"],
        ))
    conn.execute("INSERT INTO dataset VALUES (?,?)", (fingerprint, as_of.isoformat()))


@contextmanager
def connection(path, *, write=False):
    if is_postgres_url(path):
        with pool_for(path).connection() as raw:
            conn = PostgresConnection(raw)
            if write:
                with raw.transaction():
                    yield conn
            else:
                yield conn
        return
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.commit()
    except BaseException:
        if write:
            conn.rollback()
        raise
    finally:
        conn.close()


def initialize(path, source=WORKBOOK):
    if is_postgres_url(path):
        with connection(path, write=True) as conn:
            advisory_lock(conn, "marico-schema-and-import")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            import_data(conn, source)
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with connection(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
    with connection(path, write=True) as conn:
        import_data(conn, source)


def is_postgres_url(location):
    return isinstance(location, str) and location.startswith(("postgresql://", "postgres://"))


def postgres_row_lock(conn, clause="FOR UPDATE"):
    return " " + clause if isinstance(conn, PostgresConnection) else ""


def advisory_lock(conn, key):
    if isinstance(conn, PostgresConnection):
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (key,))


def db_time(conn):
    if isinstance(conn, PostgresConnection):
        return float(conn.execute("SELECT EXTRACT(EPOCH FROM clock_timestamp())").fetchone()[0])
    return time.time()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_window(window):
    if not re.fullmatch(r"\d{2}:\d{2}-\d{2}:\d{2}", window):
        raise ValueError("Expected a calling window such as 17:00-19:00")
    return tuple(datetime.strptime(t, "%H:%M").time() for t in window.split("-"))


def eligible(conn, outlet, at, mode):
    if outlet["dnc"] or conn.execute("SELECT 1 FROM opt_outs WHERE retailer=?", (outlet["id"],)).fetchone():
        return "do_not_call", None
    if mode == "scheduled":
        followup = conn.execute(
            """SELECT id FROM followups WHERE retailer=? AND kind='callback' AND status='pending'
               AND due <= ? ORDER BY due LIMIT 1""", (outlet["id"], at.isoformat())).fetchone()
        if followup:
            return None, followup["id"]
    start, end = parse_window(outlet["window"])
    if not start <= at.time() < end:
        return "outside_calling_window", None
    if mode == "scheduled":
        latest = conn.execute("SELECT MAX(ordered) FROM history WHERE retailer=?", (outlet["id"],)).fetchone()[0]
        if latest and at.date() < date.fromisoformat(latest) + timedelta(days=outlet["frequency"]):
            return "replenishment_not_due", None
    return None, None
