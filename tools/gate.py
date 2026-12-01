"""The gate: decides whether a task card's work is done, by running things, not by reading them.

    python tools/gate.py R2            check only
    python tools/gate.py R2 --commit   check, and commit when everything passes

As a Harness seat (adapter "gate" in HUB/adapters.json) the prompt comes on stdin and the card is the last
"GATE:<id>" in it; the seat commits when it passes.

Checks, in order (all run; the report lists each):
  files     every changed file is one the card allows (its "## 只许改的文件" section, plus a "gate-allow:" line)
  diff      git diff --check (no whitespace damage, no conflict markers)
  contract  tools/contract_dump.py output equals CONTRACT.md, unless the card allows CONTRACT.md
  pytest    the full suite, with HARNESS_HUB_DIR pointed at a throwaway folder (never the live hub)
  parity    tools/parity.py, old kernel (E:/dev/harness-board) against this one, once that tool exists;
            a card with a "gate-parity: report" line gets the differences reported without blocking
  selftest  the desktop self-check, when ui/, app/ or lenses/ changed
A pass with --commit stages exactly the changed files and commits them as "<id>: <card title>".
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CARDS = Path(os.environ.get('HB_GATE_CARDS') or r'E:\claude workspace\harness-overhaul\tasks')
ELECTRON = os.environ.get('HB_GATE_ELECTRON') or r'C:\dev\electron33\electron.exe'
OLD_KERNEL = os.environ.get('HB_GATE_OLD') or 'E:/dev/harness-board'  # parity: the kernel in daily use
PYTEST_TIMEOUT = 40 * 60
SELFTEST_TIMEOUT = 6 * 60
TAIL = 60
SCRATCH = ('.pytest', 'pytest-', '__pycache__')  # left by test runs: reported, never committed


def git(*args):
    r = subprocess.run(['git', *args], cwd=ROOT, capture_output=True, text=True, encoding='utf-8', errors='replace')
    return r.returncode, (r.stdout or '') + (r.stderr or '')


def tail(text, n=TAIL):
    lines = (text or '').rstrip().splitlines()
    return '\n'.join(lines[-n:])


def card_allow(text):
    m = re.search(r'^## 只许改的文件\s*\n(.*?)(?=^## )', text, re.S | re.M)
    section = m.group(1) if m else ''
    allow = {t for t in re.findall(r'`([^`\s]+)`', section) if '/' in t or '.' in t}
    for line in re.findall(r'^gate-allow:(.*)$', text, re.M):
        allow.update(line.split())
    return {a.replace('\\', '/') for a in allow}


def allowed(path, allow):
    return any(path == a or (a.endswith('/') and path.startswith(a)) for a in allow)


def changed_files():
    _, out = git('status', '--porcelain', '--untracked-files=all')
    files = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        p = line[3:].strip().strip('"')
        if ' -> ' in p:
            p = p.split(' -> ', 1)[1]
        files.append(p.replace('\\', '/'))
    return files


def run_pytest():
    with tempfile.TemporaryDirectory(prefix='hb-gate-hub-') as hub:
        env = {**os.environ, 'HARNESS_HUB_DIR': hub, 'PYTHONDONTWRITEBYTECODE': '1'}
        try:
            r = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider'], cwd=ROOT, env=env,
                               capture_output=True, text=True, encoding='utf-8', errors='replace',
                               timeout=PYTEST_TIMEOUT)
        except subprocess.TimeoutExpired:
            return False, f'pytest ran past {PYTEST_TIMEOUT // 60} minutes and was stopped'
    out = (r.stdout or '') + (r.stderr or '')
    summary = next((l for l in reversed(out.splitlines()) if ' passed' in l or ' failed' in l or ' error' in l), '')
    return r.returncode == 0, summary if r.returncode == 0 else tail(out)


def run_parity():
    env = {k: v for k, v in os.environ.items() if not k.startswith('HARNESS_')}
    try:
        r = subprocess.run([sys.executable, 'tools/parity.py', '--old', OLD_KERNEL], cwd=ROOT, env=env,
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=PYTEST_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, False, 'parity ran past the time limit and was stopped'
    out = (r.stdout or '') + (r.stderr or '')
    lines = out.strip().splitlines()
    last = lines[-1] if lines else ''
    summary = re.fullmatch(r'PARITY (\d+)/(\d+) same', last)
    count = len(json.loads((ROOT / 'tests' / 'parity' / 'scenarios.json').read_text(encoding='utf-8')))
    if not summary or not count or int(summary[2]) != count:
        return False, False, tail(out, 120) or 'missing parity summary'
    same = int(summary[1])
    passed = r.returncode == 0 and same == count
    diff = r.returncode == 1 and 0 <= same < count
    return passed, diff, last if passed else tail(out, 120)


def run_selftest():
    with tempfile.TemporaryDirectory(prefix='hb-gate-hub-') as hub:
        env = {**os.environ, 'HARNESS_HUB_DIR': hub}
        try:
            r = subprocess.run([ELECTRON, '.', '--', '--selftest'], cwd=ROOT, env=env, capture_output=True,
                               text=True, encoding='utf-8', errors='replace', timeout=SELFTEST_TIMEOUT)
        except subprocess.TimeoutExpired:
            return False, f'selftest ran past {SELFTEST_TIMEOUT // 60} minutes and was stopped'
    out = r.stdout or ''
    if r.returncode:
        return False, f'desktop selftest exited {r.returncode}: ' + tail(r.stderr or out)
    i = out.find('{')
    try:
        data = json.loads(out[i:out.rfind('}') + 1])
        result = data.get('selftest', data)  # older desktop runners returned the checks directly
        checks = result.get('checks') or []
        bad = [c for c in checks if c.get('ok') is not True]
        complete = data.get('ok', True) is True
        if 'selftest' in data:
            complete = data.get('ok') is True and result.get('ok') is True
    except Exception:
        return False, 'selftest printed no readable result:\n' + tail(out + (r.stderr or ''))
    if bad or not checks:
        return False, '\n'.join(f"{c.get('id') or c.get('name')}: {c.get('detail') or c.get('msg') or ''}"
                                for c in bad) or 'no checks ran'
    if not complete:
        return False, 'desktop selftest failed: ' + tail(str(data.get('errors') or 'incomplete report'))
    return True, f'{len(checks)} checks passed'


def gate(card_id, commit):
    card = CARDS / f'{card_id}.md'
    if not card.is_file():
        return False, f'GATE {card_id}: no card at {card}'
    text = card.read_text(encoding='utf-8')
    title = text.splitlines()[0].lstrip('# ').strip()
    allow = card_allow(text)
    files = changed_files()
    scratch = [f for f in files if any(part.startswith(SCRATCH) for part in f.split('/'))]
    files = [f for f in files if f not in scratch]
    results = []

    outside = [f for f in files if not allowed(f, allow)]
    results.append(('files', not outside and bool(files),
                    'no changes' if not files else
                    ('outside the card: ' + ', '.join(outside)) if outside else f'{len(files)} changed, all allowed'))
    rc, out = git('diff', '--check')
    results.append(('diff', rc == 0, 'clean' if rc == 0 else tail(out, 20)))
    dump = subprocess.run([sys.executable, 'tools/contract_dump.py'], cwd=ROOT, capture_output=True)
    same = dump.returncode == 0 and dump.stdout == (ROOT / 'CONTRACT.md').read_bytes()
    results.append(('contract', same, 'matches generated contract' if same else 'CONTRACT.md no longer matches the code'))
    results.append(('pytest', *run_pytest()))
    if (ROOT / 'tools' / 'parity.py').is_file():
        good, differences, detail = run_parity()
        if differences and re.search(r'^gate-parity:\s*report\s*$', text, re.M):
            detail = 'differences reported, not blocking for this card:\n' + detail
            good = True
        results.append(('parity', good, detail))
    if any(f.startswith(('ui/', 'app/', 'lenses/')) for f in files):
        results.append(('selftest', *run_selftest()))

    ok = all(r[1] for r in results)
    lines = [f'GATE {card_id} {"PASS" if ok else "FAIL"} — {title}']
    lines += [f'- {name}: {"ok" if good else "FAIL"} — {detail}' if '\n' not in detail
              else f'- {name}: {"ok" if good else "FAIL"}\n```\n{detail}\n```' for name, good, detail in results]
    if scratch:
        lines.append('- left-over test folders (not committed, delete them): ' + ', '.join(sorted(set(scratch))))
    if ok and commit:
        git('add', '--', *files)
        msg = (f'{card_id}: {title}\n\nWritten by Sol from the closed task card; the gate passed '
               f'({", ".join(n for n, _, _ in results)}).\n')
        rc, out = git('commit', '-q', '-m', msg)
        _, head = git('rev-parse', '--short', 'HEAD')
        lines.append(f'- commit: {head.strip()}' if rc == 0 else f'- commit: FAILED\n```\n{tail(out, 20)}\n```')
        ok = ok and rc == 0
    return ok, '\n'.join(lines)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    commit = '--commit' in sys.argv
    if not args:  # a Harness seat: the card is the last GATE:<id> in the prompt on stdin
        prompt = sys.stdin.buffer.read().decode('utf-8', 'replace')
        ids = re.findall(r'GATE:([A-Za-z]+\d+[a-z]?(?:-[A-Za-z0-9]+)*)(?![\w-])', prompt)
        if not ids:
            print('GATE: no "GATE:<card id>" in the message (for example GATE:R2)')
            return 0
        args, commit = [ids[-1]], True
    seat = not sys.argv[1:]
    ok, report = gate(args[0], commit)
    sys.stdout.buffer.write((report + '\n').encode('utf-8'))
    return 0 if ok or seat else 1  # as a seat a FAIL is still a finished turn: the report is the answer


if __name__ == '__main__':
    sys.exit(main())
