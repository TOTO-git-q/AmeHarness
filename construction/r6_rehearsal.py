"""Exercise old → candidate → old with real CLI and HTTP on a copy of an isolated old hub."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen


def command(tree, env, *args):
    result = subprocess.run([sys.executable, str(tree / 'board.py'), *args], cwd=tree,
                            env=env, capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError(result.stdout.decode('utf-8', 'replace') + result.stderr.decode('utf-8', 'replace'))
    return json.loads(result.stdout)


@contextlib.contextmanager
def service(tree, env):
    with subprocess.Popen([sys.executable, str(tree / 'board.py'), 'serve', '--port', '0'],
                          cwd=tree, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            deadline = time.monotonic() + 20
            pointer = Path(env['HARNESS_HUB_DIR']) / 'server.json'
            while time.monotonic() < deadline and process.poll() is None:
                if pointer.is_file():
                    info = json.loads(pointer.read_bytes())
                    if info.get('pid') == process.pid:
                        yield info['url']
                        return
                time.sleep(0.05)
            raise RuntimeError(f'service did not start: {process.poll()}')
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=15)


def rehearse(old, candidate, directory):
    original, hub, project = (directory / p for p in ('original', 'copy', 'project'))
    original.mkdir()
    project.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith('HARNESS_')}
    env.update(HARNESS_HUB_DIR=str(original), PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
    adapter = {'parser': 'text', 'exe': [[sys.executable, str(old / 'tests' / 'fake_harness.py')]],
               'new': ['--dialect', 'text'], 'access': {'read': {'lock': 'shared'}}}
    (original / 'adapters.json').write_text(json.dumps({'r6-rehearsal': adapter}), encoding='utf-8')
    sid = command(old, env, 'init', '--cwd', str(project))['session']['id']
    command(old, env, 'seat', '-s', sid, 'reviewer', '--harness', 'r6-rehearsal')
    expected, phases = [], []
    for label, tree in [('original', old), ('candidate', candidate), ('rollback', old)]:
        if label == 'candidate':
            shutil.copytree(original, hub)
            env['HARNESS_HUB_DIR'] = str(hub)
        with service(tree, env) as url:
            text = f'@@fake {json.dumps({"reply": "reply-" + label})}'
            turn = command(tree, env, 'run', '-s', sid, '--seat', 'reviewer', '--text', text, '--wait')['turn']
            assert turn['status'] == 'done', turn
            with urlopen(f'{url}/api/sessions/{sid}/state', timeout=10) as response:
                state = json.load(response)
            expected.append(turn['id'])
            assert {t['id'] for t in state['turns']} == set(expected), state['turns']
            log = Path(env['HARNESS_HUB_DIR']) / 'sessions' / sid / 'log.jsonl'
            entries = [json.loads(line) for line in log.read_bytes().splitlines()]
            replies = [e['text'] for e in entries if e.get('from') == 'reviewer']
            assert replies == ['reply-' + phase for phase in ('original', 'candidate', 'rollback')[:len(expected)]], replies
            phases.append({'phase': label, 'turn': turn['id'], 'http_turns': len(expected), 'replies': replies})
    assert len(list((original / 'sessions' / sid / 'turns').glob('t-*'))) == 1
    return phases


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--old', type=Path, required=True)
    parser.add_argument('--new', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='hb-r6-') as tmp:
        print(json.dumps(rehearse(args.old.resolve(), args.new.resolve(), Path(tmp)), indent=2))
