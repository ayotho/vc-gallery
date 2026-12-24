"""Picks: choose shots for a named purpose, across episodes.

The director browses any episode, marks a shot for a slot of the active
collection (A, B, C...), and sees every pick from every pinned folder in one
place. Agents read and set the same picks over HTTP.

No second organising system: a pick is the tag `pick:<collection>:<slot>` in
the asset's existing `tags_json`, in that folder's own DB. Collections (name and
slots) live in server.json (vc_gallery_lib.load_collections); nothing about one
case study is coded here.

Routes (dispatch hooks in vc_gallery_serve):
  GET  /api/collections                    {active, collections}
  POST /api/collections                    {collection?, active?, delete?}
  GET  /api/picks?collection=<id>          picks from every pinned folder + the current one
  POST /api/picks                          {asset_id, slot, on, collection?, folder?}
  GET  /pick-thumb/<folder key>/<sha>.jpg  a pick's thumbnail from a pinned folder's cache
Other folders' DBs are read with mode=ro; a missing or locked DB is skipped and
reported, never fatal.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

import vc_gallery_lib as lib
import vc_gallery_obs as obs_mod
import vc_gallery_thumb as thumb_mod

_WRITE_LOCK = threading.Lock()          # one pick read-modify-write at a time
_ACTIVE_CACHE: dict = {"key": None, "value": None}
_KEY_RE = re.compile(r"^[0-9a-f]{12}$")
_THUMB_RE = re.compile(r"^[0-9a-f]{8,64}\.jpg$")
_ANY_PICK_GLOB = f'*"{lib.PICK_TAG_PREFIX}*'


class PickError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ---- collections ----------------------------------------------------------

def get_collection(cid: Optional[str] = None) -> Optional[dict]:
    """The named collection, or the active one when cid is empty."""
    cols, active = lib.load_collections()
    cid = cid or active
    return next((c for c in cols if c["id"] == cid), None) if cid else None


def active_collection() -> Optional[dict]:
    """Active collection, cached on server.json's mtime (read once per card list, not per card)."""
    p = lib.SERVER_CONFIG_PATH
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(p), None, None)
    if _ACTIVE_CACHE["key"] == key:
        return _ACTIVE_CACHE["value"]
    value = get_collection()
    _ACTIVE_CACHE.update(key=key, value=value)
    return value


def slots_in(tags: Any, collection_id: Optional[str]) -> list[str]:
    """Slot keys of `collection_id` held in a tag list. Other tags are ignored."""
    if not collection_id or not isinstance(tags, list):
        return []
    prefix = f"{lib.PICK_TAG_PREFIX}{collection_id}:"
    return [t[len(prefix):] for t in tags if isinstance(t, str) and t.startswith(prefix)]


def asset_picks(tags: Any) -> list[str]:
    """`picks` field on /api/assets items: slots held in the ACTIVE collection."""
    c = active_collection()
    return slots_in(tags, c["id"]) if c else []


def _param(params: dict, name: str) -> str:
    v = params.get(name)
    if isinstance(v, list):
        v = v[0] if v else ""
    return str(v or "").strip()


def where_clause(params: dict) -> tuple[str, list]:
    """SQL for /api/assets?pick=1 (any slot) or ?pick=<slot key>, in the active
    collection unless ?pick_collection=<id>. ("", []) when no pick filter. With no
    such collection the clause matches nothing, so the filter never silently shows all."""
    raw = _param(params, "pick")
    if not raw or raw in ("0", "false", "no"):
        return "", []
    cid = _param(params, "pick_collection")
    col = get_collection(cid) if cid else active_collection()
    if col is None:
        return "0", []
    keys = {s["key"] for s in col["slots"]}
    if raw in keys:
        return "a.tags_json GLOB ?", [f'*"{lib.pick_tag(col["id"], raw)}"*']
    if raw in ("1", "true", "yes", "any"):
        return "a.tags_json GLOB ?", [f'*"{lib.PICK_TAG_PREFIX}{col["id"]}:*']
    return "0", []


# ---- folders --------------------------------------------------------------

def _norm(p) -> str:
    return str(Path(p).expanduser().resolve())


def folder_key(path) -> str:
    """Stable short id for a folder in URLs; the server maps it back, never the request."""
    return hashlib.sha1(_norm(path).encode("utf-8")).hexdigest()[:12]


def folders(current) -> list[dict]:
    """Pinned folders in config order, then the current folder when it is not pinned."""
    cfg = lib.load_server_config()
    out: list[dict] = []
    seen: set[str] = set()
    cur = _norm(current) if current else None
    for p in cfg.get("pinned_folders") or []:
        if isinstance(p, str):
            p = {"path": p}
        if not isinstance(p, dict) or not p.get("path"):
            continue
        path = _norm(p["path"])
        if path in seen:
            continue
        seen.add(path)
        out.append({"path": path, "name": p.get("name") or Path(path).name, "pinned": True})
    if cur and cur not in seen:
        out.append({"path": cur, "name": Path(cur).name, "pinned": False})
    for f in out:
        f["key"] = folder_key(f["path"])
        f["current"] = f["path"] == cur
    return out


def _resolve_write_folder(folder: Optional[str], current) -> dict:
    """The folder a write goes to: the current one, or one of the pinned ones."""
    cur = _norm(current) if current else None
    if not folder:
        if cur is None:
            raise PickError(409, "no working folder set")
        return next(f for f in folders(current) if f["current"])
    want = folder.strip()
    for f in folders(current):
        if f["key"] == want or (not _KEY_RE.match(want) and f["path"] == _norm(want)):
            if f["pinned"] or f["current"]:
                return f
    raise PickError(403, "folder is not the current folder or a pinned one")


# ---- read across folders --------------------------------------------------

def _read_only(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{quote(str(db))}?mode=ro", uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row
    return con


def _user_notes(raw) -> str:
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return str(raw)
    if isinstance(data, dict):
        return str(data.get("user_notes") or "")
    return str(raw)


def _thumb_name(row) -> str:
    return row["thumb_path"] or f"{lib.thumb_key(row['file_path'])}.jpg"


def list_picks(collection: dict, current) -> dict:
    """Every pick of `collection` in every pinned folder plus the current one, grouped by slot.
    Configured slots come first (empty ones included); slot keys found in tags but no
    longer configured follow, marked `unknown`."""
    cid = collection["id"]
    slots = [{"key": s["key"], "label": s["label"], "picks": []} for s in collection["slots"]]
    by_key = {s["key"]: s for s in slots}
    extra: dict[str, dict] = {}
    folders_out: list[dict] = []
    skipped: list[dict] = []
    pattern = f'*"{lib.PICK_TAG_PREFIX}{cid}:*'
    for f in folders(current):
        info = {k: f[k] for k in ("path", "name", "key", "pinned", "current")}
        db = lib.db_path_for(f["path"])
        if not db.is_file():
            skipped.append({**info, "reason": "no Gallery database in this folder"})
            continue
        try:
            con = _read_only(db)
            try:
                rows = con.execute(
                    "SELECT id, filename, file_path, media_type, status, shot_id, scene, notes, "
                    "tags_json, thumb_path, duration_sec FROM assets WHERE tags_json GLOB ? ORDER BY id",
                    (pattern,),
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error as e:
            skipped.append({**info, "reason": f"database not readable: {e}"})
            continue
        count = 0
        for r in rows:
            try:
                tags = json.loads(r["tags_json"])
            except (ValueError, TypeError):
                continue
            for key in slots_in(tags, cid):
                slot = by_key.get(key) or extra.setdefault(
                    key, {"key": key, "label": key, "picks": [], "unknown": True})
                slot["picks"].append({
                    "slot": key,
                    "folder": f["path"],
                    "folder_name": f["name"],
                    "folder_key": f["key"],
                    "current": f["current"],
                    "asset_id": r["id"],
                    "filename": r["filename"],
                    "file_path": r["file_path"],
                    "media_type": r["media_type"],
                    "status": r["status"],
                    "shot_id": r["shot_id"],
                    "scene": r["scene"],
                    "notes": _user_notes(r["notes"]),
                    "duration_sec": r["duration_sec"],
                    "thumb_url": f"/pick-thumb/{f['key']}/{_thumb_name(r)}",
                    "media_url": f"/media/{r['id']}" if f["current"] else None,
                })
                count += 1
        folders_out.append({**info, "count": count})
    slots += [extra[k] for k in sorted(extra)]
    return {
        "collection": collection,
        "slots": slots,
        "total": sum(len(s["picks"]) for s in slots),
        "folders": folders_out,
        "skipped": skipped,
    }


# ---- write ----------------------------------------------------------------

def _parse_tags(raw) -> list:
    if not raw:
        return []
    try:
        tags = json.loads(raw)
    except (ValueError, TypeError):
        tags = None
    if not isinstance(tags, list):
        raise PickError(409, "this asset's tags are not a readable list; left untouched")
    return tags


def _toggled(tags: list, tag: str, on: bool) -> list:
    if on:
        return tags if tag in tags else tags + [tag]
    return [t for t in tags if t != tag]


def set_pick(payload: dict, state, patch_fn: Callable[[int, dict], Optional[dict]]) -> dict:
    """Add (on) or remove a pick. The current folder goes through the Gallery's own
    PATCH path (patch_fn); a pinned folder gets the same row update on its own DB."""
    try:
        asset_id = int(payload.get("asset_id"))
    except (TypeError, ValueError):
        raise PickError(400, "asset_id (integer) is required")
    col = get_collection(str(payload.get("collection") or "").strip() or None)
    if col is None:
        raise PickError(409 if not payload.get("collection") else 404,
                        "no active collection" if not payload.get("collection") else "no such collection")
    slot = str(payload.get("slot") or "").strip()
    if slot not in {s["key"] for s in col["slots"]}:
        raise PickError(400, f"slot must be one of {[s['key'] for s in col['slots']]}")
    on = payload.get("on", True)
    on = on if isinstance(on, bool) else str(on).lower() in ("1", "true", "yes", "on")
    folder = _resolve_write_folder(str(payload.get("folder") or "").strip() or None, state.folder)
    tag = lib.pick_tag(col["id"], slot)

    with _WRITE_LOCK:
        if folder["current"]:
            row = state.conn().execute("SELECT tags_json FROM assets WHERE id = ?", (asset_id,)).fetchone()
            if row is None:
                raise PickError(404, "asset not found")
            tags = _parse_tags(row["tags_json"])
            new = _toggled(tags, tag, on)
            if new != tags:
                asset = patch_fn(asset_id, {"tags": new})
                if asset is None:
                    raise PickError(404, "asset not found")
            tags_now = new
        else:
            db = lib.db_path_for(folder["path"])
            if not db.is_file():
                raise PickError(404, "that folder has no Gallery database")
            try:
                con = lib.connect(db)
            except sqlite3.Error as e:
                raise PickError(503, f"database not writable: {e}")
            try:
                row = con.execute("SELECT filename, tags_json FROM assets WHERE id = ?", (asset_id,)).fetchone()
                if row is None:
                    raise PickError(404, "asset not found")
                tags = _parse_tags(row["tags_json"])
                new = _toggled(tags, tag, on)
                if new != tags:
                    con.execute(
                        "UPDATE assets SET tags_json = ?, last_updated_at = strftime('%s','now') WHERE id = ?",
                        (json.dumps(new, ensure_ascii=False), asset_id),
                    )
                    con.commit()
                    obs_mod.record_event(lib.log_path_for(folder["path"]), "asset.patched", source="api",
                                         asset_id=asset_id, filename=row["filename"], changes={"tags": new})
            except sqlite3.Error as e:
                raise PickError(503, f"database not writable: {e}")
            finally:
                con.close()
            tags_now = new
    return {
        "ok": True,
        "changed": new != tags,
        "collection": col["id"],
        "slot": slot,
        "on": on,
        "asset_id": asset_id,
        "folder": folder["path"],
        "folder_name": folder["name"],
        "folder_key": folder["key"],
        "current": folder["current"],
        "picks": slots_in(tags_now, col["id"]),
        "tags": tags_now,
    }


# ---- thumbnails -----------------------------------------------------------

def thumb_file(key: str, name: str, current) -> Optional[Path]:
    """A pick's thumbnail from a pinned (or the current) folder's .thumb_cache.
    Both parts are matched against fixed patterns and the folder comes from config,
    so no request text ever becomes a path. A missing thumb is made for a picked asset only."""
    if not _KEY_RE.match(key or "") or not _THUMB_RE.match(name or ""):
        return None
    f = next((x for x in folders(current) if x["key"] == key), None)
    if f is None:
        return None
    tdir = lib.thumb_dir_for(f["path"])
    target = tdir / name
    if target.is_file():
        return target
    db = lib.db_path_for(f["path"])
    if not db.is_file():
        return None
    try:
        con = _read_only(db)
        try:
            rows = con.execute(
                "SELECT file_path, thumb_path FROM assets WHERE tags_json GLOB ?", (_ANY_PICK_GLOB,)
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    src = next((r["file_path"] for r in rows if _thumb_name(r) == name), None)
    if not src or not Path(src).is_file() or lib.is_dataless(src):
        return None
    tdir.mkdir(parents=True, exist_ok=True)
    made = thumb_mod.ensure_thumb(src, tdir)
    out = tdir / made if made else None
    return out if out is not None and out.is_file() else None


# ---- HTTP hooks (handler = the server's Handler; state = its STATE) --------

def _collections_body() -> dict:
    cols, active = lib.load_collections()
    return {"active": active, "collections": cols}


def handle_get(handler, path: str, params: dict, state) -> bool:
    if path == "/api/collections":
        handler._send_json(200, _collections_body())
        return True
    if path == "/api/picks":
        cid = _param(params, "collection")
        if cid and not lib.COLLECTION_ID_RE.match(cid):
            handler._send_error_json(400, "bad collection id")
            return True
        col = get_collection(cid or None)
        if col is None:
            handler._send_error_json(404 if cid else 409, "no such collection" if cid else "no active collection")
            return True
        body = list_picks(col, state.folder)
        body["active"] = lib.load_collections()[1]
        handler._send_json(200, body)
        return True
    if path.startswith("/pick-thumb/"):
        parts = path[len("/pick-thumb/"):].split("/")
        f = thumb_file(parts[0], parts[1], state.folder) if len(parts) == 2 else None
        if f is None:
            handler._send_error_json(404, "thumbnail not found")
        else:
            handler._send_file(f)
        return True
    return False


def handle_post(handler, path: str, state, patch_fn) -> bool:
    if path == "/api/collections":
        body = handler._read_json_body()

        def mutate(cols: list, active):
            cols = list(cols)
            if body.get("delete"):
                gone = str(body["delete"])
                cols = [c for c in cols if c["id"] != gone]
                if active == gone:
                    active = None
            if isinstance(body.get("collection"), dict):
                raw = body["collection"]
                old = next((c for c in cols if c["id"] == str(raw.get("id") or "").strip()), None)
                new = lib.normalize_collection({**(old or {}), **raw})
                cols = [new if c["id"] == new["id"] else c for c in cols] if old else cols + [new]
            if "active" in body:
                active = body["active"] or None
            return cols, active

        try:
            lib.update_collections(mutate)
        except ValueError as e:
            handler._send_error_json(400, str(e))
            return True
        handler._send_json(200, _collections_body())
        return True
    if path == "/api/picks":
        try:
            handler._send_json(200, set_pick(handler._read_json_body(), state, patch_fn))
        except PickError as e:
            handler._send_error_json(e.status, str(e))
        return True
    return False
