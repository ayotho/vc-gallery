"""Regression: page requests must not die while a scan holds the write lock.

2026-11-30: the gallery hung for 22 h. A long scan held the write lock
and every request thread's new connection re-ran schema migrations (writes),
waited out busy_timeout and failed with "database is locked".
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import vc_gallery_lib as lib  # noqa: E402


def test_connect_reads_while_writer_holds_lock(tmp_path):
    db = tmp_path / ".visual_chef" / "visual_chef.db"
    first = lib.connect(db)  # migrates once
    first.execute(
        "INSERT INTO assets (file_path, filename, media_type, source_type, status) "
        "VALUES ('/x/a.png', 'a.png', 'image', 'raw_manual', 'review')"
    )

    writer = lib.connect(db)
    writer.execute("BEGIN IMMEDIATE")  # what a long scan looks like
    writer.execute("UPDATE assets SET status = 'review'")
    try:
        t0 = time.time()
        reader = lib.connect(db)  # a fresh request thread
        n = reader.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
        assert n == 1
        assert time.time() - t0 < 2.0, "connect waited on the writer's lock"
        reader.close()
    finally:
        writer.execute("ROLLBACK")
        writer.close()
        first.close()


def test_recreated_db_is_migrated_again(tmp_path):
    db = tmp_path / "visual_chef.db"
    lib.connect(db).close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    conn = lib.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0
    conn.close()


def test_scan_releases_lock_while_probing(tmp_path, monkeypatch):
    """A slow ffprobe must not block another writer (the PATCH / reap path)."""
    import sqlite3
    import threading

    import vc_gallery_scan as scan_mod

    folder = tmp_path / "proj"
    folder.mkdir()
    for i in range(3):
        (folder / f"shot_v{i:03d}.png").write_bytes(b"\x89PNG fake")
    db = tmp_path / "proj" / ".visual_chef" / "visual_chef.db"
    lib.connect(db).close()

    def slow_probe(_path):
        time.sleep(0.6)
        return {"width": None, "height": None, "duration_sec": None}

    monkeypatch.setattr(scan_mod, "probe_media_dimensions", slow_probe)

    t = threading.Thread(target=scan_mod.scan, args=(folder, db), kwargs={"quiet": True})
    t.start()
    time.sleep(0.3)  # scan is now inside a slow probe
    failures = []
    while t.is_alive():
        other = sqlite3.connect(str(db), timeout=0.4, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("COMMIT")
        except sqlite3.OperationalError as e:
            failures.append(str(e))
        finally:
            other.close()
        time.sleep(0.1)
    t.join()
    assert not failures, f"scan held the write lock during a probe: {failures[:2]}"


def test_dataless_flag_detection(tmp_path, monkeypatch):
    """iCloud-evicted files are detected and a download is requested once."""
    import os as _os
    import subprocess

    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x")
    assert lib.is_dataless(f) is False

    real_stat = _os.stat

    class FakeStat:
        def __init__(self, st):
            self._st = st
            self.st_flags = lib.SF_DATALESS

        def __getattr__(self, k):
            return getattr(self._st, k)

    monkeypatch.setattr(lib.os, "stat", lambda p, *a, **k: FakeStat(real_stat(p)))
    assert lib.is_dataless(f) is True

    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda args, **k: calls.append(args))
    lib._ICLOUD_REQUESTED.clear()
    assert lib.request_icloud_download(f) is True
    assert lib.request_icloud_download(f) is False  # debounced
    assert calls == [["/usr/bin/brctl", "download", str(f)]]
