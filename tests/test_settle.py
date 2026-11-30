"""Exercise recovery in a new process after an actual exit at a durable boundary."""
import json
import subprocess
import sys

import pytest

import board as B
from conftest import ROOT, directive, release, runners_gone, wait_for
from test_receipt import _setup as setup_receipt

CRASH_RUNNER = '''
import json, os, sys
import board as B
sid, seat, text, point = json.loads(sys.stdin.read())
save = B._save_settlement
def checkpoint(ctx):
    rec = ctx['rec']
    effect = rec['effects'].get(point, {})
    if 'result' in effect or (point == 'after_reply_step' and 'reply' in rec['done']):
        # For after_reply_step the ledger must contain the completed reply step.
        if point == 'after_reply_step':
            save(ctx)
        os._exit(73)
    save(ctx)
B._save_settlement = checkpoint
B.start_turn(sid, seat, text=text)
'''


def crash(sid, seat, reply, point):
    message = json.dumps([sid, seat, directive(chunks=['working'], reply=reply), point])
    result = subprocess.run([sys.executable, '-c', CRASH_RUNNER], cwd=ROOT, input=message,
                            encoding='utf-8', capture_output=True, timeout=50)
    assert result.returncode == 73, result.stderr


def lead_session(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-agy', 'access': 'read'})
    B.patch_session(sid, {'lead': 'lead', 'auto': {'relay': False, 'max_hops': 0}})
    return sid


@pytest.mark.parametrize('point', ['reply', 'marker_0', 'act_1', 'act_2', 'next_turn'])
def test_real_crash_reconciles_each_visible_effect(sess, point):
    sid = lead_session(sess)
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-agy', 'access': 'read'})
    reply = '[ask] confirm\n[hb] post --text once\n[hb] run --seat w --text hello'
    crash(sid, 'lead', reply, point)
    B.recover(sid)
    B.recover(sid)
    d = B.sdir(sid)
    wait_for(lambda: len(B.list_turns(d)) == 2 and runners_gone(sid)
             and all(t['status'] == 'done' for t in B.list_turns(d)), timeout=60)
    rows = B.get_log(sid)
    for value in [reply, 'confirm', 'once', 'hello']:
        assert sum(row['text'] == value for row in rows) == 1
    for t in B.list_turns(d):
        td = d / 'turns' / t['id']
        rec = B.read_json(td / 'settle.json')
        assert rec['done'] == list(B.SETTLE_STEPS)
        assert (t['ended'], t['reply_seq']) == (rec['ended'], rec['entry_seq'])
        assert sum(e['ev'] == 'end' for e in B.read_jsonl(td / 'live.jsonl')) == 1
    assert B.read_json(d / 'settling.json') == {'turns': []}


def test_recover_receipt_never_interprets_raw_markers(hub, sess):
    sid = setup_receipt(hub, sess)
    crash(sid, 'w', '[ask] private\n[hb] post --text secret', 'after_reply_step')
    B.recover(sid)
    assert B.get_turn(sid, 't-1')['status'] == 'done'
    assert not any(r['kind'] == 'ask' or r['text'] in ('private', 'secret') for r in B.get_log(sid))
    assert len([r for r in B.get_log(sid) if r.get('data', {}).get('turn') == 't-1']) == 1


def test_failed_turn_withholds_actions(sess):
    sid = lead_session(sess)
    t = B.start_turn(sid, 'lead', text=directive(reply='[hb] seat x --harness fake-codex', exit=1))
    assert t['status'] == 'failed' and 'act_failed:1' in t['signals']
    assert 'x' not in [s['id'] for s in B.load_seats(B.sdir(sid))]
    assert B.get_log(sid)[-1]['text'].startswith('回合失败了，没有执行')


@pytest.mark.parametrize(('text', 'prefix'), [
    ('[hb]', '空的'), ('[hb] post --text a [hb] post --text b', '一行里'),
    ('```hb\nseat x --harness fake-codex', '```hb 块没有收尾'),
    ('```\nseat x --harness fake-codex\n```', '这个代码块没标 hb'),
])
def test_malformed_dispatch_is_reported(sess, text, prefix):
    sid = lead_session(sess)
    t = B.start_turn(sid, 'lead', text=directive(reply=text))
    assert B.get_log(sid)[-1]['text'].startswith(prefix)
    assert t['signals'].count('act_failed:1') == 1


def test_retry_keeps_queue_for_later_prompt(hub, sess):
    sid = lead_session(sess)
    path = hub / 'adapters.json'
    ads = B.read_json(path)
    ads['fake-agy']['denied_retry'] = 'Redo ' + directive(reply='retried')
    B.write_json_atomic(path, ads)
    t = B.start_turn(sid, 'lead', text=directive(hold='retry', denied_actions=[
        {'action': 'command', 'display_name': 'Bash'}]), detach=True)
    try:
        wait_for(lambda: B.get_turn(sid, t['id'])['pid'])
        q = B.start_turn(sid, 'lead', text='deferred-task ' + directive(reply='queue delivered'), detach=True)
        assert q.get('queued')
    finally:
        release('retry')
    d = B.sdir(sid)
    wait_for(lambda: len(B.list_turns(d)) == 3 and runners_gone(sid), timeout=70)
    first, retry, queued = B.list_turns(d)
    assert retry['retry_of'] == first['id'] and retry['drained'] == []
    assert queued['drained'] == [q['trigger']]
    assert 'deferred-task' not in (d/'turns'/retry['id']/'prompt.md').read_text(encoding='utf-8')
    assert 'deferred-task' in (d/'turns'/queued['id']/'prompt.md').read_text(encoding='utf-8')
    assert queued['status'] == 'done'

def test_crash_after_releasing_seat_starts_reserved_child_once(sess):
    sid = lead_session(sess)
    proc = subprocess.Popen([sys.executable, '-c', CRASH_RUNNER], cwd=ROOT, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8')
    args = [sid, 'lead', directive(reply='first', hold='parent'), 'next_turn']
    proc.stdin.write(json.dumps(args))
    proc.stdin.close()
    try:
        wait_for(lambda: any(t.get('pid') for t in B.list_turns(B.sdir(sid))))
        queued = B.start_turn(sid, 'lead', text=directive(reply='second'), detach=True)
        assert queued.get('queued')
        release('parent')
        assert proc.wait(timeout=45) == 73, proc.stderr.read()
        B.recover(sid)
        d = B.sdir(sid)
        wait_for(lambda: len(B.list_turns(d)) == 2 and runners_gone(sid)
                 and B.get_turn(sid,'t-2')['status'] == 'done', timeout=60)
        assert B.get_turn(sid, 't-2')['drained'] == [queued['trigger']]
        assert len([r for r in B.get_log(sid) if r['text'] == 'second']) == 1
    finally:
        release('parent')
        if proc.poll() is None:
            proc.kill()
        proc.wait()
