"""SQLite storage: searches, terms, seen items, daily counters, hits, key/value state.

One connection shared by the search loop and the Telegram thread, guarded by a lock.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS searches (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    profile    TEXT NOT NULL DEFAULT 'standard',
    params     TEXT NOT NULL DEFAULT '{}',
    max_price  REAL,
    min_price  REAL,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS terms (
    search_id INTEGER NOT NULL,
    term      TEXT NOT NULL,
    seeded    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (search_id, term)
);
CREATE TABLE IF NOT EXISTS seen (
    search_id INTEGER NOT NULL,
    item_id   INTEGER NOT NULL,
    ts        REAL NOT NULL,
    PRIMARY KEY (search_id, item_id)
);
CREATE TABLE IF NOT EXISTS stats (
    day   TEXT NOT NULL,
    key   TEXT NOT NULL,
    value REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, key)
);
CREATE TABLE IF NOT EXISTS hits (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    search_id INTEGER,
    item_id   INTEGER,
    title     TEXT,
    price     REAL,
    url       TEXT,
    briefing  TEXT
);
CREATE TABLE IF NOT EXISTS listings (
    source       TEXT NOT NULL,
    ad_id        INTEGER NOT NULL,
    first_seen   REAL NOT NULL,
    last_seen    REAL NOT NULL,
    title        TEXT NOT NULL,
    price        REAL,
    url          TEXT,
    location     TEXT,
    private      INTEGER,
    condition    TEXT,
    category     TEXT,
    kind         TEXT,
    product      TEXT,
    product_from TEXT,
    components   TEXT NOT NULL DEFAULT '{}',
    text         TEXT,
    search       TEXT,
    stage        TEXT,
    reason       TEXT,
    ok           INTEGER NOT NULL DEFAULT 0,
    hit          INTEGER NOT NULL DEFAULT 0,
    deal         TEXT,
    deal_price   REAL,
    chat         TEXT,
    chat_reason  TEXT,
    chat_ts      REAL,
    PRIMARY KEY (source, ad_id)
);
CREATE INDEX IF NOT EXISTS listings_product ON listings (product, first_seen);
CREATE INDEX IF NOT EXISTS listings_kind ON listings (kind, first_seen);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


@dataclass
class Search:
    id: int
    name: str
    profile: str = "standard"
    params: dict[str, str] = field(default_factory=dict)
    max_price: float | None = None
    min_price: float | None = None
    active: bool = True
    terms: list[str] = field(default_factory=list)
    source: str = "vinted"  # "vinted", "willhaben" or "kleinanzeigen"


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.executescript(SCHEMA)
            columns = {r[1] for r in self._db.execute("PRAGMA table_info(searches)")}
            listing_cols = {r[1] for r in self._db.execute("PRAGMA table_info(listings)")}
            for col, typ in (("chat", "TEXT"), ("chat_reason", "TEXT"), ("chat_ts", "REAL")):
                if col not in listing_cols:  # listings from before 10.12.2026
                    self._db.execute(f"ALTER TABLE listings ADD COLUMN {col} {typ}")
            if "source" not in columns:  # databases from before willhaben
                self._db.execute(
                    "ALTER TABLE searches ADD COLUMN source TEXT NOT NULL DEFAULT 'vinted'"
                )
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.commit()

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # --- searches ---------------------------------------------------------

    def add_search(
        self,
        name: str,
        profile: str = "standard",
        terms: list[str] | None = None,
        params: dict | None = None,
        max_price: float | None = None,
        min_price: float | None = None,
        source: str = "vinted",
    ) -> int:
        with self._lock:
            cur = self._exec(
                "INSERT INTO searches"
                " (name, profile, params, max_price, min_price, created_at, source)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    profile,
                    json.dumps(params or {}),
                    max_price,
                    min_price,
                    time.time(),
                    source,
                ),
            )
            search_id = int(cur.lastrowid)
            for term in terms or [""]:
                self.add_term(search_id, term)
            return search_id

    def _row_to_search(self, row: sqlite3.Row) -> Search:
        return Search(
            id=row["id"],
            name=row["name"],
            profile=row["profile"],
            params=json.loads(row["params"] or "{}"),
            max_price=row["max_price"],
            min_price=row["min_price"],
            active=bool(row["active"]),
            terms=self.terms(row["id"]),
            source=row["source"] if "source" in row.keys() else "vinted",
        )

    def get_search(self, search_id: int) -> Search | None:
        rows = self._all("SELECT * FROM searches WHERE id = ?", (search_id,))
        return self._row_to_search(rows[0]) if rows else None

    def find_search_by_name(self, name: str) -> Search | None:
        rows = self._all("SELECT * FROM searches WHERE lower(name) = lower(?)", (name,))
        return self._row_to_search(rows[0]) if rows else None

    def list_searches(self, active_only: bool = False) -> list[Search]:
        sql = (
            "SELECT * FROM searches" + (" WHERE active = 1" if active_only else "") + " ORDER BY id"
        )
        return [self._row_to_search(r) for r in self._all(sql)]

    _UPDATABLE = {"name", "profile", "params", "max_price", "min_price", "active"}

    def update_search(self, search_id: int, **fields) -> None:
        unknown = set(fields) - self._UPDATABLE
        if unknown:
            raise ValueError(f"unknown fields: {unknown}")
        for key, value in fields.items():
            if key == "params":
                value = json.dumps(value)
            elif key == "active":
                value = int(bool(value))
            self._exec(f"UPDATE searches SET {key} = ? WHERE id = ?", (value, search_id))

    def delete_search(self, search_id: int) -> None:
        with self._lock:
            for table, col in (("searches", "id"), ("terms", "search_id"), ("seen", "search_id")):
                self._exec(f"DELETE FROM {table} WHERE {col} = ?", (search_id,))

    # --- terms ------------------------------------------------------------

    def terms(self, search_id: int) -> list[str]:
        rows = self._all("SELECT term FROM terms WHERE search_id = ? ORDER BY rowid", (search_id,))
        return [r["term"] for r in rows]

    def add_term(self, search_id: int, term: str) -> bool:
        term = term.strip()
        with self._lock:
            # A real search term replaces the empty "filter only" placeholder
            if term:
                self._exec("DELETE FROM terms WHERE search_id = ? AND term = ''", (search_id,))
            cur = self._exec(
                "INSERT OR IGNORE INTO terms (search_id, term) VALUES (?, ?)", (search_id, term)
            )
            return cur.rowcount > 0

    def remove_term(self, search_id: int, term: str) -> None:
        with self._lock:
            self._exec("DELETE FROM terms WHERE search_id = ? AND term = ?", (search_id, term))
            if not self.terms(search_id):
                self.add_term(search_id, "")

    def is_seeded(self, search_id: int, term: str) -> bool:
        rows = self._all(
            "SELECT seeded FROM terms WHERE search_id = ? AND term = ?", (search_id, term)
        )
        return bool(rows and rows[0]["seeded"])

    def mark_seeded(self, search_id: int, term: str) -> None:
        self._exec(
            "UPDATE terms SET seeded = 1 WHERE search_id = ? AND term = ?", (search_id, term)
        )

    def reset_seeding(self, search_id: int) -> None:
        self._exec("UPDATE terms SET seeded = 0 WHERE search_id = ?", (search_id,))

    # --- seen -------------------------------------------------------------

    def is_seen(self, search_id: int, item_id: int) -> bool:
        return bool(
            self._all(
                "SELECT 1 FROM seen WHERE search_id = ? AND item_id = ?", (search_id, item_id)
            )
        )

    def seen_by_sibling(self, search: Search, item_id: int) -> bool:
        """Another search with the same profile and source has already handled this item
        (e.g. willhaben 'iPhone' by brand and 'iPhone' without brand)."""
        return bool(
            self._all(
                "SELECT 1 FROM seen s JOIN searches x ON x.id = s.search_id"
                " WHERE s.item_id = ? AND x.id != ? AND x.profile = ? AND x.source = ?",
                (item_id, search.id, search.profile, search.source),
            )
        )

    def mark_seen(self, search_id: int, item_id: int) -> None:
        self._exec(
            "INSERT OR IGNORE INTO seen (search_id, item_id, ts) VALUES (?, ?, ?)",
            (search_id, item_id, time.time()),
        )

    def unmark_seen(self, search_id: int, item_id: int) -> None:
        self._exec("DELETE FROM seen WHERE search_id = ? AND item_id = ?", (search_id, item_id))

    def prune_seen(self, older_than_days: int) -> int:
        cutoff = time.time() - older_than_days * 86400
        return self._exec("DELETE FROM seen WHERE ts < ?", (cutoff,)).rowcount

    # --- stats / hits / kv ------------------------------------------------

    def incr(self, day: str, key: str, amount: float = 1) -> None:
        self._exec(
            "INSERT INTO stats (day, key, value) VALUES (?, ?, ?)"
            " ON CONFLICT(day, key) DO UPDATE SET value = value + excluded.value",
            (day, key, amount),
        )

    def stats(self, day: str) -> dict[str, float]:
        return {
            r["key"]: r["value"]
            for r in self._all("SELECT key, value FROM stats WHERE day = ?", (day,))
        }

    def add_hit(
        self, search_id: int, item_id: int, title: str, price: float, url: str, briefing: str
    ) -> None:
        self._exec(
            "INSERT INTO hits (ts, search_id, item_id, title, price, url, briefing)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), search_id, item_id, title, price, url, briefing),
        )

    def get(self, key: str, default: str | None = None) -> str | None:
        rows = self._all("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set(self, key: str, value: str) -> None:
        self._exec(
            "INSERT INTO kv (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def delete(self, key: str) -> None:
        self._exec("DELETE FROM kv WHERE key = ?", (key,))

    def kv_prefix(self, prefix: str) -> dict[str, str]:
        rows = self._all("SELECT key, value FROM kv WHERE key LIKE ?", (prefix + "%",))
        return {r["key"]: r["value"] for r in rows}

    # --- listings: everything the bot has seen (one price model) ---------------

    LISTING_FIELDS = (
        "source",
        "ad_id",
        "first_seen",
        "last_seen",
        "title",
        "price",
        "url",
        "location",
        "private",
        "condition",
        "category",
        "kind",
        "product",
        "product_from",
        "components",
        "text",
        "search",
        "stage",
        "reason",
        "ok",
        "hit",
        "deal",
        "deal_price",
    )

    def listing_upsert(self, row: dict) -> bool:
        """Stores a listing or updates the known one (price, last seen; product, check
        result and flags only when the new sighting knows more). True = new listing."""
        row = {f: row.get(f) for f in self.LISTING_FIELDS}
        row["components"] = row["components"] or "{}"
        row["ok"], row["hit"] = int(row["ok"] or 0), int(row["hit"] or 0)
        with self._lock:
            known = self._db.execute(
                "SELECT 1 FROM listings WHERE source = ? AND ad_id = ?",
                (row["source"], row["ad_id"]),
            ).fetchone()
            self._db.execute(
                "INSERT INTO listings ("
                + ", ".join(self.LISTING_FIELDS)
                + ") VALUES ("
                + ", ".join(":" + f for f in self.LISTING_FIELDS)
                + ")"
                " ON CONFLICT(source, ad_id) DO UPDATE SET"
                " last_seen = excluded.last_seen,"
                " price = COALESCE(excluded.price, price),"
                " title = excluded.title,"
                " private = COALESCE(excluded.private, private),"
                " condition = COALESCE(NULLIF(excluded.condition, ''), condition),"
                " category = COALESCE(NULLIF(excluded.category, ''), category),"
                " kind = COALESCE(NULLIF(excluded.kind, ''), kind),"
                " product = CASE WHEN COALESCE(excluded.product, '') != ''"
                "   AND (excluded.ok >= ok OR COALESCE(product, '') = '')"
                "   THEN excluded.product ELSE product END,"
                " product_from = CASE WHEN COALESCE(excluded.product, '') != ''"
                "   AND (excluded.ok >= ok OR COALESCE(product, '') = '')"
                "   THEN excluded.product_from ELSE product_from END,"
                " components = CASE WHEN excluded.components != '{}'"
                "   THEN excluded.components ELSE components END,"
                " text = COALESCE(NULLIF(excluded.text, ''), text),"
                " search = COALESCE(NULLIF(excluded.search, ''), search),"
                " stage = COALESCE(NULLIF(excluded.stage, ''), stage),"
                " reason = COALESCE(NULLIF(excluded.reason, ''), reason),"
                " ok = MAX(ok, excluded.ok),"
                " hit = MAX(hit, excluded.hit),"
                " deal = COALESCE(excluded.deal, deal),"
                " deal_price = COALESCE(excluded.deal_price, deal_price)",
                row,
            )
            self._db.commit()
        return known is None

    def listing_set(self, source: str, ad_id: int, **fields) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._exec(
            f"UPDATE listings SET {sets} WHERE source = ? AND ad_id = ?",
            (*fields.values(), source, ad_id),
        )

    def listings(
        self,
        since: float = 0,
        kind: str | None = None,
        product: str | None = None,
        source: str | tuple[str, ...] | None = None,
        ok: bool | None = None,
    ) -> list[dict]:
        sql, args = "SELECT * FROM listings WHERE first_seen >= ?", [since]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        if product:
            sql += " AND product = ?"
            args.append(product)
        if source:
            sources = (source,) if isinstance(source, str) else tuple(source)
            sql += f" AND source IN ({', '.join('?' for _ in sources)})"
            args += sources
        if ok is not None:
            sql += " AND ok = ?"
            args.append(int(ok))
        rows = [dict(r) for r in self._all(sql + " ORDER BY first_seen", tuple(args))]
        for r in rows:
            r["components"] = json.loads(r["components"] or "{}")
        return rows

    def old_market_rows(self) -> list[dict]:
        """Rows of the old market log (before 10.12.2026), for the one-time migration."""
        tables = {r[0] for r in self._all("SELECT name FROM sqlite_master WHERE type='table'")}
        if "market" not in tables:
            return []
        rows = [dict(r) for r in self._all("SELECT * FROM market")]
        for r in rows:
            r["components"] = json.loads(r["components"] or "{}")
        return rows

    def drop_old_price_tables(self) -> None:
        self._exec("DROP TABLE IF EXISTS market")
        self._exec("DROP TABLE IF EXISTS price_log")
