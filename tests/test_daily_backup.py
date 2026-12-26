"""Exercise the standalone host script against temporary SQLite databases."""

import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

from deploy import daily_backup as backup

DAY = date(2026, 12, 26)
SCRIPT = Path(__file__).resolve().parents[1] / "deploy/daily_backup.py"


@pytest.fixture
def live(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    with closing(sqlite3.connect(data / "reflection.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE diary (value TEXT)")
        db.execute("INSERT INTO diary VALUES ('first')")
        db.commit()
        yield db


def contents(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return db.execute("SELECT value FROM diary ORDER BY rowid").fetchall()


def test_standalone_wal_snapshot_repeat_and_next_day(tmp_path, live):
    live.execute("INSERT INTO diary VALUES ('pending')")
    path = backup.daily_backup(tmp_path, today=DAY)
    assert path == tmp_path / "backups/daily/reflection-2026-12-26.db"
    assert contents(path) == [("first",)]
    assert not list(path.parent.glob("*.db-*"))
    assert (path.stat().st_mode & 0o777) == 0o600
    live.commit()
    assert backup.daily_backup(tmp_path, today=DAY) == path
    assert contents(path) == [("first",)]
    second = backup.daily_backup(tmp_path, today=DAY + timedelta(days=1))
    assert contents(second) == [("first",), ("pending",)]


def test_rotation_by_calendar_only_touches_daily_snapshots(tmp_path, live):
    directory = tmp_path / "backups/daily"
    directory.mkdir(parents=True)
    protected = [
        directory.parent / "reflection-20200101-000000.db",
        directory / "reflection-2020-13-01.db",
        directory / "unrelated.db",
        directory / "reflection-2025-01-01.db.bak",
    ]
    for path in protected:
        path.write_bytes(b"keep")
    link = directory / "reflection-2020-01-01.db"
    link.symlink_to(protected[0])
    snapshots = [
        backup.daily_backup(tmp_path, today=DAY + timedelta(days=offset)) for offset in range(16)
    ]
    assert not any(path.exists() for path in snapshots[:2])
    assert all(path.exists() for path in snapshots[2:])
    assert link.is_symlink()
    assert all(path.read_bytes() == b"keep" for path in protected)


def test_failure_before_atomic_publication_preserves_files(tmp_path, live, monkeypatch):
    old = backup.daily_backup(tmp_path, today=DAY - timedelta(days=50))
    target = old.parent / f"reflection-{DAY}.db"
    target.write_bytes(b"damaged")
    with monkeypatch.context() as patch:
        patch.setattr(backup, "valid_snapshot", lambda _: False)
        with pytest.raises(RuntimeError, match="integrity_check"):
            backup.daily_backup(tmp_path, today=DAY)
    assert target.read_bytes() == b"damaged"
    assert old.exists()
    assert not list(old.parent.glob(".building-*"))
    assert contents(backup.daily_backup(tmp_path, today=DAY)) == [("first",)]
    assert not old.exists()


def test_missing_source_is_not_created_and_empty_db_is_rejected(tmp_path):
    (tmp_path / "data").mkdir()
    source = tmp_path / "data/reflection.db"
    with pytest.raises(sqlite3.OperationalError):
        backup.daily_backup(tmp_path)
    assert not source.exists()
    source.touch()
    with pytest.raises(RuntimeError, match="empty"):
        backup.daily_backup(tmp_path)
    assert not list((tmp_path / "backups/daily").glob("*.db"))


def test_concurrent_cli_runs_share_one_snapshot(tmp_path, live):
    def run(_):
        return subprocess.run(
            [sys.executable, "-I", "-S", str(SCRIPT), "--root", str(tmp_path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout.split()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, range(2))) == ["created", "verified"]
    (snapshot,) = (tmp_path / "backups/daily").glob("*.db")
    assert contents(snapshot) == [("first",)]
