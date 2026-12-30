"""Account-scoped durable usage outbox; records are reconciliation evidence, not bills."""
import contextvars
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import paths
from . import usage_delivery

_context = contextvars.ContextVar('batch_usage', default=None)
_lock = threading.RLock()
_unwritten = {}
_error = ''


@contextmanager
def connection():
    path = Path(paths.data_dir()) / 'usage-outbox.sqlite3'
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    try:
        usage_delivery.initialize(db, batch=True)
        with db:
            yield db
    finally:
        db.close()


def persist(owner, event, saved_path='', retrieval=None):
    global _error
    try:
        with _lock, connection() as db:
            saved = db.execute('INSERT INTO reports VALUES(?,?,?,?,1) ON CONFLICT(owner,event_id) DO UPDATE SET '
                       'sequence=excluded.sequence,payload=excluded.payload,dirty=1 '
                       'WHERE reports.sequence<=excluded.sequence',
                       (owner, event['event_id'], event['sequence'], json.dumps(event)))
            if not saved.rowcount:
                _unwritten.pop((owner, event['event_id']), None)
                return
            ctx = _context.get()
            retrieval = retrieval or (ctx or {}).get('retrieval')
            if event['status'] in ('completed', 'failed') and not saved_path:
                db.execute("DELETE FROM retrieval WHERE owner=? AND event_id=? AND saved=''",
                           (owner, event['event_id']))
            elif retrieval and event.get('task_id'):
                db.execute('INSERT INTO retrieval(owner,event_id,context) VALUES(?,?,?) '
                           'ON CONFLICT(owner,event_id) DO UPDATE SET context=excluded.context',
                           (owner, event['event_id'], json.dumps(retrieval)))
            if saved_path:
                db.execute("INSERT INTO retrieval(owner,event_id,context,saved) VALUES(?,?,'{}',?) "
                           "ON CONFLICT(owner,event_id) DO UPDATE SET saved=excluded.saved",
                           (owner, event['event_id'], saved_path))
        with _lock:
            key = owner, event['event_id']
            if key in _unwritten and _unwritten[key][0]['sequence'] <= event['sequence']:
                _unwritten.pop(key)
            _error = ''
    except (OSError, sqlite3.Error):
        with _lock:
            retrieval = retrieval or (_context.get() or {}).get('retrieval')
            _unwritten[owner, event['event_id']] = (dict(event), saved_path, retrieval)
            _error = '用量记录暂存失败，请检查磁盘空间；已发任务不会重新提交'
        raise ValueError(_error) from None


def active():
    return _context.get() is not None


def begin():
    ctx = _context.get()
    if ctx is None:
        return
    if ctx.get('event') and ctx['event']['status'] != 'failed':
        from .apiutil import ApiError, TASK_FATAL
        raise ApiError('上一提交结果待确认，不自动重新生成，请核对任务记录', kind=TASK_FATAL)
    now = int(time.time())
    event = dict(event_id=str(uuid.uuid4()), sequence=1, provider=ctx['provider'],
                 model=ctx['model'], kind=ctx['kind'], source='managed',
                 assignment_id=ctx['assignment_id'], key_id=ctx['key_id'], key_name=ctx['key_name'],
                 task_id='', status='attempted', resumed=False, started_at=now, updated_at=now)
    if ctx.get('reserve'):
        from . import managed_usage
        item = dict(provider=ctx['provider'], model=ctx['model'], kind=ctx['kind'], units=ctx['units'])
        try:
            usage_delivery.reserve(managed_usage, ctx['owner'], event, ctx['reserve'], item)
        except (sqlite3.Error, OSError) as exc:
            from .apiutil import ApiError, TASK_FATAL
            raise ApiError('无法写入用量记录，尚未提交。检查数据目录和磁盘空间后重试', kind=TASK_FATAL,
                           err_code='usage_disk') from exc
    else:
        persist(ctx['owner'], event)
    ctx['event'] = event
    ctx['request_started'] = False


def begin_request():
    """Consume the worker's reserved attempt, or start a normal HTTP attempt."""
    ctx = _context.get()
    if ctx is None:
        return
    if not (ctx.get('event', {}).get('status') == 'attempted' and not ctx.get('request_started')):
        begin()
    ctx['request_started'] = True


def note(status, task_id='', resume=None):
    ctx = _context.get()
    if not ctx or not ctx.get('event'):
        return
    event = ctx['event']
    event.update(sequence=event['sequence'] + 1, status=status, updated_at=int(time.time()))
    if task_id:
        event['task_id'] = str(task_id)[:200]
        if resume and ctx.get('retrieval'):
            from .recovery import resume_fields
            ctx['retrieval']['resume'] = resume_fields(resume)
    try:
        persist(ctx['owner'], event)
    except ValueError:
        pass  # Never turn successful generation into a resubmission on disk errors.


def response(method, data):
    if not active():
        return
    # Query responses can be provisional. Only the adapter can confirm a
    # terminal failure via task_failed(), after any provider-specific fallback.
    from .apiutil import extract_task_id
    if method.upper() == 'POST':
        note('submitted', extract_task_id(data))


def failed_request(status=0):
    # Network/5xx/invalid JSON may occur after the upstream accepted a request.
    note('failed' if 400 <= status < 500 and status not in (408, 409, 425) else 'unknown')


def snapshot():
    ctx = _context.get()
    return dict(ctx['event']) if ctx and ctx.get('event') else None


def download_event(event, path):
    updated = dict(event, sequence=event['sequence'] + 1, status='completed', updated_at=int(time.time()))
    if 'output_ms' in updated and path:
        from .billing_media import mp4_duration_ms
        updated['output_ms'] = mp4_duration_ms(path) or updated['output_ms']
    return updated


def complete_download(owner, event, path=None):
    """Update the same generation attempt after retrieval, without counting another."""
    updated = download_event(event, path)
    try:
        persist(owner, updated)
    except ValueError:
        pass  # A reporting failure must not turn a saved result into a failed task.
    return updated


@contextmanager
def tracking(assignment, task, reserve=None, run=None):
    if not assignment:
        yield
        return
    units = (getattr(task,'duration',0) or 5) if task.kind=='video' else 1
    retrieval = None
    if run is not None and task.kind == 'video':
        retrieval = dict(batch=run.id, idx=task.idx, dest=task.dest, label=run.label,
                         created=int(run.started), resume={}, public_model=run.cfg.get('_public_model', ''))
    token = _context.set(dict(assignment, provider=task.provider, model=task.model, kind=task.kind,
                              units=units, reserve=reserve, retrieval=retrieval))
    try:
        yield
        event = snapshot()
        if event:
            if 'output_ms' in event:
                from .billing_media import mp4_duration_ms
                _context.get()['event']['output_ms'] = mp4_duration_ms(task.dest)
            note('completed', (task.meta or {}).get('task_id', ''))
    except Exception as exc:
        event = snapshot()
        status = getattr(exc, 'status', 0)
        rejected = (event and event['status']=='attempted' and not event['task_id']
                    and isinstance(status, int) and 400 <= status < 500 and status not in (408, 409, 425))
        # Older YQ adapters validate the catalog and video body before
        # using the tracked HTTP transport. Opaque transports stay unknown.
        from .apiutil import ApiError, TASK_FATAL
        local_validation = (event and event['provider'] == 'yueqi' and not _context.get().get('request_started')
                            and event['status'] == 'attempted' and not event['task_id']
                            and isinstance(exc, ApiError) and exc.kind == TASK_FATAL
                            and not getattr(exc, 'err_code', '') and not status)
        if event and (local_validation or rejected or getattr(exc, 'not_submitted', False) or getattr(exc, 'provider_task_failed', False)
                      or getattr(exc, 'err_code', '') == 'relay_not_submitted'):
            note('failed')
        elif event and event['status'] not in ('failed', 'unknown'):
            note('pending' if event['task_id'] else 'unknown')
        raise
    finally:
        event = snapshot()
        if event:
            task.usage = event
        _context.reset(token)


def _flush(owner):
    with _lock:
        for key, args in list(_unwritten.items()):
            if key[0] == owner:
                persist(owner, *args)


def pending(owner, limit=20):
    _flush(owner)
    with _lock, connection() as db:
        return usage_delivery.pending(db, owner, limit)


def acknowledge(owner, events):
    with _lock, connection() as db:
        usage_delivery.acknowledge(db, owner, events)


def status(owner):
    if not owner:
        return {'pending': 0, 'error': _error}
    try:
        with _lock, connection() as db:
            error = _error
            if any(uid == owner for uid, _ in _unwritten):
                error = '用量记录暂存失败，将在磁盘恢复后补报，请勿退出'
            return usage_delivery.status(db, owner, error)
    except (OSError, sqlite3.Error):
        return {'pending': None, 'error': '用量记录目录不可用'}


def recover_interrupted(owner):
    """After a process restart, never present interrupted attempts as confirmed failures."""
    with _lock, connection() as db:
        usage_delivery.recover(db, owner)
        rows = db.execute("""SELECT payload FROM reports WHERE owner=?
            AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.status') END IN ('attempted','submitted')""", (owner,)).fetchall()
        for row in rows:
            event = json.loads(row[0])
            if event['status'] in ('attempted', 'submitted'):
                event.update(status='pending' if event['task_id'] else 'unknown',
                             sequence=event['sequence']+1, updated_at=int(time.time()))
                db.execute('UPDATE reports SET sequence=?,payload=?,dirty=1 WHERE owner=? AND event_id=?',
                           (event['sequence'], json.dumps(event), owner, event['event_id']))
