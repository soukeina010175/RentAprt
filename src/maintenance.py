"""Maintenance helpers: DB backups, weekly VACUUM, log rotation, and CSV/XLSX export."""
import logging
import sqlite3
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from .database import ACTIVE, Database, ro_connect

logger = logging.getLogger(__name__)


def backup_database(db_path: Path, backup_dir: Optional[Path] = None, keep: int = 7) -> Optional[Path]:
    """Create a consistent SQLite backup using sqlite3.Connection.backup() and keep the newest `keep`."""
    db_path = Path(db_path)
    if not db_path.exists():
        return None
    target_dir = Path(backup_dir) if backup_dir else db_path.parent / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = target_dir / f"{db_path.stem}-{stamp}.db"
    src = sqlite3.connect(str(db_path), timeout=30)
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    backups = sorted(target_dir.glob(f"{db_path.stem}-*.db"), key=lambda p: p.name, reverse=True)
    for old in backups[keep:]:
        try:
            old.unlink()
        except OSError as e:
            logger.warning("Failed to remove old backup %s: %s", old, e)
    return dest


def vacuum_database(db_path: Path):
    """Run SQLite VACUUM to reclaim space and defragment the database file."""
    db_path = Path(db_path)
    if not db_path.exists():
        return
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        conn.execute("VACUUM;")
    finally:
        conn.close()


def configure_rotating_file_logging(log_path: Path, max_bytes: int = 2_000_000, backup_count: int = 3):
    """Attach a RotatingFileHandler to the root logger (idempotent per path)."""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    resolved = str(log_path.resolve())
    for h in root.handlers:
        if isinstance(h, RotatingFileHandler) and getattr(h, "baseFilename", None) == resolved:
            return
    handler = RotatingFileHandler(resolved, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root.addHandler(handler)


def export_listings(db_path: Path, fmt: str = "csv", min_score: int = 0,
                    output_path: Optional[Path] = None) -> Path:
    """Export active listings with score >= min_score to CSV or XLSX."""
    import pandas as pd

    fmt = fmt.lower()
    if fmt not in ("csv", "xlsx"):
        raise ValueError(f"Unsupported export format: {fmt!r}")

    db_path = Path(db_path)
    if not db_path.exists():
        Database(db_path)  # ensure schema exists if empty

    conn = ro_connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, score, classification, below_market, user_status, notes, "
            "title, price, aidat, effective_cost, deposit, rooms, area_m2, furnished, "
            "neighborhood, district, univ_walk_min, metrobus_station, metrobus_walk_min, "
            "first_seen, updated_date, url "
            "FROM listings WHERE status = ? AND score >= ? "
            "ORDER BY score DESC, effective_cost ASC",
            (ACTIVE, min_score),
        ).fetchall()
    finally:
        conn.close()

    df = pd.DataFrame([dict(r) for r in rows])
    out = Path(output_path) if output_path else db_path.parent / f"listings_export.{fmt}"
    out.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "csv":
        df.to_csv(out, index=False, encoding="utf-8-sig")
    else:
        df.to_excel(out, index=False)
    return out
