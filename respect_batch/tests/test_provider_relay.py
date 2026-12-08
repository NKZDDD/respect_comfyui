import base64
import io
import json
from uuid import uuid4

import pytest
from core import model_catalog, provider_relay, providers
from core.providers.base import ImageTask, VideoTask
from PIL import Image


def test_server_r2_video_sends_chunks_and_preserves_prompt_and_ref_order(monkeypatch, tmp_path):
    import hashlib
    rules = base64.urlsafe_b64encode(b'{"fixture":"server_r2"}').decode()
    key = "respect-relay-v1|owner|kid|rev|api_key|" + rules
    files = [tmp_path / "b.mp4", tmp_path / "a.webm"]
    files[0].write_bytes(bytes(4) + b"ftypisom" + bytes(provider_relay.CHUNK))
    files[1].write_bytes(bytes.fromhex("1a45dfa3"))
    manifest, chunks, payload = [], [bytearray(), bytearray()], bytearray()
    def call(owner, action, fields):
        if action == "open":
            manifest.extend(fields["videos"])
            assert fields["reference_mode"] == "server_r2"
            return {"state":"upload"}
        if action == "part":
            target = chunks[fields["video_slot"]] if "video_slot" in fields else payload
            assert len(target) == fields["offset"]
            target.extend(base64.b64decode(fields["data"]))
        else:
            assert action == "submit"
        return {}
    monkeypatch.setattr(provider_relay.relay_transport, "call", call)
    monkeypatch.setattr(provider_relay.relay_transport, "event_id", lambda:"job")
    monkeypatch.setattr(provider_relay.submitted, "remember", lambda *a, **k:None)
    monkeypatch.setattr(provider_relay, "retrieve", lambda *a, **k:{})
    task = VideoTask("test", model="fixture", extra={"video_refs":list(map(str, files))})
    providers.build("julun", key, "").generate_video(task, str(tmp_path/"out.mp4"))
    digests = [hashlib.sha256(f.read_bytes()).hexdigest() for f in files]
    assert [v["digest"] for v in manifest] == digests
    assert chunks == [f.read_bytes() for f in files]
    assert json.loads(payload)["extra"]["video_refs"] == ["relay-video:"+d for d in digests]
    assert task.extra["video_refs"] == list(map(str, files))


def test_relay_video_preserves_reference_audio_order(monkeypatch, tmp_path):
    owner, key_id, revision, job = [str(uuid4()) for _ in range(4)]
    key = f"respect-relay-v1|{owner}|{key_id}|{revision}|api_key"
    parts = []
    def transport(actual_owner, action, body):
        assert actual_owner == owner and body['job'] == job
        if action == 'open':
            assert body['kind'] == 'video'
            return {'state': 'upload'}
        if action == 'part':
            parts.append(base64.b64decode(body['data']))
            return {'ok': True}
        assert action == 'submit'
        return {'state': 'running'}
    monkeypatch.setattr(provider_relay.relay_transport, 'call', transport)
    monkeypatch.setattr(provider_relay.relay_transport, 'event_id', lambda: job)
    monkeypatch.setattr(provider_relay.submitted, 'remember', lambda *args, **kwargs: None)
    monkeypatch.setattr(provider_relay, 'retrieve', lambda *args, **kwargs: {})
    urls = ['https://r2.invalid/b.wav', 'https://r2.invalid/a.mp3']
    provider = providers.build('julun', key, 'https://relay.invalid')
    provider.generate_video(VideoTask('test', model='fixture', extra={'audio_refs': urls}), str(tmp_path / 'test.mp4'))
    assert json.loads(b''.join(parts))['extra']['audio_refs'] == urls


def test_native_upload_and_download_retry_use_one_relay_job(monkeypatch, tmp_path):
    """Exercise the normal provider entry point with an interrupted client download."""
    owner, key_id, revision, job = [str(uuid4()) for _ in range(4)]
    ticket = f"respect-relay-v1|{owner}|{key_id}|{revision}|api_key"
    image = io.BytesIO()
    Image.effect_noise((128, 128), 50).save(image, "PNG")
    data = image.getvalue()
    actions = []
    parts = []

    def transport(actual_owner, action, body):
        assert actual_owner == owner
        actions.append(action)
        if action == "catalog":
            return {"rows": [{"id": "fixture", "type": "image"}]}
        assert body["job"] == job
        if action == "open":
            assert body["provider"] == "julun" and body["key_id"] == key_id
            return {"state": "upload"}
        if action == "part":
            parts.append(base64.b64decode(body["data"]))
            return {"ok": True}
        if action == "submit":
            return {"state": "running"}
        if action == "status":
            return {"state": "ready"}
        assert action == "read"
        if actions.count("read") == 1:
            raise ConnectionError("interrupted")
        return {"data": base64.b64encode(data).decode(), "total": len(data)}

    monkeypatch.setattr(provider_relay.relay_transport, "call", transport)
    monkeypatch.setattr(provider_relay.relay_transport, "event_id", lambda: job)
    monkeypatch.setattr(provider_relay.submitted, "remember", lambda *args, **kw: None)
    assert model_catalog.fetch("julun", {"api_key": ticket})["models"] == ["fixture"]
    p = providers.build("julun", ticket, "https://relay.invalid")
    ref = tmp_path / "ref.png"
    ref.write_bytes(data)
    dest = str(tmp_path / "result.png")
    with pytest.raises(provider_relay.ApiError) as caught:
        p.generate_image(ImageTask("test", refs=[str(ref)], model="fixture"), dest)
    assert b"data:image/png;base64," in b"".join(parts)
    session, source = caught.value.download_retry
    session.save_item(source, dest)
    assert (tmp_path / "result.png").read_bytes() == data
    assert actions.count("submit") == 1

    def interrupted(_owner, action, _params):
        if action == "open":
            return {"state": "upload"}
        assert action == "part"
        raise ConnectionError("upload interrupted")

    dismissed = []
    monkeypatch.setattr(provider_relay.relay_transport, "call", interrupted)
    monkeypatch.setattr(provider_relay.submitted, "discard", lambda: dismissed.append(job))
    with pytest.raises(provider_relay.ApiError) as caught:
        p.generate_image(ImageTask("test", refs=[str(ref)], model="fixture"), dest)
    assert caught.value.err_code == "relay_not_submitted"
    assert dismissed == [job]
