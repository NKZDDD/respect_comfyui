import base64
import json
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

from core import apiutil, batch, managed, managed_adapters, managed_usage as usage, paths, providers, recovery, submitted

GRANT = dict(owner='alice', key_id='original-key', key_name='视频', assignment_id='original-assignment')
MODEL = 'seedance-2.5-2全参-720p'
TID = 'task_exampleRecordedVideo'
MP4 = b'\0\0\0\x18ftypisom' + bytes(600)


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, 'data_dir', lambda: str(tmp_path/'data'))
    monkeypatch.setattr(paths, 'default_out_dir', lambda: str(tmp_path/'output'))
    source = Path(__file__).resolve().parents[2]/'script-to-video-studio/core/providers/julun.py'
    if not source.exists():
        pytest.skip('需要 Studio 服务商适配包源码')
    bundle = dict(protocol=1, version='test-1', modules={'julun': source.read_text(encoding='utf-8')},
                  providers=[dict(id='julun', module='julun', name='视频', **{'class':'JulunProvider'})])
    monkeypatch.setattr(providers, 'REGISTRY', managed_adapters.load(bundle))
    route = dict(api_key='test-credential', base_url='https://upstream.invalid', _usage=dict(GRANT))
    model = dict(id='model-id', provider='julun', kind='video', model=MODEL, route=route)
    monkeypatch.setattr(managed.manager, 'user', {'id':'alice'})
    monkeypatch.setattr(managed.manager, 'profile', {'models':[model]})
    monkeypatch.setattr(managed.manager, 'matches', lambda cookie: cookie=='session')
    monkeypatch.setattr(managed.manager, 'require', lambda cookie: None)
    calls = []
    def get_result(session, method, path, **kw):
        calls.append((method,path))
        assert (method,path)==('GET','/v1/videos/'+TID)
        return dict(status='completed',result_url='data:video/mp4;base64,'+base64.b64encode(MP4).decode())
    monkeypatch.setattr(apiutil.HttpSession,'request',get_result)
    monkeypatch.setattr(managed.manager,'reserve_quota',lambda *args:pytest.fail('取回不能进行第二次预留'))
    return calls


def legacy_event():
    event = dict(event_id=str(uuid.uuid4()), task_id=TID, kind='video', provider='julun', model=MODEL,
                 key_id=GRANT['key_id'], assignment_id=GRANT['assignment_id'], key_name='视频',
                 status='submitted', sequence=3, started_at=123, updated_at=124, resumed=False)
    usage.persist('alice',event)
    usage.acknowledge('alice',[event])
    return event


def test_restart_recovers_legacy_acked_event_and_repeated_click_is_idempotent(client):
    event = legacy_event()
    usage.recover_interrupted('alice')
    [row] = recovery.entries('alice',TID)
    assert row['supported'] and row['event_id']==event['event_id']
    assert not recovery.entries('bob',TID)
    with pytest.raises(ValueError,match='当前账号'):
        recovery.retrieve('bob',row['event_id'],'session',{})
    saved = recovery.retrieve('alice',row['event_id'],'session',{})
    assert Path(saved).read_bytes()==MP4
    assert recovery.retrieve('alice',row['event_id'],'session',{})==saved
    [finished] = usage.pending('alice')
    assert (finished['event_id'],finished['status'])==(event['event_id'],'completed')
    assert client==[('GET','/v1/videos/'+TID)]


def test_new_checkpoint_is_local_and_updates_original_history(client, tmp_path):
    spec = dict(provider='julun',kind='video',model=MODEL,tasks=[{'prompt':'动作'}],out_dir=str(tmp_path/'result'))
    run = batch.Run(batch.build_tasks(spec),spec,{'_usage':GRANT,'_public_model':'model-id'})
    run.write_manifest()
    task = run.tasks[0]
    with pytest.raises(ConnectionError), usage.tracking(GRANT,task,run=run):
        usage.begin()
        submitted.remember(TID,custom='julun', url='https://private.invalid/?signature=secret')
        raise ConnectionError('TLS')
    [event] = usage.pending('alice')
    assert 'dest' not in event and 'resume' not in event
    with usage.connection() as db:
        ctx = json.loads(db.execute('SELECT context FROM retrieval').fetchone()[0])
    assert ctx['resume']=={'custom':'julun'} and ctx['batch']==run.id
    with pytest.raises(ValueError,match='仍在运行'):
        recovery.retrieve('alice',event['event_id'],'session',{run.id:run})
    saved = recovery.retrieve('alice',event['event_id'],'session',{})
    manifest = json.loads(Path(run.manifest_path).read_text(encoding='utf-8'))
    assert Path(saved).parent==Path(task.dest).parent/'取回'
    assert manifest['counts']['完成']==1 and manifest['tasks'][0]['dest']==saved
    assert len(client)==1


def test_tls_failure_remains_retrievable_and_key_must_match(client, monkeypatch):
    event = legacy_event()
    usage.recover_interrupted('alice')
    grant = managed.manager.profile['models'][0]['route']['_usage']
    grant['key_id']='other-key'
    with pytest.raises(ValueError,match='授权'):
        recovery.retrieve('alice',event['event_id'],'session',{})
    grant['key_id']=GRANT['key_id']
    with monkeypatch.context() as patch:
        def interrupted(*args, **kw):
            raise apiutil.ApiError('TLS')
        patch.setattr(apiutil.HttpSession,'request',interrupted)
        with pytest.raises(ValueError,match='重试'):
            recovery.retrieve('alice',event['event_id'],'session',{})
    assert usage.pending('alice')[0]['status']=='pending'
    assert Path(recovery.retrieve('alice',event['event_id'],'session',{})).exists()


def test_process_killed_before_poll_or_manifest_finalization(client):
    script = """
import os, sys
from core import batch, managed_usage as usage, paths, submitted
paths.set_data_dir(sys.argv[1])
spec = dict(provider='julun',kind='video',model=sys.argv[2],tasks=[{'prompt':'scene'}],out_dir=sys.argv[1])
grant = dict(owner='alice',key_id='original-key',key_name='video',assignment_id='original-assignment')
run = batch.Run(batch.build_tasks(spec),spec,{'_usage':grant})
run.write_manifest()
with usage.tracking(grant,run.tasks[0],run=run):
    usage.begin()
    submitted.remember(sys.argv[3],custom='julun')
    os._exit(17)
"""
    child = subprocess.run([sys.executable,'-c',script,paths.data_dir(),MODEL,TID],
                           cwd=Path(__file__).resolve().parents[1], timeout=30)
    assert child.returncode==17
    usage.recover_interrupted('alice')
    [row] = recovery.entries('alice')
    assert Path(recovery.retrieve('alice',row['event_id'],'session',{})).read_bytes()==MP4
    [report] = usage.pending('alice')
    assert report['event_id']==row['event_id'] and report['sequence']==4


def test_upstream_terminal_failure_settles_the_original_attempt(client, monkeypatch):
    event = legacy_event()
    usage.recover_interrupted('alice')
    def failed(session, method, path, **kwargs):
        assert (method, path) == ('GET', '/v1/videos/' + TID)
        return {'status': 'failed', 'error': {'message': 'transcoding failed'}}
    monkeypatch.setattr(apiutil.HttpSession, 'request', failed)
    with pytest.raises(ValueError, match='已确认原视频生成失败'):
        recovery.retrieve('alice', event['event_id'], 'session', {})
    assert not recovery.entries('alice', TID)
    [report] = usage.pending('alice')
    assert (report['event_id'], report['status']) == (event['event_id'], 'failed')
