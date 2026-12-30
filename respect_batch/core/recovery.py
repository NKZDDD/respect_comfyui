"""Retrieve an accepted video using its original account, task ID and usage event."""
import json
import os
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
import uuid

from . import managed, managed_usage, network, paths, production_diagnostics, provider_relay, providers, task_history
from .apiutil import _check_saved
from .store import LOCK, read_manifest, write_json

_lock = threading.Lock()
_fetching = set()


def resume_fields(info):
    # Only relative adapter query templates and protocol selectors belong on disk.
    out = {key: info[key] for key in ('custom', 'picker', 'provider', 'model')
           if isinstance(info.get(key), str) and re.fullmatch(r'[\w.:-]{1,160}', info[key])}
    for key in ('path', 'content'):
        value = info.get(key)
        if isinstance(value, str) and re.fullmatch(r'/(?!/)[\w/{\}.:%-]{1,300}', value) and '..' not in value:
            out[key] = value
    if info.get('relay_job') is True:
        out['relay_job'] = True
    return out


def _protocol(event, ctx):
    info = ctx.get('resume') or {}
    if info:
        return info
    # Versions through 2026.12.03.1 already kept the ID and Key assignment,
    # but discarded the adapter's resume arguments. Julun has a known query protocol.
    if event['provider'] == 'julun' and re.fullmatch(r'task_[A-Za-z0-9_-]+', event['task_id']):
        return {'custom': 'julun'}
    return {}


def _records(owner, *, event_id='', task_id=''):
    # Drive the query from pending + previously saved tasks, not the entire
    # history. The status predicate matches the outbox partial index.
    sql = """WITH candidates AS (
          SELECT event_id FROM reports WHERE owner=?
          AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.status') END IN ('pending','unknown')
          UNION SELECT event_id FROM retrieval WHERE owner=? AND saved<>'')
        SELECT r.payload,t.context,t.saved FROM candidates c
        CROSS JOIN reports r ON r.owner=? AND r.event_id=c.event_id
        LEFT JOIN retrieval t ON r.owner=t.owner AND r.event_id=t.event_id
        WHERE CASE WHEN json_valid(r.payload) THEN json_extract(r.payload,'$.kind') END='video'
          AND json_extract(r.payload,'$.task_id')<>''"""
    args = [owner, owner, owner]
    if event_id:
        sql += ' AND r.event_id=?'
        args.append(event_id)
    if task_id:
        sql += " AND json_extract(r.payload,'$.task_id')=?"
        args.append(task_id)
    with managed_usage.connection() as db:
        return [(json.loads(event), json.loads(ctx or '{}'), saved or '')
                for event, ctx, saved in db.execute(sql + ' ORDER BY r.rowid DESC LIMIT 100', args)]


def entries(owner, task_id=''):
    with _lock:
        busy = set(_fetching)
    return [dict(event_id=e['event_id'], task_id=e['task_id'], model=e['model'], key_name=e.get('key_name', ''),
                 batch=ctx.get('batch', ''), idx=ctx.get('idx'), started=e.get('started_at'),
                 path=saved if saved and Path(saved).is_file() else '',
                 supported=bool(_protocol(e, ctx)), busy=(owner, e['event_id']) in busy)
            for e, ctx, saved in _records(owner, task_id=task_id.strip())]


def _provider(event, ctx, owner, info, cookie):
    with managed.manager.lock:
        managed.manager.require(cookie)
        if managed.manager.user['id'] != owner:
            raise managed.LoginRequired()
        for item in (managed.manager.profile or {}).get('models', []):
            route = item['route']
            grant = route['_usage']
            if (item['provider'] == event['provider'] and item['kind'] == event['kind']
                    and item['model'] == event['model'] and grant['owner'] == owner
                    and grant['key_id'] == event['key_id'] and grant['assignment_id'] == event['assignment_id']
                    and (not ctx.get('public_model') or ctx['public_model'] == item['id'])):
                if bool(info.get('relay_job')) != provider_relay.route(route['api_key']):
                    raise ValueError('原任务的线路已变更，请恢复原线路再取回')
                provider = providers.build(item['provider'], route['api_key'], route['base_url'],
                                           network.proxy_value(), adapter_sha256=item.get('adapter_sha256', ''))
                if getattr(provider, 'per_account_serial', False):
                    raise ValueError('该适配包使用多账号凭据，请按原任务号在服务商后台取回')
                return provider
    raise ValueError('当前账号缺少原任务的模型或 Key 授权，请刷新后台配置后再试')


def _update_history(owner, event, ctx, dest, live, success):
    rid = ctx.get('batch')
    if not rid:
        return
    status = '完成' if success else '失败'
    if live:
        with live._lock:
            task = next(t for t in live.tasks if t.idx == ctx['idx'])
            task.usage, task.status, task.download_retry = event, status, None
            task.error = '' if success else '服务商确认原任务失败'
            if success:
                task.dest = str(dest)
            task.ended = time.time()
            live.save_history([task])
            c = live.counts()
            live.message = f"完成 {c['完成']}、失败 {c['失败']}。已核对原任务。"
            live.write_manifest()
        return
    manifest = Path(paths.runs_dir()) / rid / 'manifest.json'
    with LOCK:
        doc = read_manifest(str(manifest), {})
        if doc.get('account_id') != owner:
            return
        row = next((t for t in doc['tasks'] if t['idx'] == ctx['idx']), None)
        if not row:
            return
        task = SimpleNamespace(idx=row['idx'], prompt=row['prompt'], kind='video',
                               history_sequence=max(3, row.get('history_sequence', 0)), status=status, download_retry=None)
        run = SimpleNamespace(id=rid, label=ctx['label'], started=ctx['created'], cfg={'_usage': {'owner': owner}})
        task_history.record(run, [task])
        row.update(status=status, history_sequence=task.history_sequence, can_retry_download=False,
                   error='' if success else '服务商确认原任务失败')
        if success:
            row['dest'] = str(dest)
        if isinstance(row.get('usage'), dict):
            row['usage'].update(status=event['status'], sequence=event['sequence'])
        doc['counts'] = {**doc.get('counts', {}), **{s:sum(t.get('status') == s for t in doc['tasks'])
                         for s in ('完成','失败','进行中','待跑','跳过','未发')}}
        if all(t.get('status') in ('完成','失败','跳过','未发') for t in doc['tasks']):
            doc.update(status='已完成', message=f"完成 {doc['counts']['完成']}、失败 {doc['counts']['失败']}。")
        write_json(str(manifest), doc, redact_output=False)  # already a public, redacted manifest


def retrieve(owner, event_id, cookie, runs):
    event_id = str(uuid.UUID(event_id))
    key = (owner, event_id)
    with _lock:
        if key in _fetching:
            raise ValueError('正在取回此任务，请稍后刷新')
        _fetching.add(key)
    try:
        rows = _records(owner, event_id=event_id)
        if not rows:
            raise ValueError('当前账号没有这条待取回的视频记录')
        event, ctx, saved = rows[0]
        if saved and Path(saved).is_file() and event['status'] == 'completed':
            return saved
        live = runs.get(ctx.get('batch'))
        if live and live.status not in ('已完成', '已停止'):
            raise ValueError('原批次仍在运行，请等待结束后取回')
        if live and any(t.idx == ctx['idx'] and t.download_retry for t in live.tasks):
            raise ValueError('请点击原批次任务行的「仅重新下载」')
        info = _protocol(event, ctx)
        if not info or not production_diagnostics.opaque_id(event['task_id']):
            raise ValueError('此任务缺少可用的续查参数，请按原编号向服务商查询')
        provider = _provider(event, ctx, owner, info, cookie)
        # A distinct path per event also survives a crash between download and settlement.
        directory = Path(ctx['dest']).parent if ctx.get('dest') else Path(paths.default_out_dir())
        dest = Path(saved) if saved else directory / '取回' / (event_id + '.mp4')
        dest.parent.mkdir(parents=True, exist_ok=True)
        record = dict(task_id=event['task_id'], model=event['model'], kind='video', resume=info)
        task = SimpleNamespace(usage=event, provider=event['provider'], model=event['model'], refs=[],
                               attempts=1, idx=ctx.get('idx', 1))
        run = SimpleNamespace(id=ctx.get('batch', ''), cfg={'_usage':dict(owner=owner, key_id=event['key_id'],
                                                                         key_name=event.get('key_name', ''))})
        public_error = '原视频暂未取回，请检查联网和输出目录后按原任务号重试'
        try:
            with production_diagnostics.attempt(run, task, reuse_usage=True):
                production_diagnostics.stage('query')
                if not dest.exists():
                    part = dest.with_suffix('.partial.mp4')
                    try:
                        provider.resume(record, str(part), log=lambda *_: None,
                                        cancel=lambda: not managed.manager.matches(cookie))
                        _check_saved(str(part), '原视频任务', extension='.mp4')
                        os.replace(part, dest)
                    except Exception as exc:
                        if getattr(exc, 'provider_task_failed', False) and event['status'] != 'completed':
                            public_error = '服务商已确认原视频生成失败'
                            task.usage = dict(event, status='failed', sequence=event['sequence'] + 1,
                                              updated_at=int(time.time()))
                            _update_history(owner, task.usage, ctx, dest, live, False)
                            managed_usage.persist(owner, task.usage)
                        raise
                    finally:
                        part.unlink(missing_ok=True)
                _check_saved(str(dest), '原视频任务', extension='.mp4')
                if event['status'] != 'completed':
                    updated = managed_usage.download_event(event, str(dest))
                    _update_history(owner, updated, ctx, dest, live, True)
                    managed_usage.persist(owner, updated, saved_path=str(dest))
                    task.usage = updated
        except Exception as exc:
            # Record the original transport/status exception; keep signed URLs out of the UI.
            raise ValueError(public_error) from exc
        return str(dest)
    finally:
        with _lock:
            _fetching.discard(key)
