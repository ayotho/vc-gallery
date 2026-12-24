"""Shared stage and craft for automatic Gallery boards. No media or live database needed."""
import json
import sqlite3
from types import SimpleNamespace
from threading import Lock
from urllib.parse import quote

import vc_gallery_canvas as canvas


def project(tmp_path):
    db = tmp_path / "test.db"
    with sqlite3.connect(db) as con:
        con.execute("create table assets (id integer primary key, file_path, filename, media_type, status, scene, shot_id)")
        for path, media, scene, shot in (
            ("02 Pre-production/blocking/SH01_v01.mp4", "video", "End", "SH01"),
            ("02 Pre-production/previs/SH01_v02.mp4", "video", "End", "SH01"),
            ("03 Production/SH01_v03.mp4", "video", "End", "SH01"),
            ("02 Pre-production/cast/SH01.png", "image", "End", "SH01"),
            ("Intro/01 References/a.jpg", "image", "Intro", None),
            ("Intro/04 Post/b.wav", "audio", "Intro", None),
            ("03 Production/clip.mov", "video", None, None),
        ):
            con.execute("insert into assets values(NULL,?,?,?,'review',?,?)",
                        (str(tmp_path / path), path.split("/")[-1], media, scene, shot))
    return db


def arrange(root, db, **params):
    replies = []
    handler = SimpleNamespace(headers={}, _read_json_body=lambda: params,
                              _send_json=lambda status, obj: replies.append(status))
    assert canvas.handle_post(handler, "/api/canvas/main/arrange", SimpleNamespace(folder=root, db_path=db, _lock=Lock()))
    assert replies == [200]
    return canvas.read(root, "main")


def test_classify(tmp_path):
    rules = canvas.stage_rules(tmp_path)
    for name, kind, expected in (
        ("02 Pre-production/props/cup.png", "image", ("Pre-production", "Props")),
        ("Intro/04 Blocking/shot.mov", "video", ("Pre-production", "Blocking")),
        ("Intro/blender/exports/blocking.mp4", "video", ("Pre-production", "Blocking")),
        ("Intro/02 Pre-production/env/set.png", "image", ("Pre-production", "Environments")),
        ("03 Production/takes/shot.mov", "video", ("Production", "Takes")),
        ("04 Post/audio/test.wav", "audio", ("Post", "Audio")),
        ("01 Development/moodboards/r.jpg", "image", ("Development", "References")),
    ):
        assert canvas.classify_asset(tmp_path, tmp_path/name, kind, rules) == expected
        assert canvas.classify_asset(tmp_path, name, kind, rules) == expected


def test_new_board_stages_and_versions(tmp_path):
    db = project(tmp_path)
    board = arrange(tmp_path, db, scene_order=["Intro", "End"])
    assert board["segment_layout"]["mode"] == "unified"
    boxes = [n for n in board["nodes"] if "segment" in n]
    assert [n["segment"] for n in boxes] == ["Intro", "End", ""]
    assert [(b["stage"], b["craft"]) for b in boxes[1]["bands"]] == [
        ("Pre-production", "Blocking"), ("Pre-production", "Cast"), ("Production", "Takes")]
    assert sum(n["assets"] for n in boxes) == 7
    cards = [n for n in board["nodes"] if n["type"] == "asset"]
    assert len(cards) == 6
    assert sorted(i for n in cards for i in n.get("stack", [n["asset_id"]])) == list(range(1, 8))
    assert next(c for c in cards if c["craft"] == "Blocking")["stack"] == [1, 2]
    for i, card in enumerate(cards):
        assert sum(canvas._inside(card, b) for b in boxes) == 1
        for other in cards[i+1:]:
            assert abs(other["x"]-card["x"]) >= card["w"] or abs(other["y"]-card["y"]) >= card["h"]
    assert arrange(tmp_path, db, by="auto")["rev"] == board["rev"]
    board = arrange(tmp_path, db, expand=True)
    assert len([n for n in board["nodes"] if n["type"] == "asset"]) == 7
    with sqlite3.connect(db) as con:
        con.execute("update assets set scene='Intro' where id=2")
    after = arrange(tmp_path, db, by="auto", expand=False)
    assert [n["assets"] for n in after["nodes"] if "segment" in n] == [3, 3, 1]


def test_existing_layout_and_explicit_configuration_win(tmp_path):
    db = project(tmp_path)
    legacy = canvas.arrange(tmp_path, db, "main")
    assert arrange(tmp_path, db)["rev"] == legacy["rev"]
    assert "segment_layout" not in canvas.read(tmp_path, "main")
    (tmp_path / ".vc_meta").mkdir(exist_ok=True)
    (tmp_path / ".vc_meta/scan.json").write_text(json.dumps({"segment_boards": ["main"]}))
    assert "mode" not in arrange(tmp_path, db)["segment_layout"]
    canvas.trash(tmp_path, "main")
    (tmp_path / ".vc_meta/scan.json").write_text(json.dumps({"compact_boards": ["main"]}))
    assert arrange(tmp_path, db)["compact"]


def test_canvas_matches_any_member_and_preserves_source_board(tmp_path):
    """Exercise actual HTML, using only a disposable, intercepted localhost fixture."""
    import shutil
    from pathlib import Path
    from urllib.parse import urlparse

    import pytest
    playwright = pytest.importorskip("playwright.sync_api")
    db = project(tmp_path)
    board = arrange(tmp_path, db)
    assets = canvas._assets(db, tmp_path)
    for asset in assets:
        asset.update(thumb_url="/image.svg", media_url="/file")
    replies = {
        "/api/canvas": {"folder": str(tmp_path), "canvases": []},
        "/api/canvas/main": board,
        "/api/canvas/main/arrange": {"added": 0, "moved": 0},
        "/api/folder-visibility": {"hidden": []},
        "/api/canvas/assets/index": {"items": assets},
    }

    def route(request):
        path = urlparse(request.request.url).path
        if path == "/canvas":
            return request.fulfill(content_type="text/html", body=canvas.PAGE.read_text())
        if path == "/image.svg":
            return request.fulfill(content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg"/>')
        return request.fulfill(json=replies.get(path, {}))

    with playwright.sync_playwright() as pw:
        chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        binary = next((str(p) for p in (pw.chromium.executable_path, chrome, shutil.which("chromium"))
                       if p and Path(p).exists()), None)
        if not binary:
            pytest.skip("Chromium not installed")
        browser = pw.chromium.launch(executable_path=binary)
        page = browser.new_page(viewport={"width": 420, "height": 600})
        page.set_default_timeout(3500)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", route)
        page.goto("http://127.0.0.1/canvas?embed=1&board=main")
        page.wait_for_selector(".band-title")
        assert page.locator(".node.asset").count() == 6
        for control in ("#fit", "#lay", "#exp", "#moreTools"):
            box = page.locator(control).bounding_box()
            assert 0 <= box["x"] < box["x"] + box["width"] <= 420
        page.click("#moreTools")
        assert page.is_visible("#addtext")
        page.keyboard.press("Escape")
        assert not page.is_visible("#addtext")
        assert page.evaluate("""() => {
            A[1].filename='SH01_v016a.mp4';A[2].filename='SH01_v016c.mp4';
            return versions(B.nodes.find(n=>n.asset_id===1)).map(v=>v.v)
        }""") == ["016c", "016a"]
        page.click("#lay")
        page.locator(".band-link").filter(has_text="Blocking").click()
        assert not page.is_visible("#layers")
        page.click("#fit")
        page.evaluate("ids => postMessage({type:'vc-gallery-filters',filters:{},ids},location.origin)", [1])
        page.wait_for_selector('[data-asset="1"]')
        assert page.locator(".node.asset").count() == 1
        assert page.locator(".band-title").count() == 1
        assert "1 file" in page.locator(".segment-caption").inner_text()
        page.evaluate("postMessage({type:'vc-gallery-filters',ids:[]},location.origin)")
        page.wait_for_selector("#empty")
        assert page.locator(".node.asset").count() == 0
        page.set_viewport_size({"width": 1400, "height": 820})
        page.evaluate("postMessage({type:'vc-gallery-filters',ids:null},location.origin)")
        page.wait_for_selector('[data-asset="6"]')
        assert page.locator(".node.asset").count() == 6
        page.click('[data-asset="6"]')
        assert page.is_visible("#peek audio")
        page.keyboard.press("Escape")
        assert page.locator("#peek audio").count() == 0
        assert page.evaluate("B.nodes") == board["nodes"]
        assert page.evaluate("""() => {
            const n=B.nodes.find(n=>n.asset_id===1);
            A[1].file_modified_at=40;A[2].file_modified_at=20;
            const newer=cover(n).id;A[1].status='rejected';
            return [newer,cover(n).id]
        }""") == [1, 2]
        assert page.evaluate("""async () => {
            const realFetch=window.fetch;
            const saved=[];
            window.fetch=async (url,options)=>{
                saved.push([decodeURIComponent(new Headers(options.headers).get('X-Gallery-Folder')), JSON.parse(options.body).rev]);
                if(saved.length===1){await new Promise(resolve=>setTimeout(resolve,10));touch()}
                return new Response(JSON.stringify({rev:saved.length+1,view:{}}))
            };
            touch();save();
            const ok=await flushGalleryCanvas();
            window.fetch=async()=>new Response('{"error":"wrong project"}',{status:409});
            touch();const wrong=await flushGalleryCanvas();
            window.fetch=realFetch;
            return [ok,saved,wrong]
        }""") == [True, [[str(tmp_path), 1], [str(tmp_path), 2]], False]
        assert not errors
        browser.close()


def test_canvas_mutations_reject_previous_project(tmp_path):
    db = project(tmp_path)
    initial = arrange(tmp_path, db)
    state = SimpleNamespace(folder=tmp_path, db_path=db, _lock=Lock())
    replies = []
    handler = SimpleNamespace(headers={"X-Gallery-Folder": quote(str(tmp_path/"Wrong · folder"))},
                              _read_json_body=lambda: {"rev": initial["rev"], "nodes": []},
                              _send_error_json=lambda status, error: replies.append(status),
                              _send_json=lambda status, data: replies.append(status))
    for path in ("main", "main/arrange", "new"):
        canvas.handle_post(handler, "/api/canvas/"+path, state)
    canvas.handle_delete(handler, "/api/canvas/main", state)
    canvas.handle_get(handler, "/api/canvas/main", state)
    canvas.handle_get(handler, "/api/canvas/assets/index", state)
    assert replies == [409]*6
    assert canvas.read(tmp_path,"main") == initial
    handler.headers["X-Gallery-Folder"] = quote(str(tmp_path))
    canvas.handle_post(handler, "/api/canvas/main/arrange", state)
    assert replies[-1] == 200


def test_version_links_return_to_specific_file_after_collapse(tmp_path):
    db = project(tmp_path)
    doc = arrange(tmp_path, db, expand=True)
    cards = {n["asset_id"]: n["id"] for n in doc["nodes"] if n["type"]=="asset"}
    doc["edges"] = [{"from": cards[2], "to": cards[3]}, {"from": cards[1], "to": cards[2]}]
    canvas.write(tmp_path, "main", doc)
    arrange(tmp_path, db, expand=False)
    restored = arrange(tmp_path, db, expand=True)
    asset = {n["id"]: n["asset_id"] for n in restored["nodes"] if n["type"]=="asset"}
    assert [(asset[e["from"]],asset[e["to"]]) for e in restored["edges"]] == [(2,3),(1,2)]
