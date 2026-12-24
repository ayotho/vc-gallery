"""Picks: shots chosen for a named collection's slots, across pinned episodes.

A pick is the tag pick:<collection>:<slot> in the asset's existing tags_json; the
collection (name + slots) lives in server.json. These tests run against a temp
server.json and two temp episode folders, never the real config.
"""
from __future__ import annotations

import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import vc_gallery_lib as lib
import vc_gallery_picks as picks
import vc_gallery_serve as serve


def _images(root: Path, names) -> None:
    for n in names:
        (root / n).parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 18), (40, 90, 160)).save(root / n)


class PicksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.a, self.b = base / "EP_A", base / "EP_B"
        self.nodb, self.outside = base / "EP_NODB", base / "OUTSIDE"
        _images(self.a, ["a1.png", "a2.png"])
        _images(self.b, ["b1.png"])
        _images(self.outside, ["o1.png"])
        self.nodb.mkdir()
        cfg_dir = base / "cfg"
        cfg_dir.mkdir()
        self.cfg = cfg_dir / "server.json"
        self.patches = [patch.object(lib, "SERVER_CONFIG_DIR", cfg_dir), patch.object(lib, "SERVER_CONFIG_PATH", self.cfg)]
        for p in self.patches:
            p.start()
        self.cfg.write_text(json.dumps({
            "current_folder": str(self.a),
            "recent_folders": [str(self.a)],
            "pinned_folders": [
                {"name": "Ep A", "path": str(self.a)},
                {"name": "Ep B", "path": str(self.b)},
                {"name": "Ep no DB", "path": str(self.nodb)},
            ],
        }))
        self.old = (serve.STATE.folder, serve.STATE.db_path, serve.STATE.log_path, serve.STATE.thumb_dir,
                    getattr(serve.STATE, "remember", True))
        serve.STATE.remember = False
        for folder in (self.outside, self.b, self.a):           # A ends current
            serve.STATE.set_folder(folder, run_scan=True)
            serve.STATE.wait_for_scan()
        self.srv = serve.GalleryHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        serve.STATE.stop_scan()
        (serve.STATE.folder, serve.STATE.db_path, serve.STATE.log_path, serve.STATE.thumb_dir,
         serve.STATE.remember) = self.old
        serve.STATE._conn = None
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    # ---- helpers ----------------------------------------------------------

    def call(self, method, path, body=None, raw=False):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=20)
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers={"Content-Type": "application/json"})
        r = c.getresponse()
        data = r.read()
        c.close()
        if raw:
            return r.status, r.getheader("Content-Type"), data
        return r.status, json.loads(data) if data else None

    def ids(self, folder: Path) -> dict:
        con = sqlite3.connect(lib.db_path_for(folder))
        try:
            return {fn: i for i, fn in con.execute("SELECT id, filename FROM assets")}
        finally:
            con.close()

    def row(self, folder: Path, asset_id: int):
        con = sqlite3.connect(lib.db_path_for(folder))
        con.row_factory = sqlite3.Row
        try:
            return con.execute("SELECT tags_json, last_updated_at FROM assets WHERE id = ?", (asset_id,)).fetchone()
        finally:
            con.close()

    def make_collection(self, active=True):
        st, body = self.call("POST", "/api/collections", {
            "collection": {"id": "case-study", "name": "Case study",
                           "slots": [{"key": "A", "label": "Opening"}, {"key": "B", "label": "Turn"}, "C"]},
            **({"active": "case-study"} if active else {}),
        })
        self.assertEqual(st, 200, body)
        return body

    # ---- config -----------------------------------------------------------

    def test_config_round_trip_and_validation(self):
        body = self.make_collection()
        self.assertEqual(body["active"], "case-study")
        self.assertEqual(body["collections"][0]["slots"],
                         [{"key": "A", "label": "Opening"}, {"key": "B", "label": "Turn"}, {"key": "C", "label": "C"}])
        st, got = self.call("GET", "/api/collections")
        self.assertEqual((st, got), (200, body))
        saved = json.loads(self.cfg.read_text())
        self.assertEqual(len(saved["pinned_folders"]), 3)              # other keys kept
        self.assertEqual(saved["current_folder"], str(self.a))
        self.assertEqual(saved["active_collection"], "case-study")
        # rename only: slots kept
        st, got = self.call("POST", "/api/collections", {"collection": {"id": "case-study", "name": "Reel"}})
        self.assertEqual(got["collections"][0]["name"], "Reel")
        self.assertEqual(len(got["collections"][0]["slots"]), 3)
        for bad in ({"collection": {"id": "Bad ID", "slots": ["A"]}},
                    {"collection": {"id": "ok", "slots": ["A-1"]}},
                    {"collection": {"id": "ok", "slots": ["A", "A"]}},
                    {"collection": {"id": "ok", "slots": []}},
                    {"active": "nope"}):
            st, err = self.call("POST", "/api/collections", bad)
            self.assertEqual(st, 400, bad)
        self.assertEqual(self.call("GET", "/api/collections")[1]["collections"][0]["name"], "Reel")
        st, got = self.call("POST", "/api/collections", {"delete": "case-study"})
        self.assertEqual((got["active"], got["collections"]), (None, []))
        self.assertEqual(len(json.loads(self.cfg.read_text())["pinned_folders"]), 3)

    def test_nothing_new_without_an_active_collection(self):
        self.make_collection(active=False)
        st, err = self.call("GET", "/api/picks")
        self.assertEqual(st, 409)
        st, page = self.call("GET", "/api/assets?limit=10")
        self.assertTrue(all(i["picks"] == [] for i in page["items"]))
        self.assertEqual(self.call("GET", "/api/assets?pick=1")[1]["total"], 0)
        st, err = self.call("POST", "/api/picks", {"asset_id": self.ids(self.a)["a1.png"], "slot": "A", "on": True})
        self.assertEqual(st, 409)

    # ---- writes -----------------------------------------------------------

    def test_pick_add_remove_on_current_folder(self):
        self.make_collection()
        aid = self.ids(self.a)["a1.png"]
        before = self.row(self.a, aid)["last_updated_at"]
        st, r = self.call("POST", "/api/picks", {"asset_id": aid, "slot": "A", "on": True})
        self.assertEqual((st, r["changed"], r["picks"], r["current"]), (200, True, ["A"], True))
        self.assertEqual(json.loads(self.row(self.a, aid)["tags_json"]), ["pick:case-study:A"])
        self.assertGreaterEqual(self.row(self.a, aid)["last_updated_at"], before)
        st, r = self.call("POST", "/api/picks", {"asset_id": aid, "slot": "A", "on": True})
        self.assertEqual((st, r["changed"]), (200, False))            # idempotent
        st, r = self.call("POST", "/api/picks", {"asset_id": aid, "slot": "B", "on": True})
        self.assertEqual(r["picks"], ["A", "B"])                      # several slots on one asset
        st, a = self.call("GET", f"/api/assets/{aid}")
        self.assertEqual(a["picks"], ["A", "B"])
        self.assertEqual(self.call("GET", "/api/assets?pick=1")[1]["total"], 1)
        self.assertEqual(self.call("GET", "/api/assets?pick=B")[1]["total"], 1)
        self.assertEqual(self.call("GET", "/api/assets?pick=C")[1]["total"], 0)
        self.assertEqual(self.call("GET", "/api/assets?pick=Z")[1]["total"], 0)  # not a slot: nothing, not everything
        st, r = self.call("POST", "/api/picks", {"asset_id": aid, "slot": "A", "on": False})
        self.assertEqual(r["picks"], ["B"])
        self.assertEqual(self.call("POST", "/api/picks", {"asset_id": aid, "slot": "Q", "on": True})[0], 400)
        self.assertEqual(self.call("POST", "/api/picks", {"asset_id": 999999, "slot": "A", "on": True})[0], 404)
        # The edit is logged like any other asset edit.
        log = lib.log_path_for(self.a).read_text()
        self.assertIn('"asset.patched"', log)

    def test_unrelated_tags_are_preserved(self):
        self.make_collection()
        aid = self.ids(self.a)["a2.png"]
        st, _ = self.call("PATCH", f"/api/assets/{aid}", {"tags": ["keep-me", "pick:other:A", "pick:case-study:Zold"]})
        self.assertEqual(st, 200)
        self.call("POST", "/api/picks", {"asset_id": aid, "slot": "C", "on": True})
        self.call("POST", "/api/picks", {"asset_id": aid, "slot": "C", "on": False})
        self.call("POST", "/api/picks", {"asset_id": aid, "slot": "B", "on": True})
        self.assertEqual(json.loads(self.row(self.a, aid)["tags_json"]),
                         ["keep-me", "pick:other:A", "pick:case-study:Zold", "pick:case-study:B"])
        # A tag list that is not a list is refused, not overwritten.
        con = lib.connect(lib.db_path_for(self.a))
        con.execute("UPDATE assets SET tags_json = ? WHERE id = ?", ('{"x": 1}', aid))
        con.close()
        st, err = self.call("POST", "/api/picks", {"asset_id": aid, "slot": "A", "on": True})
        self.assertEqual(st, 409)
        self.assertEqual(self.row(self.a, aid)["tags_json"], '{"x": 1}')

    # ---- across folders ---------------------------------------------------

    def test_picks_listed_across_two_folders_with_thumbs(self):
        self.make_collection()
        a1 = self.ids(self.a)["a1.png"]
        b1 = self.ids(self.b)["b1.png"]
        self.assertEqual(self.call("POST", "/api/picks", {"asset_id": a1, "slot": "A", "on": True})[0], 200)
        st, r = self.call("POST", "/api/picks", {"asset_id": b1, "slot": "B", "on": True, "folder": str(self.b)})
        self.assertEqual((st, r["current"], r["folder_name"]), (200, False, "Ep B"))
        self.assertEqual(json.loads(self.row(self.b, b1)["tags_json"]), ["pick:case-study:B"])
        self.assertIn('"asset.patched"', lib.log_path_for(self.b).read_text())
        # by folder key as well
        st, r = self.call("POST", "/api/picks", {"asset_id": b1, "slot": "A", "on": True, "folder": picks.folder_key(self.b)})
        self.assertEqual((st, r["picks"]), (200, ["B", "A"]))

        st, body = self.call("GET", "/api/picks?collection=case-study")
        self.assertEqual(st, 200)
        self.assertEqual(body["total"], 3)
        self.assertEqual([s["key"] for s in body["slots"]], ["A", "B", "C"])
        self.assertEqual(body["slots"][0]["label"], "Opening")
        self.assertEqual(body["slots"][2]["picks"], [])                # empty slots are listed
        slot_a = {(p["folder_name"], p["filename"]) for p in body["slots"][0]["picks"]}
        self.assertEqual(slot_a, {("Ep A", "a1.png"), ("Ep B", "b1.png")})
        pick_b = body["slots"][1]["picks"][0]
        for k in ("folder", "folder_name", "asset_id", "filename", "file_path", "media_type",
                  "status", "shot_id", "scene", "notes", "slot", "thumb_url"):
            self.assertIn(k, pick_b)
        self.assertEqual((pick_b["folder"], pick_b["asset_id"], pick_b["media_type"]), (str(self.b), b1, "image"))
        self.assertEqual([s["reason"] for s in body["skipped"]], ["no Gallery database in this folder"])
        # B's thumb works although B is not the current folder; make it from scratch.
        for f in lib.thumb_dir_for(self.b).glob("*.jpg"):
            f.unlink()
        st, ctype, data = self.call("GET", pick_b["thumb_url"], raw=True)
        self.assertEqual((st, ctype), (200, "image/jpeg"))
        self.assertTrue(data.startswith(b"\xff\xd8"))
        st, ctype, data = self.call("GET", body["slots"][0]["picks"][0]["thumb_url"], raw=True)
        self.assertEqual(st, 200)

    def test_missing_or_broken_db_is_skipped_not_fatal(self):
        self.make_collection()
        broken = Path(self.tmp.name).resolve() / "EP_BROKEN"
        lib.state_dir_for(broken).mkdir(parents=True)
        lib.db_path_for(broken).write_bytes(b"this is not a database" * 100)
        cfg = json.loads(self.cfg.read_text())
        cfg["pinned_folders"].append({"name": "Broken", "path": str(broken)})
        self.cfg.write_text(json.dumps(cfg))
        self.call("POST", "/api/picks", {"asset_id": self.ids(self.a)["a1.png"], "slot": "A", "on": True})
        st, body = self.call("GET", "/api/picks")
        self.assertEqual((st, body["total"]), (200, 1))
        reasons = {s["name"]: s["reason"] for s in body["skipped"]}
        self.assertEqual(set(reasons), {"Ep no DB", "Broken"})
        self.assertIn("not readable", reasons["Broken"])

    def test_writes_and_thumbs_refuse_folders_that_are_not_pinned(self):
        self.make_collection()
        o1 = self.ids(self.outside)["o1.png"]
        st, err = self.call("POST", "/api/picks", {"asset_id": o1, "slot": "A", "on": True, "folder": str(self.outside)})
        self.assertEqual(st, 403)
        self.assertNotIn("pick:", self.row(self.outside, o1)["tags_json"] or "")
        # A real cached thumb in a folder that is not pinned is still refused.
        tdir = lib.thumb_dir_for(self.outside)
        tdir.mkdir(parents=True, exist_ok=True)
        name = f"{lib.thumb_key(str(self.outside / 'o1.png'))}.jpg"
        (tdir / name).write_bytes(b"\xff\xd8fake")
        self.assertEqual(self.call("GET", f"/pick-thumb/{picks.folder_key(self.outside)}/{name}")[0], 404)
        key_a = picks.folder_key(self.a)
        for tricky in (f"/pick-thumb/{key_a}/../../cfg/server.json",
                       f"/pick-thumb/{key_a}/..%2F..%2Fcfg%2Fserver.json",
                       f"/pick-thumb/{key_a}/%2E%2E",
                       f"/pick-thumb/..%2F{key_a}/{name}",
                       f"/pick-thumb/{key_a}/{name[:-4]}.png",
                       f"/pick-thumb/{key_a}"):
            self.assertEqual(self.call("GET", tricky)[0], 404, tricky)


if __name__ == "__main__":
    unittest.main()
