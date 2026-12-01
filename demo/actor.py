#!/usr/bin/env python3
"""Scripted stand-in for a harness CLI, used only by demo/seed.py. It makes NO model calls.

It replays a scenario through the real kernel pipeline exactly as a real seat would: it speaks the claude-stream
dialect on stdout, makes real file changes between tool events (the kernel probes after each and cuts a step), calls
the real blackboard CLI from inside its turn ($HARNESS_BOARD_CLI: create/fork seats, dispatch work, post worklog/ask
mid-turn), streams its reply in pieces, and may hold the turn open (so a screenshot catches it running).

Script: <HUB>/demo/<session>/<seat>.json = list of calls. For each turn the actor picks the first unused call whose
`when` matches (when.from = who triggered the turn, when.text = substring of the trigger text); calls without `when`
are taken in order. A call:
  {"when": {"from": "sol"}, "think": "...", "text": ["streamed chunk", ...],
   "acts": [{"tool": "Bash", "say": "shown command", "copy": [[src, dst]], "cli": ["seat", "x", ...], "post": {...}}],
   "post": [{"kind": "worklog", "text": "...", "to": ["you"]}], "hold": 90, "reply": "...", "usage": {...}}
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ameharness import store


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\n')
    sys.stdout.flush()


def arg(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def copy_any(src, dst):
    src, dst = Path(src), Path(dst)
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def cli_prefix():
    raw = os.environ.get('HARNESS_BOARD_CLI') or ''
    parts = re.findall(r'"([^"]+)"|(\S+)', raw)
    out = [a or b for a, b in parts]
    return out or [sys.executable, str(Path(__file__).resolve().parent.parent / 'board.py')]


def cli(args, note):
    """Run the real blackboard CLI from inside this turn (from = this seat, as the kernel sees it)."""
    p = subprocess.run(cli_prefix() + [str(a) for a in args], capture_output=True, text=True, encoding='utf-8',
                       env=dict(os.environ, PYTHONIOENCODING='utf-8'))
    try:
        res = json.loads(p.stdout) if p.stdout.strip() else {}
    except ValueError:
        res = {}
    if p.returncode != 0 or res.get('ok') is False:
        note('cli_failed:' + ' '.join(map(str, args[:2])) + ' ' + (res.get('error') or p.stderr.strip().splitlines()[-1:] or [''])[0][:160])
    return p.returncode == 0 and res.get('ok') is not False, res


def trigger_of(hub, sid, tid):
    turn = store.get_turn(hub, sid, tid)
    frm = turn.get('trigger_from') or 'you'
    seq = turn.get('trigger_seq')
    if seq:
        rows = store.get_log(hub, sid, after=seq - 1, limit=1)
        if rows and rows[0]['seq'] == seq:
            return rows[0]['from'], rows[0]['text']
    return frm, ''


def pick(calls, used, frm, text):
    for i, c in enumerate(calls):
        w = c.get('when')
        if i in used or not w:
            continue
        if w.get('or_text') and w['or_text'] in text:
            return i
        if w.get('from') and w['from'] != frm:
            continue
        if w.get('text') and w['text'] not in text:
            continue
        return i
    for i, c in enumerate(calls):
        if i not in used and not c.get('when'):
            return i
    return None


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    argv = sys.argv[1:]
    sys.stdin.buffer.read()  # the prompt; a scripted actor has no use for it
    hub = Path(os.environ['HARNESS_BOARD_HUB'])
    sid, seat, tid = os.environ['HARNESS_BOARD_SESSION'], os.environ['HARNESS_BOARD_SEAT'], os.environ.get('HARNESS_BOARD_TURN', '')
    d = hub / 'demo' / sid
    script_file = d / f'{seat}.json'
    calls = json.loads(script_file.read_text(encoding='utf-8')) if script_file.exists() else []
    used_file = d / f'{seat}.used.json'
    used = set(json.loads(used_file.read_text(encoding='utf-8'))) if used_file.exists() else set()
    frm, text = trigger_of(hub, sid, tid) if tid else ('you', '')
    i = pick(calls, used, frm, text)
    call = calls[i] if i is not None else {'reply': ''}
    if i is not None:
        used.add(i)
        used_file.write_text(json.dumps(sorted(used)), encoding='utf-8')
    pace = float(os.environ.get('DEMO_PACE') or call.get('pace') or 1.2)
    notes = []

    def note(s):
        with open(d / 'notes.txt', 'a', encoding='utf-8') as f:
            f.write(f'{seat} {tid} {s}\n')
        notes.append(s)

    def stopped():
        return bool(tid and store.get_turn(hub, sid, tid)['stop_requested'])

    handle = arg(argv, '--session-id') or arg(argv, '--resume') or 'demo'
    emit({'type': 'system', 'subtype': 'init', 'session_id': handle})
    if call.get('think'):
        emit({'type': 'assistant', 'message': {'content': [{'type': 'thinking', 'thinking': call['think']}]}})
        time.sleep(min(pace, 0.6))
    for k, act in enumerate(call.get('acts') or []):
        if stopped():
            return 0
        tu = f'tu{k}'
        tool = act.get('tool') or 'Bash'
        inp = {'command': act.get('say', '')} if tool == 'Bash' else {'file_path': act.get('say', '')}
        emit({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': tu, 'name': tool, 'input': inp}]}})
        for src, dst in act.get('copy') or []:
            copy_any(src, dst)
        if act.get('cli'):
            ok, _ = cli(act['cli'], note)
            if not ok and act.get('or_cli'):
                cli(act['or_cli'], note)
        if act.get('post'):
            p = act['post']
            a = ['post', '--kind', p.get('kind', 'worklog'), '--text', p['text'], '--data', json.dumps({'turn': tid, 'live': True, **(p.get('data') or {})}, ensure_ascii=False)]
            if p.get('to'):
                a += ['--to', *p['to']]
            if p.get('refs'):
                a += ['--refs', json.dumps(p['refs'], ensure_ascii=False)]
            cli(a, note)
        emit({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': tu}]}})
        time.sleep(act.get('sleep', pace))  # longer than the kernel's probe debounce, so every act becomes its own step
    for chunk in call.get('text') or []:
        if stopped():
            return 0
        emit({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': chunk}]}})
        time.sleep(min(pace, 0.5))
    if call.get('hold'):
        end = time.monotonic() + float(call['hold'])
        while time.monotonic() < end:
            if stopped():
                return 0
            time.sleep(0.3)
    if stopped():
        return 0
    u = call.get('usage') or {'input': 900, 'cache_read': 0, 'cache_write': 5200, 'output': 420}
    cu = {'input_tokens': u.get('input', 0), 'cache_read_input_tokens': u.get('cache_read', 0),
          'cache_creation_input_tokens': u.get('cache_write', 0), 'output_tokens': u.get('output', 0)}
    reply = call.get('reply', '')
    emit({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': reply}], 'usage': cu}})
    emit({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': reply, 'session_id': handle, 'usage': cu})
    return 0


if __name__ == '__main__':
    sys.exit(main())
