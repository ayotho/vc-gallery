"""Canvas: boards saved with the project, stale-save guard, arrange places every asset and never edits them."""
from __future__ import annotations

import http.client, json, sqlite3, tempfile, threading, unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image
import vc_gallery_canvas as canvas
import vc_gallery_serve as serve


class CanvasTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve() / "proj"
        for rel in ("look/a.png", "look/b.png", "blender/renders/f1.png", "refs/r.png", "odd.png"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (32, 18)).save(self.root / rel)
        self.old = (serve.STATE.folder, serve.STATE.db_path, getattr(serve.STATE, "remember", True))
        serve.STATE.remember = False
        serve.STATE.set_folder(self.root, run_scan=True); serve.STATE.wait_for_scan()
        self.db = serve.STATE.db_path

    def tearDown(self):
        serve.STATE.folder, serve.STATE.db_path, serve.STATE.remember = self.old
        self.tmp.cleanup()

    def rows(self):
        con = sqlite3.connect(self.db)
        try:
            return con.execute("select file_path,status,scene,shot_id from assets order by 1").fetchall()
        finally:
            con.close()

    def test_save_bumps_rev_and_refuses_a_stale_save(self):
        d = canvas.write(self.root, "main", {"title": "T", "nodes": [{"id": "a", "type": "text"}], "edges": [{"from": "a", "to": "gone"}]}, 0)
        self.assertEqual((d["rev"], d["edges"]), (1, []))          # an edge to nothing is dropped
        with self.assertRaises(RuntimeError):
            canvas.write(self.root, "main", {"nodes": []}, 0)
        self.assertEqual(len(canvas.read(self.root, "main")["nodes"]), 1)
        self.assertTrue(canvas.trash(self.root, "main"))
        self.assertEqual(canvas.listing(self.root), [])
        self.assertEqual(len(list((self.root / ".visual_chef" / "canvases" / ".trash").glob("*.json"))), 1)

    def test_arrange_places_everything_once_and_changes_no_asset(self):
        before = self.rows()
        cols = [{"label": "Art direction", "match": "^look/"}, {"label": "References", "match": "^refs/"}]
        plan = canvas.plan(self.root, self.db, cols)
        self.assertEqual(plan["counts"], {"Art direction": 2, "References": 1})
        self.assertEqual(sorted(plan["unplaced"]), ["blender/renders/f1.png", "odd.png"])
        r = canvas.arrange(self.root, self.db, "main", columns=cols)
        self.assertEqual([(c["column"], c["count"]) for c in r["columns"]], [("Art direction", 2), ("References", 1), ("Not placed", 2)])
        again = canvas.arrange(self.root, self.db, "main", columns=cols)
        self.assertEqual(again["added"], 0)                         # running it twice adds nothing
        doc = canvas.read(self.root, "main")
        self.assertEqual(sum(n["type"] == "asset" for n in doc["nodes"]), 5)
        self.assertEqual(self.rows(), before)                       # scene, shot_id, status untouched

    def test_segment_board_tracks_scene_edits_across_folders_and_keeps_edits(self):
        config = self.root / ".vc_meta" / "scan.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({"segment_boards": ["main"]}))
        with sqlite3.connect(self.db) as con:
            con.execute("update assets set scene='02 Kitchen'")
            con.execute("update assets set scene='01 Cast' where filename='odd.png'")
            con.execute("update assets set shot_id='PLATE' where filename in ('a.png','r.png')")
        initial = self.rows()
        canvas.arrange(self.root, self.db, "main")
        doc = canvas.read(self.root, "main")
        sections = lambda d: [n["segment"] for n in d["nodes"] if "segment" in n]
        self.assertEqual(sections(doc), ["01 Cast", "02 Kitchen"])
        self.assertEqual(len([n for n in doc["nodes"] if n["type"] == "asset"]), 4)
        card = next(n for n in doc["nodes"] if n.get("shot") == "PLATE")
        self.assertEqual(len(card["stack"]), 2)
        card["x"] += 13
        note = {"type": "text", "x": 89, "y": -500, "id": "manual", "text": "Keep"}
        doc["nodes"].append(note)
        doc["edges"].append({"from": card["id"], "to": note["id"]})
        saved = canvas.write(self.root, "main", doc)
        self.assertEqual(canvas.arrange(self.root, self.db, "main")["rev"], saved["rev"])
        self.assertEqual(self.rows(), initial)
        with sqlite3.connect(self.db) as con:
            con.execute("update assets set scene='03 Restaurant' where filename='r.png'")
        canvas.arrange(self.root, self.db, "main", scene_order=["03 Restaurant", "02 Kitchen", "03 Restaurant"])
        after = canvas.read(self.root, "main")
        self.assertEqual(sections(after), ["03 Restaurant", "02 Kitchen", "01 Cast"])
        self.assertIn(note, after["nodes"])
        self.assertEqual(len(after["edges"]), 1)
        self.assertTrue(any(n["id"] == card["id"] and n["x"] == n["slot"][0]+13 for n in after["nodes"]))
        self.assertEqual(len([n for n in after["nodes"] if n["type"] == "asset"]), 5)
        self.assertEqual(canvas.arrange(self.root, self.db, "main")["rev"], after["rev"])
        canvas.arrange(self.root, self.db, "other")
        self.assertNotIn("segment_layout", canvas.read(self.root, "other"))
        config.write_text("{}")
        canvas.arrange(self.root, self.db, "main")
        self.assertNotIn("segment_layout", canvas.read(self.root, "main"))

    def test_segment_board_visibility_growth_and_version_toggle(self):
        cfg = self.root / ".vc_meta"
        cfg.mkdir(exist_ok=True)
        (cfg / "scan.json").write_text('{"segment_boards":["main"]}')
        with sqlite3.connect(self.db) as con:
            con.execute("update assets set scene='Set',shot_id='A' where filename in ('a.png','r.png')")
        canvas.arrange(self.root, self.db, "main", expand=True)
        d = canvas.read(self.root, "main")
        assets = lambda d: [n for n in d["nodes"] if n["type"] == "asset"]
        self.assertEqual(len(assets(d)), 5)
        self.assertEqual([n["segment"] for n in d["nodes"] if "segment" in n], ["Set", ""])
        canvas.arrange(self.root, self.db, "main", expand=False)
        self.assertEqual(len(assets(canvas.read(self.root, "main"))), 4)
        (cfg / "folder_visibility.json").write_text('{"hidden":["look"]}')
        r = canvas.arrange(self.root, self.db, "main")
        self.assertEqual(r["hidden_skipped"], 2)
        self.assertEqual(len(assets(canvas.read(self.root, "main"))), 3)
        (cfg / "folder_visibility.json").write_text('{}')
        self.assertEqual(canvas.arrange(self.root, self.db, "main")["added"], 2)
        with sqlite3.connect(self.db) as con:
            con.execute("update assets set scene='New name'")
        canvas.arrange(self.root, self.db, "main")
        self.assertEqual([n["segment"] for n in canvas.read(self.root, "main")["nodes"] if "segment" in n], ["New name"])

    def test_auto_follows_folders_segments_and_shot_versions(self):
        con = sqlite3.connect(self.db)
        con.execute("update assets set scene='Intro' where file_path like '%look/a.png'")
        con.execute("update assets set shot_id='S1' where file_path like '%look/b.png' or file_path like '%refs/r.png'")
        con.commit(); con.close()
        before = self.rows()
        r = canvas.arrange(self.root, self.db, "main")
        doc = canvas.read(self.root, "main")
        keys = sorted(n["key"] for n in doc["nodes"] if n.get("key"))
        self.assertEqual(keys, ["Development / refs", "Pre-production / look", "Pre-production / look · Intro", "Pre-production / look · Loose files", "Pre-production / renders"])   # folder, split by Segment
        stacks = [n for n in doc["nodes"] if n.get("stack")]
        self.assertEqual((len(stacks), len(stacks[0]["stack"])), (2, 1))    # same shot in two folders: one card in each
        self.assertTrue(doc["auto"])
        self.assertEqual(r["added"], 5)
        # a new take lands in the same folder: it joins its section and lower rows move down, nothing else moves
        look = next(n for n in doc["nodes"] if n.get("key") == "Pre-production / look")
        moved = {n["id"]: (n["x"], n["y"]) for n in doc["nodes"] if n["y"] < look["y"]}
        for i in range(6):
            Image.new("RGB", (32, 18), (i, 0, 0)).save(self.root / "look" / f"new{i}.png")
        serve.STATE.set_folder(self.root, run_scan=True); serve.STATE.wait_for_scan()
        r2 = canvas.arrange(self.root, self.db, "main")
        doc2 = canvas.read(self.root, "main")
        self.assertEqual(r2["added"], 6)
        self.assertEqual(sorted(n["key"] for n in doc2["nodes"] if n.get("key")), keys)   # no new section
        look2 = next(n for n in doc2["nodes"] if n.get("key") == "Pre-production / look")
        self.assertEqual((look2["assets"], look2["title"]), (7, "Extras · 7 files"))
        self.assertGreater(look2["h"], look["h"])
        for n in doc2["nodes"]:
            if n["id"] in moved:
                self.assertEqual((n["x"], n["y"]), moved[n["id"]])
        boxes = [(n["x"], n["y"], n["w"], n["h"]) for n in doc2["nodes"] if n.get("key")]      # a stage heading wraps its sections by design
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                self.assertFalse(a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3], (a, b))
        self.assertEqual(canvas.arrange(self.root, self.db, "main")["added"], 0)
        self.assertEqual([x for x in self.rows() if "new" not in x[0]], before)   # assets untouched

    def test_project_shot_patterns_fill_empty_shot_ids_only(self):
        import vc_gallery_scan as scan
        (self.root / ".vc_meta").mkdir(exist_ok=True)
        (self.root / ".vc_meta" / "scan.json").write_text(json.dumps({"shot_patterns": ["^(LF\\d{2})_", "(", "^(.+?)_v\\d+\\."]}))
        pats = scan.shot_patterns(self.root)
        self.assertEqual(len(pats), 2)                                           # the broken one is skipped
        self.assertEqual(scan.extract_shot_id("LF02_mid_v017.png", pats), "LF02")
        self.assertEqual(scan.extract_shot_id("board_v3.png", pats), "BOARD")
        self.assertEqual(scan.extract_shot_id("SH120_LF02_x.png", pats), "SH120")  # house rule still wins
        self.assertIsNone(scan.extract_shot_id("odd.png", pats))
        for n in ("LF07_a_v001.png", "LF07_a_v002.png"):
            Image.new("RGB", (32, 18)).save(self.root / "look" / n)
        con = sqlite3.connect(self.db); con.execute("update assets set shot_id='MINE' where file_path like '%look/a.png'"); con.commit(); con.close()
        serve.STATE.set_folder(self.root, run_scan=True); serve.STATE.wait_for_scan()
        got = {Path(r[0]).name: r[3] for r in self.rows()}
        self.assertEqual((got["LF07_a_v001.png"], got["LF07_a_v002.png"], got["a.png"]), ("LF07", "LF07", "MINE"))

    def test_lanes_split_inputs_from_takes_and_a_pick_stays_in_its_lane(self):
        for rel in ("dev/assets/inputs/photo.png", "dev/assets/takes/AS01_v001_a.png", "dev/assets/takes/AS01_v002_a.png",
                    "dev/assets/takes/HC01_v001_a.png", "dev/assets/review/board.png", "dev/assets/loose.png"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (32, 18), (len(rel), 0, 0)).save(self.root / rel)
        (self.root / ".vc_meta").mkdir(exist_ok=True)
        (self.root / ".vc_meta" / "scan.json").write_text(json.dumps({"shot_patterns": ["^((?:AS|HC)\\d{2})_"]}))
        serve.STATE.set_folder(self.root, run_scan=True); serve.STATE.wait_for_scan()
        canvas.arrange(self.root, self.db, "main")
        doc = canvas.read(self.root, "main")
        row = [n["key"] for n in sorted((n for n in doc["nodes"] if n.get("key", "").startswith("Pre-production / assets")), key=lambda n: n["x"])]
        self.assertEqual(row, ["Pre-production / assets", "Pre-production / assets · Inputs", "Pre-production / assets · Takes", "Pre-production / assets · Review boards", "Pre-production / assets · Loose files"])   # one row, lanes in order, loose files last
        takes = next(n for n in doc["nodes"] if n.get("key") == "Pre-production / assets · Takes")
        self.assertEqual((takes["count"], takes["assets"]), (2, 3))             # AS01's two versions share a card
        Image.new("RGB", (32, 18), (9, 9, 9)).save(self.root / "dev/assets/inputs/AS01_source.png")   # an input named like the shot
        serve.STATE.set_folder(self.root, run_scan=True); serve.STATE.wait_for_scan()
        canvas.arrange(self.root, self.db, "main")
        doc = canvas.read(self.root, "main")
        self.assertEqual(sorted(len(n["stack"]) for n in doc["nodes"] if n.get("shot") == "AS01"), [1, 2])   # stays out of the take's stack
        con = sqlite3.connect(self.db); con.execute("update assets set status='accepted' where file_path like '%AS01_v001_a.png'"); con.commit(); con.close()
        r = canvas.arrange(self.root, self.db, "main")
        self.assertEqual((r["added"], r["moved"]), (0, 0))      # a pick is a verdict, not a place: the card stays put
        doc = canvas.read(self.root, "main")
        self.assertFalse([n for n in doc["nodes"] if n.get("key", "").endswith("· Picks")])
        self.assertTrue(canvas._inside(next(n for n in doc["nodes"] if n.get("shot") == "AS01" and len(n["stack"]) == 2), next(n for n in doc["nodes"] if n.get("key") == "Pre-production / assets · Takes")))

    def test_a_file_is_sorted_into_its_stage_by_what_it_is(self):
        R = canvas.stage_rules(None)
        for rel, kind, want in (
                ("development/generation/intro/takes/S3_full_v003.mp4", "video", "Production"),   # a take, wherever it is filed
                ("development/generation/intro/guides/guide_v043.mp4", "video", "Pre-production"),  # an input beside the takes
                ("development/generation/intro/starts/start.png", "image", "Pre-production"),
                ("development/generation/intro/loose.mp4", "video", "Production"),
                ("development/asset-production/takes/AS01_v001.png", "image", "Pre-production"),   # a still is never footage
                ("development/blender/exports/v045/blocking.mp4", "video", "Pre-production"),
                ("development/blender/final/hero.mp4", "video", "Production"),                    # a final render counts
                ("references/brand/adlib/videos/ad.mp4", "video", "Development"),
                ("development/motion-design/counter/boards/b.png", "image", "Pre-production"),   # motion design is a lane: each file by what it is
                ("development/motion-design/references/swipe/count.mp4", "video", "Development"),
                ("development/motion-design/counter/renders/counter_v001.mp4", "video", "Production"),
                ("development/motion-design/counter/style_A.png", "image", "Pre-production"),
                ("development/motion-design/harness/cinetic/docs/demo.mp4", "video", "Agents"),
                ("development/previews/counter_over_clip_v001.mp4", "video", "Post"),
                ("development/previews/cut_v2.mp4", "video", "Post"),
                ("takes/a.mp4", "video", "Production"), ("refs/r.png", "image", "Development"),
                ("03 Production/x.mp4", "video", "Production"), ("02 Pre-production/blocking/b.mp4", "video", "Pre-production"),
                ("01_Development/swipe/s.mp4", "video", "Development"), ("04 Post/audio/mix.png", "image", "Post"),
                ("05 Agents/runs/qc.png", "image", "Agents"),
                ("01 References/a.png", "image", "Development"), ("02 Media/takes/t.mp4", "video", "Production"),   # the older roots
                ("02 Media/stills/s.png", "image", "Pre-production"), ("04 Blocking/b.mp4", "video", "Pre-production"),
                ("development/notes.png", "image", "Pre-production"), ("weird/thing.mp4", "video", "Production"),   # no folder says: the file type decides
                ("weird/thing.txt", None, "Unsorted")):
            self.assertEqual(canvas.stage_of(rel, kind, R), want, rel)
        self.assertTrue(R["tests"].search("intro/takes/S1_build_probe_v009.mp4") and R["tests"].search("takes/scouts/a.mp4"))
        self.assertFalse(R["tests"].search("intro/takes/S3_full_intro_v003.mp4") or R["tests"].search("takes/latest_v2.mp4"))

    def test_stages_follow_the_pipeline_and_a_project_rule_overrides(self):
        (self.root / ".vc_meta").mkdir(exist_ok=True)
        (self.root / ".vc_meta" / "scan.json").write_text(json.dumps({"stages": {"Production": ["^refs/"]}, "stage_rules": {"Post": ["^look/"]}}))
        canvas.arrange(self.root, self.db, "main")
        doc = canvas.read(self.root, "main")
        heads = [n["stage"] for n in sorted((n for n in doc["nodes"] if n.get("stage")), key=lambda n: n["y"])]
        self.assertEqual(heads, ["Development", "Pre-production", "Post"])       # pipeline order; the retired "stages" key is ignored
        self.assertIn("Post / look", [n.get("key") for n in doc["nodes"]])       # the project's rule wins, no file moved
        (self.root / "blender" / "previs").mkdir()
        Image.new("RGB", (32, 18), (7, 7, 7)).save(self.root / "blender" / "previs" / "n.png")
        serve.STATE.set_folder(self.root, run_scan=True); serve.STATE.wait_for_scan()
        canvas.arrange(self.root, self.db, "main")
        doc = canvas.read(self.root, "main")
        by = {n["key"]: n for n in doc["nodes"] if n.get("key")}
        self.assertLess(by["Pre-production / previs"]["y"], by["Post / look"]["y"])   # a new station joins its stage, above the next one
        secs = [n for n in doc["nodes"] if n.get("key")]
        for a in secs:
            for b in secs:
                self.assertFalse(a is not b and a["x"] < b["x"] + b["w"] and b["x"] < a["x"] + a["w"] and a["y"] < b["y"] + b["h"] and b["y"] < a["y"] + a["h"], (a["key"], b["key"]))
        self.assertEqual(canvas.arrange(self.root, self.db, "main")["added"], 0)

    def test_hidden_folders_are_left_out(self):
        (self.root / ".vc_meta").mkdir(exist_ok=True)
        (self.root / ".vc_meta" / "folder_visibility.json").write_text(json.dumps({"hidden": ["blender/renders"]}))
        r = canvas.arrange(self.root, self.db, "main", by="folder")
        self.assertEqual((r["added"], r["hidden_skipped"]), (4, 1))

    def test_render_frame_folders_hide_themselves_until_the_director_shows_one(self):
        for rel in ("blender/exports/v047/frames/f_0001.png", "blender/exports/v047/v047.png", "blender/frames_v004/f.png"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (32, 18)).save(self.root / rel)
        serve.STATE.set_folder(self.root, run_scan=True); serve.STATE.wait_for_scan()
        r = canvas.arrange(self.root, self.db, "main")
        self.assertEqual(r["hidden_skipped"], 0)                                  # nobody listed these folders, and the scan
        self.assertFalse([p for p, *_ in self.rows() if "/frames" in p])          # skipped them instead of probing (2 Dec 2026)
        (self.root / ".vc_meta").mkdir(exist_ok=True)
        (self.root / ".vc_meta" / "folder_visibility.json").write_text(json.dumps({"hidden": ["refs"]}))
        canvas.arrange(self.root, self.db, "main")                                 # hiding a folder takes its cards off the board
        self.assertFalse([n for n in canvas.read(self.root, "main")["nodes"] if "Refs" in (n.get("key") or "")])
        (self.root / ".vc_meta" / "folder_visibility.json").unlink()
        canvas.arrange(self.root, self.db, "main")
        info = serve._folder_visibility()
        self.assertEqual(info["hidden"], ["blender/exports/v047/frames", "blender/frames_v004"])
        self.assertEqual(serve._list_assets({})["total"], 6)                      # the Grid leaves them out too
        serve._set_folder_visibility({"folder": "blender/frames_v004", "hidden": False})
        serve.STATE.wait_for_scan()                                                # showing it indexes it
        self.assertEqual(serve._folder_visibility()["hidden"], ["blender/exports/v047/frames"])
        self.assertEqual(canvas.arrange(self.root, self.db, "main")["added"], 1)   # shown by hand: it joins the board
        (self.root / ".vc_meta" / "scan.json").write_text(json.dumps({"hide": []}))
        self.assertEqual(serve._folder_visibility()["hidden"], [])                # a project can switch the rule off

    def test_compact_board_wraps_a_lane_after_growth(self):
        lane = {"type": "section", "key": "Production / Cut", "cols": 1, "x": 0, "y": 0}
        cards = [dict(type="asset", box=lane["key"], x=20, y=20+i*166) for i in range(674)]
        doc = {"nodes": [lane, *cards]}
        canvas._pack(doc, ["Production"], str, compact=True)
        self.assertEqual(lane["cols"], 26)
        self.assertEqual(len({(c["x"],c["y"]) for c in cards}), 674)
        self.assertEqual(len({c["y"] for c in cards}), 26)
        self.assertTrue(all(c["x"]+canvas.CARD_W <= lane["w"] and
                            c["y"]+canvas.CARD_H <= lane["h"] for c in cards))

    def test_http(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            def call(m, u, body=None):
                c.request(m, u, body=json.dumps(body) if body is not None else None, headers={"Content-Type": "application/json"})
                r = c.getresponse(); raw = r.read()
                return r.status, raw
            self.assertIn(b"Canvas", call("GET", "/canvas")[1])
            status, data = call("GET", "/api/canvas/assets/index")
            self.assertEqual(status, 200)
            items = json.loads(data)["items"]
            self.assertEqual(len(items), 5)
            self.assertTrue(all(a["thumb_url"].startswith("/thumb/") for a in items))
            self.assertIn(b'data-view="canvas"', call("GET", "/")[1])
            s, raw = call("POST", "/api/canvas/board-1", {"title": "One", "nodes": [{"id": "n1", "type": "text", "x": 0, "y": 0, "w": 9, "h": 9}], "edges": [], "rev": 0})
            self.assertEqual((s, json.loads(raw)["rev"]), (200, 1))
            self.assertEqual(call("POST", "/api/canvas/board-1", {"nodes": [], "rev": 0})[0], 409)
            self.assertEqual(call("POST", "/api/canvas/..%2Fx", {"nodes": []})[0], 404)
            self.assertEqual(json.loads(call("POST", "/api/canvas/board-1/arrange", {"by": "folder"})[1])["added"], 5)
            self.assertEqual(json.loads(call("GET", "/api/canvas")[1])["canvases"][0]["nodes"], 10)
            self.assertEqual(call("DELETE", "/api/canvas/board-1")[0], 200)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
