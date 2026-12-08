import pytest

from core import assets, batch, managed, paths, server


def test_history_preserves_inputs_after_restart_and_checks_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, 'data_dir', lambda: str(tmp_path))
    monkeypatch.setattr(managed, 'enabled', lambda: True)
    monkeypatch.setattr(managed.manager, 'matches', lambda cookie: cookie == 'authenticated')
    monkeypatch.setattr(managed.manager, 'user', {'id': 'alice'})
    monkeypatch.setattr(server, '_RUNS', {})
    first = assets.save(b'a', 'shared.png')['path']
    second = assets.save(b'b', 'item.png')['path']
    audio = assets.save(b'fLaCfixture', 'voice.flac')['path']
    video = assets.save(bytes(4) + b'ftypisom', 'reference.mp4')['path']
    spec = dict(model='model', kind='video', refs=[first], audio_refs=[audio], video_refs=[video],
                tasks=[dict(prompt='产品'*220, refs=[second])])
    run = batch.Run(batch.build_tasks(spec), spec, {'_usage': {'owner': 'alice'}})
    run.write_manifest()
    assert [entry['id'] for entry in server._batch_history('authenticated')['runs']] == [run.id]
    result = server._batch_history('authenticated', run.id)
    assert result['full_prompts']
    assert result['audios'][0]['path'] == audio
    assert result['videos'][0]['path'] == video
    assert result['tasks'][0]['prompt'] == '产品'*220
    assert [img['path'] for img in result['tasks'][0]['images']] == [first, second]
    server._RUNS[run.id] = run
    assert server._batch_history('authenticated', run.id) == result
    assert len(server._batch_history('authenticated')['runs']) == 1
    monkeypatch.setattr(managed.manager, 'user', {'id': 'bob'})
    assert server._batch_history('authenticated')['runs'] == []
    with pytest.raises(ValueError):
        server._batch_history('authenticated', run.id)
    with pytest.raises(managed.LoginRequired):
        server._batch_history('wrong-cookie', run.id)


def test_legacy_manifest_keeps_missing_image_position(monkeypatch, tmp_path):
    from core.store import write_json

    monkeypatch.setattr(paths, 'data_dir', lambda: str(tmp_path))
    monkeypatch.setattr(managed, 'enabled', lambda: False)
    monkeypatch.setattr(server, '_RUNS', {})
    rid = '20261012-120000-1234'
    manifest = tmp_path / 'runs' / rid / 'manifest.json'
    write_json(str(manifest), dict(id=rid, tasks=[dict(idx=1, prompt='旧提示词',
        refs=[str(tmp_path / 'removed.png'), 'https://example.invalid/asset?signature=secret'])]))
    result = server._batch_history(None, rid)
    assert not result['full_prompts']
    assert result['tasks'][0]['images'] == [dict(name='removed.png'), dict(name='外部参考图')]
