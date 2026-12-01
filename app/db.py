"""SQLite-Zugriff. Alles läuft im selben Event-Loop-Thread → eine Verbindung reicht."""

import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = "1"

_conn: sqlite3.Connection | None = None


def connect(path: str) -> sqlite3.Connection:
    global _conn
    if path != ":memory:":
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    c = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA foreign_keys=OFF")
    c.executescript((Path(__file__).parent / "schema.sql").read_text(encoding="utf-8"))
    c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    # Jobs, die beim letzten Beenden liefen, wieder einreihen
    c.execute("UPDATE job SET state='queued' WHERE state='running'")
    _conn = c
    return c


def conn() -> sqlite3.Connection:
    assert _conn is not None, "db.connect() fehlt"
    return _conn


def q(sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
    return conn().execute(sql, tuple(args)).fetchall()


def one(sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
    return conn().execute(sql, tuple(args)).fetchone()


def val(sql: str, args: Iterable[Any] = (), default: Any = None) -> Any:
    r = one(sql, args)
    return default if r is None or r[0] is None else r[0]


def exe(sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
    return conn().execute(sql, tuple(args))


def many(sql: str, rows: Iterable[Iterable[Any]]) -> None:
    conn().executemany(sql, [tuple(r) for r in rows])


class tx:
    """`with db.tx():` – eine Transaktion (deutlich schneller bei vielen Upserts)."""

    def __enter__(self):
        conn().execute("BEGIN")

    def __exit__(self, et, ev, tb):
        conn().execute("ROLLBACK" if et else "COMMIT")
        return False


def upsert(table: str, row: dict[str, Any], key: str = "id", keep_existing: Iterable[str] = ()) -> None:
    """INSERT … ON CONFLICT DO UPDATE. `None`-Werte überschreiben vorhandene Daten nicht
    (Listen-Antworten haben weniger Felder als Details). Spalten in `keep_existing` werden nur gesetzt,
    wenn sie noch leer sind."""
    cols = list(row.keys())
    keep = set(keep_existing)
    sets = []
    for c in cols:
        if c == key:
            continue
        if c in keep:
            sets.append(f"{c}=COALESCE({table}.{c}, excluded.{c})")
        else:
            sets.append(f"{c}=COALESCE(excluded.{c}, {table}.{c})")
    sql = (
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
        f"ON CONFLICT({key}) DO UPDATE SET {', '.join(sets) if sets else f'{key}={key}'}"
    )
    conn().execute(sql, tuple(row[c] for c in cols))


def get_meta(key: str, default: str | None = None) -> str | None:
    r = one("SELECT value FROM meta WHERE key=?", (key,))
    return r[0] if r else default


def set_meta(key: str, value: str) -> None:
    exe("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def now() -> float:
    return time.time()


def backup(target: str) -> None:
    dst = sqlite3.connect(target)
    with dst:
        conn().backup(dst)
    dst.close()
