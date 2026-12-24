"""Regression: switching projects must feel instant.

Switching the Gallery to a large project blocked POST /api/folder for
minutes: the scan probed ~11,000 files, ~90% render / QA frame dumps, before
the request returned, and new takes stayed invisible until the walk reached
them. Now the switch serves the saved index at once, the scan runs behind it
newest-first, skips hidden folders and image-sequence folders, and unchanged
files cost no ffprobe.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import vc_gallery_canvas as vis  # noqa: E402
import vc_gallery_lib as lib  # noqa: E402
import vc_gallery_scan as scan_mod  # noqa: E402


def _touch(path: Path, age: float = 0.0, data: bytes = b"\x89PNG fake") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    t = time.time() - age
    os.utime(path, (t, t))
    return path


class ProbeCounter:
    def __init__(self, delay: float = 0.0, dims=None):
        self.paths: list[str] = []
        self.delay = delay
        self.dims = dims or {"width": 64, "height": 36, "duration_sec": None}

    def __call__(self, path):
        self.paths.append(str(path))
        if self.delay:
            time.sleep(self.delay)
        if str(path).endswith(".wav"):
            return {"width": None, "height": None, "duration_sec": 2.0}
        return dict(self.dims)


def _quiet_audio_probe(monkeypatch):
    monkeypatch.setattr(scan_mod, "probe_has_audio", lambda _p: False)


# --- sequence detection -----------------------------------------------------

def test_numbered_frame_runs_are_sequences():
    assert scan_mod.is_image_sequence_dir([f"pov_{i:04d}.png" for i in range(1, 31)])
    # sampled check frames, every 12th
    assert scan_mod.is_image_sequence_dir([f"s_{1 + 12 * i:04d}.png" for i in range(30)])


def test_numbered_stills_made_hours_apart_are_not_a_sequence():
    names = [f"look_{i:03d}.png" for i in range(1, 101)]
    burst = {n: 1000.0 + i * 0.04 for i, n in enumerate(names)}     # a render: 25 frames a second
    spread = {n: 1000.0 + i * 7200 for i, n in enumerate(names)}    # one look still every 2 h
    assert scan_mod.is_image_sequence_dir(names, burst.__getitem__)
    assert not scan_mod.is_image_sequence_dir(names, spread.__getitem__)


def test_review_folders_are_not_sequences():
    # version marks are takes, not frames
    assert not scan_mod.is_image_sequence_dir([f"hero_v{i:03d}.png" for i in range(1, 31)])
    # any video means a human reviews this folder
    assert not scan_mod.is_image_sequence_dir([f"pov_{i:04d}.png" for i in range(1, 31)] + ["cut.mp4"])
    # too few frames
    assert not scan_mod.is_image_sequence_dir([f"pov_{i:04d}.png" for i in range(1, 10)])
    # four-up grids from many prompts
    assert not scan_mod.is_image_sequence_dir(
        [f"prompt{p}_x_{i}.png" for p in "abcdefghij" for i in range(4)])


# --- the scan walk ----------------------------------------------------------

def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    for i in range(1, 41):
        _touch(root / "blocking" / "renders_v009" / "pov" / f"pov_{i:04d}.png", age=86400)
    _touch(root / "blocking" / "renders_v009" / "pov" / "keep" / "note_still.png", age=86400)
    for i in range(1, 6):
        _touch(root / "analysis" / f"qa_{i}.png", age=86400)          # hidden by hand
    for i in range(1, 6):
        _touch(root / "exports" / "frames" / f"f_{i}.png", age=86400)  # hidden by default rule
    _touch(root / "regen" / "old_take_v001.mp4", age=7200, data=b"mp4")
    _touch(root / "regen" / "NEW_take_v002.mp4", age=10, data=b"mp4")
    _touch(root / "vo.wav", age=3600, data=b"wav")
    (root / ".vc_meta").mkdir(parents=True, exist_ok=True)
    (root / ".vc_meta" / "folder_visibility.json").write_text(json.dumps({"hidden": ["analysis"]}))
    return root


def test_walk_skips_hidden_and_sequences_newest_first(tmp_path):
    root = _project(tmp_path)
    walk: dict = {}
    files = [p.relative_to(root.resolve()).as_posix()
             for p in scan_mod._iter_media_files(root, True, walk)]
    assert files[0] == "regen/NEW_take_v002.mp4"          # newest first
    assert "blocking/renders_v009/pov/keep/note_still.png" in files  # child of a sequence still walked
    assert not any(f.startswith(("analysis/", "exports/frames/")) for f in files)
    assert not any("/pov/pov_" in f for f in files)
    assert walk["sequences"] == {"blocking/renders_v009/pov"}
    assert {"analysis", "exports/frames"} <= walk["pruned"]


def test_scan_records_sequences_and_gallery_hides_them(tmp_path, monkeypatch):
    root = _project(tmp_path)
    probe = ProbeCounter()
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", probe)
    _quiet_audio_probe(monkeypatch)
    db = lib.db_path_for(root)
    counts = scan_mod.scan(root, db, recurse=True)
    assert counts["sequence_dirs"] == 1
    assert not any("pov_0" in p or "/analysis/" in p for p in probe.paths)
    assert vis.sequence_dirs(root) == {"blocking/renders_v009/pov"}
    hidden = vis.auto_hidden(root, set())
    assert "blocking/renders_v009/pov" in hidden
    assert "exports/frames" in hidden   # skipped by the rule, still listed so a reviewer can show it
    # The director un-hides it: the next scan indexes the frames.
    (root / ".vc_meta" / "folder_visibility.json").write_text(
        json.dumps({"hidden": ["analysis"], "shown": ["blocking/renders_v009/pov"]}))
    assert "blocking/renders_v009/pov" not in vis.auto_hidden(root, set())
    counts = scan_mod.scan(root, db, recurse=True)
    assert counts["added"] == 40
    assert vis.sequence_dirs(root) == set()


def test_unchanged_files_cost_no_probe(tmp_path, monkeypatch):
    root = _project(tmp_path)
    probe = ProbeCounter()
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", probe)
    _quiet_audio_probe(monkeypatch)
    db = lib.db_path_for(root)
    scan_mod.scan(root, db, recurse=True)
    assert probe.paths, "first scan probes new files"
    probe.paths.clear()
    counts = scan_mod.scan(root, db, recurse=True)
    assert counts["added"] == 0
    assert probe.paths == [], f"rescan re-probed unchanged files: {probe.paths}"


def test_failed_probe_is_not_retried_every_scan(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    _touch(root / "broken.png")
    probe = ProbeCounter(dims={"width": None, "height": None, "duration_sec": None})
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", probe)
    db = lib.db_path_for(root)
    scan_mod.scan(root, db, recurse=True)
    scan_mod.scan(root, db, recurse=True)
    n = len(probe.paths)
    scan_mod.scan(root, db, recurse=True)
    assert len(probe.paths) == n


def test_scan_stops_when_told(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    for i in range(10):
        _touch(root / f"still_{chr(97 + i)}.png", age=i)
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", ProbeCounter())
    seen = []
    counts = scan_mod.scan(root, lib.db_path_for(root), recurse=True,
                           should_stop=lambda: len(seen) >= 3,
                           on_progress=lambda c: seen.append(c["added"]))
    assert counts.get("stopped") is True
    assert counts["added"] == 3


# --- the server switch ------------------------------------------------------

def _fresh_state(monkeypatch):
    import vc_gallery_serve as server
    state = server.State()
    state.remember = False
    return state


def test_switch_returns_before_the_scan_and_keeps_review_data(tmp_path, monkeypatch):
    a, b = tmp_path / "A", tmp_path / "B"
    for i in range(12):
        _touch(a / f"a_take_{chr(97 + i)}.png", age=100 + i)
    _touch(b / "b_hero.png", age=100)
    _quiet_audio_probe(monkeypatch)

    # B was indexed before, and the reviewer marked its hero accepted.
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", ProbeCounter())
    scan_mod.scan(b, lib.db_path_for(b), recurse=True)
    conn = lib.connect(lib.db_path_for(b))
    conn.execute("UPDATE assets SET status='accepted', scene='Segment 1'")
    conn.commit()
    conn.close()
    _touch(b / "b_new_take.png", age=1)  # arrived while the Gallery looked elsewhere

    # Every probe now takes 0.3 s: a full scan of A would take ~3.6 s.
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", ProbeCounter(delay=0.3))
    state = _fresh_state(monkeypatch)
    t0 = time.time()
    info = state.set_folder(a, run_scan=True)
    assert time.time() - t0 < 1.0, "switch waited for the scan"
    assert info["scan"]["running"] is True

    time.sleep(0.5)
    t0 = time.time()
    info = state.set_folder(b, run_scan=True)   # switch away mid-scan
    assert time.time() - t0 < 1.0
    assert info["asset_count"] == 1             # B's saved card, served at once
    state._scan_thread.join(10)
    assert state.scan_status["running"] is False
    assert state.scan_status["added"] == 1      # the new take came in

    rows = {r["filename"]: dict(r) for r in state.conn().execute("SELECT * FROM assets")}
    assert rows["b_hero.png"]["status"] == "accepted"
    assert rows["b_hero.png"]["scene"] == "Segment 1"

    # A's scan was abandoned, not finished in the background.
    a_rows = lib.connect(lib.db_path_for(a)).execute("SELECT count(*) FROM assets").fetchone()[0]
    assert a_rows < 12


def test_rescan_waits_and_never_doubles_rows(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    for i in range(6):
        _touch(root / f"s_{chr(97 + i)}.png", age=i)
    _quiet_audio_probe(monkeypatch)
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", ProbeCounter(delay=0.05))
    state = _fresh_state(monkeypatch)
    state.set_folder(root, run_scan=True)       # background scan running
    counts = state.rescan()                     # button press during it
    assert "error" not in counts
    n = state.conn().execute("SELECT count(*) FROM assets").fetchone()[0]
    assert n == 6


def test_a_locked_database_is_retried_not_given_up(tmp_path, monkeypatch):
    """The working folders sit on the iCloud Desktop; a sync can briefly
    refuse the lock (seen live on a large project, 2 Dec 2026)."""
    import sqlite3

    root = tmp_path / "proj"
    _touch(root / "a.png")
    real_scan = scan_mod.scan
    calls = []

    def flaky(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_scan(*a, **kw)

    monkeypatch.setattr(scan_mod, "scan", flaky)
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", ProbeCounter())
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    state = _fresh_state(monkeypatch)
    state.set_folder(root, run_scan=True)
    state.wait_for_scan(10)
    assert len(calls) == 2
    assert "error" not in state.scan_status
    assert state.scan_status["added"] == 1


def test_watcher_sees_a_new_take_in_a_subfolder(tmp_path, monkeypatch):
    """#228: a take saved in regen/shot_sequence/... was never picked up,
    because the watcher only listed the project's top folder."""
    import vc_gallery_serve as server

    root = tmp_path / "proj"
    _touch(root / "regen" / "R8" / "take_v001.mp4", age=100, data=b"mp4")
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", ProbeCounter())
    _quiet_audio_probe(monkeypatch)
    state = _fresh_state(monkeypatch)
    state.set_folder(root, run_scan=True)
    state.wait_for_scan(10)
    watcher = server.FolderWatcher(state)
    watcher._tick()                        # first look: remembers what is there
    _touch(root / "regen" / "R8" / "D_combined" / "take_v1_recut_a.mp4", data=b"mp4")
    watcher._tick()                        # sees it, starts a background scan
    state.wait_for_scan(10)
    names = {r[0] for r in state.conn().execute("SELECT filename FROM assets")}
    assert "take_v1_recut_a.mp4" in names
    watcher._tick()
    assert state.scan_status.get("reason") != "watcher" or not state.scan_status.get("running")


def test_folder_list_is_cached_but_sees_new_folders(tmp_path, monkeypatch):
    """#228 point 3: the filter counts rebuilt the folder list from every row
    once per filter (5-8 s on a large project). Cached now, but a new take's folder must
    still show at once."""
    import vc_gallery_serve as server

    root = tmp_path / "proj"
    _touch(root / "a" / "one.png")
    monkeypatch.setattr(scan_mod, "probe_media_dimensions", ProbeCounter())
    state = _fresh_state(monkeypatch)
    monkeypatch.setattr(server, "STATE", state)
    server._LIBRARY_DIRS_CACHE.clear()
    state.set_folder(root, run_scan=True)
    state.wait_for_scan(10)
    assert server._library_dirs() == {"a"}
    _touch(root / "b" / "c" / "two.png")
    state.start_scan("test").join(10)
    assert server._library_dirs() == {"a", "b", "b/c"}
