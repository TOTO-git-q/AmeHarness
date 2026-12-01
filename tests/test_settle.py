"""Exercise recovery in a new process after an actual exit at a durable boundary."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
from threading import Event

import pytest

import board as B
from conftest import ROOT, directive, release, runners_gone, wait_for
from test_receipt import _setup as setup_receipt

CRASH_RUNNER = '''
import json, os, sys
import board as B
sid, seat, text, point, *options = json.loads(sys.stdin.read())
sender, hold_child = options or [None, False]
if hold_child:
    B.spawn_runner = lambda *_: None
save = B._save_settlement
def checkpoint(ctx):
    rec = ctx['rec']
    effect = rec['effects'].get(point, {})
    if point.startswith('after:') and point[6:] in rec['done']:
        save(ctx)
        os._exit(73)
    if 'result' in effect or (point == 'after_reply_step' and 'reply' in rec['done']):
        # For after_reply_step the ledger must contain the completed reply step.
        if point == 'after_reply_step':
            save(ctx)
        os._exit(73)
    save(ctx)
B._save_settlement = checkpoint
B.start_turn(sid, seat, text=text, from_=sender)
'''


def crash(sid, seat, reply, point, sender=None, hold_child=False):
    message = json.dumps([sid, seat, directive(chunks=['working'], reply=reply), point, sender, hold_child])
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
        ref = B.upload(sid, 'deferred-image.png', b'img')
        q = B.start_turn(sid, 'lead', text='deferred-task ' + directive(reply='queue delivered'),
                         refs=[{'path': ref['path'], 'image': ref['path']}], detach=True)
        assert q.get('queued')
    finally:
        release('retry')
    d = B.sdir(sid)
    wait_for(lambda: len(B.list_turns(d)) == 3 and runners_gone(sid), timeout=70)
    first, retry, queued = B.list_turns(d)
    assert retry['retry_of'] == first['id'] and retry['drained'] == []
    assert queued['drained'] == [q['trigger']]
    retry_prompt = (d / 'turns' / retry['id'] / 'prompt.md').read_text(encoding='utf-8')
    queued_prompt = (d / 'turns' / queued['id'] / 'prompt.md').read_text(encoding='utf-8')
    assert 'deferred-task' not in retry_prompt and 'deferred-image.png' not in retry_prompt
    assert 'deferred-task' in queued_prompt and 'deferred-image.png' in queued_prompt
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


def test_archive_refuses_pending_relay_and_forced_archive_cancels_it(sess):
    sid = sess['id']
    for seat in ('lead', 'worker'):
        B.add_seat(sid, {'id': seat, 'harness': 'fake-agy', 'access': 'read'})
    crash(sid, 'worker', 'result for lead', 'after:turn_end', sender='lead')
    t = B.get_turn(sid, 't-1')
    assert t['status'] == 'done' and t['relay_delivery']['status'] == 'pending'
    d = B.sdir(sid)
    before = (d / 'turns/t-1/settle.json').read_bytes()
    assert B.get_state(sid)['inflight_turns'] == ['t-1']
    assert (d / 'turns/t-1/settle.json').read_bytes() == before
    with pytest.raises(B.BoardError) as ex:
        B.archive_session(sid)
    assert ex.value.status == 409 and ex.value.extra == {'running': ['t-1']}
    assert B.archive_session(sid, stop_=True)['status'] == 'archived'
    B.unarchive_session(sid)
    assert B.recover(sid) == B.recover(sid) == []
    assert len(B.list_turns(d)) == 1
    edge = next(e for e in B.topology(sid)['edges'] if e['kind'] == 'reply')
    assert edge['relay_delivery'] == {'status': 'cancelled', 'seat': 'lead', 'trigger': t['reply_seq']}
    assert 'relay:lead' not in B.get_turn(sid, 't-1')['signals']


def test_recover_after_relay_acceptance_launches_the_same_receiver_once(sess):
    sid = sess['id']
    for seat in ('lead', 'worker'):
        B.add_seat(sid, {'id': seat, 'harness': 'fake-agy', 'access': 'read'})
    crash(sid, 'worker', 'reply once', 'relay', sender='lead', hold_child=True)
    assert B.get_turn(sid, 't-1')['relay_delivery']['status'] == 'pending'
    assert B.get_turn(sid, 't-2')['runner_pid'] is None
    B.recover(sid)
    B.recover(sid)
    d = B.sdir(sid)
    wait_for(lambda: runners_gone(sid) and B.get_turn(sid, 't-2')['status'] == 'done', timeout=45)
    assert len(B.list_turns(d)) == 2
    t = B.get_turn(sid, 't-1')
    assert t['relay_delivery'] == {'status': 'delivered', 'seat': 'lead', 'trigger': t['reply_seq'], 'turn': 't-2'}
    assert sum(row['text'] == 'reply once' and row.get('data', {}).get('turn') == 't-1'
               for row in B.get_log(sid)) == 1
    assert all(sum(row['ev'] == 'end' for row in B.turn_live(sid, tid)) == 1 for tid in ('t-1', 't-2'))


def test_stop_all_includes_downstream_accepted_before_settlement_crash(sess):
    sid = lead_session(sess)
    B.add_seat(sid, {'id': 'worker', 'harness': 'fake-agy', 'access': 'read'})
    crash(sid, 'lead', '[hb] run --seat worker --text accepted', 'act_0', hold_child=True)
    assert B.stop_all(sid) == {'stopped': ['t-1', 't-2'], 'pending': []}
    B.recover(sid)
    B.recover(sid)
    turns = B.list_turns(B.sdir(sid))
    assert [t['status'] for t in turns] == ['stopped', 'stopped']
    assert turns[1]['pid'] is None


def test_stop_all_blocks_dispatch_between_action_check_and_acceptance(sess, monkeypatch):
    sid = lead_session(sess)
    B.add_seat(sid, {'id': 'worker', 'harness': 'fake-agy', 'access': 'read'})
    action_ready = Event()
    resume_action = Event()
    run_acts = B._run_reply_acts

    def delayed_act(*args):
        action_ready.set()
        assert resume_action.wait(20)
        return run_acts(*args)

    monkeypatch.setattr(B, '_run_reply_acts', delayed_act)
    with ThreadPoolExecutor(2) as pool:
        run = pool.submit(B.start_turn, sid, 'lead', text=directive(reply='[hb] run --seat worker --text denied'))
        try:
            assert action_ready.wait(20)
            stop = pool.submit(B.stop_all, sid)
            wait_for(lambda: (B.tdir_of(sid, 't-1') / 'stop').exists())
        finally:
            resume_action.set()
        assert stop.result(timeout=20) == {'stopped': ['t-1'], 'pending': []}
        assert run.result(timeout=20)['status'] == 'stopped'
    assert [t['id'] for t in B.list_turns(B.sdir(sid))] == ['t-1']
    assert not any(row['text'] == 'denied' for row in B.get_log(sid))
