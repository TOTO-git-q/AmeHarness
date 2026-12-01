"""Run one parity scenario using the kernel at --root."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / 'tests' / 'parity' / 'scenarios.json'
DATA_FILES = (
    'log.jsonl', 'seats.json', 'session.json', 'settling.json',
    'turns/*/turn.json', 'turns/*/settle.json', 'turns/*/live.jsonl',
)
DROP_KEYS = {
    'ts', 'at', 'due', 'created', 'updated', 'started', 'ended',
    'finished', 'pid', 'elapsed', 'duration', 'mtime', 'ctime', 'duration_sec',
    'runner_pid', 'pid_ctime', 'runner_ctime', 'idle_sec',
}
TIMESTAMP = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)?')
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def wait_idle(B, sid):
    def runner_running(turn):
        pid = turn.get('runner_pid')
        if not pid or pid == os.getpid():
            return False
        if sys.platform.startswith('linux'):
            # An old kernel reports unreaped (Z) runners as alive. The harness is
            # finished at that point; a zombie cannot produce any further output.
            try:
                status = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
            except FileNotFoundError:
                return False
            if status == 'Z':
                return False
        return B.pid_alive(pid, turn.get('runner_ctime'))

    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        turns = B.list_turns(B.sdir(sid), limit=10**6)
        if not any(
            turn.get('status') in B.BUSY
            or runner_running(turn)
            for turn in turns
        ):
            return
        time.sleep(0.2)
    raise TimeoutError('超时')


def fake_paths(value, proj):
    if isinstance(value, str):
        return value.replace('<PROJ>', proj)
    if isinstance(value, dict):
        return {key: fake_paths(item, proj) for key, item in value.items()}
    if isinstance(value, list):
        return [fake_paths(item, proj) for item in value]
    return value


def step_text(step, proj):
    text = step['text']
    if 'fake' in step:
        text += ' @@fake ' + json.dumps(fake_paths(step['fake'], proj.as_posix()), ensure_ascii=False)
    return text


def run_steps(B, sid, steps, hub, proj):
    for step in steps:
        op = step['op']
        if op == 'seat':
            seat = {key: step[key] for key in ('id', 'harness', 'access')}
            if 'scope' in step:
                seat['scope'] = step['scope']
            B.add_seat(sid, seat)
        elif op == 'lead':
            B.patch_session(sid, {'lead': step['id']})
        elif op == 'run':
            B.start_turn(sid, step['seat'], text=step_text(step, proj), detach=step.get('detach', False))
        elif op == 'say':
            B.say(sid, {'to': step['to'], 'text': step_text(step, proj)})
        elif op == 'release':
            release = hub / 'fake_store' / 'release' / step['name']
            release.parent.mkdir(parents=True, exist_ok=True)
            release.touch()
        elif op == 'wait_idle':
            wait_idle(B, sid)
    wait_idle(B, sid)


def collect(directory):
    all_files = sorted((path for path in directory.rglob('*') if path.is_file()),
                       key=lambda path: path.relative_to(directory).as_posix())
    files = [path.relative_to(directory).as_posix() for path in all_files
             if not path.name.startswith('.')]
    selected = sorted((path for pattern in DATA_FILES for path in directory.glob(pattern)),
                      key=lambda path: path.relative_to(directory).as_posix())
    data = {}
    for path in selected:
        content = path.read_text(encoding='utf-8')
        if path.suffix == '.jsonl':
            value = [json.loads(line) for line in content.splitlines()]
            if path.name == 'live.jsonl':
                value = [{'ev': row['ev'], 'text': row['text'],
                          **({'data': row['data']} if row['ev'] == 'end' else {})} for row in value]
        else:
            value = json.loads(content)
        data[path.relative_to(directory).as_posix()] = value
    return files, data


def normalize(result, hub, proj, root, sid):
    replacements = (
        (hub, '<HUB>'), (proj, '<PROJ>'), (root, '<ROOT>'), (Path(sys.executable), '<PY>'),
    )
    uuids = {}

    def replace_uuid(match):
        value = match.group()
        return uuids.setdefault(value, f'<UUID{len(uuids) + 1}>')

    def visit(value):
        if isinstance(value, str):
            if value == str(ROOT / 'tests' / 'fake_harness.py'):
                return '<FAKE>'
            for path, token in replacements:
                forward = path.as_posix()
                for prefix in {forward, str(path)}:
                    value = re.sub(re.escape(prefix) + r'(?=$|[/\\])', lambda _: token, value)
            value = TIMESTAMP.sub('<TIME>', value.replace(sid, '<SID>'))
            return UUID.sub(replace_uuid, value)
        if isinstance(value, dict):
            return {key: visit(item) for key, item in value.items()
                    if key not in DROP_KEYS}
        if isinstance(value, list):
            return [visit(item) for item in value]
        return value

    return visit(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('root', 'hub', 'proj', 'out'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--scenario', required=True)
    args = parser.parse_args()
    root, hub, proj = (path.resolve() for path in (args.root, args.hub, args.proj))

    for name in list(os.environ):
        if name.startswith('HARNESS_'):
            del os.environ[name]
    os.environ['HARNESS_HUB_DIR'] = str(hub)
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(ROOT / 'tests'))
    import board as B
    from conftest import fake_adapters

    scenarios = json.loads(SCENARIOS.read_text(encoding='utf-8'))
    scenario = next(scenario for scenario in scenarios if scenario['name'] == args.scenario)
    (hub / 'adapters.json').write_text(json.dumps(fake_adapters()), encoding='utf-8')
    (proj / 'a.txt').write_text('alpha v1', encoding='utf-8')
    sid = B.create_session('parity', str(proj))['id']
    error = None
    try:
        run_steps(B, sid, scenario['steps'], hub, proj)
    except TimeoutError as exc:
        error = str(exc)
    if error:
        raise TimeoutError(f'{args.scenario}: {error}')
    files, data = collect(B.sdir(sid))
    result = normalize({'scenario': args.scenario, 'error': error, 'files': files, 'data': data},
                       hub, proj, root, sid)
    args.out.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=1),
                        encoding='utf-8', newline='\n')


if __name__ == '__main__':
    main()
