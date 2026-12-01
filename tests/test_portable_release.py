import os

import pytest

import board as B


def test_hub_switch_uses_env_pointer(tmp_path, monkeypatch):
    program = tmp_path / 'program'
    pointer = tmp_path / 'appdata' / 'harness-board' / 'hub_location.json'
    default = tmp_path / 'default'
    new_hub = tmp_path / 'chosen'
    monkeypatch.setattr(B, 'ROOT', program)
    monkeypatch.setattr(B, 'default_hub', lambda: default)
    monkeypatch.delenv('HARNESS_HUB_DIR', raising=False)
    monkeypatch.delenv('HARNESS_HUB_LOCATION', raising=False)
    assert B.hub_config_path() == program / 'hub_location.json'

    monkeypatch.setenv('HARNESS_HUB_LOCATION', str(pointer))
    assert B.hub_config_path() == pointer
    assert not pointer.parent.exists()
    assert B.hub() == default
    info = B.set_hub_dir(new_hub)

    assert info['source'] == 'config'
    assert B.read_json(pointer)['hub_dir'] == B.norm_path(new_hub)
    assert B.hub() == new_hub
    assert not (program / 'hub_location.json').exists()


@pytest.mark.skipif(os.name != 'nt', reason='PATHEXT lookup of .exe is Windows-only')
def test_adapters_public_resolves_cli_availability(tmp_path, monkeypatch):
    fake_exe = tmp_path / 'fake-harness.exe'
    fake_exe.touch(mode=0o755)
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setattr(B, 'load_adapters', lambda: {
        'installed': {'exe': [[fake_exe.name, '--fake']]},
        'missing': {'exe': [str(tmp_path / 'missing.exe')]},
    })

    public = B.adapters_public()

    assert public['installed']['available'] is True
    assert public['missing']['available'] is False
    # the public view says whether a CLI is there, never where (nor the exe candidates from the adapter)
    assert 'exe' not in public['installed'] and 'exe' not in public['missing']


def test_missing_git_reads_as_not_a_git_folder(tmp_path, monkeypatch):
    # a machine without git must still run turns: git calls fail softly and the folder is treated as a plain one
    monkeypatch.setenv('PATH', str(tmp_path))
    r = B.run_git(['--version'], tmp_path)
    assert r.returncode == 127
    assert B.git_toplevel(tmp_path) is None


def test_a_running_seat_reads_as_hot_cache(tmp_path):
    # the seat window showed 冷 for a seat 26 minutes into a turn: idle time counted from the previous turn's end
    turn = tmp_path / 'turns' / 't-4'
    turn.mkdir(parents=True)
    (turn / 'turn.json').write_text('{"id": "t-4", "status": "running"}', encoding='utf-8')
    seat = {'id': 'sol', 'harness': 'h', 'lease': {'handle': 'x'}, 'running_turn': 't-4',
            'metrics': {'last_active': '2026-01-01T00:00:00+09:00'}}
    v = B.seat_view(tmp_path, seat, {'h': {'cache_ttl_sec': 300}})
    assert (v['running'], v['cache'], v['idle_sec']) == (True, 'hot', 0)
    idle = B.seat_view(tmp_path, {**seat, 'running_turn': None}, {'h': {'cache_ttl_sec': 300}})
    assert idle['cache'] == 'cold' and idle['idle_sec'] > 300
