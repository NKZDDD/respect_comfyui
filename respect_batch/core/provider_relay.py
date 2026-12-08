"""Client for authenticated provider relay protocol 1 (shared by Studio and Batch)."""

import base64
import hashlib
import json
import mimetypes
import os
import time
from pathlib import Path

from . import relay_transport, submitted
from .apiutil import TASK_FATAL, ApiError, _atomic_output, _check_saved

PREFIX = "respect-relay-v1|"
CHUNK = 512 * 1024


def route(key):
    return isinstance(key, str) and key.startswith(PREFIX)


def reference_rules(key):
    parts = key.split("|")
    return json.loads(base64.urlsafe_b64decode(parts[5])) if len(parts) > 5 else {}


def ticket(pid, key):
    _, owner, kid, revision, field = key.split("|")[:5]
    return owner, {"provider": pid, "key_id": kid, "revision": revision, "field": field}


def catalog(pid, key):
    owner, params = ticket(pid, key)
    try:
        response = relay_transport.call(owner, "catalog", params)
        rows = response["rows"]
        names = sorted({r["id"] for r in rows})
        return {
            "ok": bool(names),
            "models": names,
            "rows": rows,
            "strict": response.get("strict", False),
            "msg": "服务器已读取模型目录" if names else "服务器返回空模型目录",
        }
    except Exception:  # noqa: BLE001 - one provider's catalogue failure is non-fatal
        return {
            "ok": False,
            "models": [],
            "rows": [],
            "msg": "服务器读取模型目录失败，请检查该服务商的授权与线路",
        }


def catalogs(pid, keys):
    results = [catalog(pid, key) for key in dict.fromkeys(keys)]
    if len(results) == 1:
        return results[0]
    rows = {r["id"]: r for result in results for r in result["rows"]}
    return {
        "ok": bool(rows),
        "models": sorted(rows),
        "rows": list(rows.values()),
        "partial": any(not r["ok"] for r in results),
        "strict": all(r.get("strict") for r in results),
        "msg": "已合并服务器返回的模型目录" if rows else results[0]["msg"],
    }


def inline(ref):
    if ref.startswith(("http://", "https://", "data:")):
        return ref
    path = Path(ref)
    mime = mimetypes.guess_type(path.name)[0]
    if not mime or not mime.startswith("image/"):
        from PIL import Image

        with Image.open(path) as image:
            mime = Image.MIME.get(image.format)
    if not mime:
        raise ApiError("无法识别参考图片格式", kind=TASK_FATAL)
    return "data:" + mime + ";base64," + base64.b64encode(path.read_bytes()).decode()


class Result:
    def __init__(self, owner):
        self.owner = owner

    def save_item(self, job, dest, log=print):
        try:
            with _atomic_output(dest) as part:
                with open(part, "wb") as out:
                    offset = 0
                    while True:
                        chunk = relay_transport.call(self.owner, "read", {"job": job, "offset": offset})
                        data = base64.b64decode(chunk["data"], validate=True)
                        out.write(data)
                        offset += len(data)
                        if offset == chunk["total"] and offset:
                            break
                        if not data or offset > chunk["total"]:
                            raise ValueError("invalid result length")
                _check_saved(part, "relay", extension=os.path.splitext(dest)[1].lower())
        except Exception as exc:
            err = ApiError(
                "转发结果已生成，下载中断。请仅重新下载原任务。",
                kind=TASK_FATAL,
                err_code="result_download_failed",
            )
            err.download_retry = (self, job)
            raise err from exc


def retrieve(owner, job, dest, cancel=None, poll_interval=5, poll_timeout=2400, log=print):
    deadline = time.monotonic() + poll_timeout
    while time.monotonic() < deadline and not (cancel and cancel()):
        try:
            state = relay_transport.call(owner, "status", {"job": job})["state"]
        except Exception as exc:
            raise ApiError(
                f"暂时无法查询转发任务 {job}，请按原任务编号取回",
                kind=TASK_FATAL,
                err_code="submitted_pending",
            ) from exc
        if state == "ready":
            Result(owner).save_item(job, dest, log)
            return {"task_id": job, "source": "server_relay"}
        if state == "failed":
            submitted.discard()
            err = ApiError("服务商明确拒绝了原转发任务", kind=TASK_FATAL, err_code="relay_rejected")
            err.provider_task_failed = True
            raise err
        if state in ("unknown", "upload"):
            break
        time.sleep(max(1, min(poll_interval, 10)))
    raise ApiError(
        f"转发任务 {job} 结果待确认，请按原编号查询",
        kind=TASK_FATAL,
        err_code="submitted_pending",
    )


class Relay:
    per_account_serial = False  # Credentials and upstream concurrency belong to the server.

    def __init__(self, cls, key, proxy=""):
        self.adapter = cls()
        self.proxy = proxy
        self.reference_rules = reference_rules(key)
        self.owner, self.params = ticket(cls.id, key)

    def needs_url(self, model="", media="image"):
        return model not in self.reference_rules and self.adapter.needs_url(model, media)

    def accepts_url(self, model="", media="image"):
        return model not in self.reference_rules and self.adapter.accepts_url(model, media)

    def needs_bytes(self, model=""):
        return model not in self.reference_rules and self.adapter.needs_bytes(model)

    def __getattr__(self, name):
        return getattr(self.adapter, name)

    def generate(
        self,
        kind,
        task,
        dest,
        log=print,
        cancel=None,
        poll_interval=5,
        poll_timeout=2400,
    ):
        job = relay_transport.event_id()
        log(f"服务器转发任务编号：{job}")
        def call(action, **fields):
            return relay_transport.call(self.owner, action, dict(job=job, **fields))

        try:
            mode = self.reference_rules.get(task.model, "auto")
            if task.refs and mode.endswith("_r2") and not self.adapter.accepts_url(task.model, kind):
                raise ApiError("此模型的适配器不接收自有 R2 图片链接，请管理员调整参考图线路", kind=TASK_FATAL)
            payload = dict(vars(task), refs=[inline(r) for r in task.refs])
            videos = []
            manifest = []
            if mode == "server_r2" and task.extra.get("video_refs"):
                from .assets import MAX_VIDEO_BYTES, VIDEO_MIME
                for ref in task.extra["video_refs"]:
                    path = Path(ref)
                    mime = VIDEO_MIME.get(path.suffix.lower())
                    size = path.stat().st_size
                    if not mime or not 0 < size <= MAX_VIDEO_BYTES:
                        raise ApiError("参考视频格式或大小不符合素材 R2 限制", kind=TASK_FATAL)
                    digest = hashlib.sha256()
                    with path.open("rb") as stream:
                        for block in iter(lambda: stream.read(CHUNK), b""):
                            digest.update(block)
                    manifest.append(dict(mime=mime, size=size, digest=digest.hexdigest()))
                    videos.append(path)
                payload["extra"] = dict(task.extra, video_refs=["relay-video:" + v["digest"] for v in manifest])
            uploads = []
            if mode in ("client_native", "client_r2"):
                from .relay_ref_upload import reference_data
                for slot, ref in enumerate(payload["refs"]):
                    if mode == "client_r2" and ref.startswith("https://"):
                        continue  # Validated against this account's managed R2 prefix at submit.
                    data, metadata = reference_data(ref, self.proxy)
                    payload["refs"][slot] = "relay-ref:" + metadata["digest"]
                    uploads.append((slot, data, metadata))
            raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
            if len(raw) > 160 * 1024 * 1024:
                raise ApiError("转发任务及参考素材超过 160 MiB，尚未提交生成", kind=TASK_FATAL)
            reply = call(
                "open",
                **self.params,
                **({"reference_mode": mode} if mode != "auto" else {}),
                kind=kind,
                model=task.model,
                checksum=hashlib.sha256(raw).hexdigest(),
                **({"videos": manifest} if manifest else {}),
            )
            if reply["state"] == "upload":
                for slot, path in enumerate(videos):
                    with path.open("rb") as stream:
                        offset = 0
                        for block in iter(lambda: stream.read(CHUNK), b""):
                            if cancel and cancel():
                                raise ApiError("参考视频上传已取消，尚未提交生成", kind=TASK_FATAL)
                            call("part", video_slot=slot, offset=offset, data=base64.b64encode(block).decode())
                            offset += len(block)
                for slot, data, metadata in uploads:
                    from .relay_ref_upload import put_reference
                    if cancel and cancel():
                        raise ApiError("参考图上传已取消，尚未提交生成", kind=TASK_FATAL)
                    log(f"由客户机上传第 {slot + 1} 张参考图")
                    deadline = time.monotonic() + 90
                    while True:
                        try:
                            ticket_data = call("reference", slot=slot, **metadata)
                            break
                        except Exception as exc:
                            if getattr(exc, "code", "") != "relay_busy" or time.monotonic() >= deadline or (cancel and cancel()):
                                raise
                            time.sleep(2)
                    put_reference(ticket_data, data, self.proxy)
                for offset in range(0, len(raw), CHUNK):
                    if cancel and cancel():
                        raise ApiError("转发已停止，尚未生成", kind=TASK_FATAL)
                    data = base64.b64encode(raw[offset : offset + CHUNK]).decode()
                    call("part", offset=offset, data=data)
        except ApiError as exc:
            submitted.discard()
            exc.not_submitted = True
            raise
        except Exception as exc:
            if getattr(exc, "code", "") in ("relay_conflict", "already_submitted"):
                raise ApiError(
                    "已有同编号转发任务，请先核对原任务",
                    kind=TASK_FATAL,
                    err_code="submitted_pending",
                ) from exc
            submitted.discard()
            raise ApiError(
                f"转发准备失败，此次尚未提交生成：{exc}",
                kind=TASK_FATAL,
                err_code="relay_not_submitted",
            ) from exc
        # Record before submit: a lost acknowledgement must never create a new job.
        submitted.remember(job, relay_job=True, owner=self.owner)
        if reply["state"] == "upload":
            deadline = time.monotonic() + poll_timeout
            while True:
                try:
                    call("submit")
                    break
                except Exception as exc:
                    if (
                        getattr(exc, "code", "") == "relay_busy"
                        and time.monotonic() < deadline
                        and not (cancel and cancel())
                    ):
                        time.sleep(3)
                        continue
                    code = getattr(exc, "code", "")
                    if code in (
                        "route_changed",
                        "assignment_changed",
                        "relay_payload",
                        "reference_mode",
                        "storage_denied",
                        "storage_sign_failed",
                        "quota_exhausted",
                        "money_exhausted",
                        "price_missing",
                        "billing_client_required",
                        "billing_item_invalid",
                        "relay_busy",
                        "relay_unavailable",
                        "quota_event_closed",
                    ):
                        submitted.discard()
                        error = ApiError(str(exc), kind=TASK_FATAL, err_code=code)
                        error.not_submitted = code != "quota_event_closed"
                        raise error from exc
                    raise ApiError(str(exc), kind=TASK_FATAL, err_code="submitted_pending") from exc
        return retrieve(self.owner, job, dest, cancel, poll_interval, poll_timeout, log)

    def generate_image(self, task, dest, **kw):
        return self.generate("image", task, dest, **kw)

    def generate_video(self, task, dest, **kw):
        return self.generate("video", task, dest, **kw)

    def resume(self, record, dest, **kw):
        if not record.get("resume", {}).get("relay_job"):
            raise ApiError(
                "这条旧任务由直连提交。请从原服务商取回，或恢复原直连线路后续查。",
                kind=TASK_FATAL,
                err_code="submitted_pending",
            )
        return retrieve(self.owner, record["task_id"], dest, **kw)
