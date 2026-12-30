import io
import threading
from pathlib import Path

import pytest
from PIL import Image
from tests.test_model_statistics_ui import page, playwright  # noqa: F401
from tests.test_batch import sandbox  # noqa: F401
from tests.test_managed import online  # noqa: F401


def test_copy_failed_outputs_into_separate_editable_draft(online, monkeypatch, tmp_path):
    from core import assets, batch, distribution, managed, release, server
    from core.store import read_json, write_json
    from tools.build_managed import page as managed_page

    _, state = online
    monkeypatch.setattr(distribution, 'page', managed_page)
    monkeypatch.setattr(server, '_RUNS', {})
    original_boot = release.public_boot
    model = next(r for r in release.catalog() if r['kind'] == 'video')

    def boot():
        data = original_boot()
        data['upload_ready'] = True
        data['config']['video_upload_upgrade'] = False
        data['providers'][0]['video']['model_options'][model['id']].update(
            max_video_refs=1, max_audio_refs=1, durations=[5, 15])
        return data

    monkeypatch.setattr(release, 'public_boot', boot)
    shared, item, library = [assets.save(bytes([i]), f'pic{i}.png')['path'] for i in range(3)]
    video = assets.save(bytes(4) + b'ftypisom', 'faker-original.mp4')['path']
    audio = assets.save(b'fLaCfixture', 'voice.flac')['path']
    spec = dict(kind='video', provider=model['provider'], model=model['model'], refs=[shared],
                ref_slots=[[library]], video_refs=[video], audio_refs=[audio], repeat=2,
                duration=15, ratio='9:16', out_dir=str(tmp_path/'outputs'),
                tasks=[dict(prompt='长提示词'*90, refs=[item]), dict(prompt='另一条', refs=[])])
    run = batch.Run(batch.build_tasks(spec), spec, dict(_public_model=model['id'], _usage={'owner':'account-a'}))
    for task, status in zip(run.tasks, ['完成', '失败', '未发', '失败']):
        task.status = status
    run.tasks[3].usage = {'status':'pending', 'task_id':'original-id'}
    run.write_manifest()
    doc = read_json(run.manifest_path)
    assert doc.pop('public_model') == model['id']
    write_json(run.manifest_path, doc, redact_output=False)  # previously shipped format with a model label
    httpd = server.serve(port=0)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    url = f'http://127.0.0.1:{httpd.server_port}'
    starts = []
    def start(route):
        starts.append(route.request.post_data_json)
        route.fulfill(json=dict(ok=False, msg='测试拦截提交'))
    try:
        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context()
            context.add_cookies([dict(name=managed.COOKIE, value=state['cookie'].split('=',1)[1], url=url)])
            context.route('**/api/start', start)
            source = context.new_page()
            source.goto(url)
            source.locator('#cards textarea').fill('正在编辑的其他批次')
            source.locator('#btnHistory').click()
            with context.expect_page() as opened:
                source.get_by_role('link', name='将失败或未发任务复制到新批次（2 条）').click()
            draft = opened.value
            playwright.expect(source.locator('#historyRows')).to_contain_text('1 条需先核对原任务')
            playwright.expect(source.locator('#historyRows')).to_contain_text('待取回')
            playwright.expect(draft.locator('#retryDraftNotice')).to_contain_text('已复制 2 条')
            assert '再次扣费' not in draft.locator('#retryDraftNotice').inner_text()
            actual = draft.evaluate('buildSpec()')
            assert actual['model'] == model['id'] and actual['duration'] == 15 and actual['repeat'] == 1
            assert [(t['prompt'], t['refs']) for t in actual['tasks']] == [
                ('长提示词'*90, [shared, item, library]), ('另一条', [shared, library])]
            assert actual['audio_refs'] == [audio] and actual['video_refs'] == [video]
            assert actual['ref_slots'] == [] and actual['refs'] == []
            assert Path(actual['out_dir']).parent == tmp_path/'outputs'
            assert draft.evaluate('window.opener === null')
            assert source.locator('#cards textarea').input_value() == '正在编辑的其他批次'
            draft.reload()
            playwright.expect(draft.locator('#cards textarea')).to_have_count(2)
            assert draft.evaluate('buildSpec()') == actual
            with context.expect_page() as opened:
                source.get_by_role('link', name='仍要重新生成（可能再次计费）').click()
            draft = opened.value
            playwright.expect(draft.locator('#retryDraftNotice')).to_contain_text('再次扣费')
            actual = draft.evaluate('buildSpec()')
            assert len(actual['tasks']) == 1 and actual['tasks'][0]['prompt'] == '另一条'
            draft.once('dialog', lambda d:d.dismiss())
            draft.locator('#btnRun').click()
            assert not starts
            draft.once('dialog', lambda d:d.accept())
            draft.locator('#btnRun').click()
            playwright.expect(draft.locator('#keyWarn')).to_contain_text('测试拦截提交')
            assert len(starts) == 1 and starts[0]['spec'] == actual
            with context.expect_page() as opened:
                source.get_by_role('link', name='复制此条到新批次').last.click()
            single = opened.value
            playwright.expect(single.locator('#cards textarea')).to_have_value('另一条')
            assert single.evaluate('buildSpec().tasks[0].refs') == [shared, library]
            Path(video).unlink()
            with context.expect_page() as opened:
                source.get_by_role('link', name='复制此条到新批次').first.click()
            incomplete = opened.value
            playwright.expect(incomplete.locator('#retryDraftNotice')).to_contain_text('缺少本地参考视频或音频')
            playwright.expect(incomplete.locator('#btnRun')).to_be_disabled()
            assert len(starts) == 1
            browser.close()
    finally:
        httpd.shutdown()
        worker.join(3)
        httpd.server_close()


def test_copy_completed_batch_from_progress_and_saved_history(online, monkeypatch, tmp_path):
    from core import assets, batch, distribution, managed, release, server
    from tools.build_managed import page as managed_page

    _, state = online
    monkeypatch.setattr(distribution, 'page', managed_page)
    model = next(r for r in release.catalog() if r['kind'] == 'image')
    rows = [dict(prompt=f'产品 {i} 的完整提示词', refs=[assets.save(bytes([i]), f'{i}.png')['path']])
            for i in range(6)]
    spec = dict(kind='image', provider=model['provider'], model=model['model'],
                out_dir=str(tmp_path/'成品'), tasks=rows)
    run = batch.Run(batch.build_tasks(spec), spec, dict(_public_model=model['id'], _usage={'owner':'account-a'}))
    for task in run.tasks:
        task.status = '完成'
        task.usage = {'status':'completed'}
    run.status = '已完成'
    run.write_manifest()
    monkeypatch.setattr(server, '_RUNS', {run.id:run})
    httpd = server.serve(port=0)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    url = f'http://127.0.0.1:{httpd.server_port}'
    starts = []
    def start(route):
        starts.append(route.request.post_data_json)
        route.fulfill(json=dict(ok=False, msg='测试拦截提交'))
    try:
        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context()
            context.add_cookies([dict(name=managed.COOKIE, value=state['cookie'].split('=',1)[1], url=url)])
            context.route('**/api/start', start)
            source = context.new_page()
            source.goto(url)
            source.locator('#cards textarea').fill('另一份草稿')
            source.locator('#btnAdd').click()
            original = source.evaluate('buildSpec()')
            for entry in ('#progCard', '#historyRows'):
                if entry == '#historyRows':
                    server._RUNS.clear()  # after restart only the on-disk manifest remains
                    source.locator('#btnHistory').click()
                with context.expect_page() as opened:
                    source.locator(entry).get_by_role('link', name='复制整批到新批次').click()
                draft = opened.value
                playwright.expect(draft.locator('#retryDraftNotice')).to_contain_text('已复制 6 条到新草稿')
                assert '待确认' not in draft.locator('#retryDraftNotice').inner_text()
                actual = draft.evaluate('buildSpec()')
                assert actual['model'] == model['id'] and actual['tasks'] == rows
                assert actual['repeat'] == 1 and Path(actual['out_dir']).parent == tmp_path/'成品'
                assert source.evaluate('buildSpec()') == original
                assert not starts
            draft.locator('#btnRun').click()
            playwright.expect(draft.locator('#keyWarn')).to_contain_text('测试拦截提交')
            assert len(starts) == 1 and starts[0]['spec'] == actual
            browser.close()
    finally:
        httpd.shutdown()
        worker.join(3)
        httpd.server_close()


def test_recover_video_by_original_id_from_history_without_resubmitting(page):
    page.route('**/api/batch-history', lambda r:r.fulfill(json=dict(ok=True,runs=[],recovery=True)))
    calls = []
    def results(route):
        if route.request.method == 'POST':
            calls.append(route.request.post_data_json)
            route.fulfill(json=dict(ok=True,path='D:/成品/取回/old.mp4'))
        else:
            route.fulfill(json=dict(ok=True,entries=[dict(event_id='original-event',task_id='task_original',
                model='视频',key_name='Key A',started=1,supported=True)]))
    page.route('**/api/recovery*', results)
    page.route('**/api/start',lambda r:pytest.fail('取回不能请求生成接口'))
    page.locator('#btnHistory').click()
    page.locator('#recoveryTask').fill('task_original')
    page.locator('#findRecovery').click()
    page.get_by_role('button',name='取回原视频').click()
    playwright.expect(page.locator('#historyRows')).to_contain_text('已取回到 D:/成品/取回/old.mp4')
    assert calls==[{'event_id':'original-event'}]


def test_select_historical_batch_preserves_draft(page):
    page.route('**/api/batch-history', lambda r:r.fulfill(json=dict(ok=True, runs=[
        dict(id='latest', label='模型 A', total=1), dict(id='older', label='模型 B', total=1)])))
    def detail(route):
        older = route.request.url.endswith('older')
        route.fulfill(json=dict(ok=True, full_prompts=not older, tasks=[
            dict(idx=1, prompt='第一批提示词' if older else '第二批提示词',
                 images=[dict(name='共用图.png',path='D:/uploads/shared.png'),dict(name='原单条图.png')])]))
    page.route('**/api/batch-history?*',detail)
    page.route('**/api/file?*',lambda r:r.fulfill(content_type='image/png',body=bytes.fromhex(
        '89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489'
        '0000000b49444154789c636000020000050001a5f645400000000049454e44ae426082')))
    editor=page.locator('#cards textarea').first
    editor.fill('新的草稿')
    page.locator('#btnHistory').click()
    page.locator('#historyPicker').select_option('older')
    playwright.expect(page.locator('#historyRows')).to_contain_text('第一批提示词')
    playwright.expect(page.locator('#historyRows img')).to_have_attribute('alt','图 1 · 共用图.png')
    playwright.expect(page.locator('#historyRows')).to_contain_text('图 2 · 原单条图.png')
    page.locator('#closeHistory').click()
    playwright.expect(editor).to_have_value('新的草稿')


def drop_image(page, selector, name='微信图片.png'):
    data = io.BytesIO()
    Image.new('RGB', (24, 24), 'green').save(data, format='PNG')
    transfer = page.evaluate_handle('''({bytes,name})=>{
      const transfer=new DataTransfer();
      transfer.items.add(new File([new Uint8Array(bytes)],name,{type:''}));
      return transfer;
    }''', dict(bytes=list(data.getvalue()), name=name))
    try:
        page.locator(selector).dispatch_event('drop', dict(dataTransfer=transfer))
    finally:
        transfer.dispose()


@pytest.mark.parametrize('kind', ['image', 'video'])
def test_file_drop_after_login_uses_current_references(page, kind):
    data = io.BytesIO()
    Image.new('RGB', (24, 24), 'green').save(data, format='PNG')
    uploads = []
    def upload(route):
        uploads.append(route.request.post_data_buffer)
        route.fulfill(json=dict(ok=True, path=f'D:/uploads/drop-{len(uploads)}.png', name='微信图片.png'))
    page.route('**/api/upload?*', upload)
    page.route('**/api/file?*', lambda r:r.fulfill(body=data.getvalue(), content_type='image/png'))
    # The permanent drop zone is bound before the login handler replaces SHARED.
    drop_image(page, '#sharedDrop')
    playwright.expect(page.locator('#sharedThumbs img')).to_have_count(1)
    auth = dict(ok=True, authenticated=False, user=dict(username='next-account'), usage={}, adapter={})
    page.route('**/api/auth/status', lambda r:r.fulfill(json=auth))
    page.locator('#managed-logout').click()
    playwright.expect(page.locator('#managed-login')).to_be_visible()
    def login(route):
        auth['authenticated'] = True
        route.fulfill(json=dict(ok=True))
    page.route('**/api/auth/login', login)
    page.locator('#managed-signin [name=username]').fill('next-account')
    page.locator('#managed-signin [name=password]').fill('test-only')
    page.locator('#managed-signin [type=submit]').click()
    playwright.expect(page.locator('#managed-login')).not_to_be_visible()
    playwright.expect(page.locator('#sharedThumbs img')).to_have_count(0)
    page.select_option('#kind', kind)
    drop_image(page, '#sharedDrop')
    playwright.expect(page.locator('#sharedThumbs img')).to_have_count(1, timeout=2000)
    page.wait_for_function('document.querySelector("#sharedThumbs img").naturalWidth>0')
    assert page.evaluate('buildSpec().refs') == ['D:/uploads/drop-2.png']
    drop_image(page, '#cards .cd', '单条.png')
    playwright.expect(page.locator('#cards .thumbs img')).to_have_count(1)
    assert page.evaluate('TASKS[0].refs[0].path') == 'D:/uploads/drop-3.png'
    page.locator('#managed-refresh').click()
    playwright.expect(page.locator('#sharedThumbs img')).to_have_count(1)
    assert page.evaluate('buildSpec().refs') == ['D:/uploads/drop-2.png']
    assert uploads == [data.getvalue()] * 3


@pytest.mark.parametrize('selector', ['#sharedDrop', '#cards .cd'])
def test_drop_without_file_explains_how_to_import(page, selector):
    page.route('**/api/upload?*', lambda r:pytest.fail('A link is not an image file'))
    transfer = page.evaluate_handle('''()=>{
      const transfer=new DataTransfer();
      transfer.setData('text/uri-list','file:///C:/WeChat/temporary.png');
      return transfer;
    }''')
    try:
        page.locator(selector).dispatch_event('drop', dict(dataTransfer=transfer))
    finally:
        transfer.dispose()
    playwright.expect(page.locator('#toast')).to_contain_text('没有收到可读取的图片文件')
    assert page.evaluate('buildSpec().refs') == []
    assert page.evaluate('TASKS[0].refs') == []


@pytest.mark.parametrize('kind', ['image', 'video'])
def test_uploaded_references_are_visible_and_removed_library_is_not_reported(page, kind):
    page.select_option('#kind', kind)
    data = io.BytesIO()
    Image.new('RGB', (24, 24), 'green').save(data, format='PNG')
    sequence = []
    def upload(route):
        sequence.append(1)
        route.fulfill(json=dict(ok=True, path=f'D:/uploads/{len(sequence)}.png', name='watch.png'))
    page.route('**/api/upload?*', upload)
    page.route('**/api/file?*', lambda r: r.fulfill(body=data.getvalue(), content_type='image/png'))
    file = dict(name='watch.png', mimeType='image/png', buffer=data.getvalue())
    page.locator('#sharedDrop').click()
    page.locator('#filePick').set_input_files(file)
    playwright.expect(page.locator('#sharedThumbs img')).to_be_visible()
    page.wait_for_function('document.querySelector("#sharedThumbs img").naturalWidth>0')
    page.locator('#cards textarea').fill('手表开箱展示。' * 60)
    page.locator('#cards button').filter(has_text='＋图').click()
    page.locator('#filePick').set_input_files(file)
    playwright.expect(page.locator('#cards .thumbs img')).to_be_visible()
    # Single-task references belong below the prompt, not squeezed beside it.
    prompt = page.locator('#cards textarea').bounding_box()
    thumb = page.locator('#cards .thumbs').bounding_box()
    assert thumb['y'] >= prompt['y'] + prompt['height']
    page.locator('#folderSection').evaluate('(e)=>e.open=true')
    page.locator('#btnAddLibrary').click()
    page.locator('#libraries input:not([webkitdirectory])').set_input_files([file, dict(file, name='watch2.png')])
    playwright.expect(page.locator('#libraries img')).to_have_count(2)
    playwright.expect(page.locator('#libraryMsg')).to_contain_text('共 2 张')
    page.locator('#managed-refresh').click()
    playwright.expect(page.locator('#libraries img')).to_have_count(2)
    playwright.expect(page.locator('#sharedThumbs img')).to_have_count(1)
    page.locator('#libraries button').filter(has_text='删除素材库').click()
    playwright.expect(page.locator('#libraries img')).to_have_count(0)
    assert page.locator('#libraryMsg').inner_text() == ''
    assert page.evaluate('buildSpec().ref_slots') == []
    assert len(page.evaluate('buildSpec().refs')) == 1


def test_preview_failure_is_visible_and_does_not_remove_reference(page):
    page.route('**/api/file?*', lambda r: r.fulfill(status=404))
    page.evaluate("SHARED=[{path:'D:/missing.png',name:'missing.png'}];render()")
    playwright.expect(page.locator('#sharedThumbs')).to_contain_text('预览失败')
    assert page.evaluate('buildSpec().refs') == ['D:/missing.png']


def test_draft_survives_navigation_and_clears_only_after_confirmation(page):
    from base64 import b64decode
    pixel = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j0zsAAAAASUVORK5CYII=')
    page.route('**/api/file?*', lambda r: r.fulfill(content_type='image/png', body=pixel))
    page.route('**/api/upload?*', lambda r: r.fulfill(json=dict(ok=True, path='D:/uploads/ref.png', name='ref.png')))
    page.locator('#cards textarea').fill('保留这行提示词')
    drop_image(page, '#sharedDrop')
    drop_image(page, '#cards .cd')
    playwright.expect(page.locator('#cards .thumbs img')).to_have_count(1)
    page.select_option('#kind', 'video')
    page.select_option('#model', 'm2')
    page.locator('#folderSection').evaluate('(e)=>e.open=true')
    page.locator('#btnAddLibrary').click()
    page.locator('#libraries input:not([webkitdirectory])').set_input_files(
        dict(name='ref.png', mimeType='image/png', buffer=pixel))
    playwright.expect(page.locator('#libraries img')).to_have_count(1)
    page.select_option('#libraryMode', 'random')
    page.goto('about:blank')
    page.go_back()
    page.reload()
    playwright.expect(page.locator('#cards textarea')).to_have_value('保留这行提示词')
    playwright.expect(page.locator('#sharedThumbs img')).to_have_count(1)
    playwright.expect(page.locator('#cards .thumbs img')).to_have_count(1)
    playwright.expect(page.locator('#libraries img')).to_have_count(1)
    assert page.locator('#model').input_value() == 'm2'
    assert page.locator('#libraryMode').input_value() == 'random'
    page.once('dialog', lambda d: d.dismiss())
    page.get_by_role('button', name='清除草稿').click()
    playwright.expect(page.locator('#cards textarea')).to_have_value('保留这行提示词')
    page.once('dialog', lambda d: d.accept())
    page.get_by_role('button', name='清除草稿').click()
    page.reload()
    playwright.expect(page.locator('#managed-login')).not_to_be_visible()
    playwright.expect(page.locator('#cards textarea')).to_have_value('')
    assert not page.locator('#sharedThumbs img,#cards .thumbs img,#libraries img').count()


def test_retry_button_submits_only_the_existing_result_identity(page):
    data = dict(ok=True, id='run-1', status='已完成', seconds=100, message='下载失败', logs=[],
        counts={'总数':1,'完成':0,'失败':1,'未发':0,'跳过':0,'进行中':0,'待跑':0},
        tasks=[dict(idx=1,prompt='视频',status='失败',seconds=100,attempts=1,error='TLS 连接中断',can_retry_download=True)])
    page.route('**/api/run?*', lambda r:r.fulfill(json=data))
    calls=[]
    def retry(route):
        calls.append(route.request.post_data_json)
        data['tasks'][0].update(status='完成',error='',dest='D:/out.mp4',can_retry_download=False)
        data['counts'].update({'完成':1,'失败':0})
        route.fulfill(json=dict(ok=True))
    page.route('**/api/retry-download', retry)
    page.route('**/api/start', lambda r:pytest.fail('Retrieval must never start generation'))
    page.evaluate("document.querySelector('#progCard').classList.remove('hide');poll()")
    page.get_by_role('button',name='仅重新下载',exact=True).click()
    playwright.expect(page.locator('#taskBody')).to_contain_text('完成')
    assert calls == [dict(run_id='run-1', task_idx=1)]


def test_real_authenticated_folder_upload_and_preview(online, monkeypatch, tmp_path):
    from core import server, distribution, managed, assets
    from tools.build_managed import page as managed_page
    _, state = online
    monkeypatch.setattr(distribution, 'page', managed_page)
    folder=tmp_path/'watch-materials';folder.mkdir()
    for name in ('watch1.png','watch2.jpg'):
        Image.new('RGB',(40,40),'green').save(folder/name)
    httpd=server.serve(port=0)
    worker=threading.Thread(target=httpd.serve_forever,daemon=True);worker.start()
    url=f'http://127.0.0.1:{httpd.server_port}'
    try:
        with playwright.sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            context=browser.new_context(viewport=dict(width=1280,height=900))
            context.add_cookies([dict(name=managed.COOKIE,value=state['cookie'].split('=',1)[1],url=url)])
            tab=context.new_page()
            errors=[];tab.on('pageerror',lambda error:errors.append(str(error)))
            # All production/API networking uses the fake online fixture.
            tab.goto(url)
            tab.wait_for_selector('#managed-name:has-text("account-a")')
            tab.select_option('#kind','video')
            drop_image(tab, '#sharedDrop')
            playwright.expect(tab.locator('#sharedThumbs img')).to_have_count(1)
            tab.wait_for_function('document.querySelector("#sharedThumbs img").naturalWidth>0')
            stored = tab.evaluate('buildSpec().refs[0]')
            assert assets.readable(stored)
            with Image.open(stored) as image:
                assert image.size == (24, 24)
            tab.locator('#folderSection').evaluate('(e)=>e.open=true')
            tab.locator('#btnAddLibrary').click()
            tab.locator('#libraries input[webkitdirectory]').set_input_files(folder)
            playwright.expect(tab.locator('#libraries img')).to_have_count(2)
            tab.wait_for_function('[...document.querySelectorAll("#libraries img")].every(i=>i.naturalWidth>0)')
            tab.locator('#cards textarea').fill('手表展示视频')
            assert len(tab.evaluate('buildSpec().ref_slots[0]'))==2
            assert all(assets.readable(p) for p in tab.evaluate('buildSpec().ref_slots[0]'))
            tab.locator('#sharedDrop').scroll_into_view_if_needed()
            tab.screenshot(path=str(tmp_path/'real-folder-preview.png'))
            assert not errors
            browser.close()
    finally:
        httpd.shutdown();worker.join(3);httpd.server_close()
