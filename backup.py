"""Nightly SQLite online backup + 90-day event retention pruning."""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from db import DATA_DIR, DEFAULT_DB_PATH, DeskDB

BACKUP_DIR = DATA_DIR / "backups"


def run_backup(db_path: Path = DEFAULT_DB_PATH, retain_days: int = 90) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"desk_{ts}.db"

    src_conn = sqlite3.connect(str(db_path), timeout=15.0)
    dst_conn = sqlite3.connect(str(dest))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    # 90-day event retention pruning
    cutoff = time.time() - (retain_days * 86400)
    db = DeskDB(db_path)
    with db.connect() as conn:
        pruned = conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,)).rowcount
    db.log_event("backup", "BACKUP_OK", f"Saved online backup {dest.name}; pruned {pruned} events older than {retain_days}d")
    return dest


if __name__ == "__main__":
    p = run_backup()
    print(f"Backup complete: {p}")
