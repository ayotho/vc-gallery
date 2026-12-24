#!/usr/bin/env python3
"""vc_gallery_scan — walk a working gallery folder and upsert assets into SQLite.

Usage:
    python3 vc_gallery_scan.py \\
        --source "/path/to/working-folder" \\
        --db    "/path/to/working-folder/.visual_chef/visual_chef.db"

Options:
    --recurse        Walk subdirectories too (default: top-level only).
                     Recursive walks skip project scaffolding dirs
                     (production/, development/, distribution/, .git/, …).
    --dry-run        Report counts without writing to DB
    --quiet          Suppress per-file logging

Behavior:
- Identity is the absolute file_path. Re-running scan upserts: only writes
  when size_bytes or file_modified_at has changed.
- Sidecar pairing is by stem match: SH120A_v01.png <-> SH120A_v01.md.
- Frontmatter fields are cached into the assets row for fast filter queries.
- Prompt body + refs land in the `prompts` table (separate, large fields).
- Source_type is classified by filename pattern (see vc_gallery_lib.classify_source_type).
- Every meaningful change is appended to visual_chef.jsonl alongside the DB,
  via the existing flock-safe jsonl_append helper.

This script is read-only against the source folder. It never modifies media
or sidecars on disk.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

# Local imports — sibling utilities in arsenal/00-utilities/
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import vc_gallery_lib as lib  # noqa: E402
import vc_gallery_obs as obs_mod  # noqa: E402
from jsonl_append import append_jsonl  # noqa: E402


# Columns we upsert into the assets table (excluding id/timestamps).
# Patch 2026-05-14: added width, height, duration_sec — schema had them since
# day one but nothing wrote them, so every drawer showed "? × ?". Probed via
# ffprobe inside _row_for. Backfilled for existing rows via vc_gallery_backfill_media_probe.py.
ASSET_COLUMNS = [
    "file_path", "filename", "media_type",
    "size_bytes", "file_modified_at",
    "source_type", "has_sidecar", "sidecar_path",
    "status", "shot_id", "scene", "model", "workflow",
    "pass_num", "variant", "client", "project",
    "parent_filename", "session", "session_date", "score",
    "width", "height", "duration_sec",
    "stack_id", "has_audio",
]

import re as _re

# Regex for extracting shot_id from filenames.
# Matches patterns like SH450, SH1740A, sh120b at the start of the filename
# (before the first underscore or other separator).
# Case-insensitive. Captures the full shot token including optional letter suffix.
_SHOT_ID_RE = _re.compile(r'(?:^|[_\-\s])(SH\d+[A-Z]?)(?=[_\-\s.]|$)', _re.IGNORECASE)


def extract_shot_id(filename: str, patterns=()) -> str | None:
    """Extract a shot_id like 'SH450' or 'SH1740A' from a filename.
    Returns the uppercased shot_id or None if no match.

    `patterns`: a project's own naming, tried in order after the house SH### rule; each is a compiled regex
    whose first group is the shot (see shot_patterns())."""
    m = _SHOT_ID_RE.search(filename)
    if m:
        return m.group(1).upper()
    for rx in patterns:
        rx, const = rx if isinstance(rx, tuple) else (rx, None)
        m = rx.search(filename)
        if m and const:
            return const.upper()
        if m and rx.groups and m.group(1):
            return m.group(1).upper()
    return None


def shot_patterns(source) -> list:
    """A project's shot naming, from <folder>/.vc_meta/scan.json  {"shot_patterns": ["regex with one group", ...]}.
    Lets a job that names files LF02_..., AS01_... stack its versions per shot like SH### files do, without
    renaming anything. A bad pattern is skipped, never fatal."""
    try:
        raw = json.loads((Path(source) / ".vc_meta" / "scan.json").read_text()).get("shot_patterns", [])
    except (OSError, ValueError, AttributeError):
        return []
    out = []
    for p in raw:
        try:
            if isinstance(p, dict):     # {"match": regex, "shot": "INTRO"}: every file that matches is that one shot
                if p.get("match") and p.get("shot"):
                    out.append((_re.compile(str(p["match"]), _re.IGNORECASE), str(p["shot"])))
                continue
            rx = _re.compile(str(p), _re.IGNORECASE)
            if rx.groups >= 1:
                out.append(rx)
        except _re.error:
            pass
    return out


def probe_media_dimensions(media_path) -> dict:
    """Run ffprobe and return {width, height, duration_sec}.

    All three default to None on probe failure. ffprobe handles PNG/JPG/WebP
    /GIF as single-frame streams, so the same code path covers images + video.

    Patch 2026-05-14: addresses the "SIZE ? × ?" complaint. Cheap (<200ms per
    file on local SSD), so we do it at scan time. Aborts after 5s wall-clock
    to keep a single bad file from stalling a 2k-file rescan.
    """
    import subprocess as _subprocess
    import json as _json
    out = {"width": None, "height": None, "duration_sec": None}
    p = Path(media_path)
    # Skip 0-byte files and partial-download .tmp.* fragments — same skip
    # the rest of the scanner uses.
    try:
        st = p.stat()
        if st.st_size == 0 or ".tmp." in p.name:
            return out
    except OSError:
        return out
    try:
        res = _subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height,duration:format=duration",
                "-of", "json",
                str(p),
            ],
            capture_output=True, text=True, timeout=5,
        )
        if res.returncode != 0:
            return out
        data = _json.loads(res.stdout)
        stream = (data.get("streams") or [{}])[0]
        out["width"] = int(stream["width"]) if stream.get("width") else None
        out["height"] = int(stream["height"]) if stream.get("height") else None
        # Try stream duration first (works for video); fall back to format duration
        dur = stream.get("duration")
        if not dur:
            dur = (data.get("format") or {}).get("duration")
        if dur:
            try:
                d = float(dur)
                out["duration_sec"] = d if d > 0 else None
            except (TypeError, ValueError):
                pass
    except (_subprocess.TimeoutExpired, _subprocess.SubprocessError, _json.JSONDecodeError, FileNotFoundError):
        # ffprobe missing on this machine — log once at first miss elsewhere
        return out
    return out


def probe_has_audio(media_path) -> bool | None:
    """Check whether a media file contains an audio stream via ffprobe.
    Returns True/False, or None on probe failure."""
    import subprocess as _subprocess
    p = Path(media_path)
    try:
        if p.stat().st_size == 0 or ".tmp." in p.name:
            return None
    except OSError:
        return None
    if p.suffix.lower() in lib.AUDIO_EXTS:
        return True
    if p.suffix.lower() not in lib.VIDEO_EXTS:
        return None
    try:
        res = _subprocess.run(
            ['ffprobe', '-v', 'quiet', '-select_streams', 'a:0',
             '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', str(p)],
            capture_output=True, text=True, timeout=10,
        )
        return bool(res.stdout.strip())
    except (_subprocess.TimeoutExpired, _subprocess.SubprocessError, FileNotFoundError):
        return None


# Directory basenames recursive scan never enters. Project roots (Tallvue
# commercials, episodic productions, etc.) often sit BESIDE gallery drops and
# contain hundreds of UI refs / design exports that are not director review
# media. Without this list, recurse=True floods "Newest first" with child
# scaffolding and buries the actual root drops the director just added.
SCAN_SKIP_DIR_NAMES = frozenset({
    # Gallery / VCS / tooling internals
    ".visual_chef", ".thumb_cache", ".drafts", ".git", ".svn", ".hg", ".jj",
    "node_modules", "__pycache__", ".venv", "venv", ".tox", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".overnight", ".claude", ".github",
    # Client project scaffolding that commonly coexists with drop folders
    "production", "development", "distribution",
})


def _skip_names(source: Path) -> frozenset:
    """The skip list for one working folder. A project whose real work sits in a normally skipped folder
    (e.g. a spec job that keeps everything under development/) opts in with
    <folder>/.vc_meta/scan.json  {"include_dirs": ["development"]} ."""
    try:
        inc = json.loads((Path(source) / ".vc_meta" / "scan.json").read_text()).get("include_dirs", [])
        return SCAN_SKIP_DIR_NAMES - {str(x) for x in inc if not str(x).startswith(".")}
    except (OSError, ValueError, AttributeError):
        return SCAN_SKIP_DIR_NAMES


def _rel_parts_under_source(path: Path, source: Path) -> tuple[str, ...]:
    try:
        try:                                # a shortcut (symlink) counts as where it sits, not where it points
            return Path(os.path.abspath(path)).relative_to(source.resolve()).parts
        except ValueError:
            return path.resolve().relative_to(source.resolve()).parts
    except (ValueError, OSError):
        return path.parts


def _is_skipped_scan_path(path: Path, source: Path) -> bool:
    """True if path lives under a non-gallery directory (skip list)."""
    parts = _rel_parts_under_source(path, source)
    # For files, only directory components count; for dirs, all parts count.
    check = parts if path.is_dir() else parts[:-1]
    skip = _skip_names(source)
    return any(part in skip for part in check)


def _is_internal_gallery_path(path: Path, source: Path) -> bool:
    """Return True for paths recursive scan must never ingest as assets."""
    return _is_skipped_scan_path(path, source)


# ---------------------------------------------------------------------------
# Image-sequence folders.
# A large project held ~11k media files, ~90% render / QA frame dumps. Probing every frame
# took minutes on a project switch. A folder that holds only stills, most of
# them one numbered run (pov_0001.png, pov_0002.png ...), is a frame dump: the
# scan records it, skips its files and the Gallery hides it. Version marks
# (hero_v003.png) are never frames, and a folder with any video or audio in it
# is a review folder, never a sequence.
# ---------------------------------------------------------------------------
SEQ_MIN_FRAMES = 24
SEQ_SHARE = 0.8
SEQ_MAX_STEP = 12
# A render writes its frames seconds apart; numbered stills (look_001 ...
# look_100, board panels) arrive minutes or hours apart. Median gap between
# neighbouring frames' modified times must be under this.
SEQ_MAX_GAP_SEC = 60.0
_SEQ_TAIL = _re.compile(r"^(.*?)(\d+)$")
_VERSION_MARK = _re.compile(r"[vV]$")


def is_image_sequence_dir(names, mtime_of=None) -> bool:
    """True for a frame dump. `mtime_of(name)` (optional) gives a file's
    modified time; with it, frames written far apart are not a sequence."""
    stems = []
    ext_of = {}
    for name in names:
        ext = os.path.splitext(name)[1].lower()
        if ext in lib.IMAGE_EXTS:
            stem = os.path.splitext(name)[0]
            stems.append(stem)
            ext_of[stem] = name
        elif ext in lib.MEDIA_EXTS:
            return False
    if len(stems) < SEQ_MIN_FRAMES:
        return False
    runs: dict = {}
    for stem in stems:
        m = _SEQ_TAIL.match(stem)
        if not m or _VERSION_MARK.search(m.group(1)):
            continue
        runs.setdefault(m.group(1), []).append((int(m.group(2)), ext_of[stem]))
    if not runs:
        return False
    run = sorted(max(runs.values(), key=len))
    if len(run) < SEQ_MIN_FRAMES or len(run) < SEQ_SHARE * len(stems):
        return False
    steps = sorted(b[0] - a[0] for a, b in zip(run, run[1:]))
    if not 1 <= steps[len(steps) // 2] <= SEQ_MAX_STEP:
        return False
    if mtime_of is None:
        return True
    try:
        times = [mtime_of(name) for _n, name in run]
    except OSError:
        return False
    gaps = sorted(abs(b - a) for a, b in zip(times, times[1:]))
    return gaps[len(gaps) // 2] <= SEQ_MAX_GAP_SEC


def _walk_plan(source: Path):
    """What the recursive walk should skip for this project: (prune(rel) -> bool,
    folders the director has shown, whether sequence detection is on).
    Reads the same rule the Gallery uses to hide folders, so the scan never
    probes what the Gallery would hide anyway."""
    try:
        import vc_gallery_canvas as vis
        prune, shown = vis.scan_prune_test(source)
        return prune, shown, vis.hide_sequences(source)
    except Exception:  # noqa: BLE001 — never let a bad visibility file stop a scan
        return (lambda _rel: False), set(), True


def change_signature(source: Path) -> dict:
    """A cheap fingerprint of every media file the scan would look at:
    {relative path: (size, mtime)}, plus each skipped frame-dump folder's
    modified time. The watcher compares two of these to notice a new take
    anywhere in the project, not just the top folder (#228: a take saved in
    regen/shot_sequence/... was never picked up)."""
    source = source.resolve()
    skip = _skip_names(source)
    prune, shown, detect = _walk_plan(source)
    try:
        import vc_gallery_canvas as vis
        seq = vis.sequence_dirs(source) if detect else set()
    except Exception:  # noqa: BLE001
        seq = set()
    sig: dict = {}
    for dirpath, dirnames, filenames in os.walk(source):
        rel = os.path.relpath(dirpath, source).replace(os.sep, "/")
        rel = "" if rel == "." else rel
        dirnames[:] = [d for d in dirnames
                       if d not in skip and not d.startswith(".")
                       and not prune(f"{rel}/{d}" if rel else d)]
        if rel in seq and rel not in shown:
            try:
                sig[rel + "/"] = os.stat(dirpath).st_mtime
            except OSError:
                pass
            continue
        for name in filenames:
            if os.path.splitext(name)[1].lower() not in lib.MEDIA_EXTS:
                continue
            try:
                st = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            sig[f"{rel}/{name}" if rel else name] = (st.st_size, st.st_mtime)
    return sig


def _iter_media_files(source: Path, recurse: bool, walk: dict | None = None):
    """Yield Path objects for media files in source.

    Skips 0-byte files — they're placeholder reservations from the wrapper's
    O_CREAT|O_EXCL claim, not real assets. Picking them up pollutes the
    dashboard with empty cards. The wrapper unlinks them on its own failure
    paths; vc_gallery_cleanup.py sweeps any stragglers.

    When recurse=True, walks with an explicit directory denylist so project
    scaffolding (`production/`, `.git/`, …) never enters the gallery DB.
    """
    if not recurse:
        iterator = source.iterdir()
        for p in iterator:
            if not p.is_file():
                continue
            if p.suffix.lower() not in lib.MEDIA_EXTS:
                continue
            try:
                if p.stat().st_size == 0:
                    continue
            except OSError:
                continue
            if p.name.endswith(".tmp") or ".tmp." in p.name:
                continue
            if p.name.startswith("temp_conform_"):
                continue
            yield p
        return

    # Recursive: os.walk so we can prune skip-dirs before descending.
    # The walk itself is cheap (large project: 11k files in 0.05 s); probing is what
    # costs. So collect first, skip what the Gallery hides, then hand files
    # back newest first: new takes land in the Gallery within seconds even
    # on a project the scan has never seen.
    # `walk` (optional) receives what the walk found: "sequences" (folders
    # detected as frame dumps), "visited" (every folder walked), "pruned".
    source = source.resolve()
    skip = _skip_names(source)
    prune, shown, detect = _walk_plan(source)
    found = walk if walk is not None else {}
    found.setdefault("sequences", set())
    found.setdefault("visited", set())
    found.setdefault("pruned", set())
    picked = []
    for dirpath, dirnames, filenames in os.walk(source):
        rel = os.path.relpath(dirpath, source).replace(os.sep, "/")
        rel = "" if rel == "." else rel
        # Prune in-place — prevents descent into scaffolding / internals,
        # and into folders the director hid (by hand or by the hide rule).
        keep = []
        for d in dirnames:
            if d in skip or d.startswith("."):
                continue
            sub = f"{rel}/{d}" if rel else d
            if prune(sub):
                found["pruned"].add(sub)
                continue
            keep.append(d)
        dirnames[:] = keep
        found["visited"].add(rel)
        if rel and detect and rel not in shown and is_image_sequence_dir(
                filenames, lambda n, d=dirpath: os.stat(os.path.join(d, n)).st_mtime):
            found["sequences"].add(rel)
            continue  # frame dump: skip its files, still walk its subfolders
        for name in filenames:
            if os.path.splitext(name)[1].lower() not in lib.MEDIA_EXTS:
                continue
            if name.endswith(".tmp") or ".tmp." in name or name.startswith("temp_conform_"):
                continue
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size == 0:
                continue
            picked.append((st.st_mtime, p))
    picked.sort(key=lambda t: t[0], reverse=True)
    for _mtime, p in picked:
        yield p


# A live fire holds its 0-byte placeholder for at most wait_timeout (≤30 min
# in practice). Anything older is a leaked reservation from a failed/abandoned
# fire — wait-failures intentionally keep the placeholder for manual recovery,
# but nothing reaped them afterwards (issues #108/#109 symptom: stale 0-byte
# files block refires and trip /api/health forever).
STALE_PLACEHOLDER_AGE_SEC = 2 * 3600

# Preserve arrival time for recent cp -p / Drive drops into an indexed folder.
# Older imports keep their historical order, as do *all* files on initial index.
FIRST_SEEN_FRESH_WINDOW_SEC = 2 * 3600
BULK_FIRST_SEEN_CLUSTER_MIN = 6
BULK_FIRST_SEEN_MAX_GAP_SEC = 10


def _first_seen_for_new_file(mtime: float | None, *, initial=False, started=None) -> float:
    # All arrivals in one watcher pass share a timestamp. Recent/oldest sorts
    # break that tie by mtime, never by the order in which ffprobe finished.
    now = time.time() if started is None else started
    if mtime is not None and (initial or now - mtime > FIRST_SEEN_FRESH_WINDOW_SEC):
        return mtime
    return now


def _begin_index(conn) -> bool:
    """Remember an incomplete initial index across a folder switch or restart."""
    conn.execute("CREATE TABLE IF NOT EXISTS gallery_scan_state (key TEXT PRIMARY KEY)")
    if not conn.execute("SELECT 1 FROM assets WHERE status NOT IN ('draft','firing') LIMIT 1").fetchone():
        conn.execute("INSERT OR IGNORE INTO gallery_scan_state VALUES ('initial')")
    return bool(conn.execute("SELECT 1 FROM gallery_scan_state WHERE key='initial'").fetchone())


def _heal_inflated_first_seen(conn) -> int:
    """Repair old imports without moving genuine watcher arrivals backwards.

    The former recursive scan walked newest first and gave later IDs later
    timestamps, *inverting* write order. Match that signature across clock
    minute boundaries. Shared timestamps from current watcher passes do not
    qualify. A few copies in the same minute alone are not sufficient.
    """
    cur = conn.execute(
        """
        UPDATE assets
           SET first_seen_at = file_modified_at
         WHERE (first_seen_at - file_modified_at) > ?
        """,
        (FIRST_SEEN_FRESH_WINDOW_SEC,),
    )
    # Only legacy projects need the burst repair. Separate, genuine drops
    # into the new watcher could otherwise eventually mimic that pattern.
    once = conn.execute("INSERT OR IGNORE INTO gallery_scan_state VALUES ('legacy_order_checked')")
    if not once.rowcount:
        return cur.rowcount
    burst, repair = [], []
    for row in conn.execute(
        "SELECT id, first_seen_at, file_modified_at FROM assets "
        "WHERE first_seen_at > file_modified_at AND status NOT IN ('draft','firing') ORDER BY id"
    ):
        if burst:
            last_id, last_seen, last_modified = burst[-1]
            if not (row[0] == last_id + 1 and 0 < row[1] - last_seen <= BULK_FIRST_SEEN_MAX_GAP_SEC
                    and row[2] <= last_modified):
                burst.clear()
        burst.append(row)
        if len(burst) == BULK_FIRST_SEEN_CLUSTER_MIN:
            repair.extend((item[0],) for item in burst)
        elif len(burst) > BULK_FIRST_SEEN_CLUSTER_MIN:
            repair.append((row[0],))
    if repair:
        conn.executemany("UPDATE assets SET first_seen_at=file_modified_at WHERE id=?", repair)
    return cur.rowcount + len(repair)


def _iter_scan_files(source: Path, recurse: bool):
    """Yield every file under source using the same directory denylist as media walk."""
    if not recurse:
        for p in source.iterdir():
            if p.is_file():
                yield p
        return
    source_res = source.resolve()
    skip = _skip_names(source_res)
    for dirpath, dirnames, filenames in os.walk(source_res):
        dirnames[:] = [
            d for d in dirnames
            if d not in skip and not d.startswith(".")
        ]
        for name in filenames:
            yield Path(dirpath) / name


def _reap_stale_placeholders(source: Path, recurse: bool, log_target: Path) -> int:
    """Unlink 0-byte placeholder media files older than STALE_PLACEHOLDER_AGE_SEC.

    Runs at the start of every scan, so the periodic rescan keeps the gallery
    free of leaked reservations without anyone remembering vc_gallery_cleanup.
    Recent placeholders (in-flight fires) are left alone.
    """
    reaped = 0
    now = time.time()
    for p in _iter_scan_files(source, recurse):
        try:
            if not p.is_file() or p.suffix.lower() not in lib.MEDIA_EXTS:
                continue
            st = p.stat()
            if st.st_size != 0:
                continue
            age = now - st.st_mtime
            if age < STALE_PLACEHOLDER_AGE_SEC:
                continue
            p.unlink()
        except OSError:
            continue
        reaped += 1
        obs_mod.record_event(
            log_target, "scan.placeholder_reaped", source="scan",
            filename=p.name, file_path=str(p), age_seconds=round(age, 1),
        )
    return reaped


def _prune_skipped_dir_assets(conn, source: Path, log_target: Path) -> int:
    """Delete DB rows that live under SCAN_SKIP_DIR_NAMES paths.

    Heals galleries that were recursively scanned before the denylist existed
    (e.g. production/ UI reference dumps flooding the review queue).
    """
    source_res = str(source.resolve())
    prefix = source_res.rstrip(os.sep) + os.sep
    rows = conn.execute(
        "SELECT id, file_path, filename FROM assets WHERE file_path = ? OR file_path LIKE ?",
        (source_res, prefix + "%"),
    ).fetchall()
    removed = 0
    # API-staged drafts live at synthetic <gallery>/.drafts/<name>.draft.json
    # paths; `.drafts` is a skipped dir name, so without this guard every
    # rescan deleted every staged draft (same exemption as the orphan sweep).
    synthetic_marker = f"{os.sep}.drafts{os.sep}"
    for r in rows:
        try:
            p = Path(r["file_path"])
        except TypeError:
            continue
        if synthetic_marker in str(p):
            continue
        if not _is_skipped_scan_path(p, source):
            continue
        conn.execute("DELETE FROM prompts WHERE asset_id = ?", (r["id"],))
        conn.execute("DELETE FROM jobs WHERE asset_id = ?", (r["id"],))
        conn.execute("DELETE FROM reviews WHERE asset_id = ?", (r["id"],))
        conn.execute("DELETE FROM assets WHERE id = ?", (r["id"],))
        removed += 1
        obs_mod.record_event(
            log_target, "scan.skipped_dir_pruned", source="scan",
            asset_id=r["id"], filename=r["filename"], file_path=r["file_path"],
        )
    return removed


def _pair_sidecar(media: Path) -> Path | None:
    """Return the sidecar path if a `<stem>.md` exists next to the media."""
    candidate = media.with_suffix(".md")
    return candidate if candidate.exists() else None


def _row_for(media: Path, sidecar: Path | None) -> tuple[dict, dict | None]:
    """Build the assets row (dict) and the optional prompts row for this media."""
    stat = media.stat()
    has_sidecar = sidecar is not None
    sidecar_data = {}
    if sidecar is not None:
        try:
            text = sidecar.read_text(errors="ignore")
            meta, _ = lib.split_frontmatter(text)
            sidecar_data = lib.extract_from_sidecar(meta)
        except OSError:
            sidecar_data = {}

    # Width/height/duration are probed LAZILY in _upsert_asset, not here —
    # otherwise every startup re-ffprobes 2000+ files even when nothing
    # changed (~80s of wasted CPU per server restart). _upsert_asset has the
    # existing-row context to decide if probing is necessary.
    row = {
        "file_path": os.path.abspath(media),   # not resolve(): a symlinked file is catalogued where it sits
        "filename": media.name,
        "media_type": lib.media_type_for(media.suffix),
        "size_bytes": stat.st_size,
        "file_modified_at": stat.st_mtime,
        "source_type": lib.classify_source_type(media.name, has_sidecar),
        "has_sidecar": 1 if has_sidecar else 0,
        "sidecar_path": str(sidecar.resolve()) if sidecar else None,
        "status": sidecar_data.get("status", "review"),
        "shot_id": sidecar_data.get("shot_id") or extract_shot_id(media.name),
        "scene": sidecar_data.get("scene") or None,
        "model": sidecar_data.get("model") or None,
        "workflow": sidecar_data.get("workflow") or None,
        "pass_num": sidecar_data.get("pass_num"),
        "variant": sidecar_data.get("variant") or None,
        "client": sidecar_data.get("client") or None,
        "project": sidecar_data.get("project") or None,
        "parent_filename": sidecar_data.get("parent_filename") or None,
        "session": sidecar_data.get("session") or None,
        "session_date": sidecar_data.get("session_date") or None,
        "score": sidecar_data.get("score"),
        # Placeholders — filled in by _upsert_asset only when needed
        "width": None,
        "height": None,
        "duration_sec": None,
        "stack_id": None,
        "has_audio": None,
    }

    prompt_row = None
    if sidecar_data.get("prompt_text") or sidecar_data.get("refs"):
        prompt_row = {
            "prompt_text": sidecar_data.get("prompt_text") or "",
            "refs_json": json.dumps(sidecar_data.get("refs") or [], ensure_ascii=False),
        }
    # Pass through the Higgsfield link out-of-band (not a column on assets)
    row["_hf_job_url"] = sidecar_data.get("hf_job_url", "")
    row["_hf_job_id"] = sidecar_data.get("hf_job_id", "")
    return row, prompt_row


def _existing_fingerprint(conn, file_path: str) -> tuple | None:
    """Return (id, size_bytes, file_modified_at, source_type, model, width, height, duration_sec, stack_id, has_audio)
    for a known asset, else None.
    """
    cur = conn.execute(
        "SELECT id, size_bytes, file_modified_at, source_type, model, "
        "width, height, duration_sec, stack_id, has_audio FROM assets WHERE file_path = ?",
        (file_path,),
    )
    r = cur.fetchone()
    return tuple(r) if r else None


def _find_renamed_ghost(conn, gallery_dir: str, size_bytes: int, mtime: float) -> int | None:
    """Issue #33 — detect a renamed-on-disk file before inserting a duplicate row.

    Returns the asset id of an existing row that:
      - Lives in the same gallery directory (matched by file_path prefix),
      - Has the same `size_bytes`,
      - Has a `file_modified_at` within 1 second of the new file's mtime
        (POSIX `os.rename` preserves mtime; allow tiny float drift),
      - Has a `file_path` that NO LONGER EXISTS on disk (ghost row).

    Only returns when EXACTLY ONE row matches — ambiguous matches (multiple
    candidates) fall through to normal insert because guessing would risk
    overwriting the wrong row's metadata.

    Caller treats a returned id as "rename detected — UPDATE this row's
    file_path/filename/sidecar_path instead of inserting a fresh row".
    """
    # Same-gallery filter: file_path starts with the gallery dir + sep.
    # Cheap LIKE for the prefix; the exists-check below does the heavy lifting.
    sep = os.sep
    prefix = gallery_dir.rstrip(sep) + sep
    cur = conn.execute(
        "SELECT id, file_path, file_modified_at FROM assets "
        "WHERE size_bytes = ? AND file_path LIKE ? "
        "AND abs(file_modified_at - ?) < 1.0",
        (size_bytes, prefix + "%", mtime),
    )
    candidates = []
    for r in cur:
        # Ghost-check: file_path no longer exists on disk
        if not Path(r["file_path"]).exists():
            candidates.append(r["id"])
            if len(candidates) > 1:
                # Ambiguous — bail out, fall through to normal insert
                return None
    return candidates[0] if len(candidates) == 1 else None


_PROBE_MISSES: set = set()


def _upsert_asset(conn, row: dict, *, initial=False, started=None) -> tuple[int, str]:
    """Insert or update an asset. Returns (asset_id, 'added' | 'updated' | 'unchanged').

    Probes width/height/duration via ffprobe ONLY when:
      - the file is new (no existing row), OR
      - the file changed (size/mtime differ from DB), OR
      - the existing row has NULL dimensions (legacy / backfill miss)

    For the steady state — server restart on an already-scanned gallery —
    we skip the probe entirely. Startup time drops from ~80s to <1s.
    """
    existing = _existing_fingerprint(conn, row["file_path"])
    if existing is None:
        gallery_dir = str(Path(row["file_path"]).parent)

        # Issue #33 — check if this is a renamed version of a row we already
        # have. POSIX rename preserves size+mtime, so a ghost row with the
        # same fingerprint AND a stale file_path is almost certainly the same
        # logical asset renamed on disk. Reconciling preserves status/scene/
        # sidecar metadata instead of creating a duplicate.
        ghost_id = _find_renamed_ghost(
            conn, gallery_dir, row["size_bytes"], row["file_modified_at"]
        )
        if ghost_id is not None:
            conn.execute(
                """UPDATE assets
                   SET file_path = ?, filename = ?, sidecar_path = ?, has_sidecar = ?,
                       size_bytes = ?, file_modified_at = ?, thumb_path = NULL,
                       last_updated_at = strftime('%s','now')
                   WHERE id = ?""",
                (row["file_path"], row["filename"], row["sidecar_path"],
                 row["has_sidecar"], row["size_bytes"], row["file_modified_at"],
                 ghost_id),
            )
            _upsert_job(conn, ghost_id, row)
            return ghost_id, "renamed"

        # Issue #27 (scanner debounce) — if a draft/firing row with the same
        # filename already exists in this gallery, the wrapper owns this
        # file's eventual row. Normally the wrapper's `_write_db_row` mutates
        # that row to status=review when the fire completes. If we observe
        # the real file on disk AND the row is still in 'firing' status, the
        # fire completed but the wrapper never finished its DB write
        # (timeout, crash, container killed, etc). Heal in-place by adopting
        # the firing row: point its file_path at the real file, flip status
        # to review, probe dimensions. Prevents the "stuck Cooking…" card
        # the director was seeing for fired-and-rendered assets.
        owning_draft = conn.execute(
            "SELECT id, status FROM assets "
            "WHERE filename = ? AND status IN ('draft','firing') "
            "AND file_path LIKE ?",
            (row["filename"], gallery_dir.rstrip(os.sep) + os.sep + "%"),
        ).fetchone()
        if owning_draft is not None:
            if owning_draft["status"] == "firing":
                dims = probe_media_dimensions(row["file_path"])
                conn.execute(
                    """UPDATE assets SET
                        file_path = ?, status = 'review',
                        size_bytes = ?, file_modified_at = ?,
                        width = ?, height = ?, duration_sec = ?,
                        sidecar_path = ?, has_sidecar = ?,
                        thumb_path = NULL,
                        last_updated_at = strftime('%s','now')
                       WHERE id = ?""",
                    (row["file_path"], row["size_bytes"], row["file_modified_at"],
                     dims["width"], dims["height"], dims["duration_sec"],
                     row["sidecar_path"], row["has_sidecar"], owning_draft["id"]),
                )
                _upsert_job(conn, owning_draft["id"], row)
                # Issue #111 — when the wrapper exits 6 (DB write blocked by
                # server lock), it writes a <filename>.failed.json sidecar
                # alongside the PNG. The wrapper already stored the payload on
                # disk during fire-time. Rescue prompt + refs from that sidecar
                # so the gallery drawer shows them instead of "No prompt recorded".
                _rescue_prompt_from_failed_json(
                    conn, owning_draft["id"], Path(row["file_path"])
                )
                return owning_draft["id"], "updated"
            return owning_draft["id"], "deferred"

        # New file → probe dimensions + audio before insert.
        dims = probe_media_dimensions(row["file_path"])
        row["width"] = dims["width"]
        row["height"] = dims["height"]
        row["duration_sec"] = dims["duration_sec"]
        if row["has_audio"] is None:
            ha = probe_has_audio(row["file_path"])
            row["has_audio"] = (1 if ha else 0) if ha is not None else None
        # Compute stack_id from _v<N> suffix
        base, ver = lib.strip_variant_suffix(Path(row["file_path"]).stem)
        if ver is not None:
            row["stack_id"] = base
        # Store the correct timestamp atomically with the row. A second
        # UPDATE used to expose the schema default during a background scan.
        cols = ", ".join(ASSET_COLUMNS + ["first_seen_at"])
        values = [row[c] for c in ASSET_COLUMNS]
        values.append(_first_seen_for_new_file(row["file_modified_at"], initial=initial, started=started))
        placeholders = ", ".join("?" for _ in values)
        cur = conn.execute(f"INSERT INTO assets ({cols}) VALUES ({placeholders})", values)
        asset_id = cur.lastrowid
        _upsert_job(conn, asset_id, row)
        # Rescue prompt + refs from a co-located .failed.json if present
        # (wrapper exited 6 — image saved, DB write failed).
        _rescue_prompt_from_failed_json(conn, asset_id, Path(row["file_path"]))
        return asset_id, "added"

    (asset_id, old_size, old_mtime, old_source_type, old_model,
     old_w, old_h, old_dur, old_stack_id, old_has_audio) = existing

    # Don't let a sidecar-driven re-scan downgrade a `generated` row the
    # wrapper wrote directly. If the existing row already has rich metadata
    # (source_type=generated AND a model), trust it over filename heuristics.
    if old_source_type == "generated" and old_model and row["source_type"] != "generated":
        row["source_type"] = "generated"

    unchanged = (old_size == row["size_bytes"]
                 and abs((old_mtime or 0) - row["file_modified_at"]) < 1.0)

    # Preserve existing dimensions on unchanged files. Probe lazily if NULL.
    if unchanged:
        backfill_sets = []
        backfill_vals = []
        # Audio has no width/height, so test its duration instead (28 project
        # audio rows were re-probed on every scan). A probe that came back
        # empty for this exact file is not retried until the file changes or
        # the server restarts.
        is_audio = row["media_type"] == "audio"
        missing = (old_dur is None) if is_audio else (old_w is None or old_h is None)
        miss_key = (row["file_path"], row["size_bytes"], row["file_modified_at"])
        if missing and miss_key not in _PROBE_MISSES:
            dims = probe_media_dimensions(row["file_path"])
            if is_audio and dims["duration_sec"] is not None:
                backfill_sets.append("duration_sec = ?")
                backfill_vals.append(dims["duration_sec"])
            elif not is_audio and (dims["width"] is not None or dims["height"] is not None):
                backfill_sets.extend(["width = ?", "height = ?", "duration_sec = COALESCE(?, duration_sec)"])
                backfill_vals.extend([dims["width"], dims["height"], dims["duration_sec"]])
            else:
                _PROBE_MISSES.add(miss_key)
        if old_stack_id is None:
            base, ver = lib.strip_variant_suffix(Path(row["file_path"]).stem)
            if ver is not None:
                backfill_sets.append("stack_id = ?")
                backfill_vals.append(base)
        if (old_has_audio is None and Path(row["file_path"]).suffix.lower() in lib.VIDEO_EXTS
                and ("audio",) + miss_key not in _PROBE_MISSES):
            ha = probe_has_audio(row["file_path"])
            if ha is not None:
                backfill_sets.append("has_audio = ?")
                backfill_vals.append(1 if ha else 0)
            else:
                _PROBE_MISSES.add(("audio",) + miss_key)
        if backfill_sets:
            backfill_vals.append(asset_id)
            conn.execute(
                f"UPDATE assets SET {', '.join(backfill_sets)} WHERE id = ?",
                backfill_vals,
            )
        _upsert_job(conn, asset_id, row)
        return asset_id, "unchanged"

    # File changed → probe + full update.
    dims = probe_media_dimensions(row["file_path"])
    row["width"] = dims["width"]
    row["height"] = dims["height"]
    row["duration_sec"] = dims["duration_sec"]
    if row["has_audio"] is None:
        ha = probe_has_audio(row["file_path"])
        row["has_audio"] = (1 if ha else 0) if ha is not None else None
    if row["stack_id"] is None:
        base, ver = lib.strip_variant_suffix(Path(row["file_path"]).stem)
        if ver is not None:
            row["stack_id"] = base

    # Existing editorial organisation belongs to Gallery, not a rescan.
    # Sidecars may initialise new assets, but must not undo later choices.
    update_columns = [c for c in ASSET_COLUMNS if c not in {"status", "scene", "shot_id"}]
    # model/workflow are PATCHable for sidecar-less media: a changed-file rescan
    # with no sidecar value must not wipe a manually set label back to NULL.
    for c in ("model", "workflow"):
        if row.get(c) is None and c in update_columns:
            update_columns.remove(c)
    set_clause = ", ".join(f"{c} = ?" for c in update_columns)
    values = [row[c] for c in update_columns] + [asset_id]
    conn.execute(
        f"UPDATE assets SET {set_clause}, last_updated_at = strftime('%s','now') WHERE id = ?",
        values,
    )
    _upsert_job(conn, asset_id, row)
    return asset_id, "updated"


def _upsert_job(conn, asset_id: int, row: dict) -> None:
    """Populate the jobs table for assets with a Higgsfield link."""
    url = row.get("_hf_job_url") or ""
    job_id = row.get("_hf_job_id") or ""
    if not url:
        return
    conn.execute(
        """INSERT INTO jobs (asset_id, provider, provider_job_id, source_url)
           VALUES (?, 'higgsfield', ?, ?)
           ON CONFLICT(asset_id) DO UPDATE SET
               provider = excluded.provider,
               provider_job_id = excluded.provider_job_id,
               source_url = excluded.source_url""",
        (asset_id, job_id, url),
    )


def _rescue_prompt_from_failed_json(conn, asset_id: int, media_path: Path) -> None:
    """Rescue prompt + refs from a <name>.failed.json sidecar (issue #111).

    When the wrapper exits 6 (DB write blocked by server WAL lock), it saves
    a <filename>.failed.json next to the PNG containing wrapper metadata + the
    path to the original payload file. Read that payload and upsert
    prompts.prompt_text / prompts.refs_json so the gallery drawer shows the
    generation context instead of "No prompt recorded".

    Idempotent — skips when prompts row already has a non-empty prompt_text.
    """
    failed_path = Path(str(media_path) + ".failed.json")
    if not failed_path.exists():
        return
    try:
        import json as _json
        meta = _json.loads(failed_path.read_text())
        # Only rescue for exit-6 failures (DB write failed, image OK)
        if meta.get("exit_code") not in (6, None):
            return
        # Find the payload file from argv
        argv = meta.get("argv", [])
        payload_file: str | None = None
        for i, a in enumerate(argv):
            if a == "--payload-file" and i + 1 < len(argv):
                payload_file = argv[i + 1]
                break
        if not payload_file or not Path(payload_file).exists():
            return
        payload = _json.loads(Path(payload_file).read_text())
        prompt = payload.get("prompt", "")
        if not prompt:
            return
        refs: list[str] = []
        for key in ("image", "start_image", "end_image", "video", "audio", "media", "refs"):
            v = payload.get(key)
            if isinstance(v, list):
                refs.extend([str(x) for x in v if x])
            elif isinstance(v, str) and v:
                refs.append(v)
        conn.execute(
            """INSERT INTO prompts (asset_id, prompt_text, refs_json)
               VALUES (?, ?, ?)
               ON CONFLICT(asset_id) DO UPDATE SET
                   prompt_text = CASE WHEN excluded.prompt_text != '' AND (prompts.prompt_text IS NULL OR prompts.prompt_text = '') THEN excluded.prompt_text ELSE prompts.prompt_text END,
                   refs_json   = CASE WHEN excluded.refs_json != '[]' AND (prompts.refs_json IS NULL OR prompts.refs_json = '[]') THEN excluded.refs_json ELSE prompts.refs_json END""",
            (asset_id, prompt, _json.dumps(refs, ensure_ascii=False)),
        )
    except Exception:
        pass  # rescue is best-effort; never break the scan


def _upsert_prompt(conn, asset_id: int, prompt_row: dict | None, has_sidecar: bool = False) -> None:
    """Insert/update or DELETE the prompts row for one asset.

    CRITICAL PATCH 2026-05-14 — was the cause of every wrapper-fired asset
    showing empty References + empty Prompt:

    Previously, this function DELETE'd from `prompts` whenever `prompt_row is
    None`. The scanner builds `prompt_row` from a `.md` sidecar; if the file
    has no sidecar, `prompt_row` is None — but the wrapper writes prompts
    directly via `upsert_asset_direct` (under the 2026-05-13 skip_sidecar=True
    policy). So every rescan blew away the wrapper-written prompts + refs.

    Worse, this happened even on `unchanged` actions — just running `scan`
    on a quiet directory was destructive.

    Fix: only DELETE when a sidecar EXISTED and is now the source of truth
    (i.e. director removed the .md and we should mirror that). Otherwise, if
    there's no sidecar prompt data to write, leave any wrapper-written row
    alone. This unblocks bugs from issue #19 (refs missing) without forcing
    a backfill — going forward, prompts simply stop being wiped.
    """
    if prompt_row is None:
        if has_sidecar:
            # Sidecar exists but carries no prompt/refs → mirror by clearing.
            conn.execute("DELETE FROM prompts WHERE asset_id = ?", (asset_id,))
        # No sidecar → leave wrapper-written prompts untouched.
        return
    conn.execute(
        """INSERT INTO prompts (asset_id, prompt_text, refs_json)
           VALUES (?, ?, ?)
           ON CONFLICT(asset_id) DO UPDATE SET
               prompt_text = excluded.prompt_text,
               refs_json   = excluded.refs_json""",
        (asset_id, prompt_row["prompt_text"], prompt_row["refs_json"]),
    )


def _reconcile_renames(conn, source: Path, log_target: Path) -> int:
    """Detect renames BEFORE the upsert pass to prevent dupe-row pollution.

    For each row whose file_path is missing on disk:
      - If a file with the same filename exists in the gallery, AND
      - That file has same size_bytes, AND
      - That filename's basename is not already pointed at by another row,
      → update the row's file_path to the new location (preserves status, model,
        notes, etc) and skip the upsert pass for that file.

    Conservative: only fires when there's a single unambiguous match. Logs every
    decision to the event log so the director can audit later.
    """
    renames = 0
    source_str = str(source.resolve())
    # Exclude drafts AND firings — they use synthetic .drafts/*.draft.json paths
    # and must not be touched by rename reconciliation. The wrapper owns 'firing'
    # rows exclusively until its _write_db_row mutates them to status='review'
    # via the asset_id-keyed path (issue #27).
    cur = conn.execute(
        "SELECT id, filename, file_path, size_bytes FROM assets WHERE file_path LIKE ? AND status NOT IN ('draft','firing')",
        (f"{source_str}%",),
    )
    db_rows = cur.fetchall()

    # Build {filename: row} for quick lookup
    by_filename = {}
    missing_rows = []
    for r in db_rows:
        by_filename.setdefault(r["filename"], []).append(r)
        if not Path(r["file_path"]).exists():
            missing_rows.append(r)

    # Build {filename: Path} for on-disk files NOT yet in DB. Includes ONE
    # level of subfolders (2026-06-13): the director sorts keepers into
    # subfolders like EP5/Accepted/ — 50 accepted/hero rows were ghosting
    # with dead top-level paths while the files sat one folder down. Moved
    # files repoint exactly like renamed ones (same filename + size guard).
    # Hidden dirs, .drafts and _exports stay excluded.
    db_paths = {r["file_path"] for r in db_rows}
    on_disk_unmatched = {}

    def _collect(p: Path) -> None:
        if not p.is_file() or p.suffix.lower() not in lib.MEDIA_EXTS:
            return
        try:
            if p.stat().st_size == 0:
                return
        except OSError:
            return
        if os.path.abspath(p) not in db_paths and str(p.resolve()) not in db_paths:
            on_disk_unmatched.setdefault(p.name, []).append(p)

    for p in source.iterdir():
        if p.is_dir() and not p.name.startswith((".", "_")) and p.name != "tmp":
            try:
                for child in p.iterdir():
                    _collect(child)
            except OSError:
                continue
        else:
            _collect(p)

    for missing in missing_rows:
        candidates = on_disk_unmatched.get(missing["filename"], [])
        if len(candidates) != 1:
            continue  # ambiguous or no match — leave for manual /api/rename
        new_path = candidates[0]
        try:
            new_size = new_path.stat().st_size
        except OSError:
            continue
        if missing["size_bytes"] and new_size != missing["size_bytes"]:
            # Size mismatch — file content actually changed, not just renamed
            continue
        # Apply the rename
        conn.execute(
            "UPDATE assets SET file_path = ?, thumb_path = NULL, last_updated_at = strftime('%s','now') WHERE id = ?",
            (str(new_path.resolve()), missing["id"]),
        )
        renames += 1
        obs_mod.record_event(
            log_target, "scan.rename_reconciled", source="scan",
            asset_id=missing["id"],
            filename=missing["filename"],
            old_file_path=missing["file_path"],
            new_file_path=str(new_path.resolve()),
        )
    return renames


def _record_skipped_dirs(source: Path, walk: dict) -> None:
    """Keep the project's list of skipped folders current. Folders whose
    parent this walk visited take today's answer; folders it never reached
    (inside a hidden folder) keep the last one."""
    try:
        import vc_gallery_canvas as vis
        visited = walk["visited"]
        hand, _shown, _rule = vis._visibility(source)
        old_seq, old_rule = vis.skipped_dirs(source)
        parent = lambda d: d.rpartition("/")[0]  # noqa: E731
        seq = (old_seq - visited) | walk["sequences"]
        rule = {d for d in old_rule if parent(d) not in visited} | (walk["pruned"] - hand)
        if (seq, rule) != (old_seq, old_rule):
            vis.save_skipped_dirs(source, seq, rule)
    except Exception as e:  # noqa: BLE001
        print(f"[scan] could not record skipped folders: {e}", file=sys.stderr)


def scan(
    source: Path,
    db_path: Path,
    *,
    recurse: bool = False,
    dry_run: bool = False,
    quiet: bool = True,
    log_path: Path | None = None,
    should_stop=None,
    on_progress=None,
) -> dict:
    """Walk the source folder and upsert every media file.

    should_stop(): checked before every file; True ends the scan early
    (a project switch abandons the old project's scan).
    on_progress(counts): called after every file that was added or updated,
    so the server can tell the page new cards exist while the scan runs.
    """
    if not source.exists() or not source.is_dir():
        raise FileNotFoundError(f"source folder not found: {source}")

    counts = {"added": 0, "updated": 0, "unchanged": 0, "skipped": 0, "renamed": 0, "deferred": 0}
    started = time.time()

    if dry_run:
        # Dry-run: walk only, no DB writes.
        for media in _iter_media_files(source, recurse):
            counts["added"] += 1  # treat every file as "would be added/updated"
        counts["elapsed_sec"] = round(time.time() - started, 2)
        return counts

    conn = lib.connect(db_path)
    log_target = log_path or (db_path.parent / "visual_chef.jsonl")

    counts["reaped"] = _reap_stale_placeholders(source, recurse, log_target)

    try:
        conn.execute("BEGIN")
        # Drop rows previously ingested from scaffolding dirs (production/,
        # .git/, …) so recurse heal is automatic after a denylist change.
        counts["pruned_skipped_dirs"] = _prune_skipped_dir_assets(
            conn, source, log_target
        )
        initial = _begin_index(conn)
        counts["healed_first_seen"] = _heal_inflated_first_seen(conn)
        # Pre-pass: reconcile renames before walking files, so the upsert
        # loop doesn't insert a fresh dupe row for the renamed file.
        if not recurse:  # rename detection only at the top level for now
            counts["renamed"] = _reconcile_renames(conn, source, log_target)

        # Never hold the write lock while probing a file. One transaction
        # around the whole walk held the lock for the full scan (ffprobe on
        # every file of a large recursive folder, 10+ min), so PATCHes,
        # the watcher's zombie reap and new connections all failed with
        # "database is locked" (2026-11-30). Commit the pre-pass, then walk in
        # autocommit; the lock is then held only per statement. Upserts are
        # idempotent, so per-statement commits are safe.
        conn.execute("COMMIT")
        walk: dict = {}
        for media in _iter_media_files(source, recurse, walk):
            if should_stop is not None and should_stop():
                counts["stopped"] = True
                break
            try:
                row, prompt_row = _row_for(media, _pair_sidecar(media))
            except OSError as e:
                counts["skipped"] += 1
                if not quiet:
                    print(f"SKIP {media.name}: {e}", file=sys.stderr)
                continue

            if row["media_type"] is None:
                counts["skipped"] += 1
                continue

            # Autocommit (isolation_level=None): each statement is its own
            # short write. _upsert_asset runs ffprobe between its SELECT and
            # its write, so wrapping it in a transaction would hold the lock
            # through the probe again.
            asset_id, action = _upsert_asset(conn, row, initial=initial, started=started)
            # has_sidecar flag controls whether _upsert_prompt is allowed to
            # DELETE existing prompts when prompt_row is None. Wrapper-written
            # prompts MUST survive scans of files that have no sidecar.
            _upsert_prompt(conn, asset_id, prompt_row, has_sidecar=bool(row.get("has_sidecar")))
            counts[action] += 1
            if on_progress is not None and action in ("added", "updated", "renamed"):
                on_progress(counts)

            if action != "unchanged":
                if not quiet:
                    print(f"{action:>9}  {row['filename']}")
                obs_mod.record_event(
                    log_target, f"scan.{action}", source="scan",
                    asset_id=asset_id,
                    file_path=row["file_path"],
                    status=row["status"],
                    source_type=row["source_type"],
                )

        if recurse and walk.get("visited") is not None:
            _record_skipped_dirs(source, walk)
            counts["sequence_dirs"] = len(walk.get("sequences") or ())
            counts["pruned_hidden_dirs"] = len(walk.get("pruned") or ())
        if counts.get("stopped"):
            return counts

        conn.execute("BEGIN")
        if initial:
            conn.execute("DELETE FROM gallery_scan_state WHERE key='initial'")
        # Orphan-draft sweep: a draft row points at a real on-disk file that
        # has since vanished (the director moved/deleted the source). Remove
        # the row so the gallery doesn't show a ghost card.
        #
        # CRITICAL: drafts staged via POST /api/draft use a SYNTHETIC
        # file_path under <gallery>/.drafts/<name>.draft.json — no real file
        # is ever written there. Those drafts are managed by the API
        # (create / fire / delete), not by the scanner. Skip them via the
        # sentinel path component. Previously this sweep deleted EVERY
        # API-staged draft on every rescan because their synthetic paths
        # don't exist on disk.
        sep = os.sep
        synthetic_marker = f"{sep}.drafts{sep}"
        orphan_drafts = conn.execute(
            "SELECT id, file_path FROM assets "
            "WHERE status = 'draft' AND file_path LIKE ? "
            "AND file_path NOT LIKE ?",
            (str(source.resolve()) + "%", f"%{synthetic_marker}%"),
        ).fetchall()
        orphan_count = 0
        for od in orphan_drafts:
            if not Path(od["file_path"]).exists():
                conn.execute("DELETE FROM assets WHERE id = ?", (od["id"],))
                conn.execute("DELETE FROM prompts WHERE asset_id = ?", (od["id"],))
                orphan_count += 1
        counts["orphan_drafts_removed"] = orphan_count
        if orphan_count and not quiet:
            print(f"removed {orphan_count} orphan draft rows (source missing)", file=sys.stderr)

        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    counts["elapsed_sec"] = round(time.time() - started, 2)
    return counts


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", required=True, help="Working gallery folder")
    ap.add_argument(
        "--db",
        default=None,
        help="SQLite DB path. Defaults to <source>/.visual_chef/visual_chef.db",
    )
    ap.add_argument("--recurse", action="store_true", help="Walk subdirectories")
    ap.add_argument("--dry-run", action="store_true", help="Walk only; no writes")
    ap.add_argument("--quiet", action="store_true", help="Suppress per-file logging")
    args = ap.parse_args(argv)

    source = Path(args.source).expanduser().resolve()
    db_path = Path(args.db).expanduser() if args.db else lib.db_path_for(source)

    try:
        counts = scan(
            source,
            db_path,
            recurse=args.recurse,
            dry_run=args.dry_run,
            quiet=args.quiet,
        )
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    parts = " ".join(f"{k}={v}" for k, v in counts.items())
    prefix = "DRY-RUN " if args.dry_run else ""
    print(f"{prefix}db={db_path}  {parts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
