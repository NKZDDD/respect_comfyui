"""Online login and in-memory account configuration for the public batch client."""
import copy
import hashlib
import json
import secrets
import threading
import time
import uuid
from http.cookies import SimpleCookie
from pathlib import Path

import requests

from . import distribution, paths, managed_usage, production_diagnostics, login_diagnostics, task_history

AUTH_URL = 'https://login.respect.chat'
VERSION = '2026.12.21.1'
COOKIE = 'respect_batch_login'


def enabled():
    return distribution.ENABLED and getattr(distribution, 'MANAGED', False)


class LoginRequired(ValueError):
    def __init__(self, message='请先登录', code='login_required', status=401):
        super().__init__(message)
        self.code, self.status = code, status


def build_headers():
    """The release manifest is public registration data, never a secret or login bypass."""
    manifest = Path(paths.PROGRAM_DIR) / 'batch-build.json'
    try:
        data = json.loads(manifest.read_text(encoding='utf-8'))
        name = data['exe']
        if Path(name).name != name or '/' in name or '\\' in name or ':' in name:
            raise ValueError()
        with (manifest.parent / name).open('rb') as fp:
            digest = hashlib.file_digest(fp, 'sha256').hexdigest()
        if data['version'] != VERSION or data['sha256'] != digest:
            raise ValueError()
        return {'X-Studio-Flavor': 'batch', 'X-Studio-Version': VERSION, 'X-Studio-Build': digest,
                'X-Respect-Application': 'batch'}
    except (OSError, ValueError, KeyError, TypeError):
        raise LoginRequired('批量程序版本文件缺失或校验失败，请重新下载安装', 'client_unregistered', 426) from None


class Manager:
    def __init__(self):
        self.lock = threading.RLock()
        self.tokens = None
        self.quota_protocol = False
        self.billing_protocol = False
        self.user = None
        self._diagnostic_owner = None
        self.local_session = ''
        self.profile = None
        self.configs = None
        self.storage = None
        self.adapter_config = None
        self.until = 0
        self._headers = None
        self._recovered = set()
        self._worker_started = False
        self._device = None

    def device_id(self):
        with self.lock:
            if self._device:
                return self._device
            file = Path(paths.data_dir()) / 'login-device.txt'
            file.parent.mkdir(parents=True, exist_ok=True)
            if file.is_file():
                self._device = str(uuid.UUID(file.read_text().strip()))
            else:
                self._device = str(uuid.uuid4())
                file.write_text(self._device, encoding='ascii')
            return self._device

    def post(self, action, body, token=''):
        if action not in ('login', 'verify', 'refresh', 'logout', 'adapters'):
            return self._post(action, body, token)
        request_id = str(uuid.uuid4())
        started = time.monotonic()
        owner = self._diagnostic_owner
        try:
            result = self._post(action, body, token, request_id)
        except LoginRequired as exc:
            exc.request_id = request_id
            category = getattr(exc, 'diagnostic_category', 'validation')
            login_diagnostics.record(owner, action + '.' + login_diagnostics.reason(exc),
                error=True, category=category, status=getattr(exc, 'http_status', 0),
                request_id=request_id, duration_ms=round((time.monotonic()-started)*1000))
            raise
        if action in ('login', 'verify') and isinstance(result.get('user'), dict):
            owner = result['user'].get('id')
        login_diagnostics.record(owner, action, status=200, request_id=request_id,
                                 duration_ms=round((time.monotonic()-started)*1000))
        return result

    def _post(self, action, body, token, request_id=''):
        if self._headers is None:
            self._headers = build_headers()
        headers = dict(self._headers)
        headers['X-Respect-Quota'] = '1'
        headers['X-Respect-Billing'] = '1'
        headers['X-Respect-Relay'] = '1'
        headers["X-Respect-Reference-Routing"] = "1"
        if action == 'usage':
            headers['X-Respect-Usage-Results'] = '1'
        if request_id:
            headers['X-Studio-Request-ID'] = request_id
        if token:
            headers['Authorization'] = 'Bearer ' + token
        status = 0
        try:
            # Match Studio login: inherit system/environment proxy settings.
            with requests.Session() as session:
                payload = {'json': body}
                if action == 'batch-tasks':
                    headers['Content-Type'] = 'application/json'
                    payload = {'data': json.dumps(body,ensure_ascii=False).encode('utf-8')}
                response = session.post(AUTH_URL + '/api/v1/auth/' + action, **payload,
                    headers=headers, timeout=(8, 50 if action in ('relay/catalog', 'relay/reference') else 30), allow_redirects=False)
            status = response.status_code
            payload = response.json()
            if response.status_code != 200:
                error = payload.get('error', {})
                raise LoginRequired(str(error.get('message') or '登录服务返回错误')[:300],
                    str(error.get('code') or 'auth_error'), response.status_code)
            if not isinstance(payload, dict):
                raise ValueError()
            return payload
        except LoginRequired as exc:
            exc.http_status = status
            exc.diagnostic_category = 'authentication' if status in (401, 403) else 'http'
            raise
        except (requests.RequestException, ValueError, AttributeError) as failure:
            exc = LoginRequired('登录服务连接失败，请重试；已发任务不会重新提交', 'auth_unavailable', 503)
            exc.http_status = status
            exc.diagnostic_category = (('http' if status >= 400 else 'validation') if status
                                       else production_diagnostics.error_info(failure)['category'])
            raise exc from None

    def _tokens(self, data):
        if any(not isinstance(data.get(k), str) or not 40 <= len(data[k]) <= 128 for k in ('access_token', 'refresh_token')):
            raise LoginRequired('登录服务未返回有效凭证', 'auth_response_invalid', 503)
        self.tokens = {k: data[k] for k in ('access_token', 'refresh_token')}

    def clear(self, cause='', error=None):
        from . import providers
        with self.lock:
            if cause and self._diagnostic_owner:
                login_diagnostics.ended(login_diagnostics.fingerprint(self.local_session) if self.user else '',
                                        self._diagnostic_owner, cause, error)
            self._diagnostic_owner = None
            self.tokens = self.user = self.profile = self.configs = self.storage = None
            self.adapter_config = None
            if enabled():
                providers.activate_remote({}, '')
            self.local_session = ''
            self.until = 0
            self._diagnostics_retry_at = 0
            self._diagnostics_retry_delay = 0
            self._diagnostics_error = ''

    def login(self, body):
        username, password = body.get('username'), body.get('password')
        if not isinstance(username, str) or not isinstance(password, str) or not username.strip() or not password:
            raise LoginRequired('请填写账号和密码', status=400)
        with self.lock:
            self.clear('new_login')
            result = self.post('login', dict(username=username, password=password,
                device_id=self.device_id(), device_name='Respect 批量客户端'))
            try:
                if isinstance(result.get('user'), dict):
                    self._diagnostic_owner = result['user'].get('id')
                self._tokens(result)
                self.local_session = secrets.token_urlsafe(32)
                self.verify(refresh_models=True)
            except Exception as exc:
                self.clear('login_setup_failed', exc)
                raise
            login_diagnostics.bind(self.local_session, self.user['id'])
            if self.user['id'] not in self._recovered:
                managed_usage.recover_interrupted(self.user['id'])
                self._recovered.add(self.user['id'])
            self.start_sender()
            return self.local_session

    def verify(self, refresh_models=False):
        from . import managed_models, managed_adapters, providers
        with self.lock:
            if not self.tokens:
                raise LoginRequired()
            self.until = 0
            for attempt in range(2):
                try:
                    result = self.post('verify', {'device_id': self.device_id()}, self.tokens['access_token'])
                    break
                except LoginRequired as exc:
                    if exc.code == 'access_expired' and attempt == 0:
                        try:
                            self._tokens(self.post('refresh', dict(device_id=self.device_id(), refresh_token=self.tokens['refresh_token'])))
                        except Exception as failure:
                            self.clear('refresh_failed', failure)  # The server may already have rotated the token.
                            raise
                        continue
                    if exc.status in (401, 403):
                        self.clear('verify_rejected', exc)
                    raise
            if result.get('valid') is not True or not isinstance(result.get('user'), dict) or not result['user'].get('id'):
                raise LoginRequired('登录服务未确认授权', 'auth_response_invalid', 503)
            user = {k: result['user'].get(k) for k in ('id', 'username', 'expires_at')}
            self._diagnostic_owner = user['id']
            configs, storage = result.get('provider_config', {}), result.get('storage_config', {})
            adapter = result.get('adapter_config')
            if (refresh_models or self.profile is None or configs != self.configs or storage != self.storage
                    or adapter != self.adapter_config or user['id'] != (self.user or {}).get('id')):
                try:
                    classes = managed_adapters.install(user['id'], adapter, lambda sha: self.post(
                        'adapters', dict(device_id=self.device_id(), sha256=sha), self.tokens['access_token']))
                    providers.activate_remote(classes, adapter['version'])
                    self.profile = managed_models.build(user['id'], configs, storage)
                    self.profile['adapter'] = dict(version=adapter['version'], sha256=adapter['sha256'])
                    for model in self.profile['models']:
                        model['adapter_sha256'] = adapter['sha256']
                except LoginRequired:
                    self.profile = None
                    raise
                except (ValueError, TypeError, KeyError):
                    self.profile = None
                    raise LoginRequired('后台模型或适配包无法加载，请确认已发布适配包且包含账号所需服务商，再刷新重试', 'configuration_invalid', 503) from None
                self.configs, self.storage = copy.deepcopy(configs), copy.deepcopy(storage)
                self.adapter_config = copy.deepcopy(adapter)
            self.user = user
            self.quota_protocol = result.get('quota_protocol') == 1
            self.billing_protocol = result.get('billing_protocol') == 1
            self.until = time.monotonic() + 60

    def matches(self, cookie):
        value = self.cookie_value(cookie)
        return bool(value and self.local_session) and secrets.compare_digest(value, self.local_session)

    @staticmethod
    def cookie_value(cookie):
        try:
            values = SimpleCookie(cookie or '')
            value = values[COOKIE].value
            return value if value.isascii() and len(value) <= 128 else ''
        except Exception:
            return ''

    def require(self, cookie=None, force=False):
        with self.lock:
            if (cookie is not None and not self.matches(cookie)) or not self.tokens:
                raise LoginRequired()
            if force or time.monotonic() >= self.until:
                self.verify()
            if not self.user or (self.user.get('expires_at') is not None and time.time() >= self.user['expires_at']):
                raise LoginRequired('账号已到期，请联系管理员', 'account_expired', 403)

    def authorize_task(self, assignment):
        with self.lock:
            self.require()
            if self.user['id'] != assignment['owner'] or not any(
                    m['route']['_usage'] == assignment for m in self.profile['models']):
                raise LoginRequired('账号或 Key 授权已变化，尚未提交的任务已停止', 'assignment_changed', 403)

    def _account_request(self, owner, session, action, body):
        # Do not hold the account lock during per-file / per-event I/O.
        # An old response must never authorize work in another session.
        def check():
            if (not self.tokens or not self.user or self.user['id'] != owner
                    or session != self.local_session):
                raise LoginRequired('登录账号已变化，请重新创建任务', 'assignment_changed', 403)

        for attempt in range(2):
            with self.lock:
                check()
                token = self.tokens['access_token']
            try:
                result = self.post(action, body, token)
            except LoginRequired as exc:
                if attempt or exc.code != 'access_expired':
                    raise
                with self.lock:
                    check()
                    if token == self.tokens['access_token']:
                        self.verify()
                continue
            with self.lock:
                check()
            return result

    def reserve_quota(self, owner, event_id, item=None):
        from .apiutil import ApiError, TASK_FATAL
        with self.lock:
            if not self.user or self.user['id'] != owner:
                raise ApiError('账号已变化，请登录原账号后再提交', kind=TASK_FATAL)
            if not self.quota_protocol:
                return
            session, billing = self.local_session, self.billing_protocol
            body = dict(device_id=self.device_id(), event_id=event_id)
            if billing:
                body['item'] = item
        try:
            result = self._account_request(owner, session, 'quota/reserve', body)
        except LoginRequired as exc:
            raise ApiError(str(exc), kind=TASK_FATAL, err_code=exc.code) from None
        if result.get('reserved') is not True or result.get('event_id') != event_id:
            raise ApiError('服务端未确认生成额度，任务尚未提交', kind=TASK_FATAL, err_code='quota_unavailable')
        return billing

    def snapshot(self):
        from . import config
        with self.lock:
            return copy.deepcopy(self.profile) if self.profile else dict(preview=False, managed=True,
                models=[], config=copy.deepcopy(config.DEFAULTS), issues=[])

    def status(self, cookie):
        with self.lock:
            marker = login_diagnostics.fingerprint(self.cookie_value(cookie))
            try:
                self.require(cookie or '')
                return dict(ok=True, authenticated=True, user=dict(self.user), issues=self.profile['issues'],
                            diagnostic_session=marker,
                            adapter=self.profile.get('adapter', {}),
                            usage=managed_usage.status(self.user['id']),
                            task_history_error=getattr(self, 'history_error', ''),
                            diagnostics=dict(production_diagnostics.status(self.user['id']),
                                             error=getattr(self, '_diagnostics_error', '')))
            except LoginRequired as exc:
                login_diagnostics.page(marker, login_diagnostics.reason(exc),
                    request_id=getattr(exc, 'request_id', ''), category=getattr(exc, 'diagnostic_category', 'none'))
                return dict(ok=True, authenticated=False, msg=str(exc), code=exc.code)

    def report_page(self, cookie, body):
        marker = login_diagnostics.fingerprint(self.cookie_value(cookie))
        state, at = body.get('state'), body.get('at')
        if state not in ('ready', 'local_status_unreachable', 'workspace_load_failed') or type(at) is not int:
            raise ValueError('登录页诊断格式无效')
        if marker and body.get('session') == marker:
            now = int(time.time())
            login_diagnostics.page(marker, state, at=min(now, max(0, at)),
                                   category='connection' if state == 'local_status_unreachable' else 'none')

    def logout(self, cookie):
        with self.lock:
            if not self.matches(cookie):
                raise LoginRequired()
            tokens = self.tokens
            try:
                if tokens:
                    self.post('logout', dict(device_id=self.device_id(), refresh_token=tokens['refresh_token']))
            finally:
                self.clear('manual_logout')

    def send_usage(self):
        with self.lock:
            if not self.user or not self.tokens:
                return
            owner, token = self.user['id'], self.tokens['access_token']
            device = self.device_id()
        from . import usage_delivery
        usage_delivery.send(managed_usage, owner, device, lambda body: self.post('usage', body, token))

    def storage_ticket(self, cfg, data, mime):
        return self.sign_storage(cfg, hashlib.sha256(data).hexdigest(), len(data), mime)

    def sign_storage(self, cfg, digest, size, mime):
        with self.lock:
            self.require()
            if self.user['id'] != cfg.get('owner'):
                raise LoginRequired('参考图属于另一个登录账号，请重新创建任务')
            session, owner = self.local_session, self.user['id']
            body = dict(device_id=self.device_id(), revision=cfg.get('revision', ''),
                        sha256=digest, bytes=size, content_type=mime)
        return self._account_request(owner, session, 'storage/sign', body)

    def start_sender(self):
        if self._worker_started:
            return
        self._worker_started = True
        def worker():
            from .usage_delivery import Sender
            sender = Sender()
            while True:
                time.sleep(5)
                try:
                    sender.tick(self)
                except Exception:
                    pass  # Durable records remain pending; never restart generation.
                try:
                    production_diagnostics.send(self)
                except Exception:
                    pass  # Independent of usage delivery and production execution.
        threading.Thread(target=worker, daemon=True, name='batch-usage-upload').start()
        threading.Thread(target=task_history.sender,args=(self,),daemon=True,name='batch-task-history').start()


manager = Manager()
