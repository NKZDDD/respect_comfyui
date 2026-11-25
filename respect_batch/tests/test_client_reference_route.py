def test_client_native_upload_keeps_picture_out_of_relay_parts(monkeypatch, tmp_path):
    import base64
    import hashlib
    import json
    from uuid import uuid4
    from core import provider_relay, relay_ref_upload
    from core.providers.base import ImageTask

    model = "doubao-seedream-5-5-261028"
    rules = base64.urlsafe_b64encode(json.dumps({model:"client_native"}).encode()).decode()
    key = f"respect-relay-v1|owner|key|rev|api_key|{rules}"
    class Adapter:
        id = "cangyuan"
    relay = provider_relay.Relay(Adapter, key)
    job = str(uuid4())
    image = tmp_path / "ref.png"
    data = b"\x89PNG\r\n\x1a\n" + bytes(2000)
    image.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    calls, parts = [], []
    def call(owner, action, body):
        assert owner == "owner" and body["job"] == job
        calls.append(action)
        if action == "open":
            assert body["reference_mode"] == "client_native"
            return {"state":"upload"}
        if action == "reference":
            assert body["digest"] == digest and body["slot"] == 0
            return {"upload_url":"https://upload.example.test", "headers":{}}
        if action == "part":
            parts.append(base64.b64decode(body["data"]))
        return {}
    sent = []
    monkeypatch.setattr(relay_ref_upload,"put_reference",lambda ticket,raw,proxy:sent.append(raw))
    monkeypatch.setattr(provider_relay.relay_transport,"call",call)
    monkeypatch.setattr(provider_relay.relay_transport,"event_id",lambda:job)
    monkeypatch.setattr(provider_relay.submitted,"remember",lambda *a,**k:None)
    monkeypatch.setattr(provider_relay,"retrieve",lambda *a:job)
    assert relay.generate_image(ImageTask("demo",refs=[str(image)],model=model),"unused") == job
    assert sent == [data] and calls == ["open","reference","part","submit"]
    assert json.loads(b"".join(parts))["refs"] == ["relay-ref:"+digest]
