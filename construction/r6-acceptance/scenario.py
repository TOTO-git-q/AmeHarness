"""Run the R6 user journey against a specified source tree using one isolated session."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen


def wait_for(observe):
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        if observe():
            return
        time.sleep(0.08)
    raise TimeoutError('the expected receiver state did not arrive')


def directive(**values):
    return '@@fake ' + json.dumps(values)


def verify(candidate, project_dir):
    sys.path[:0] = [str(candidate / 'construction'), str(candidate / 'tests'), str(candidate)]
    from conftest import fake_adapters
    from r6_rehearsal import command, service

    hub = project_dir / 'hub'
    project = project_dir / 'project'
    hub.mkdir()
    project.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith('HARNESS_')}
    env.update(HARNESS_HUB_DIR=str(hub), PYTHONIOENCODING='utf-8', PYTHONDONTWRITEBYTECODE='1')
    (hub / 'adapters.json').write_text(json.dumps(fake_adapters()), encoding='utf-8')
    session_id = command(candidate, env, 'init', '--cwd', str(project))['session']['id']
    session = hub / 'sessions' / session_id

    def cli(operation, *args):
        return command(candidate, env, operation, '-s', session_id, *args)

    def release(name):
        signal = hub / 'fake_store' / 'release' / name
        signal.parent.mkdir(parents=True, exist_ok=True)
        signal.touch()

    cli('seat', 'worker', '--harness', 'fake-codex', '--model', 'source-model')
    image = project / 'example.png'
    image.write_bytes(bytes.fromhex('89504e470d0a1a0a'))
    uploaded = cli('upload', str(image))
    expected = b'R6 verified output'
    with service(candidate, env) as url:
        body = dict(to=['worker'], refs=[{'path': uploaded['path']}],
                    text=directive(reply='saw attachment', hold='first'))
        headers = {'Content-Type': 'application/json', 'X-HB-Token': (hub / '.hb_token').read_text().strip()}
        request = Request(f'{url}/api/sessions/{session_id}/say', data=json.dumps(body).encode(), headers=headers)
        with urlopen(request, timeout=10) as response:
            posted = json.load(response)
        wait_for(lambda: any((hub / 'fake_store' / 'calls').glob('*/fake_call.json')))
        first = json.loads((session / 'turns/t-1/turn.json').read_bytes())
        assert Path(uploaded['path']) in [Path(path) for path in first['images']]

        args = [sys.executable, str(candidate / 'board.py'), 'run', '-s', session_id, '--seat', 'worker',
                '--wait', '--text', directive(exit=9, reply='controlled failure')]
        with subprocess.Popen(args, cwd=candidate, env=env, stdout=subprocess.PIPE) as worker:
            def queued():
                seats = json.loads((session / 'seats.json').read_bytes())['seats']
                return any(seat['id'] == 'worker' and seat['queue'] for seat in seats)
            wait_for(queued)
            assert worker.poll() is None
            release('first')
            stdout, _ = worker.communicate(timeout=40)
            failed = json.loads(stdout)
            assert worker.returncode != 0 and not failed['ok'] and failed['turn']['id'] == 't-2'

        successor = cli('seat', 'worker', '--harness', 'fake-claude')['seat']
        assert not successor.get('model') and successor['handoff']
        followup = directive(reply='completed', hold='restart',
                             artifact={'name': 'result.txt', 'content': expected.decode()})
        turn = cli('run', '--seat', 'worker', '--detach', '--text', followup)['turn']
        assert turn['id'] == 't-3'
        artifact = session / 'turns/t-3/out/result.txt'
        wait_for(lambda: artifact.exists() and artifact.read_bytes() == expected)

    with service(candidate, env) as url:
        release('restart')
        def settled():
            turn = json.loads((session / 'turns/t-3/turn.json').read_bytes())
            return turn['status'] == 'done' and not json.loads((session / 'settling.json').read_bytes())['turns']
        wait_for(settled)
        with urlopen(f'{url}/api/sessions/{session_id}/state', timeout=10) as response:
            state = json.load(response)
        assert len(state['turns']) == 3
        rows = [json.loads(line) for line in (session / 'log.jsonl').read_bytes().splitlines()]
        replies = sum(row.get('text') == 'completed' for row in rows)
        assert replies == 1 and artifact.read_bytes() == expected
        return dict(http_attachment_request=posted['entry']['seq'], image_received=True,
                    waited_for=failed['turn']['id'], failed_status=failed['delivery_status'],
                    switch='fake-codex -> fake-claude', handoff=True, restarted_while_inflight=turn['id'],
                    visible_turns=len(state['turns']), final_replies=replies,
                    file=artifact.relative_to(session).as_posix(), sha256=hashlib.sha256(artifact.read_bytes()).hexdigest())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('candidate', type=Path)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='hb-r6-chain-') as tmp:
        print(json.dumps(verify(options.candidate.resolve(), Path(tmp)), indent=2))
