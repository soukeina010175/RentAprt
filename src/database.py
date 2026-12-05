"""SQLite persistence: listings, price history, notifications and cycle runs."""
import json
import sqlite3
import statistics
from contextlib import contextmanager
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .models import CycleReport, Listing
from .textutil import fold

SCHEMA_VERSION = 2

ACTIVE, REMOVED, REJECTED = "ACTIVE", "REMOVED", "REJECTED"
NEW, PRICE_DROP, PRICE_INCREASE, UNCHANGED, REACTIVATED = (
    "NEW", "PRICE_DROP", "PRICE_INCREASE", "UNCHANGED", "REACTIVATED",
)
USER_STATUSES = ("NONE", "FAVOURITE", "CONTACTED", "VISITED", "HIDDEN")

# Tables use new names so an old rentals.db from earlier versions never conflicts
_SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    price REAL NOT NULL,
    effective_cost REAL NOT NULL,
    rooms TEXT,
    area_m2 REAL,
    furnished INTEGER,
    elevator INTEGER,
    balcony INTEGER,
    heating TEXT,
    aidat REAL,
    deposit REAL,
    building_age INTEGER,
    bills_included INTEGER DEFAULT 0,
    floor TEXT,
    neighborhood TEXT,
    district TEXT,
    description TEXT,
    photos TEXT,
    listing_date TEXT,
    updated_date TEXT,
    lat REAL,
    lon REAL,
    univ_walk_min INTEGER,
    metrobus_station TEXT,
    metrobus_walk_min INTEGER,
    score INTEGER DEFAULT 0,
    score_breakdown TEXT,
    classification TEXT,
    below_market INTEGER DEFAULT 0,
    duplicate_of INTEGER REFERENCES listings(id),
    user_status TEXT NOT NULL DEFAULT 'NONE',
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    status_reason TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    last_verified TEXT NOT NULL,
    last_price_change TEXT,
    removed_at TEXT,
    UNIQUE(source, source_id)
);
CREATE TABLE IF NOT EXISTS listing_price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    old_price REAL NOT NULL,
    new_price REAL NOT NULL,
    change_pct REAL NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER REFERENCES listings(id),
    alert_type TEXT NOT NULL,
    channel TEXT NOT NULL,
    price REAL,
    status TEXT NOT NULL,
    error TEXT,
    sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cycle_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    report TEXT NOT NULL
);
"""

_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_listings_status_score ON listings(status, score);
CREATE INDEX IF NOT EXISTS idx_price_hist_listing ON listing_price_history(listing_id);
CREATE INDEX IF NOT EXISTS idx_alert_log_listing ON alert_log(listing_id, alert_type, channel);
"""

_MIGRATION_COLUMNS = (
    ("below_market", "INTEGER DEFAULT 0"),
    ("duplicate_of", "INTEGER REFERENCES listings(id)"),
    ("user_status", "TEXT NOT NULL DEFAULT 'NONE'"),
    ("notes", "TEXT"),
    ("removed_at", "TEXT"),
    ("lat", "REAL"),
    ("lon", "REAL"),
)

_JSON_FIELDS = {"photos", "score_breakdown"}
_BOOL_FIELDS = {"elevator", "balcony", "bills_included", "below_market"}
_USER_MANAGED_FIELDS = {"user_status", "notes", "first_seen", "removed_at"}
_LISTING_FIELDS = [f.name for f in fields(Listing) if f.name != "id"]


def ro_connect(path: Path) -> sqlite3.Connection:
    """Open an existing SQLite database in read-only URI mode (safe alongside WAL writer)."""
    resolved = Path(path).resolve()
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_SCHEMA)
            self._migrate_columns(conn)
            conn.executescript(_INDEXES)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _migrate_columns(conn: sqlite3.Connection):
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(listings)").fetchall()}
        for col, ddl in _MIGRATION_COLUMNS:
            if col not in existing:
                conn.execute(f"ALTER TABLE listings ADD COLUMN {col} {ddl}")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---- listings -------------------------------------------------------

    @staticmethod
    def _to_row(listing: Listing) -> Dict[str, Any]:
        row = {}
        for name in _LISTING_FIELDS:
            if name in _USER_MANAGED_FIELDS:
                continue
            value = getattr(listing, name)
            if name in _JSON_FIELDS:
                value = json.dumps(value, ensure_ascii=False)
            elif name in _BOOL_FIELDS and value is not None:
                value = int(value)
            row[name] = value
        return row

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Listing:
        kwargs = {}
        keys = set(row.keys())
        for name in _LISTING_FIELDS:
            value = row[name] if name in keys else None
            if name in _JSON_FIELDS:
                value = json.loads(value) if value else ({} if name == "score_breakdown" else [])
            elif name in _BOOL_FIELDS and value is not None:
                value = bool(value)
            elif name == "user_status" and not value:
                value = "NONE"
            kwargs[name] = value
        return Listing(id=row["id"], **kwargs)

    def get_row(self, source: str, source_id: str) -> Optional[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM listings WHERE source = ? AND source_id = ?", (source, source_id)
            ).fetchone()

    def get_listing(self, listing_id: int) -> Optional[Listing]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
        return self._from_row(row) if row else None

    def _find_duplicate_row(self, conn: sqlite3.Connection, listing: Listing) -> Optional[sqlite3.Row]:
        """Find an existing listing matching neighbourhood, rooms, area (±3 m²), price (±5%) and title."""
        nh = fold(listing.neighborhood)
        if not nh or not listing.rooms or listing.price <= 0:
            return None
        title_f = fold(listing.title)
        rows = conn.execute(
            "SELECT * FROM listings WHERE source_id != ? AND duplicate_of IS NULL AND rooms = ?",
            (listing.source_id, listing.rooms),
        ).fetchall()
        for row in rows:
            if fold(row["neighborhood"]) != nh:
                continue
            if listing.area_m2 and row["area_m2"] and abs(listing.area_m2 - row["area_m2"]) > 3.0:
                continue
            if abs(listing.price - row["price"]) / max(row["price"], 1.0) > 0.05:
                continue
            row_title = fold(row["title"])
            if title_f and row_title and SequenceMatcher(None, title_f, row_title).ratio() < 0.72:
                continue
            return row
        return None

    def upsert(self, listing: Listing, now: Optional[datetime] = None) -> Tuple[str, Optional[float]]:
        """Insert or refresh a verified listing. Returns (change, previous_price)."""
        now_s = _iso(now or utcnow())
        data = self._to_row(listing)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id, price, status, first_seen, user_status, notes, duplicate_of "
                "FROM listings WHERE source = ? AND source_id = ?",
                (listing.source, listing.source_id),
            ).fetchone()
            if row is None:
                dup = None if listing.duplicate_of is not None else self._find_duplicate_row(conn, listing)
                inherited_status = "NONE"
                if dup is not None:
                    listing.duplicate_of = dup["id"]
                    data["duplicate_of"] = dup["id"]
                    if dup["user_status"] == "HIDDEN":
                        inherited_status = "HIDDEN"
                data.update(status=ACTIVE, status_reason=None, first_seen=now_s,
                            last_seen=now_s, last_verified=now_s, removed_at=None,
                            user_status=inherited_status)
                if dup is not None and listing.price != dup["price"]:
                    data["last_price_change"] = now_s
                cols = ", ".join(data)
                cur = conn.execute(
                    f"INSERT INTO listings ({cols}) VALUES ({', '.join('?' * len(data))})",
                    list(data.values()),
                )
                listing.id = cur.lastrowid
                listing.first_seen = now_s
                listing.user_status = inherited_status
                listing.removed_at = None
                if dup is not None:
                    hist = conn.execute(
                        "SELECT old_price, new_price, change_pct, changed_at "
                        "FROM listing_price_history WHERE listing_id = ? ORDER BY id",
                        (dup["id"],),
                    ).fetchall()
                    for h in hist:
                        conn.execute(
                            "INSERT INTO listing_price_history (listing_id, old_price, new_price, change_pct, changed_at)"
                            " VALUES (?, ?, ?, ?, ?)",
                            (listing.id, h["old_price"], h["new_price"], h["change_pct"], h["changed_at"]),
                        )
                    if listing.price != dup["price"] and dup["price"] > 0:
                        pct = round((listing.price - dup["price"]) / dup["price"] * 100, 2)
                        conn.execute(
                            "INSERT INTO listing_price_history (listing_id, old_price, new_price, change_pct, changed_at)"
                            " VALUES (?, ?, ?, ?, ?)",
                            (listing.id, dup["price"], listing.price, pct, now_s),
                        )
                return NEW, None

            listing.id = row["id"]
            listing.first_seen = row["first_seen"]
            listing.user_status = row["user_status"] or "NONE"
            listing.notes = row["notes"]
            if listing.duplicate_of is None:
                listing.duplicate_of = row["duplicate_of"]
                data["duplicate_of"] = row["duplicate_of"]
            old_price = row["price"]
            if listing.price < old_price:
                change = PRICE_DROP
            elif listing.price > old_price:
                change = PRICE_INCREASE
            elif row["status"] != ACTIVE:
                change = REACTIVATED
            else:
                change = UNCHANGED
            if change in (PRICE_DROP, PRICE_INCREASE):
                pct = round((listing.price - old_price) / old_price * 100, 2)
                conn.execute(
                    "INSERT INTO listing_price_history (listing_id, old_price, new_price, change_pct, changed_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (listing.id, old_price, listing.price, pct, now_s),
                )
                data["last_price_change"] = now_s
            listing.removed_at = None
            data.update(status=ACTIVE, status_reason=None, last_seen=now_s, last_verified=now_s, removed_at=None)
            assignments = ", ".join(f"{k} = ?" for k in data)
            conn.execute(f"UPDATE listings SET {assignments} WHERE id = ?", [*data.values(), listing.id])
            return change, old_price

    def touch_seen(self, listing_id: int, now: Optional[datetime] = None):
        with self.connect() as conn:
            conn.execute("UPDATE listings SET last_seen = ? WHERE id = ?", (_iso(now or utcnow()), listing_id))

    def set_status(self, listing_id: int, status: str, reason: str, now: Optional[datetime] = None):
        now_s = _iso(now or utcnow())
        with self.connect() as conn:
            if status == REMOVED:
                conn.execute(
                    "UPDATE listings SET status = ?, status_reason = ?, last_verified = ?, removed_at = ? WHERE id = ?",
                    (status, reason, now_s, now_s, listing_id),
                )
            else:
                conn.execute(
                    "UPDATE listings SET status = ?, status_reason = ?, last_verified = ? WHERE id = ?",
                    (status, reason, now_s, listing_id),
                )

    def set_user_status(self, listing_id: int, user_status: str, notes: Optional[str] = None):
        if user_status not in USER_STATUSES:
            raise ValueError(f"Invalid user_status {user_status!r}; expected one of {USER_STATUSES}")
        with self.connect() as conn:
            if notes is None:
                conn.execute("UPDATE listings SET user_status = ? WHERE id = ?", (user_status, listing_id))
            else:
                conn.execute(
                    "UPDATE listings SET user_status = ?, notes = ? WHERE id = ?",
                    (user_status, notes, listing_id),
                )

    def neighborhood_room_medians(self, min_samples: int = 3) -> Dict[Tuple[str, str], float]:
        """Median effective_cost per (folded neighbourhood, rooms) over active, non-duplicate listings."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT neighborhood, rooms, effective_cost FROM listings "
                "WHERE status = ? AND duplicate_of IS NULL AND effective_cost > 0",
                (ACTIVE,),
            ).fetchall()
        buckets: Dict[Tuple[str, str], List[float]] = {}
        for r in rows:
            nh = fold(r["neighborhood"])
            rooms = (r["rooms"] or "").strip()
            if nh and rooms:
                buckets.setdefault((nh, rooms), []).append(float(r["effective_cost"]))
        return {
            k: float(statistics.median(vals))
            for k, vals in buckets.items()
            if len(vals) >= min_samples
        }

    def recompute_below_market(self, discount_ratio: float = 0.15, min_samples: int = 3) -> int:
        """Flag active listings priced >= 15% below their neighbourhood+room median as below_market."""
        medians = self.neighborhood_room_medians(min_samples=min_samples)
        flagged = 0
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, neighborhood, rooms, effective_cost FROM listings WHERE status = ?",
                (ACTIVE,),
            ).fetchall()
            for r in rows:
                med = medians.get((fold(r["neighborhood"]), (r["rooms"] or "").strip()))
                is_deal = int(bool(med and r["effective_cost"] <= med * (1.0 - discount_ratio)))
                flagged += is_deal
                conn.execute("UPDATE listings SET below_market = ? WHERE id = ?", (is_deal, r["id"]))
        return flagged

    def stale_active(self, seen_ids: set, older_than_hours: float, limit: int,
                     now: Optional[datetime] = None, source: Optional[str] = "Emlakjet") -> List[sqlite3.Row]:
        """Active listings not seen this cycle whose last verification is older than the cutoff."""
        cutoff = _iso((now or utcnow()) - timedelta(hours=older_than_hours))
        sql = "SELECT * FROM listings WHERE status = ? AND last_verified < ?"
        params: List[Any] = [ACTIVE, cutoff]
        if source:
            sql += " AND source = ?"
            params.append(source)
        sql += " ORDER BY last_verified"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [r for r in rows if r["id"] not in seen_ids][:limit]

    def active_listings(self, min_score: int = 0, limit: Optional[int] = None,
                        include_hidden: bool = True) -> List[Listing]:
        sql = "SELECT * FROM listings WHERE status = ? AND score >= ?"
        params: List[Any] = [ACTIVE, min_score]
        if not include_hidden:
            sql += " AND user_status != 'HIDDEN'"
        sql += " ORDER BY score DESC, effective_cost ASC"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            return [self._from_row(r) for r in conn.execute(sql, params).fetchall()]

    def price_history(self, listing_id: int) -> List[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM listing_price_history WHERE listing_id = ? ORDER BY id ASC",
                (listing_id,),
            ).fetchall()

    def price_drop(self, listing_id: int) -> Optional[sqlite3.Row]:
        """Most recent price change of a listing, if it was a reduction."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM listing_price_history WHERE listing_id = ? ORDER BY id DESC LIMIT 1",
                (listing_id,),
            ).fetchone()
        return row if row and row["new_price"] < row["old_price"] else None

    # ---- alerts ---------------------------------------------------------

    def was_alerted(self, listing_id: int, alert_type: str, channel: str,
                    price: Optional[float] = None, include_deferred: bool = False) -> bool:
        """True if this alert was already delivered (or deferred when include_deferred=True)."""
        statuses = ("'SENT'", "'DEFERRED'") if include_deferred else ("'SENT'",)
        sql = (
            f"SELECT 1 FROM alert_log WHERE listing_id = ? AND alert_type = ? AND channel = ? "
            f"AND status IN ({', '.join(statuses)})"
        )
        params: List[Any] = [listing_id, alert_type, channel]
        if price is not None:
            sql += " AND price = ?"
            params.append(price)
        with self.connect() as conn:
            return conn.execute(sql, params).fetchone() is not None

    def log_alert(self, listing_id: Optional[int], alert_type: str, channel: str,
                  ok: bool, price: Optional[float] = None, error: str = "",
                  status: Optional[str] = None):
        final_status = status or ("SENT" if ok else "FAILED")
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO alert_log (listing_id, alert_type, channel, price, status, error, sent_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (listing_id, alert_type, channel, price, final_status, error, _iso(utcnow())),
            )

    def deferred_alerts(self, channel: str = "telegram") -> List[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM alert_log WHERE channel = ? AND status = 'DEFERRED' ORDER BY id ASC",
                (channel,),
            ).fetchall()

    def resolve_deferred(self, log_id: int, ok: bool, error: str = ""):
        with self.connect() as conn:
            conn.execute(
                "UPDATE alert_log SET status = ?, error = ?, sent_at = ? WHERE id = ?",
                ("SENT" if ok else "FAILED", error, _iso(utcnow()), log_id),
            )

    def alerts_for_listing(self, listing_id: int) -> List[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM alert_log WHERE listing_id = ? ORDER BY id DESC",
                (listing_id,),
            ).fetchall()

    def last_digest_date(self) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT MAX(sent_at) FROM alert_log WHERE alert_type = 'DAILY_DIGEST' AND status = 'SENT'"
            ).fetchone()
        return row[0][:10] if row and row[0] else None

    # ---- runs & stats ---------------------------------------------------

    def record_run(self, report: CycleReport):
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO cycle_runs (started_at, finished_at, report) VALUES (?, ?, ?)",
                (report.started_at, report.finished_at, json.dumps(report.__dict__)),
            )

    def recent_runs(self, limit: int = 50) -> List[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                "SELECT * FROM cycle_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    def statistics(self, since_hours: float = 24) -> Dict[str, Any]:
        since = _iso(utcnow() - timedelta(hours=since_hours))
        with self.connect() as conn:
            one = lambda sql, *p: conn.execute(sql, p).fetchone()[0]
            return {
                "total_tracked": one("SELECT COUNT(*) FROM listings"),
                "active": one("SELECT COUNT(*) FROM listings WHERE status = ?", ACTIVE),
                "removed": one("SELECT COUNT(*) FROM listings WHERE status = ?", REMOVED),
                "new_recent": one("SELECT COUNT(*) FROM listings WHERE first_seen >= ?", since),
                "price_drops_recent": one(
                    "SELECT COUNT(*) FROM listing_price_history WHERE new_price < old_price AND changed_at >= ?", since),
                "top_score": one("SELECT COALESCE(MAX(score), 0) FROM listings WHERE status = ?", ACTIVE),
                "average_cost": round(one(
                    "SELECT COALESCE(AVG(effective_cost), 0) FROM listings WHERE status = ?", ACTIVE)),
                "lowest_cost": round(one(
                    "SELECT COALESCE(MIN(effective_cost), 0) FROM listings WHERE status = ?", ACTIVE)),
                "runs_recent": one("SELECT COUNT(*) FROM cycle_runs WHERE started_at >= ?", since),
            }
