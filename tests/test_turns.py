import json
import os
import subprocess
import sys

import pytest

import board as B
from conftest import directive, sleeper, wait_for


def call(sid, tid):
    return json.loads((B.hub() / 'fake_store' / 'calls' / tid / 'fake_call.json').read_text(encoding='utf-8'))


def prompt_of(sid, tid):
    return (B.sdir(sid) / 'turns' / tid / 'prompt.md').read_text(encoding='utf-8')


def entries(sid):
    return B.get_log(sid)


def seat(sid, sid_seat='sol'):
    return B.get_seat(sid, sid_seat)


def test_fresh_then_resume_claude(sess, monkeypatch):
    sid = sess['id']
    monkeypatch.setenv('CLAUDECODE', '1')
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude', 'model': 'm-base', 'effort': 'high',
                     'env': {'FAKE_SEAT_ENV': 'yes'}, 'extra_args': ['--extra', 'x']})
    B.add_seat(sid, {'id': 'astra', 'harness': 'fake-codex'})
    B.post_entry(sid, {'kind': 'pin', 'text': 'PIN-ONE'})
    B.post_entry(sid, {'to': ['astra'], 'text': 'NOT-FOR-SOL'})
    reply = 'ok\n[worklog] chose Esc\n[ask] keep rows?\n```\n[pin] fenced\n```'
    t1 = B.start_turn(sid, 'sol', text='first task ' + directive(reply=reply))
    assert t1['status'] == 'done' and t1['mode'] == 'fresh'
    p1 = prompt_of(sid, t1['id'])
    assert 'PIN-ONE' in p1 and 'first task' in p1 and '- sol · fake-claude · m-base · high · write' in p1
    assert 'NOT-FOR-SOL' not in p1  # scope: addressed
    c1 = call(sid, t1['id'])
    assert c1['env']['CLAUDECODE'] is None  # cleared per adapter
    assert c1['env']['FAKE_SEAT_ENV'] == 'yes' and c1['env']['HARNESS_BOARD_SEAT'] == 'sol'
    assert '--extra' in c1['argv'] and '--rw' in c1['argv']
    s = seat(sid)
    h1 = s['lease']['handle']
    assert c1['argv'][c1['argv'].index('--session-id') + 1] == h1
    trigger = t1['trigger']
    assert s['lease']['cursor'] == trigger and s['lease']['turns'] == 1
    assert s['metrics']['input'] == 11 and s['metrics']['cache_read'] == 200
    assert s['metrics']['cache_write'] == 30 and s['metrics']['output'] == 7
    log = entries(sid)
    msg = next(e for e in log if e['seq'] == t1['reply_seq'])
    assert msg['from'] == 'sol' and msg['re'] == trigger and msg['data']['turn'] == t1['id']
    # markers surface while the turn runs (re = trigger, data.live) and are not repeated at the end (§8.3)
    kinds = [(e['kind'], e['text']) for e in log if (e.get('data') or {}).get('turn') == t1['id'] and e['kind'] != 'msg']
    assert kinds == [('worklog', 'chose Esc'), ('ask', 'keep rows?')]
    assert all(e['re'] == trigger and e['data']['live'] for e in log if e['kind'] in ('worklog', 'ask'))
    ask = next(e for e in log if e['kind'] == 'ask')
    assert ask['to'] == ['you'] and ask['state'] == 'open'

    B.post_entry(sid, {'kind': 'pin', 'text': 'PIN-TWO'})
    t2 = B.start_turn(sid, 'sol', text='second ' + directive(reply='two'))
    assert t2['status'] == 'done' and t2['mode'] == 'resume'
    p2 = prompt_of(sid, t2['id'])
    assert 'PIN-TWO' in p2 and 'second' in p2
    assert 'first task' not in p2 and 'PIN-ONE' not in p2 and 'fake-claude' not in p2
    c2 = call(sid, t2['id'])
    argv = c2['argv']
    assert argv[argv.index('--resume') + 1] == h1 and '--fork-session' in argv
    h2 = argv[argv.index('--session-id') + 1]
    s = seat(sid)
    assert s['lease']['handle'] == h2 != h1 and s['lease']['turns'] == 2 and s['lease']['cursor'] == t2['trigger']
    v = B.get_state(sid)['seats'][0]
    assert v['cache'] == 'hot' and v['running'] is False and 0 < v['cache_hit'] < 1


def test_failure_keeps_cursor_and_fork_pointer(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    B.start_turn(sid, 'sol', text='a ' + directive(reply='a'))
    before = seat(sid)['lease']
    t = B.start_turn(sid, 'sol', text='b ' + directive(reply='partial', exit=3))
    assert t['status'] == 'failed' and t['exit_code'] == 3 and 'nonzero_exit' in t['signals']
    assert seat(sid)['lease'] == before  # forked handle discarded, cursor not advanced
    t3 = B.start_turn(sid, 'sol', text='c ' + directive(reply='c'))
    assert 'b ' in prompt_of(sid, t3['id'])  # the failed turn's input is re-fed


def test_empty_reply_is_not_failure(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    t = B.start_turn(sid, 'sol', text=directive(reply=''))
    assert t['status'] == 'done' and t['signals'] == ['no_reply']
    msg = next(e for e in entries(sid) if e['seq'] == t['reply_seq'])
    assert msg['text'] == '' and msg['data']['signals'] == ['no_reply']


def test_text_dialect(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'plain', 'harness': 'fake-text'})
    t = B.start_turn(sid, 'plain', text=directive(reply='line1\n[pin] from text'))
    assert t['status'] == 'done' and seat(sid, 'plain')['lease'] is None
    log = entries(sid)
    assert next(e for e in log if e['seq'] == t['reply_seq'])['text'] == 'line1\n[pin] from text'
    pin = next(e for e in log if e['kind'] == 'pin')
    assert pin['state'] == 'proposed' and pin['from'] == 'plain'


def test_resume_failure_falls_back_to_fresh(sess, hub):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    B.start_turn(sid, 'sol', text='hello ' + directive(reply='r1'))
    h1 = seat(sid)['lease']['handle']
    os.remove(hub / 'fake_store' / h1)  # the native session vanished
    t = B.start_turn(sid, 'sol', text='again ' + directive(reply='r2'))
    assert t['status'] == 'done' and t['mode'] == 'fresh' and 'lease_reset' in t['signals']
    s = seat(sid)
    assert s['lease']['handle'] != h1 and s['lease']['turns'] == 1
    assert s['past_leases'][-1]['handle'] == h1 and s['past_leases'][-1]['reason'] == 'handle_lost'
    assert 'hello' in prompt_of(sid, t['id'])  # fresh lease is re-fed the blackboard


def test_codex_stream_handle(sess, hub):
    sid = sess['id']
    B.add_seat(sid, {'id': 'cx', 'harness': 'fake-codex'})
    t1 = B.start_turn(sid, 'cx', text=directive(reply='r1', usage={'input': 5, 'cache_read': 50, 'cache_write': 0,
                                                                  'output': 3}))
    h = seat(sid, 'cx')['lease']['handle']
    assert h and t1['lease_after']['handle'] == h
    m = seat(sid, 'cx')['metrics']
    assert (m['input'], m['cache_read'], m['output']) == (5, 50, 3)  # cached split out of input_tokens
    t2 = B.start_turn(sid, 'cx', text=directive(reply='r2'))
    assert t2['mode'] == 'resume' and call(sid, t2['id'])['argv'][-3:] == ['resume', h, '-']
    os.remove(hub / 'fake_store' / h)
    t3 = B.start_turn(sid, 'cx', text=directive(reply='r3'))
    assert t3['status'] == 'done' and 'lease_reset' in t3['signals'] and seat(sid, 'cx')['lease']['handle'] != h


def test_agy_silent_new_conversation_is_handle_loss(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'g', 'harness': 'fake-agy', 'model': 'flash'})
    t1 = B.start_turn(sid, 'g', text='one ' + directive(reply='r1'))
    h = seat(sid, 'g')['lease']['handle']
    assert t1['status'] == 'done' and h
    assert call(sid, t1['id'])['prompt'].startswith(prompt_of(sid, t1['id'])[:20])  # stdin_json unwrapped by fake
    t2 = B.start_turn(sid, 'g', text='two ' + directive(reply='r2', new_handle='other-convo'))
    assert 'lease_reset' in t2['signals'] and t2['status'] == 'done' and t2['mode'] == 'fresh'
    assert 'one' in prompt_of(sid, t2['id'])


def test_turn_level_model_override(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude', 'model': 'seat-model', 'effort': 'low'})
    t = B.start_turn(sid, 'sol', text=directive(reply='x'), model='Weird/Model-9.9[1m]', effort='ultra')
    argv = call(sid, t['id'])['argv']
    assert argv[argv.index('--model') + 1] == 'Weird/Model-9.9[1m]' and argv[argv.index('--effort') + 1] == 'ultra'
    assert seat(sid)['model'] == 'seat-model' and t['model'] == 'Weird/Model-9.9[1m]'
    t2 = B.start_turn(sid, 'sol', text=directive(reply='y'))
    argv = call(sid, t2['id'])['argv']
    assert argv[argv.index('--model') + 1] == 'seat-model' and t2['mode'] == 'resume'  # lease not cut


def test_lease_policy_only_when_set(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    B.start_turn(sid, 'sol', text=directive(reply='x'))
    assert B.preview(sid, 'sol')['mode'] == 'resume'
    B.patch_seat(sid, 'sol', {'lease_policy': {'max_ctx_tokens': 10}})
    pv = B.preview(sid, 'sol', text='hi')
    assert pv['mode'] == 'fresh' and pv['est_tokens'] > 0 and pv['cache'] == 'hot'
    t = B.start_turn(sid, 'sol', text=directive(reply='y'))
    assert t['mode'] == 'fresh' and 'lease_rotated:max_ctx_tokens' in t['signals']
    assert seat(sid)['past_leases'][-1]['reason'] == 'policy:max_ctx_tokens'


def test_release_and_preview(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    pv = B.preview(sid, 'sol', text='hello')
    assert pv['mode'] == 'fresh' and pv['cache'] == 'none' and pv['lease_ctx_tokens'] == 0
    B.start_turn(sid, 'sol', text=directive(reply='x'))
    pv = B.preview(sid, 'sol', text='hello')
    assert pv['mode'] == 'resume' and pv['lease_ctx_tokens'] == 248 and 'hello' in pv['prompt']
    B.release(sid, 'sol', 'manual')
    s = seat(sid)
    assert s['lease'] is None and s['past_leases'][-1]['reason'] == 'manual'
    assert B.preview(sid, 'sol')['mode'] == 'fresh'


def test_scope_all_and_threads(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-claude', 'scope': 'all'})
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    root = B.post_entry(sid, {'to': ['sol'], 'text': 'THREAD-ROOT'})
    B.post_entry(sid, {'from': 'astra', 'to': ['you'], 're': root['seq'], 'text': 'IN-THREAD-REPLY'})
    B.post_entry(sid, {'from': 'astra', 'to': ['you'], 'text': 'UNRELATED'})
    p_sol = B.preview(sid, 'sol')['prompt']
    assert 'THREAD-ROOT' in p_sol and 'IN-THREAD-REPLY' in p_sol and 'UNRELATED' not in p_sol
    assert 'UNRELATED' in B.preview(sid, 'lead')['prompt']


def _dead(pid):
    return not B.pid_alive(pid)


def test_timeout_kills_exact_tree(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    bystander = sleeper()
    try:
        t = B.start_turn(sid, 'sol', text=directive(reply='never', sleep=60, spawn_child=True), timeout=3)
        assert t['status'] == 'timeout' and 'timeout' in t['signals']
        child = int((B.hub() / 'fake_store' / 'calls' / t['id'] / 'child.pid').read_text())
        wait_for(lambda: _dead(t['pid']) and _dead(child), timeout=10)
        assert B.pid_alive(bystander.pid)
        assert seat(sid).get('running_turn') is None
    finally:
        bystander.kill()


def test_stop_from_another_caller(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    bystander = sleeper()
    try:
        t = B.start_turn(sid, 'sol', text=directive(reply='never', sleep=60, spawn_child=True), detach=True)
        td = B.sdir(sid) / 'turns' / t['id']
        cp = B.hub() / 'fake_store' / 'calls' / t['id'] / 'child.pid'
        wait_for(lambda: cp.exists())
        q = B.start_turn(sid, 'sol', text='second while busy')  # busy: queued, not refused (§8.1)
        assert q['queued'] and q['seat'] == 'sol' and B.get_seat(sid, 'sol')['queue'][0]['seq'] == q['trigger']
        tj = B.read_json(td / 'turn.json')
        child = int(cp.read_text())
        assert B.pid_alive(tj['pid'], tj['pid_ctime']) and B.pid_alive(child)
        r = subprocess.run([sys.executable, str(B.ROOT / 'board.py'), 'stop', '-s', sid, '--seat', 'sol'],
                           capture_output=True, timeout=60)
        assert r.returncode == 0, r.stdout
        wait_for(lambda: B.read_json(td / 'turn.json')['status'] == 'stopped', timeout=20)
        wait_for(lambda: _dead(tj['pid']) and _dead(child), timeout=10)
        wait_for(lambda: _dead(tj['runner_pid']), timeout=20)
        assert B.pid_alive(bystander.pid)
        assert 'stopped' in B.read_json(td / 'turn.json')['signals']
        # the runner is gone (waited above), so nothing can continue the queue any more: a manual stop keeps it
        s = B.get_seat(sid, 'sol')
        assert s.get('running_turn') is None and [x['seq'] for x in s['queue']] == [q['trigger']]
    finally:
        bystander.kill()


def test_crash_leftover_is_reclaimed(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    dead = subprocess.Popen([sys.executable, '-c', 'pass'])
    dead.wait()
    harness = sleeper()
    bystander = sleeper()
    try:
        td = B.sdir(sid) / 'turns' / 't-7'
        (td / 'out').mkdir(parents=True)
        B.write_json_atomic(td / 'turn.json', {
            'id': 't-7', 'seat': 'sol', 'status': 'running', 'started': B.now_iso(), 'signals': [],
            'runner_pid': dead.pid, 'runner_ctime': 1, 'pid': harness.pid,
            'pid_ctime': B.process_create_time(harness.pid)})
        with B.seat_txn(sid, 'sol') as (_, s):
            s['running_turn'] = 't-7'
        assert B.recover(sid) == ['t-7']
        t = B.get_turn(sid, 't-7')
        assert t['status'] == 'failed' and 'orphaned' in t['signals']
        wait_for(lambda: harness.poll() is not None, timeout=10)
        assert B.pid_alive(bystander.pid)
        assert seat(sid).get('running_turn') is None
        assert B.start_turn(sid, 'sol', text=directive(reply='ok'))['status'] == 'done'
    finally:
        harness.kill()
        bystander.kill()


def test_say_and_veto_rerun(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    r = B.say(sid, {'to': ['sol'], 'text': 'do it ' + directive(reply='[worklog] dropped rows'), 'detach': False})
    assert r['entry']['to'] == ['sol'] and r['turns'][0]['status'] == 'done'
    wl = next(e for e in entries(sid) if e['kind'] == 'worklog')
    v = B.mark(sid, {'re': wl['seq'], 'op': 'veto', 'text': 'keep rows ' + directive(reply='redone'), 'run': True,
                     'detach': False})
    assert v['turn']['status'] == 'done' and v['turn']['trigger'] == v['entry']['seq']
    assert 'keep rows' in prompt_of(sid, v['turn']['id'])
    assert next(e for e in entries(sid) if e['seq'] == wl['seq'])['state'] == 'vetoed'


def test_seat_can_post_via_cli(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    env = dict(os.environ, HARNESS_BOARD_SESSION=sid, HARNESS_BOARD_SEAT='sol')
    r = subprocess.run([sys.executable, str(B.ROOT / 'board.py'), 'post', '--kind', 'worklog', '--text', 'via cli'],
                       capture_output=True, env=env, timeout=60)
    assert r.returncode == 0
    e = json.loads(r.stdout.decode('utf-8'))['entry']
    assert e['from'] == 'sol' and e['kind'] == 'worklog'
