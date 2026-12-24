"""Canvas and Grid must open the same editable drawer, even past the Grid's first page."""
import base64
from pathlib import Path
import threading

import pytest

import vc_gallery_lib as lib
import vc_gallery_serve as gallery

pw = pytest.importorskip("playwright.sync_api")
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    # No watcher, no persisted project switch and no writes to real Gallery state.
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".config" / "visual_chef"
    monkeypatch.setattr(lib, "SERVER_CONFIG_DIR", config)
    monkeypatch.setattr(lib, "SERVER_CONFIG_PATH", config / "server.json")
    root = tmp_path / "project"
    root.mkdir()
    state = gallery.State()
    monkeypatch.setattr(gallery, "STATE", state)
    state.remember = False
    state.set_folder(root, run_scan=False)
    db = state.conn()
    (state.thumb_dir / "abc123.jpg").write_bytes(PNG)
    for i in range(1, 73):
        # SH002 has two versions, both outside the 60 newest results.
        shot = "SH002" if i == 3 else f"SH{i:03}"
        path = root / f"{shot}_v{2 if i == 3 else 1:03}.png"
        path.write_bytes(PNG)
        db.execute(
            """INSERT INTO assets(id, file_path, filename, media_type, scene, shot_id,
                                  status, thumb_path, width, height, first_seen_at, file_modified_at)
               VALUES(?, ?, ?, 'image', 'Intro', ?, 'review', 'abc123.jpg', 1, 1, ?, ?)""",
            (i, str(path), path.name, shot, i, i),
        )
    db.commit()
    with gallery.GalleryHTTPServer(("127.0.0.1", 0), gallery.Handler) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", db
        finally:
            http.shutdown()
            thread.join()
            state.close_thread_connection()


def test_canvas_drawer_off_page_stack_and_grid(project):
    origin, db = project
    with pw.sync_playwright() as driver:
        options = {} if Path(driver.chromium.executable_path).exists() else {"channel": "chrome"}
        browser = driver.chromium.launch(headless=True, **options)
        page = browser.new_page(viewport={"width": 1500, "height": 950})
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", lambda route: route.continue_()
                   if route.request.url.startswith(origin + "/") else route.abort())
        page.goto(origin + "/?board=main#canvas")
        canvas = page.frame_locator("#canvas-frame")
        stack = canvas.locator('.node.asset[data-asset="3"]')
        stack.wait_for()
        page.locator('#grid-root .card[data-id="72"]').wait_for(state="attached")
        assert page.locator('#grid-root .card[data-id="3"]').count() == 0
        canvas_url = page.locator("#canvas-frame").get_attribute("src")
        url = page.url
        stack.click()
        page.locator("#drawer:not(.hidden) #notes").wait_for()
        page.locator('#drawer-pos [data-copy-id="3"]').wait_for()
        page.wait_for_function("document.querySelector('#preview img')?.naturalWidth > 0")
        page.locator('#drawer-version-strip .vs-card[data-id="2"]').click()
        page.locator('#drawer-pos [data-copy-id="2"]').wait_for()
        page.locator('#drawer-version-strip .vs-card[data-id="3"]').click()
        page.locator('#drawer-pos [data-copy-id="3"]').wait_for()

        def edited(response):
            return response.url == origin + "/api/assets/3" and response.request.method == "PATCH"

        page.locator("#notes").fill("Keep the earlier framing")
        with page.expect_response(edited) as note:
            page.locator("#notes").blur()
        assert note.value.ok
        pw.expect(page.locator("#notes")).to_have_value("Keep the earlier framing")
        page.locator("#chk-auto-advance").uncheck()
        with page.expect_response(edited) as status:
            page.locator('#drawer .act-btn[data-status="accepted"]').click()
        assert status.value.ok
        assert tuple(db.execute("SELECT notes, status FROM assets WHERE id=3").fetchone()) == (
            "Keep the earlier framing", "accepted")
        assert db.execute("SELECT count(*) FROM assets WHERE status='review'").fetchone()[0] == 71
        page.locator("#drawer-next").click()
        page.locator('#drawer-pos [data-copy-id="4"]').wait_for()
        pw.expect(page.locator("#notes")).to_have_value("")
        page.locator("#drawer-close").click()
        page.locator("#drawer.hidden").wait_for(state="attached")
        stack.wait_for()
        assert page.url == url and page.locator("#canvas-frame").get_attribute("src") == canvas_url
        page.locator('.view-toggle button[data-view="grid"]').click()
        grid_card = page.locator("#grid-root .card").first
        grid_card.click()
        page.locator(f'#drawer:not(.hidden) [data-copy-id="{grid_card.get_attribute("data-id")}"]').wait_for()
        assert not errors
        browser.close()


def test_existing_project_can_open_separate_segment_board(project):
    from urllib.request import urlopen, Request
    import json

    origin, db = project
    def send(path, body):
        req = Request(origin + path, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
        with urlopen(req, timeout=5) as response:
            return json.load(response)

    original = send('/api/canvas/main', {'title':'Sketches', 'rev':0, 'nodes':[
        {'id':'kept','type':'text','text':'Do not move','x':460,'y':35,'w':220,'h':100}]})
    with pw.sync_playwright() as driver:
        options = {} if Path(driver.chromium.executable_path).exists() else {"channel":"chrome"}
        browser = driver.chromium.launch(headless=True, **options)
        page = browser.new_page(viewport={'width': 539, 'height': 800})
        page.set_default_timeout(4000)
        page.goto(origin+'/?board=main#canvas')
        frame = page.frame_locator('#canvas-frame')
        frame.locator('.node.text').wait_for()
        frame.locator('#boards').select_option(value='+segments')
        frame.locator('.band-title').first.wait_for()
        assert frame.locator('body.free').count() == 1
        frame.locator('#moreTools').click()
        frame.locator('#frameStyle').click()
        assert frame.locator('body.free').count() == 0
        frame.locator('#boards').select_option(value='main')
        frame.locator('.node.text').wait_for()
        assert json.load(urlopen(origin+'/api/canvas/main')) == original
        browser.close()


def test_review_filter_keeps_drawer_for_auto_advance(project):
    origin, db = project
    with pw.sync_playwright() as driver:
        options = {} if Path(driver.chromium.executable_path).exists() else {"channel":"chrome"}
        browser = driver.chromium.launch(headless=True, **options)
        page = browser.new_page(viewport={'width': 1390, 'height': 830})
        page.set_default_timeout(4500)
        page.goto(origin+'/?board=main&status=review#canvas')
        frame = page.frame_locator('#canvas-frame')
        frame.locator('.node.asset[data-asset="1"]').click()
        page.locator('#chk-auto-advance').check()
        page.locator('#drawer .act-btn[data-status="accepted"]').click()
        frame.locator('.node.asset[data-asset="1"]').wait_for(state='detached')
        page.locator('#drawer:not(.hidden) #notes').wait_for()
        page.wait_for_function("state.selectedId > 1 && state.canvasDrawer?.items.length === 71")
        assert db.execute("SELECT status FROM assets WHERE id=1").fetchone()[0]=='accepted'
        assert '#canvas' in page.url
        browser.close()
