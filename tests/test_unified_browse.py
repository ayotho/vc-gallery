"""Every review surface should agree, including across a page boundary."""
import pytest
import vc_gallery_serve as server


@pytest.fixture
def library(tmp_path, monkeypatch):
    state = server.State()
    state.remember = False
    monkeypatch.setattr(server, 'STATE', state)
    state.set_folder(tmp_path, run_scan=False)
    db = state.conn()
    for name, scene, phase, status in [
        ('a', 'Intro', '02 Pre-production/Blocking', 'accepted'),
        ('b', 'End', '03 Production', 'review'),
        ('c', 'Intro', '03 Production', 'rejected'),
        ('d', None, '04 Post', 'review'),
    ]:
        db.execute('INSERT INTO assets(file_path,filename,media_type,scene,status,shot_id,width,height) VALUES(?,?,?,?,?,?,?,?)',
                   (str(tmp_path/phase/(name+'.png')),name+'.png','image',scene,status,name,160,90))
    db.commit()
    yield db
    state.close_thread_connection()


@pytest.mark.parametrize('search',[{}, {'q':['png']}])
def test_multi_axis(library,search):
    filters = dict(scene=['Intro','End'],status=['accepted','review'],aspect=['9:16','16:9'],**search)
    assert server._list_assets(filters)['total']==2
    assert len(server._list_assets(dict(filters,ids_only=['1']))['ids'])==2
    assert server._facet_counts(filters)['status']=={'accepted':1,'review':1,'rejected':1}
    assert server._list_assets(dict(filters,scene=["' OR 1=1 --"]))['total']==0


def test_stage_and_overview(library):
    params={'stage':['Pre-production','Production'],'scene':['Intro','End']}
    assert server._list_assets(params)['total']==3
    assert server._facet_counts({'stage':['Production']})['scene']=={'Intro':1,'End':1}
    assert server._facet_counts({'craft':['Blocking']})['stage']=={'Pre-production':1}
    assert server._list_assets({'craft':['Blocking']})['total']==1
    overview=server._scene_overview(params=params)
    assert sum(s['counts']['total'] for s in overview['scenes'])==3
    assert server._scene_overview(params={'stage':['Post']})['unassigned_count']==1
    assert server._scene_overview(params={'stage':['Post']})['scenes'][0]['scene']==''


def test_ids_ignore_page_limit(library):
    assert len(server._list_assets({'ids_only':['1'],'limit':['1']})['ids'])==4


def test_old_project_cannot_change_current_project(library):
    from http.server import ThreadingHTTPServer
    from http.client import HTTPConnection
    import threading
    with ThreadingHTTPServer(('127.0.0.1', 0), server.Handler) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            for method,path,payload in [
                ('PATCH','/api/assets/1','{"status":"hero"}'),
                ('POST','/api/assets/bulk-scene','{"asset_ids":[1],"scene":"Elsewhere"}'),
                ('POST','/api/assets/bulk-status','{"asset_ids":[1],"status":"hero"}'),
            ]:
                client=HTTPConnection(*http.server_address, timeout=5)
                client.request(method,path,payload,{'X-Gallery-Folder':'%2Fprevious'})
                response=client.getresponse()
                assert response.status==409, response.read()
                client.close()
            assert tuple(library.execute('select status,scene from assets where id=1').fetchone())==('accepted','Intro')
        finally:
            http.shutdown()


def test_shot_groups_do_not_fold_blocking_into_takes(library):
    library.execute("UPDATE assets SET shot_id='same'")
    data=server._list_assets({'group_by':['shot']})
    assert len(data['shot_groups'])==4
    assert {a['craft'] for a in data['items']} >= {'Blocking','Takes'}
    assert len(server._list_assets({'latest_per_shot':['1']})['items'])==4


def test_active_view_limits_bulk_actions():
    """Selecting a Board version must never select its siblings from the hidden Grid."""
    from pathlib import Path
    pw=pytest.importorskip('playwright.sync_api')
    html=Path('visual_chef_gallery.html').read_text()
    with pw.sync_playwright() as driver:
        options={} if Path(driver.chromium.executable_path).exists() else {'channel':'chrome'}
        browser=driver.chromium.launch(headless=True, **options)
        page=browser.new_page()
        page.set_content("""
        <div class="view-toggle"><button data-view="grid" class="active"></button></div>
        <div id="grid-root"><div class="card" data-id="1"></div><div class="card" data-id="3"></div></div>
        <div id="board-root"><div class="card" data-id="1"></div><div class="card" data-id="4"></div></div>""")
        page.add_script_tag(content="""
          const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
          const state={multiSelection:new Set([1]),stackVersions:true};
          const renderMultiSelectChrome=()=>{},syncSelectionToServer=()=>{};
        """ + html[html.index('function groupByShot('):html.index('function renderGrid(')]
            + html[html.index('function visibleReviewCards('):html.index('function clearMultiSelection(')])
        result=page.evaluate("""() => {
          const items=['Takes','Takes','Blocking'].map((craft,i)=>({
            id:i+1,scene:'End',shot_id:'SH01',craft,filename:'v00'+(i+1)+'.png',status:'review'
          }));
          state._renderItems=groupByShot(items).stackedItems;
          const grid=[...selectedFiles()];
          $('button').dataset.view='board';
          const board=[...selectedFiles()];
          selectAllVisible();
          return [grid,board,[...selectedFiles()]];
        }""")
        assert result==[[1,2],[1],[1,4]]
        browser.close()
