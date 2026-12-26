"""One verified SQLite snapshot per UTC day on the Reflic Linux host."""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path("/opt/reflic_bot")
RETENTION_DAYS = 14
SNAPSHOT = re.compile(r"reflection-(\d{4}-\d{2}-\d{2})\.db")


def valid_snapshot(path: Path) -> bool:
    # Snapshots are standalone files. Never attach sidecars from the live DB.
    uri = path.as_uri() + "?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
            ).fetchone() == (1,) and db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    except sqlite3.DatabaseError:
        return False


def copy_database(source: Path, target: Path) -> None:
    with TemporaryDirectory(dir=target.parent, prefix=".building-") as temp:
        work = Path(temp) / "snapshot.db"
        # A live SQLite read-only connection sees committed pages still in the WAL.
        uri = source.as_uri() + "?mode=ro"
        reader = closing(sqlite3.connect(uri, uri=True))
        with reader as live, closing(sqlite3.connect(work)) as snapshot:
            live.backup(snapshot, pages=256)
            snapshot.execute("PRAGMA journal_mode=DELETE")
        if not valid_snapshot(work):
            raise RuntimeError("SQLite snapshot is empty or failed integrity_check")
        work.chmod(0o600)
        os.replace(work, target)


def prune(directory: Path, today: date) -> int:
    cutoff = today - timedelta(days=RETENTION_DAYS)
    removed = 0
    for item in directory.iterdir():
        match = SNAPSHOT.fullmatch(item.name)
        if not match or item.is_symlink() or not item.is_file():
            continue
        try:
            day = date.fromisoformat(match[1])
        except ValueError:
            continue
        if day <= cutoff:
            item.unlink()
            removed += 1
    return removed


def daily_backup(root: Path = ROOT, *, today: date | None = None) -> Path:
    root = root.resolve()
    source = root / "data/reflection.db"
    directory = root / "backups/daily"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        today = today or datetime.now(timezone.utc).date()  # noqa: UP017 - host Python 3.8+
        target = directory / f"reflection-{today}.db"
        created = not (target.exists() and valid_snapshot(target))
        if created:
            copy_database(source, target)
        # A failed copy must never remove older backups.
        removed = prune(directory, today)
        print(f"{'created' if created else 'verified'} {target.name}, expired={removed}")
        return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    daily_backup(parser.parse_args().root)
