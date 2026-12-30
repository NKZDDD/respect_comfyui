import sqlite3
import pytest
from core import usage_delivery as delivery, managed_usage as usage


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(usage.paths, 'data_dir', lambda: str(tmp_path))


def test_rejection_does_not_starve_later_records():
    for i in range(21):
        usage.persist('alice', dict(event_id=str(i), sequence=1, status='completed'))
    received = []
    class Conflict(Exception):
        status = 409
        code = 'usage_conflict'
    def legacy(body):
        ids = [e['event_id'] for e in body['events']]
        if '0' in ids:
            raise Conflict()
        received.extend(ids)
        return dict(accepted=ids)
    for _ in range(2):
        delivery.send(usage, 'alice', 'device', legacy)
    assert received == list(map(str, range(1,21)))
    assert usage.status('alice')['pending']==1 and usage.status('alice')['error']
    assert not usage.pending('alice')
    usage.persist('alice', dict(event_id='0', sequence=2, status='completed'))
    assert usage.pending('alice')[0]['sequence']==2
    delivery.send(usage, 'alice', 'device', lambda body: dict(accepted=['0']))
    assert usage.status('alice')==dict(pending=0,error='')


def test_per_record_response_and_offline():
    for id_ in ['a','b']:
        usage.persist('alice',dict(event_id=id_, sequence=2, status='completed'))
    with pytest.raises(TimeoutError):
        delivery.send(usage, 'alice','device',lambda b: (_ for _ in ()).throw(TimeoutError()))
    assert len(usage.pending('alice'))==2
    delivery.send(usage,'alice','device',lambda b:dict(accepted=['b'],rejected=['a']))
    assert not usage.pending('alice') and usage.status('alice')['pending']==1


def test_intent_not_visible_during_reservation_and_recovered_after_crash():
    event = dict(event_id='job', sequence=1, kind='video', status='attempted', task_id='')
    def interrupted(*args):
        assert usage.pending('alice')==[]
        raise SystemExit()
    with pytest.raises(SystemExit):
        delivery.reserve(usage, 'alice', event, interrupted, {})
    usage.recover_interrupted('alice')
    [e] = usage.pending('alice')
    assert e['status']=='failed' and e['event_id']=='job'
    assert not usage.pending('another')


def test_durable_before_reserve(monkeypatch):
    called=[]
    def unavailable():
        raise sqlite3.OperationalError('disk')
    monkeypatch.setattr(usage,'connection',unavailable)
    with pytest.raises(sqlite3.Error):
        delivery.reserve(usage,'alice',dict(event_id='job'),lambda *a:called.append(a),{})
    assert not called


def test_unsynced_completion_replayed_after_disk_recovers(monkeypatch):
    event = dict(event_id='original', sequence=3, status='completed')
    def unavailable():
        raise sqlite3.OperationalError('disk')
    with monkeypatch.context() as m:
        m.setattr(usage, 'connection', unavailable)
        try:
            usage.persist('alice',event)
        except ValueError:
            pass
    assert usage.pending('alice')==[event]

def test_provisional_failure_keeps_resume_metadata(tmp_path):
    from core import recovery
    from core.apiutil import ApiError, TASK_FATAL
    from types import SimpleNamespace as NS
    t=NS(kind='video',provider='yueqi',idx=1,duration=5,dest='unused',model='test',meta={})
    run=NS(id='r',label='test',started=10,cfg={})
    grant=dict(owner='alice',assignment_id='a',key_id='k',key_name='fixture')
    with pytest.raises(ApiError):
        with usage.tracking(grant,t,lambda *a:True,run):
            usage.begin_request()
            usage.response('POST',dict(id='abc',status='failed'))
            usage.note('submitted','abc',dict(provider='yueqi',path='/v1/videos/abc'))
            usage.response('GET',dict(id='abc',status='failed'))
            raise ApiError('timeout',kind=TASK_FATAL)
    usage.recover_interrupted('alice')
    assert t.usage['status']=='pending'
    [record]=recovery.entries('alice')
    assert record['supported'] and record['task_id']=='abc'
    with pytest.raises(ApiError):
        with usage.tracking(grant,t,lambda *a:True,run):
            usage.begin()
            raise ApiError('invalid model',kind=TASK_FATAL)
    assert t.usage['status']=='failed'


def test_slow_reservation_survives_startup_recovery():
    event = dict(event_id='slow', sequence=1, kind='image', status='attempted', task_id='')
    def success(*args):
        usage.recover_interrupted('alice')
        assert not usage.pending('alice')
        return True
    assert delivery.reserve(usage,'alice',event,success,{})
    assert usage.pending('alice') == [event]


def test_corrupt_local_row_does_not_block_good_receipts():
    with usage.connection() as db:
        db.execute("INSERT INTO reports VALUES('alice','damaged',1,'{',1)")
    good = dict(event_id='good', sequence=1, status='completed')
    usage.persist('alice',good)
    assert usage.pending('alice') == [good]
    usage.acknowledge('alice',[good])
    assert not usage.pending('alice')
    assert usage.status('alice')['pending']==1 and usage.status('alice')['error']
    from core import recovery
    assert not recovery.entries('alice')


def test_offline_and_authorization_errors_keep_whole_batch():
    for i in range(4):
        usage.persist('alice',dict(event_id=str(i),sequence=1,status='completed'))
    for status in (401, 429, 503, 0):
        calls = []
        def outage(body):
            calls.append(body)
            exc = RuntimeError('outage')
            exc.status = status
            raise exc
        with pytest.raises(RuntimeError):
            delivery.send(usage,'alice','device',outage)
        assert len(calls)==1 and len(usage.pending('alice'))==4


def test_sender_backs_off_and_new_session_does_not_wait(monkeypatch):
    from types import SimpleNamespace
    calls, now = [], [1]
    monkeypatch.setattr(delivery.time,'monotonic',lambda:now[0])
    def offline():
        calls.append(1)
        raise OSError('offline')
    m=SimpleNamespace(user=dict(id='alice'),send_usage=offline)
    sender=delivery.Sender()
    sender.tick(m)
    now[0]+=5
    sender.tick(m)
    assert len(calls)==1
    now[0]+=5
    sender.tick(m)
    assert len(calls)==2
    m.user=dict(id='bob')
    sender.tick(m)
    assert len(calls)==3


def test_yq_unauthorized_catalog_never_reserves_or_creates(monkeypatch):
    from core import batch, managed
    from core.apiutil import ApiError
    from types import SimpleNamespace
    sent=[]
    monkeypatch.setattr(managed.manager,'authorize_task',lambda a: None)
    monkeypatch.setattr(managed.manager,'reserve_quota',lambda *args:sent.append('reserved'))
    prov=SimpleNamespace(_read_specs=lambda:{},build_video_body=lambda *a:{},
                         generate_video=lambda *a,**kw:sent.append('created'))
    run=SimpleNamespace(cfg={'_usage':{'owner':'alice'}})
    task=SimpleNamespace(provider='yueqi',kind='video',model='absent')
    with pytest.raises(ApiError,match='未授权'):
        batch._tracked_dispatch(prov,task,run,print,[],{})
    assert not sent and task.status=='未发'
