"""PostgreSQL connection and row adapters for the shared domain store."""

from functools import lru_cache


class Row(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


def rows(cursor):
    names = tuple(column.name for column in cursor.description or ())
    return lambda values: Row(zip(names, values))


class PostgresConnection:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, values=()):
        return self.conn.execute(sql.replace("?", "%s"), values)


@lru_cache(maxsize=8)
def pool_for(dsn):
    try:
        from psycopg.conninfo import conninfo_to_dict
        from psycopg_pool import ConnectionPool
    except ImportError:
        raise RuntimeError("Install requirements-scale.txt to use PostgreSQL.") from None

    options = conninfo_to_dict(dsn).get("options", "")
    pool = ConnectionPool(dsn, min_size=1, max_size=12, max_waiting=64, timeout=5,
                          kwargs={"autocommit": True, "row_factory": rows,
                                  "options": options + " -c lock_timeout=5000 -c statement_timeout=10000"}, open=False)
    pool.open(wait=True, timeout=10)
    return pool
