import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FAKE = str(Path(__file__).resolve().parent / 'fake_harness.py')
sys.path.insert(0, str(ROOT))

import board as B  # noqa: E402


def _tpl(dialect, resume_tail, new_tail=()):
    common = ['--dialect', dialect, ['--model', '{model}'], ['--effort', '{effort}'], ['--add-dir', '{add_dir}'],
              ['-i', '{image}'], ['--image-dir', '{image_dir}'], '{access_args}', '{extra_args}']
    return common + list(new_tail), common + list(resume_tail)


def fake_adapters():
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


@pytest.fixture
def hub(tmp_path, monkeypatch):
    h = tmp_path / 'hub'
    h.mkdir()
    monkeypatch.setenv('HARNESS_HUB_DIR', str(h))
    for k in ('HARNESS_BOARD_SESSION', 'HARNESS_BOARD_SEAT'):
        monkeypatch.delenv(k, raising=False)
    (h / 'adapters.json').write_text(json.dumps(fake_adapters()), encoding='utf-8')
    return h


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / 'proj'
    p.mkdir()
    (p / 'a.txt').write_text('alpha v1', encoding='utf-8')
    return p


@pytest.fixture
def sess(hub, proj):
    return B.create_session('t', str(proj))


def directive(**kw) -> str:
    return '@@fake ' + json.dumps(kw)


def wait_for(pred, timeout=20, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    raise AssertionError('timed out waiting')


def release(name):
    """Let a fake turn started with directive(hold=name) finish."""
    p = B.hub() / 'fake_store' / 'release'
    p.mkdir(parents=True, exist_ok=True)
    (p / str(name)).touch()


def runners_gone(sid):
    """Every runner process of the session has exited: nothing can still start a follow-up turn (relay, queue)."""
    return all(not B.pid_alive(t.get('runner_pid'), t.get('runner_ctime'))
               for t in B.list_turns(B.sdir(sid), limit=10 ** 6)
               if t.get('runner_pid') and t['runner_pid'] != os.getpid())  # in-process turns ran to the end


def sleeper():
    """An unrelated process that must survive any kill the kernel does."""
    return subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
