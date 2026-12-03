import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FAKE = str(Path(__file__).resolve().parent / 'fake_harness.py')
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def own_environment(tmp_path_factory, monkeypatch):
    """Every test starts from the same environment whoever launches it (a shell, the gate, a seat's turn): no
    HARNESS_* variable is inherited, and the hub pointer is aimed at a throwaway folder, so a test that forgets to
    name its hub can never reach the live one. A test that needs a variable sets it itself."""
    for name in [name for name in os.environ if name.startswith('HARNESS_')]:
        monkeypatch.delenv(name)
    scratch = tmp_path_factory.mktemp('ambient')
    pointer = scratch / 'hub.json'
    pointer.write_text(json.dumps({'hub_dir': str(scratch / 'hub')}), encoding='utf-8')
    monkeypatch.setenv('HARNESS_HUB_POINTER', str(pointer))


def _tpl(dialect, resume_tail, new_tail=()):
    common = ['--dialect', dialect, ['--model', '{model}'], ['--effort', '{effort}'], ['--add-dir', '{add_dir}'],
              ['-i', '{image}'], ['--image-dir', '{image_dir}'], '{access_args}', '{extra_args}']
    return common + list(new_tail), common + list(resume_tail)


def fake_adapters():
    """The stand-in harnesses (tests/fake_harness.py under each stream dialect); tools/parity_side.py uses them too."""
    cn, cr = _tpl('claude', ['--resume', '{handle}', '--fork-session', '--session-id', '{new_handle}'],
                  ['--session-id', '{new_handle}'])
    xn, xr = _tpl('codex', ['exec', 'resume', '{handle}', '-'], ['exec', '-'])
    an, ar = _tpl('agy', ['--conversation', '{handle}', '-p', ''], ['-p', ''])
    tn, _ = _tpl('text', [])
    exe = [[sys.executable, FAKE]]
    acc = {'read': {'args': ['--ro'], 'lock': 'shared'}, 'write': {'args': ['--rw']}, 'full': {'args': ['--full']}}
    claude = {'exe': exe, 'new': cn, 'resume': cr, 'fork': cr, 'access': acc, 'handle': 'uuid',
              'file_tools': ['Write', 'Edit'], 'parser': 'claude-stream', 'clear_env': ['CLAUDECODE'],
              'resume_fail': ['No conversation found'], 'cache_ttl_sec': 300}
    return {
        'fake-claude': claude,
        'fake-claude-nofork': {k: v for k, v in claude.items() if k != 'fork'},
        'fake-codex': {'exe': exe, 'new': xn, 'resume': xr, 'access': acc, 'handle': 'stream',
                       'parser': 'codex-jsonl', 'resume_fail': ['no rollout found'], 'cache_ttl_sec': 300},
        'fake-agy': {'exe': exe, 'new': an, 'resume': ar, 'access': acc, 'handle': 'stream', 'parser': 'agy-stream',
                     'resume_handle_check': True, 'cache_ttl_sec': 300,
                     'stdin_json': {'event': 'user', 'message': {'content': '{prompt}'}}},
        'fake-text': {'exe': exe, 'new': tn, 'access': acc, 'parser': 'text', 'cache_ttl_sec': 300},
    }
