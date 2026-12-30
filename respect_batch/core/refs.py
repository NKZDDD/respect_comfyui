# -*- coding: utf-8 -*-
"""参考图 → 能发出去的形式。

这一层不能省，也不能一刀切。各家要的形式**互相矛盾**，而给错形式的后果
不是报错，是**参考图被静默丢掉照样出图** —— 图出来了、任务标 ok、
只有脸不是本人。几百张里靠肉眼发现。

三种形式，按服务商自己的声明分派（base.py 里的 ref_mode / url_only_models）：

  needs_bytes   走 multipart，只收真文件字节 —— 给链接会被丢掉（超模图生图、坤鸡 edits）
  needs_url     只收公网链接 —— 给 data URI 会被丢掉（鹤 SD2、一手、智）
  其余          data URI 或链接都行

配了对象存储就一律换成链接：不只是为了 URL-only 那几家，能吃 data URI 的家
请求体也从几 MB 的 base64 缩成一行，快且稳。
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import Future
from typing import Callable

from . import uploader
from .apiutil import ApiError, TASK_FATAL, resolve_ref


class UploadCache:
    """One batch only. Join concurrent uploads without serializing unrelated files."""

    def __init__(self):
        self._lock = threading.Lock()
        self._entries = {}

    def get(self, key, upload):
        with self._lock:
            flight, expires = self._entries.get(key, (None, 0))
            if flight is not None and expires > time.monotonic():
                leader = False
            else:
                flight, leader = Future(), True
                self._entries[key] = (flight, float('inf'))
        if not leader:
            return flight.result()
        try:
            url = upload()
        except BaseException as exc:
            with self._lock:
                self._entries.pop(key, None)
            flight.set_exception(exc)
            raise
        with self._lock:
            self._entries[key] = (flight, time.monotonic() + 600)
        flight.set_result(url)
        return url

    def file(self, path, scope, upload):
        def stamp():
            st = os.stat(path)
            return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

        try:
            version = stamp()
        except OSError:
            return upload()  # Let the uploader handle URLs and invalid paths.
        key = ('file', scope, os.path.normcase(os.path.abspath(path)), version)

        def checked():
            url = upload()
            if stamp() != version:
                raise ApiError('上传期间参考文件发生变化，请检查后重试', kind=TASK_FATAL)
            return url

        return self.get(key, checked)


def upload_config(cfg: dict, provider: str) -> dict:
    """服务商专用上传配置优先，不把一家服务商的图床用于另一家。"""
    specific = (cfg.get("providers", {}).get(provider) or {}).get("upload")
    return dict(specific) if isinstance(specific, dict) else dict(cfg.get("upload") or {})


def rules_for(prov, media: str, override_side: int = 0, override_fmt: str = "") -> tuple:
    """这一家对参考图有什么要求 → `(最长边, 要什么格式)`。

    **没声明就是没要求：不缩、不转、原样发。** 参考图是喂给模型的身份和
    构图来源，压过之后脸就飘，而且日志里看不出来。只有服务商自己在
    capabilities 里声明了 ref_max_side / ref_format 才动它。
    """
    side, fmt = 0, ""
    try:
        cap = prov.capabilities() or {}
        for blk in ((cap.get(media) or {}), cap):
            side = side or int(blk.get("ref_max_side") or 0)
            fmt = fmt or str(blk.get("ref_format") or "")
    except Exception:                                       # noqa: BLE001
        pass
    if override_side:
        side = int(override_side)
    if override_fmt:
        fmt = str(override_fmt)
    return side, fmt


def make_resolver(prov, model: str, media: str, upload_cfg: dict,
                  ref_side: int = 0, ref_fmt: str = "") -> Callable:
    """返回 `resolve(src, log) -> str`。src 可以是本机路径 / http 链接 / data URI。"""
    up = upload_cfg or {}
    have_store = uploader.configured(up) and up.get("mode", "always") != "when_required"
    need_url = prov.needs_url(model, media)
    need_bytes = prov.needs_bytes(model)
    can_url = prov.accepts_url(model, media)
    use_url = need_url or (have_store and can_url)
    uploads = UploadCache()
    scope = ('image', up.get('owner'), up.get('revision'), ref_side, ref_fmt)

    def resolve(src: str, log: Callable = print) -> str:
        src = (src or "").strip()
        if not src:
            return ""
        if src.startswith("data:"):
            # 只收链接的家拿到 data URI 会当没给 —— 这里直接拦，别让它静默降级
            if need_url:
                raise ApiError(
                    f"{prov.name} 的这个模型只收公网链接，你给的是 data URI。"
                    f"改成本机文件路径并配好对象存储（设置 → 参考图上传），"
                    f"或者换一家能直接吃图片内容的。", kind=TASK_FATAL)
            return src
        if src.startswith("http"):
            if need_bytes:
                raise ApiError(
                    f"{prov.name} 的这个模型走 multipart，只收真的文件字节，"
                    f"给链接会被丢掉（图照出、人不对）。请给本机文件路径。",
                    kind=TASK_FATAL)
            return src

        path = os.path.abspath(os.path.expanduser(src))
        # **先验这张图是不是真的图。** 0 字节的文件在三条分支上都过得去：
        # 传上去是个空对象、转 data URI 是段空数据 —— 服务商收到的是
        # "有参考图"，实际什么都没有。
        if not os.path.isfile(path):
            raise ApiError(f"参考图不存在：{path}", kind=TASK_FATAL)
        if os.path.getsize(path) < 512:
            raise ApiError(
                f"参考图是个空文件或者太小，不是一张真的图：{path}"
                f"（{os.path.getsize(path)} 字节）。少一张参考图出来的就不是同一个人，"
                f"所以这一条不出。", kind=TASK_FATAL)

        if need_bytes:
            return path                       # provider 自己读字节塞 multipart
        if not use_url:
            return resolve_ref(path, "", max_side=ref_side, fmt=ref_fmt)
        if up.get('backend') == 'managed':
            return uploads.file(path, scope, lambda: uploader.to_url(
                path, up, max_side=ref_side, fmt=ref_fmt, log=log, uploads=uploads))
        return uploader.to_url(path, up, max_side=ref_side, fmt=ref_fmt, log=log)

    return resolve
