"""Compare the results of running the same scenarios on two kernels."""

import argparse
import difflib
from fnmatch import fnmatch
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


def compare(scenario, old, new, allowed):
    same = True
    for path, before, after in comparison_parts(old, new):
        left = json.dumps(before, sort_keys=True, indent=1, ensure_ascii=False).splitlines()
        right = json.dumps(after, sort_keys=True, indent=1, ensure_ascii=False).splitlines()
        if left == right:
            continue
        rule = next((rule for rule in allowed
                     if rule['scenario'] in (scenario, '*') and fnmatch(path, rule['file'])), None)
        if rule is not None:
            print(f"ALLOWED {scenario} {path} — {rule['reason']}")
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
        old, new = run_scenario(args.old, args.new, scenario)
        matches = compare(scenario, old, new, allowed)
        print(f'{"SAME" if matches else "DIFF"} {scenario}')
        same += matches
    print(f'PARITY {same}/{len(scenarios)} same')
    return 0 if same == len(scenarios) else 1


if __name__ == '__main__':
    sys.exit(main())
