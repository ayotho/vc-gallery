"""TRJ-248. Exercise real directory walks and Gallery queries, with no live state."""
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vc_gallery_lib as lib
import vc_gallery_scan as scanner
import vc_gallery_serve as serve


@pytest.fixture
def gallery(tmp_path, monkeypatch):
    state = serve.State()
    state.remember = False
    monkeypatch.setattr(serve, "STATE", state)
    monkeypatch.setattr(scanner, "probe_media_dimensions",
                        lambda _: {"width": 64, "height": 36, "duration_sec": None})
    state.set_folder(tmp_path, run_scan=False)
    try:
        yield state
    finally:
        state.close_thread_connection()


def _add(folder, filename, age):
    path = folder / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"test image")
    timestamp = time.time() - age
    os.utime(path, (timestamp, timestamp))


def _scan(state, **kwargs):
    return scanner.scan(state.folder, lib.db_path_for(state.folder), recurse=True, **kwargs)


def _order(sort="recent", **options):
    return [item["filename"] for item in serve._list_assets({"sort": [sort], **options})["items"]]


def test_bulk_initial_scan_sorts_newest_mtime_first(gallery):
    for i in range(12):
        _add(gallery.folder, f"takes/SH{i:02d}_magi_v001.png", (12-i)*400)
    _scan(gallery)
    expected = [f"SH{i:02d}_magi_v001.png" for i in reversed(range(12))]
    assert _order() == expected
    assert _order("oldest") == expected[::-1]
    assert gallery.conn().execute(
        "SELECT count(*) FROM assets WHERE first_seen_at != file_modified_at"
    ).fetchone()[0] == 0


def test_incremental_batch_preserves_write_order_and_drop_time(gallery):
    _add(gallery.folder, "base.png", 10)
    _scan(gallery)
    before = time.time()
    for i, age in enumerate([1800, 30, 20, 5]):
        _add(gallery.folder, f"take{i}.png", age)
    _scan(gallery)
    expected = ["take3.png", "take2.png", "take1.png", "take0.png"]
    assert _order() == expected + ["base.png"]
    assert _order(seen_after=[str(before)]) == expected
    assert _order(limit=["2"], offset=["2"]) == expected[2:]


def test_single_preserved_mtime_drop_surfaces_in_indexed_folder(gallery):
    _add(gallery.folder, "existing_newer.png", 600)
    _add(gallery.folder, "existing_older.png", 3600)
    _scan(gallery)
    _add(gallery.folder, "preserved.png", 1800)
    _add(gallery.folder, "historical.png", 9000)
    _scan(gallery)
    assert _order() == ["preserved.png", "existing_newer.png", "existing_older.png", "historical.png"]


def test_repair_old_inverted_scan_across_minute_boundary(gallery):
    for i in range(8):
        _add(gallery.folder, f"shot_{i:02d}.png", (8-i)*300)
    _scan(gallery)
    db = gallery.conn()
    db.execute("DROP TABLE IF EXISTS gallery_scan_state")  # pre-fix Gallery DB
    start = int(time.time()//60)*60 - 1
    ids = db.execute("SELECT id FROM assets ORDER BY file_modified_at DESC").fetchall()
    for i, asset in enumerate(ids):
        db.execute("UPDATE assets SET first_seen_at=?, scene='Kitchen', status='hero' WHERE id=?",
                   (start + i*0.25, asset["id"]))
    assert _scan(gallery)["healed_first_seen"] == 8
    assert _order() == [f"shot_{i:02d}.png" for i in reversed(range(8))]
    assert _scan(gallery)["healed_first_seen"] == 0
    assert db.execute("SELECT count(*) FROM assets WHERE scene='Kitchen' AND status='hero'").fetchone()[0] == 8


def test_separate_or_non_inverted_arrivals_are_not_bulk_repairs(gallery):
    for i in range(8):
        _add(gallery.folder, f"asset_{i}.png", 600 + i*10)
    _scan(gallery)
    db = gallery.conn()
    db.execute("DROP TABLE IF EXISTS gallery_scan_state")
    # Insertion order matches write order here, not the inverted scan signature.
    now = time.time()
    for i in range(8):
        db.execute("UPDATE assets SET first_seen_at=? WHERE filename=?",
                   (now - i, f"asset_{i}.png"))
    assert _scan(gallery)["healed_first_seen"] == 0


def test_interrupted_first_index_preserves_order_on_resume(gallery):
    for i in range(5):
        _add(gallery.folder, f"clip_{i}.png", 300*i + 50)
    seen = []
    assert _scan(gallery, should_stop=lambda: len(seen) == 2,
                 on_progress=lambda counts: seen.append(counts["added"]))["stopped"]
    _scan(gallery)
    assert _order() == [f"clip_{i}.png" for i in range(5)]


def test_new_watcher_arrivals_cannot_trigger_legacy_repair(gallery):
    _add(gallery.folder, "base.png", 90)
    _scan(gallery)
    before = time.time()
    # A director can copy in six files separately, newest file first.
    for i in range(6):
        _add(gallery.folder, f"take_{i}.png", 100+i)
        _scan(gallery)
    assert _scan(gallery)["healed_first_seen"] == 0
    assert len(_order(seen_after=[str(before)])) == 6


def test_latest_per_shot_keeps_same_top_take_and_ties_are_stable(gallery):
    _add(gallery.folder, "base.png", 9000)
    _scan(gallery)
    for i, age in enumerate((240, 180, 180)):
        name = f"SH450_v00{i}.png"
        _add(gallery.folder, name, age)
        if i == 2:
            stamp = (gallery.folder / "SH450_v001.png").stat().st_mtime_ns
            os.utime(gallery.folder / name, ns=(stamp, stamp))
    _scan(gallery)
    files = _order(shot_id=["SH450"])
    assert set(files[:2]) == {"SH450_v001.png", "SH450_v002.png"}
    assert _order(shot_id=["SH450"], latest_per_shot=["1"]) == files[:1]
    assert _order(shot_id=["SH450"], offset=["1"], limit=["1"]) == files[1:2]
    assert _order("oldest", shot_id=["SH450"]) == files[::-1]
