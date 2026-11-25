"""Prepare client-side reference PUTs without exposing signed URLs in errors."""
import base64
import hashlib

import requests

from .apiutil import ApiError, TASK_FATAL

MAX_BYTES = 25 * 1024 * 1024


def proxies(value):
    if value and value.lower() in ("direct", "off", "none", "直连", "关闭"):
        return {"http": "", "https": ""}
    return {"http": value, "https": value} if value else None


def reference_data(ref, proxy):
    try:
        if ref.startswith("https://"):
            with requests.get(ref, proxies=proxies(proxy), stream=True, timeout=(15, 90)) as response:
                response.raise_for_status()
                raw = bytearray()
                for block in response.iter_content(65536):
                    raw.extend(block)
                    if len(raw) > MAX_BYTES:
                        raise ValueError()
        else:
            header, encoded = ref.split(",", 1)
            if not header.startswith("data:image/") or not header.endswith(";base64") or len(encoded) > 4*((MAX_BYTES+2)//3):
                raise ValueError()
            raw = base64.b64decode(encoded, validate=True)
        if not 0 < len(raw) <= MAX_BYTES:
            raise ValueError()
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif raw.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
            mime = "image/webp"
        elif raw.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
        else:
            raise ValueError()
        return raw, dict(bytes=len(raw), content_type=mime, digest=hashlib.sha256(raw).hexdigest(),
                         md5=base64.b64encode(hashlib.md5(raw).digest()).decode("ascii"))
    except (requests.RequestException, ValueError, OSError):
        raise ApiError("无法读取参考图，请检查图片格式、大小及来源，尚未提交生成", kind=TASK_FATAL) from None


def put_reference(ticket, data, proxy):
    try:
        with requests.put(ticket["upload_url"], data=data, headers=ticket["headers"],
                          proxies=proxies(proxy), timeout=(120, 180), allow_redirects=False) as response:
            if not 200 <= response.status_code < 300:
                raise ApiError(f"参考图上传失败（HTTP {response.status_code}），尚未提交生成", kind=TASK_FATAL)
    except requests.RequestException as exc:
        raise ApiError(f"客户机上传参考图失败（{type(exc).__name__}），尚未提交生成", kind=TASK_FATAL) from None
