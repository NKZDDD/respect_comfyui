"""Local-only checks for batch concurrency, account isolation and read retries."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import apiutil, managed, refs, uploader


def account():
    m = managed.Manager()
    m.user = {'id': 'a'}
    m.local_session = 'first'
    m.tokens = {'access_token': 'old'}
    m.device_id = lambda: 'device'
    m.until = time.monotonic() + 60
    m.quota_protocol = m.billing_protocol = True
    return m


def test_quota_and_storage_are_concurrent_and_refresh_only_once():
    m = account()
    refresh = []
    barrier = threading.Barrier(6, timeout=6)

    def post(action, body, token):
        if token == 'old':
            barrier.wait()
            raise managed.LoginRequired('expired', 'access_expired', 401)
        assert token == 'new'
        if action == 'storage/sign':
            return 'signed'
        return dict(reserved=True, event_id=body['event_id'])

    def verify():
        refresh.append(True)
        m.tokens = {'access_token': 'new'}

    m.verify, m.post = verify, post
    with ThreadPoolExecutor(6) as pool:
        calls = [pool.submit(m.reserve_quota, 'a', str(i)) for i in range(5)]
        calls.append(pool.submit(m.sign_storage, {'owner': 'a'}, 'digest', 10, 'image/png'))
        assert [f.result() for f in calls] == [True] * 5 + ['signed']
    assert refresh == [True]


def test_new_login_rejects_late_reservation():
    m = account()

    def late(*args):
        m.local_session = 'second'
        return dict(reserved=True, event_id='event')

    m.post = late
    with pytest.raises(apiutil.ApiError, match='登录账号已变化'):
        m.reserve_quota('a', 'event')


def test_managed_repeated_images_join_and_invalidate(tmp_path, monkeypatch):
    encoded, sent = [], []
    def encode(path, **kwargs):
        encoded.append(path)
        return Path(path).read_bytes(), 'image/png', 0, 0

    def put(cfg, data, *args):
        sent.append(data)
        return 'https://example.invalid/' + str(len(sent))

    monkeypatch.setattr(uploader, 'encode_ref', encode)
    monkeypatch.setattr(uploader, '_managed_put', put)
    cfg = dict(backend='managed', owner='a', revision='r')
    prov = SimpleNamespace(needs_url=lambda *a: True, accepts_url=lambda *a: True,
                           needs_bytes=lambda *a: False)
    resolve = refs.make_resolver(prov, 'm', 'image', cfg)
    a, b = tmp_path / 'a.png', tmp_path / 'b.png'
    a.write_bytes(b'x' * 1024)
    b.write_bytes(a.read_bytes())
    with ThreadPoolExecutor(8) as pool:
        result = list(pool.map(resolve, [str(a)] * 8))
    assert result == ['https://example.invalid/1'] * 8
    assert len(encoded) == len(sent) == 1
    assert resolve(str(b)) == result[0]
    assert len(sent) == 1
    a.write_bytes(b'y' * 1025)
    assert resolve(str(a)).endswith('/2')
    assert refs.make_resolver(prov, 'm', 'image', cfg)(str(a)).endswith('/3')


def test_media_different_files_run_together_failed_upload_can_retry(tmp_path):
    cache = refs.UploadCache()
    gate = threading.Barrier(2, timeout=5)
    def resolve(i):
        f = tmp_path / str(i)
        f.write_bytes(b'abc')
        return cache.file(f, 'video', lambda: (gate.wait(), str(i))[1])

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(resolve, range(2))) == ['0','1']
    with pytest.raises(OSError):
        cache.get('bad', lambda: (_ for _ in ()).throw(OSError()))
    assert cache.get('bad', lambda: 'ok') == 'ok'


def test_poll_survives_six_transient_errors_only_queries_original():
    calls = []
    def request(method, path, **kwargs):
        calls.append((method, path))
        if len(calls) <= 6:
            raise apiutil.ApiError('busy', status=503)
        return dict(status='completed', url='done')
    result = apiutil.HttpSession.poll(SimpleNamespace(request=request), '/v/{id}', 'original',
                                      interval=0, picker=lambda x: x.get('url'))
    assert result == 'done'
    assert calls == [('GET', '/v/original')] * 7


def test_interrupted_manifest_replays_only_this_batch_and_no_prompt_duplicates(tmp_path, monkeypatch):
    from core import batch, paths, store
    monkeypatch.setattr(paths,'data_dir',lambda: str(tmp_path))
    spec = dict(model='model',kind='video',tasks=[dict(prompt='private text'*100) for _ in range(100)])
    run = batch.Run(batch.build_tasks(spec), spec, {'_usage':{'owner':'alice'}})
    run.write_manifest(active=True)
    manifest=Path(run.manifest_path)
    before=manifest.read_bytes()
    for t in run.tasks[:50]:
        t.status='完成'
        run.checkpoint(t)
    t=run.tasks[50]
    t.usage={'status':'pending','task_id':'original'}
    t.status='失败'
    run.checkpoint(t)
    assert before == manifest.read_bytes()
    progress=Path(run.manifest_path+'.progress')
    assert b'private text' not in progress.read_bytes()
    store.append_jsonl(str(progress),dict(id='other',idx=t.idx,status='完成'))
    with progress.open('ab') as f:
        f.write(b'{"id":"interrupted')
    doc=store.read_manifest(run.manifest_path)
    assert doc['counts']['完成']==50 and doc['counts']['失败']==1
    assert doc['tasks'][50]['usage']['task_id']=='original'
    assert doc['tasks'][50]['prompt']=='private text'*100
    t.status='完成'
    run.write_manifest()
    assert store.read_manifest(run.manifest_path)['counts']['完成']==51
