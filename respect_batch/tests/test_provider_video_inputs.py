"""Check provider video inputs through the installed managed Batch contract, without live calls."""
import base64
import copy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from core import assets, config, distribution, managed_adapters, managed_models, providers, release
from core.providers.base import VideoTask


@pytest.fixture(scope="module")
def adapters(tmp_path_factory):
    studio = Path(__file__).resolve().parents[2] / "script-to-video-studio"
    if not studio.is_dir():
        pytest.skip("Needs the sibling Studio adapter sources")
    output = tmp_path_factory.mktemp("video-inputs") / "bundle.json"
    subprocess.run([sys.executable, "-B", str(studio / "tools/build_provider_bundle.py"), str(output),
                    "--version", "video-input-test"], cwd=studio, capture_output=True, check=True)
    return managed_adapters.load(json.loads(output.read_bytes()))


def profile_for(monkeypatch, adapters, pid, models, key="dummy", rows=()):
    monkeypatch.setattr(providers, "REGISTRY", adapters)
    monkeypatch.setattr("core.model_catalog.fetch", lambda *_: {"ok": bool(rows), "rows": rows})
    profile = managed_models.build("test", {pid: {"api_key": key, "models": models}},
                                   dict(assigned=True, available=True, revision=1, max_video_bytes=20000000))
    monkeypatch.setattr(distribution, "profile", lambda: profile)
    monkeypatch.setattr(config, "load", lambda: copy.deepcopy(profile["config"]))
    monkeypatch.setattr(assets, "readable", lambda _: True)
    boot = release.public_boot()["providers"][0]["video"]
    result = {r["model"]: (r["id"], boot["model_options"][r["id"]]) for r in profile["models"]}
    assert set(result) == set(models)
    return result


def supports(opts):
    cap = opts.get("max_video_refs")
    return opts.get("supports_video_refs") is True if cap is None else cap > 0


def task(mid):
    return dict(model=mid, tasks=[{"prompt": "test"}], video_refs=["ref.mp4"])


@pytest.mark.parametrize("pid,yes,no", [
    ("ake", ["happywan-1", "happywan-2", "happywan-prime", "wan3.0-video", "taco-2.0-per-second"],
     ["happywan-T1", "gemini-omni-1.2-flash", "seedance2.0-fast-2", "kling-4.0-flash"]),
    ("chaomo", ["seedance2", "seedance2-fast", "seedance2-mini"], []),
    ("cangyuan_video", ["sd8-seedance-2.5", "sd17-seedance-2.0", "grok-imagine-video", "happywan-TE", "MAGI-2"],
     ["sd17-seedance-2.0-2", "kl1-kling-3.0"]),
    ("julun", ["SD 2.5", "seedance-2.5-480p", "Seedance2.5-JL", "seedance-2.6-flash-pro"],
     ["happywan-deal-720p", "sd2-mini", "seedance-2.5-slow"]),
    ("paisio", ["sd3-720p"], ["seedance2.5-4-1-720p"]),
    ("aicopy", ["开源h3-720p"], ["grok-imagine-1.0-video", "happyhorse-1.1-t2v-720p"]),
    ("xiaobalong", ["sd2-mini-720p", "sd2.5-720p-301010"], ["sd2-900", "happywan-720p"]),
    ("threefatai", ["MiniMax H3 · 官方直连"], ["GK-video-3.5"]),
    ("wuxianhuabu", ["seedance2.5-720-wd"], ["NTT-720p"]),
    ("zhongheng", ["BBseadanco-720"], ["BBseadanco-1080"]),
    ("yueqi", ["mi-seedance2.5"], ["vidu-q4", "kling-4.0"]),
])
def test_bound_input_visibility_and_preflight(adapters, monkeypatch, pid, yes, no):
    public = profile_for(monkeypatch, adapters, pid, yes + no)
    for name, (mid, opts) in public.items():
        assert supports(opts) == (name in yes), name
        if name in yes:
            assert release.prepare(task(mid))[0]["video_refs"] == ["ref.mp4"]
        else:
            with pytest.raises(ValueError, match="参考视频"):
                release.prepare(task(mid))


@pytest.mark.parametrize("pid,rows", [
    ("zhi", [{"id": 37, "capability": "video"}, {"id": 42, "capability": "image"}]),
    ("yishou", [{"id": "alpha", "max_videos": 3}, {"id": "beta", "max_videos": 0}]),
    ("yueqi", [{"id": "速刷happywan", "supported_endpoint_types": ["openai-video"],
                "request_spec": {"capabilities": {"modes": ["multi_reference"]}}},
               {"id": "limited", "supported_endpoint_types": ["openai-video"],
                "request_spec": {"capabilities": {"max_videos": 0}}}]),
])
def test_account_catalog_preserves_media_and_zero(adapters, monkeypatch, pid, rows):
    p = adapters[pid]()
    monkeypatch.setattr(p.session, "request", lambda *_a, **_kw: {"data": rows})
    names = [str(r["id"]) for r in rows]
    allowed = names[:1] if pid == "zhi" else names
    public = profile_for(monkeypatch, adapters, pid, allowed, rows=p.catalog_rows())
    assert supports(public[names[0]][1])
    if len(allowed) > 1:
        assert not supports(public[names[1]][1])


@pytest.mark.parametrize("route", ["client_r2", "server_r2", "auto", "client_native"])
def test_happywan_preserves_upload_policy_and_request_order(adapters, monkeypatch, route):
    name = "happywan-2"
    policy = base64.urlsafe_b64encode(json.dumps({name: route}).encode()).decode()
    key = "respect-relay-v1|test|1|1|api_key|" + policy
    mid, opts = profile_for(monkeypatch, adapters, "ake", [name], key)[name]
    assert supports(opts)
    if route in ("auto", "client_native"):
        with pytest.raises(ValueError, match="R2"):
            release.prepare(task(mid))
        return
    if route == "server_r2":
        distribution.profile()["config"]["upload"]["relay_video_parts"] = True
    assert release.prepare(task(mid))[0]["video_refs"] == ["ref.mp4"]
    p = adapters["ake"]()
    urls = ["https://example.test/2.mp4", "https://example.test/1.mp4"]

    class Sent(Exception):
        pass

    def capture(method, path, **kw):
        assert (method, path) == ("POST", "/v1/videos")
        assert kw["json_body"]["video_urls"] == urls
        raise Sent()

    monkeypatch.setattr(p.session, "request", capture)
    with pytest.raises(Sent):
        p.generate_video(VideoTask("test", model=name, extra={"video_refs": urls}), "unused.mp4")
