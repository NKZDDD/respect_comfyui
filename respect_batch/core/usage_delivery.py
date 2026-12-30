"""Outbox protocol shared by the two independently packaged desktops."""
import json
import sqlite3
import time

# Only accessed while holding the outbox lock. The first sender tick can
# overlap a slow /reserve. Such a request does not belong to a past process.
_reserving = set()


_SHARED_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports(
    owner TEXT,event_id TEXT,sequence INTEGER,payload TEXT,dirty INTEGER,PRIMARY KEY(owner,event_id));
CREATE INDEX IF NOT EXISTS usage_dirty ON reports(owner) WHERE dirty=1;
CREATE INDEX IF NOT EXISTS usage_prepared ON reports(owner) WHERE dirty=2;
CREATE TABLE IF NOT EXISTS usage_backoff(
    owner TEXT,event_id TEXT,sequence INTEGER,retry_at INTEGER,reason TEXT,PRIMARY KEY(owner,event_id));
"""
_BATCH_SCHEMA = """
CREATE INDEX IF NOT EXISTS usage_open ON reports(owner)
    WHERE CASE WHEN json_valid(payload) THEN json_extract(payload,'$.status') END IN ('attempted','submitted');
CREATE TABLE IF NOT EXISTS retrieval(
    owner TEXT,event_id TEXT,context TEXT NOT NULL,saved TEXT NOT NULL DEFAULT '',PRIMARY KEY(owner,event_id));
CREATE INDEX IF NOT EXISTS usage_retrievable ON reports(owner,event_id)
    WHERE CASE WHEN json_valid(payload) THEN json_extract(payload,'$.status') END IN ('pending','unknown');
CREATE INDEX IF NOT EXISTS retrieval_saved ON retrieval(owner,event_id) WHERE saved<>'';
"""


def initialize(db, *, batch=False):
    # The outbox may also contain diagnostics. Probe only our own schema and
    # create it atomically once instead of re-running DDL for each event.
    names = ('reports', 'usage_dirty', 'usage_prepared', 'usage_backoff')
    if batch:
        names += ('usage_open', 'retrieval', 'usage_retrievable', 'retrieval_saved')
    marks = ','.join('?' for _ in names)
    if db.execute(f'SELECT COUNT(*) FROM sqlite_master WHERE name IN ({marks})', names).fetchone()[0] == len(names):
        return
    db.executescript('BEGIN IMMEDIATE;' + _SHARED_SCHEMA + (_BATCH_SCHEMA if batch else '') + 'COMMIT;')


def reserve(store, owner, event, callback, item):
    """Only publish an attempt after the server and the local journal agree.

    dirty=2 holds a compensating not-sent receipt. A crash before the promotion
    can never have sent a generation. The conditional promotion also fences a
    concurrent restart recovering the same journal.
    """
    key = owner, event['event_id']
    with store._lock:
        _reserving.add(key)
    try:
        return _reserve(store, key, event, callback, item)
    finally:
        with store._lock:
            _reserving.discard(key)


def _reserve(store, key, event, callback, item):
    unsent = json.dumps(dict(event, status='failed'))
    with store._lock, store.connection() as db:
        db.execute('INSERT INTO reports VALUES(?,?,1,?,2)', (*key, unsent))
    try:
        billed = callback(*key, item)
        if billed and event['kind'] == 'video':
            event['output_ms'] = None
        with store._lock, store.connection() as db:
            promoted = db.execute('UPDATE reports SET payload=?,dirty=1 WHERE owner=? AND event_id=? AND dirty=2',
                                  (json.dumps(event), *key))
            if not promoted.rowcount:
                raise sqlite3.OperationalError('reservation superseded')
        return billed
    except Exception as exc:
        # Only a definite refusal can be removed without a compensating report.
        denied = getattr(exc, 'err_code', '') in (
            'quota_exhausted', 'money_exhausted', 'price_missing', 'billing_client_required',
            'quota_event_closed', 'billing_conflict', 'billing_item_invalid')
        with store._lock, store.connection() as db:
            action = 'DELETE FROM reports' if denied else 'UPDATE reports SET dirty=1'
            db.execute(action + ' WHERE owner=? AND event_id=? AND dirty=2', key)
        raise


def recover(db, owner):
    for (eid,) in db.execute('SELECT event_id FROM reports WHERE owner=? AND dirty=2', (owner,)).fetchall():
        if (owner, eid) not in _reserving:
            db.execute('UPDATE reports SET dirty=1 WHERE owner=? AND event_id=? AND dirty=2', (owner, eid))


def pending(db, owner, limit):
    rows = db.execute('''SELECT r.payload,r.event_id,r.sequence FROM reports r WHERE r.owner=? AND r.dirty=1 AND NOT EXISTS(
        SELECT 1 FROM usage_backoff b WHERE b.owner=r.owner AND b.event_id=r.event_id
          AND b.sequence=r.sequence AND b.retry_at>?)
        ORDER BY r.rowid LIMIT ?''', (owner, int(time.time()), limit))
    result = []
    for raw, eid, seq in rows.fetchall():
        try:
            event = json.loads(raw)
            if isinstance(event, dict) and event.get('event_id') == eid and event.get('sequence') == seq:
                result.append(event)
                continue
        except (TypeError, ValueError, RecursionError):
            pass
        # Quarantine damaged local records; never discard the original evidence.
        db.execute('INSERT OR REPLACE INTO usage_backoff VALUES(?,?,?,?,?)',
                   (owner, eid, seq, int(time.time()) + 300, 'invalid_local_record'))
    return result


def status(db, owner, error):
    total = db.execute('SELECT COUNT(*) FROM reports WHERE owner=? AND dirty=1', (owner,)).fetchone()[0]
    deferred = db.execute('''SELECT COUNT(*) FROM usage_backoff b JOIN reports r USING(owner,event_id,sequence)
        WHERE b.owner=? AND r.dirty=1''', (owner,)).fetchone()[0]
    if deferred:
        error = error or f'{deferred} 条用量记录异常，已单独保留并定时重试，请管理员核对'
    return dict(pending=total, error=error)


def postpone(store, owner, event, reason):
    with store._lock, store.connection() as db:
        db.execute('''INSERT OR REPLACE INTO usage_backoff
            SELECT owner,event_id,sequence,?,? FROM reports
            WHERE owner=? AND event_id=? AND sequence=? AND dirty=1''',
            (int(time.time()) + 300, reason, owner, event['event_id'], event['sequence']))


def acknowledge(db, owner, events):
    for e in events:
        key = owner, e['event_id'], e['sequence']
        db.execute('UPDATE reports SET dirty=0 WHERE owner=? AND event_id=? AND sequence=?', key)
        db.execute('DELETE FROM usage_backoff WHERE owner=? AND event_id=? AND sequence<=?', key)


class Sender:
    """Back off the usage lane alone. Never block diagnostics or force a login."""
    def __init__(self):
        self.session = None
        self.failures = 0
        self.retry_at = 0

    def tick(self, manager):
        session = ((manager.user or {}).get('id'), getattr(manager, 'generation', None),
                   getattr(manager, 'local_session', None))
        if session != self.session:
            self.session, self.failures, self.retry_at = session, 0, 0
        if not session[0] or time.monotonic() < self.retry_at:
            return
        try:
            manager.send_usage()
        except Exception as exc:
            self.failures = min(6, self.failures + 1)
            delay = min(120, 5 * 2**self.failures)
            if getattr(exc, 'status', None) in (401, 403, 429):
                delay = max(30, delay)
            self.retry_at = time.monotonic() + delay
            return
        self.failures, self.retry_at = 0, 0


def send(store, owner, device, post):
    """Split only record-level errors. Never split on expired auth, 429, or outages."""
    def deliver(events):
        if not events:
            return
        body = dict(device_id=device, events=events)
        if len(json.dumps(body).encode()) > 14000:
            reason = 'payload_too_large'
        else:
            try:
                reply = post(body)
            except Exception as exc:
                code = getattr(exc, 'code', '')
                if (code != 'usage_conflict' and getattr(exc, 'status', None) not in (413, 422)
                        and not (getattr(exc, 'status', None) == 400 and code in ('invalid_request','validation_error'))):
                    raise
                reason = 'usage_conflict' if code == 'usage_conflict' else 'invalid_record'
            else:
                ids = [e['event_id'] for e in events]
                accepted = reply.get('accepted', [])
                rejected = reply.get('rejected', [])
                if (not isinstance(accepted, list) or not isinstance(rejected, list)
                        or not all(isinstance(i, str) for i in accepted + rejected)
                        or sorted(accepted + rejected) != sorted(ids)
                        or len(set(ids)) != len(ids)):
                    return
                good = [e for e in events if e['event_id'] in accepted]
                if good:
                    store.acknowledge(owner, good)
                for event in events:
                    if event['event_id'] in rejected:
                        postpone(store, owner, event, 'usage_conflict')
                return
        if len(events) == 1:
            postpone(store, owner, events[0], reason)
            return
        mid = len(events) // 2
        deliver(events[:mid])
        deliver(events[mid:])
    deliver(store.pending(owner))
