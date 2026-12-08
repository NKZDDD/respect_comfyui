"""发行版模型目录和请求边界；凭据只由编译后的 distribution 模块提供。"""
from __future__ import annotations

import copy
import json
import re
from urllib.parse import quote, urlsplit

from . import distribution

OPTION_KEYS = ("sizes", "default_size", "ratios", "default_ratio", "durations",
               "default_duration", "resolutions", "default_resolution", "max_video_refs", "max_audio_refs",
               "supports_audio_refs", "supports_video_refs", "min_refs", "max_refs", "ref_mode", "video_upload_route")
TASK_KEYS = {"model", "kind", "provider", "tasks", "refs", "ref_slots", "ref_pick_mode",
             "size", "ratio", "duration", "resolution", "repeat", "concurrency",
             "max_retry", "skip_existing", "out_dir", "video_refs", "audio_refs"}


def catalog() -> list:
    return distribution.profile()["models"]


def public_boot() -> dict:
    from . import config, paths, refs, uploader
    cfg = config.load()
    profile = distribution.profile()
    incomplete = bool(profile.get('managed') and profile.get('issues'))
    caps = {"id": "preset", "name": "Respect", "supports": []}
    for kind in ("image", "video"):
        rows = [r for r in profile['models'] if r["kind"] == kind]
        # A failed discovery does not mean the account lost that production mode.
        # Keep the entry visible without restoring stale or unapproved routes.
        if not rows and not incomplete:
            continue
        caps["supports"].append(kind)
        caps[kind] = {"models": [r["id"] for r in rows], "default_model": rows[0]["id"] if rows else '',
                      "model_labels": {r["id"]: r["label"] for r in rows},
                      "model_options": {r["id"]: {**{k: v for k, v in r["options"].items()
                                                if k in OPTION_KEYS},
                          "upload_ready": uploader.configured(refs.upload_config(cfg, r["provider"])),
                          "upload_warning": uploader.unavailable_reason(refs.upload_config(cfg, r["provider"]))}
                          for r in rows}}
        if not rows:
            name = '图片' if kind == 'image' else '视频'
            caps[kind]['empty_message'] = f'暂无可用{name}模型。模型目录未完整加载，请检查上方提示，再点击“刷新后台配置与模型”。'
    return {"ok": True, "distribution": True, "preview": bool(profile.get("preview")),
            "providers": [caps], "templates": [],
            "config": {"providers": {"preset": {"api_key": "configured"}},
                       "video_upload_upgrade": (cfg.get("upload") or {}).get("backend") == "managed" and not (cfg.get("upload") or {}).get("max_video_bytes"),
                       "relay_video_parts": bool((cfg.get("upload") or {}).get("relay_video_parts")),
                       "defaults": cfg["defaults"], "limits": {"global": cfg["limits"]["global"]}},
            "default_out_dir": paths.default_out_dir(), "data_dir": "",
            "upload_ready": uploader.configured(cfg.get("upload")),
            "upload_warning": uploader.unavailable_reason(cfg.get("upload"))}


def prepare(raw: dict) -> tuple[dict, dict]:
    """在任何凭据解析或网络调用前，把公开模型选项转换成唯一批准的路由。"""
    from . import assets, config, refs
    if distribution.profile().get("preview"):
        raise ValueError("这是待配置的预览版，请联系管理员提供正式发行包")
    if set(raw) - TASK_KEYS:
        raise ValueError("发行版不接受自定义服务商、接口地址或高级调用字段")
    if raw.get("provider") not in (None, "", "preset"):
        raise ValueError("发行版只能使用预设模型")
    item = next((r for r in catalog() if r["id"] == raw.get("model")), None)
    if item is None or raw.get("kind", item["kind"]) != item["kind"]:
        raise ValueError("这个模型不在发行版开放清单中")
    cfg = config.load()
    if item.get('route'):
        cfg['providers'][item['provider']] = copy.deepcopy(item['route'])
    if item.get('adapter_sha256'):
        cfg['_adapter_sha256'] = item['adapter_sha256']
    pc = cfg["providers"][item["provider"]]
    if not pc.get("api_key"):
        raise ValueError("这是待配置的预览版，请联系管理员提供正式发行包")
    out = copy.deepcopy(raw)
    rows = out.get("tasks")
    if not isinstance(rows, list) or not rows:
        raise ValueError("至少填写一条任务")

    def check_refs(refs, extensions=assets.OK_EXT):
        from pathlib import Path
        if not isinstance(refs, list) or any(not isinstance(r, str) or not assets.readable(r)
                                            or Path(r).suffix.lower() not in extensions for r in refs):
            raise ValueError("参考图须通过本程序的图片或文件夹入口导入")

    shared = out.get("refs", [])
    check_refs(shared)
    pools = out.get("ref_slots", [])
    if not isinstance(pools, list):
        raise ValueError("素材库格式不正确")
    for pool in pools:
        check_refs(pool)
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"prompt", "refs", "output_folder"}:
            raise ValueError("任务格式不正确")
        if not isinstance(row.get("prompt"), str):
            raise ValueError("提示词必须是文字")
        check_refs(row.get("refs", []))
    opts = item["options"]
    audios = out.get("audio_refs", [])
    check_refs(audios, assets.AUDIO_MIME)
    if audios:
        cap = opts.get("max_audio_refs")
        if item["kind"] != "video" or (cap is None and not opts.get("supports_audio_refs")) or (cap is not None and len(audios) > cap):
            raise ValueError("当前模型不支持该数量的参考音频")
        storage = cfg.get("upload") or {}
        from . import uploader
        if not uploader.configured(storage) or storage.get("backend") == "aicopy":
            raise ValueError("参考音频需要可用的对象存储，请检查账号的 R2 上传授权")
    videos = out.get("video_refs", [])
    check_refs(videos, assets.VIDEO_EXT)
    if videos:
        from . import uploader
        cap = opts.get("max_video_refs")
        if item["kind"] != "video" or (cap is None and not opts.get("supports_video_refs")) or (cap is not None and len(videos) > cap):
            raise ValueError("当前模型不支持该数量的参考视频")
        if opts.get("video_upload_route") in ("auto", "client_native"):
            raise ValueError("该服务商的视频需走 R2，请管理员选择素材上传线路并刷新配置")
        storage = cfg.get("upload") or {}
        if not uploader.configured(storage) or storage.get("backend") == "aicopy":
            raise ValueError("参考视频需要可用的对象存储，请检查账号的 R2 上传授权")
        if storage.get("backend") == "managed" and (not storage.get("max_video_bytes")
                or (opts.get("video_upload_route") == "server_r2" and not storage.get("relay_video_parts"))):
            raise ValueError("请管理员升级服务端以支持参考视频，然后刷新后台配置与模型")
    for key, choices in (("size", "sizes"), ("ratio", "ratios"),
                         ("duration", "durations"), ("resolution", "resolutions")):
        value = out.get(key)
        if value in (None, "", 0) and opts.get(choices):
            value = opts.get('default_' + key) or opts[choices][0]
            out[key] = value
        if value not in (None, "", 0) and (key not in ("duration",) and not isinstance(value, str)):
            raise ValueError("模型参数格式不正确")
        if value not in (None, "", 0) and str(value) not in [str(v) for v in opts.get(choices, [])]:
            raise ValueError(f"当前模型不支持这个{dict(size='尺寸', ratio='比例', duration='时长', resolution='分辨率')[key]}")
    max_refs = opts.get("max_refs")
    pool_count = sum(bool(pool) for pool in pools)
    if any(len(set(shared + row.get("refs", []))) + pool_count < opts.get("min_refs", 0)
           for row in rows):
        raise ValueError("当前模型每条任务需要一张首帧参考图")
    if max_refs is not None and any(len(set(shared + row.get("refs", []))) + pool_count > max_refs
                                    for row in rows):
        raise ValueError(f"当前模型每条最多 {max_refs} 张参考图，请减少参考图或素材库")
    if (shared or pool_count or any(r.get("refs") for r in rows)) and opts.get("ref_mode") == "url":
        from .uploader import configured, unavailable_reason
        if not configured(refs.upload_config(cfg, item["provider"])):
            raise ValueError(unavailable_reason(refs.upload_config(cfg, item["provider"])))
    defaults = cfg["defaults"]
    out.update(provider=item["provider"], model=item["model"], kind=item["kind"])
    out["concurrency"] = max(1, int(raw.get("concurrency") or defaults["concurrency"]))
    # 发行默认值只负责预填。单批运行时，全局闸门跟随用户选的并发，
    # 避免线程池已经放开、实际调用仍被封装时的 4 路挡住。
    cfg.setdefault("limits", {})["global"] = out["concurrency"]
    out["max_retry"] = max(0, min(int(raw.get("max_retry", defaults["max_retry"])), defaults["max_retry"]))
    out["repeat"] = max(1, min(int(raw.get("repeat") or 1), 500))
    for key in ("timeout", "skip_existing", "out_dir"):
        out.setdefault(key, defaults[key])
    out["poll_timeout"] = defaults["poll_timeout_image" if item["kind"] == "image" else "poll_timeout_video"]
    if cfg['providers'][item['provider']].get('_usage'):
        cfg['_usage'] = copy.deepcopy(cfg['providers'][item['provider']]['_usage'])
    return out, cfg


def redact(value, profile=None):
    """输出到页面和记录前，隐藏凭据、上游标识和原始响应。"""
    if not distribution.ENABLED:
        return value
    profile = profile or distribution.profile()
    routes = list(profile['config']['providers'].values()) + [m['route'] for m in profile['models'] if m.get('route')]
    secrets = [p.get("api_key", "") for p in routes]
    upload = profile["config"].get("upload", {})
    secrets += [upload.get(k, "") for k in ("access_key", "secret_key")]
    private_names = set(profile.get("private_names", []))
    private_names.update(profile["config"]["providers"])
    for pc in [upload, *routes]:
        for key in ("endpoint", "public_base_url", "base_url"):
            host = urlsplit(pc.get(key, "")).hostname
            if host:
                private_names.add(host)
    model_labels = {row["model"]: row["label"] for row in profile["models"]}
    hidden_fields = {"api_key", "access_key", "secret_key", "proxy", "base_url",
                     "endpoint", "public_base_url", "bucket", "region", "meta",
                     "source", "raw", "response", "headers", "authorization",
                     "per_provider_limit", "per_provider_inflight", "_usage", "route", "adapter_sha256", "_adapter_sha256"}

    user_fields = {"prompt", "path", "dest", "manifest", "out_dir", "output_dirs", "refs", "ref_slots", "name"}

    def clean(v, hide_source=True):
        if isinstance(v, dict):
            result = {}
            for k, x in v.items():
                if str(k).lower() in hidden_fields:
                    continue
                if k == 'provider':
                    result[k] = 'Respect'
                elif k == 'model' and isinstance(x, str):
                    result[k] = model_labels.get(x, clean(x))
                elif k in ('video_refs', 'audio_refs') and isinstance(x, list):
                    from . import assets
                    # Local cache filenames are part of the submitted inputs, including vendor names.
                    result[k] = [clean(ref, not (isinstance(ref, str) and '://' not in ref
                                                 and not ref.startswith(('data:', '//', '\\\\'))
                                                 and assets.readable(ref))) for ref in x]
                else:
                    result[k] = clean(x, hide_source and k not in user_fields)
            return result
        if isinstance(v, (list, tuple)):
            return [clean(x, hide_source) for x in v]
        if isinstance(v, str):
            for secret in secrets:
                if secret:
                    for form in (secret, quote(secret, safe=""), json.dumps(secret)[1:-1]):
                        v = v.replace(form, "[凭据已隐藏]")
            v = re.sub(r"(?i)(Bearer\s+)\S+", r"\1[凭据已隐藏]", v)
            if hide_source:
                v = re.sub(r'https?://[^\s<>"\']+', '[服务链接]', v, flags=re.I)
                for name in sorted(private_names, key=len, reverse=True):
                    if name:
                        pattern = (r"(?<![a-zA-Z0-9])" + re.escape(name) + r"(?![a-zA-Z0-9])"
                                   if name.isascii() else re.escape(name))
                        v = re.sub(pattern, "Respect", v, flags=re.I)
                v = v.replace("服务商", "服务").replace("联系管理员", "联系 Respect 支持")
        return v
    return clean(value)
