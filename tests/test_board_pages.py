"""Exercise the actual board UI on large mock lanes without touching a running Gallery."""
from pathlib import Path
import pytest

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def board():
    html = Path(__file__).parents[1].joinpath("visual_chef_gallery.html").read_text()
    with playwright.sync_playwright() as pw:
        options = {} if Path(pw.chromium.executable_path).exists() else {"channel": "chrome"}
        browser = pw.chromium.launch(headless=True, **options)
        page = browser.new_page()
        page.set_content('<div id="board-root"></div>')
        page.add_script_tag(content="""
            const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
            const escapeHtml = String, refresh = () => renderKanban();
            const state = {filters: {scene: ['A','B'],status: ['review','alternate']},
                           facets: {status: {review: 11111}}, boardItems: []};
            const buildQuery = () => 'scene=A&scene=B&shot_mates=1&status=review&status=alternate';
            const calls = [];
            let _refreshVersion = 0, count = 2007;
            async function api(path) {
                const p = new URL(path, 'http://example.test').searchParams;
                calls.push(Object.fromEntries(p));
                if (p.getAll('scene').join() !== 'A,B' || p.getAll('status').length !== 1)
                    throw Error('lost filters');
                const status = p.get('status'), offset = +p.get('offset');
                const total = status === 'review' ? count : 1;
                const items = Array.from({length:Math.min(total-offset, +p.get('limit'))},
                    (_, i) => ({id: (status === 'review' ? 0 : 3000) + offset + i + 1, status}));
                return {items,total,offset};
            }
            function cardEl(asset) {
                const el = document.createElement('div');
                el.className = "card"; el.textContent = String(asset.id);
                Object.assign(el.dataset,{id: asset.id,status:asset.status});
                return el;
            }
            async function patchAsset() {throw Error('Reject this move');}
        """ + html[html.index("const STATUSES ="):html.index("const SOURCE_TYPES =")]
            + html[html.index("function groupByShot("):html.index("function renderGrid(")]
            + html[html.index("//  REVIEW BOARD (Kanban)"):html.index("// -------- Shots View")])
        page.evaluate("renderKanban()")
        yield page
        browser.close()


def test_filtered_board_pages_and_totals(board):
    lane = board.locator('.board-column[data-status="review"]')
    assert board.locator('.board-column').count() == 2
    assert lane.locator('.board-col-count').text_content() == '2007'
    assert 0 < lane.locator('.card').count() < 100
    assert board.evaluate("calls.every(c => !c.shot_mates)")
    assert board.locator('#board-segment option:checked').text_content() == '2 segments'
    lane.locator('[data-page="last"]').click()
    board.wait_for_selector('.card[data-id="2007"]')
    assert board.evaluate("calls.length") == 3  # no reload of adjacent column
    board.evaluate("reconcileKanban()")
    assert lane.locator('.card[data-id="2007"]').count() == 1
    board.evaluate("count = 60; reconcileKanban()")
    assert lane.locator('.card[data-id="60"]').count() == 1
    assert lane.locator('.board-col-count').text_content() == '60'
    lane.locator('[data-page="first"]').click()
    board.wait_for_selector('.card[data-id="1"]')
    board.evaluate("boardMoveCard(1, 'alternate')")
    assert lane.locator('.card[data-id="1"]').count() == 1
    assert lane.locator('.board-col-count').text_content() == '60'
    assert board.locator('.board-column[data-status="alternate"] .board-col-count').text_content() == '1'


def test_off_board_status_explains_why_no_lanes(board):
    board.evaluate("state.filters.status = 'draft'; renderKanban()")
    assert board.locator('.board-column').count() == 0
    assert "Grid" in board.locator('#board-root').inner_text()


def test_move_on_last_page_refills_and_preserves_other_lanes(board):
    board.evaluate("count = 49; reconcileKanban()")
    board.evaluate("turnBoardPage('review', 'last')")
    board.evaluate("""async () => {
        patchAsset = async id => { count--; return {id, status: 'accepted'}; };
        await boardMoveCard(49, 'accepted');
    }""")
    board.wait_for_selector('.card[data-id="1"]', timeout=2000)
    lane = board.locator('.board-column[data-status="review"]')
    assert lane.locator('.board-col-count').text_content() == '48'
    assert lane.locator('.board-pager').is_hidden()
    assert lane.locator('.card').count() == 48


def test_copy_queue_reaches_unseen_notes_and_uses_live_edits(board):
    board.evaluate("""async () => {
        state.filters.status = 'revise';
        window.flashToast = () => {};
        Object.defineProperty(navigator,'clipboard',{value:{writeText: text => window.copied = text}});
        api = async path => {
            const p = new URL(path, 'http://example.test').searchParams;
            const offset = +p.get('offset'), total = 507;
            const items = Array.from({length: Math.min(total-offset,+p.get('limit'))}, (_,i) =>
                ({status:'revise', id:offset+i+1, notes:'Note '+(offset+i+1)}));
            return {items,total,offset};
        };
        await renderKanban();
        document.querySelector('.board-revise-note input').value = 'Edited note';
        await copyReviseQueue();
    }""")
    lines = board.evaluate("window.copied").splitlines()
    assert len(lines) == 507
    assert lines[0] == '#1 — Edited note'
    assert lines[-1] == '#507 — Note 507'


def test_late_page_does_not_replace_changed_filter(board):
    board.evaluate("""async () => {
        const normal = api;
        let resume;
        api = path => new Promise(resolve => { resume = () => resolve(normal(path)) });
        const late = turnBoardPage('review', 'last');
        api = normal;
        state.filters.status = 'alternate';
        await renderKanban();
        resume();
        await late;
    }""")
    assert board.locator('.board-column').count() == 1
    assert board.locator('.board-column[data-status="alternate"] .card').count() == 1
    assert board.evaluate('state.boardItems.map(a => a.id)') == [3001]
