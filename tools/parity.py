"""Compare the results of running the same scenarios on two kernels."""

import argparse
import difflib
import copy
import re
from itertools import islice
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PARITY = ROOT / 'tests' / 'parity'


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def run_side(root, workspace, scenario):
    hub, proj = workspace / 'hub', workspace / 'proj'
    hub.mkdir(parents=True)
    proj.mkdir()
    out = workspace / 'result.json'
    subprocess.run([sys.executable, str(ROOT / 'tools' / 'parity_side.py'),
                    '--root', str(root), '--hub', str(hub), '--proj', str(proj),
                    '--scenario', scenario, '--out', str(out)], timeout=180, check=True)
    return read_json(out)


def run_scenario(old_root, new_root, scenario):
    scratch = Path(tempfile.mkdtemp(prefix='hb-parity-'))
    try:
        old = run_side(old_root, scratch / 'old', scenario)
        new = run_side(new_root, scratch / 'new', scenario)
        return old, new
    finally:
        shutil.rmtree(scratch)


def comparison_parts(old, new):
    for field in ('error', 'files'):
        yield f'<{field}>', old[field], new[field]
    old_data, new_data = old['data'], new['data']
    for path in sorted(old_data.keys() | new_data.keys()):
        yield path, old_data.get(path), new_data.get(path)


def check_queue_replies(data, rule, *, candidate):
    """Only the old kernel may consume the second request in its first prompt."""
    records = [data[f'turns/t-{n}/turn.json'] for n in (1, 2)]
    replies = [next(e for e in data['log.jsonl'] if e['seq'] == t['reply_seq']) for t in records]
    events = [[e for e in data[f'turns/t-{n}/live.jsonl'] if e['ev'] == 'text'] for n in (1, 2)]
    texts = [r['text'] for r in replies]
    expected = rule['intended_replies']
    legacy = not candidate and texts == rule['legacy_prelaunch_race']
    if (texts != expected and not legacy) or any(
            [e['text'] for e in group] != [reply['text']] or reply['re'] != turn['trigger']
            for group, reply, turn in zip(events, replies, records)):
        raise ValueError('queue reply differs from its triggering request')
    cursor = records[1 if legacy else 0]['trigger']
    leases = [records[0]['lease_after'], records[1]['lease_before']]
    if any(lease['cursor'] != cursor for lease in leases):
        raise ValueError('queue cursor differs from the consumed request')
    if legacy:
        for group, reply, intended in zip(events, replies, expected):
            group[0]['text'] = reply['text'] = intended
        for lease in leases:
            lease['cursor'] = records[0]['trigger']


def checked_result(side, scenario, rules, *, candidate):
    side = copy.deepcopy(side)
    if side['error'] is not None:
        raise ValueError(f"{scenario}: {side['error']}")
    queue_rule = rules.get('queue_ownership', {})
    if scenario == queue_rule.get('scenario'):
        check_queue_replies(side['data'], queue_rule, candidate=candidate)
    turns = {path: t for path, t in side['data'].items() if re.fullmatch(r'turns/t-\d+/turn\.json', path)}
    count = 2 if scenario in ('resume-same-seat', 'queue-behind-hold') else 1
    if len(turns) != count:
        raise ValueError(f'{scenario}: expected {count} turns, got {len(turns)}')
    for path, turn in turns.items():
        status = 'failed' if scenario == 'failed-turn' else 'done'
        if turn.get('status') != status:
            raise ValueError(f'{scenario} {path}: expected {status}')
        expected = 'queue' if scenario == 'queue-behind-hold' and path == 'turns/t-2/turn.json' else 'human'
        if candidate or 'trigger_reason' in turn:
            if turn.pop('trigger_reason', None) != expected:
                raise ValueError(f'{scenario} {path}: expected trigger_reason {expected}')
        ledger_path = path.replace('turn.json', 'settle.json')
        if 'settlement' in rules and (candidate or ledger_path in side['data']):
            ledger = side['data'].pop(ledger_path, {})
            if (ledger.get('done') != ['reply','markers','acts','requeue','turn_end','relay','next']
                    or ledger.get('entry_seq') != turn.get('reply_seq') or ledger_path not in side['files']):
                raise ValueError(f'{scenario}: incomplete {ledger_path}')
            side['files'].remove(ledger_path)
        if scenario == 'write-seat-file' and 'scratch' in rules:
            argv = turn['argv']
            scratch = '<HUB>/sessions/<SID>/turns/t-1/scratch/tmp'
            indices = [i for i, arg in enumerate(argv) if arg.replace(chr(92), '/') == scratch]
            if (candidate and len(indices) != 1) or len(indices) > 1:
                raise ValueError(f'{scenario}: expected one scratch directory argument')
            if indices:
                idx, = indices
                if idx < 1 or argv[idx-1] != '--add-dir':
                    raise ValueError('unexpected scratch argument')
                del argv[idx-1:idx+1]
    if 'settlement' in rules and (candidate or 'settling.json' in side['data']):
        if side['data'].pop('settling.json', None) != {'turns': []}:
            raise ValueError(f'{scenario}: pending settlement')
        side['files'].remove('settling.json')
    if scenario == 'unclosed-hb-block' and 'unclosed' in rules:
        rows = side['data']['log.jsonl']
        if candidate or len(rows) == 3:
            turn = turns['turns/t-1/turn.json']
            note = rows[-1]
            expected = rules['unclosed']
            if len(rows) != 3 or any(note.get(k) != v for k,v in expected.items()) or note['re'] != turn['reply_seq']:
                raise ValueError('unexpected unclosed-block diagnostic')
            rows.pop()
            if turn['signals'].count('act_failed:1') != 1:
                raise ValueError('missing unclosed-block signal')
            turn['signals'].remove('act_failed:1')
            end, = [e for e in side['data']['turns/t-1/live.jsonl'] if e['ev'] == 'end']
            if end['data']['signals'].count('act_failed:1') != 1:
                raise ValueError('missing unclosed-block end signal')
            end['data']['signals'].remove('act_failed:1')
    return side


def compare(scenario, old, new, allowed):
    old = checked_result(old, scenario, allowed, candidate=False)
    new = checked_result(new, scenario, allowed, candidate=True)
    same = True
    for path, before, after in comparison_parts(old, new):
        left = json.dumps(before, sort_keys=True, indent=1, ensure_ascii=False).splitlines()
        right = json.dumps(after, sort_keys=True, indent=1, ensure_ascii=False).splitlines()
        if left == right:
            continue
        same = False
        diff = difflib.unified_diff(left, right, f'old/{path}', f'new/{path}', lineterm='')
        for line in islice(diff, 80):
            print(line)
    return same


def main():
    scenarios = [scenario['name'] for scenario in read_json(PARITY / 'scenarios.json')]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--old', type=Path, default=Path('E:/dev/harness-board'))
    parser.add_argument('--new', type=Path, default=ROOT)
    parser.add_argument('--only', choices=scenarios)
    args = parser.parse_args()
    if args.only:
        scenarios = [args.only]
    allowed = read_json(PARITY / 'allowed.json')
    same = 0
    for scenario in scenarios:
        try:
            old, new = run_scenario(args.old, args.new, scenario)
            matches = compare(scenario, old, new, allowed)
        except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
            print(f'PARITY ERROR {scenario}: {exc}', file=sys.stderr)
            return 2
        print(f'{"SAME" if matches else "DIFF"} {scenario}')
        same += matches
    print(f'PARITY {same}/{len(scenarios)} same')
    return 0 if same == len(scenarios) else 1


if __name__ == '__main__':
    sys.exit(main())
