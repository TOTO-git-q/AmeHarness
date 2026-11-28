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
