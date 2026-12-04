"""Standalone SQLite schema migration helper (also runs automatically on Database init)."""
import sys
from pathlib import Path

from .config import load_settings
from .database import Database


def migrate(db_path: Path) -> Database:
    """Apply WAL mode, v2 columns, and indexes to the SQLite database at `db_path`."""
    return Database(db_path)


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else load_settings().db_path
    db = migrate(target)
    print(f"Database migrated successfully: {db.path}")
