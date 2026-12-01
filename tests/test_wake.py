"""Alarms a seat sets to carry on later by itself (ARCHITECTURE 8.22)."""
import subprocess
import sys
import time

import pytest

import board as B
from conftest import ROOT, directive, release, runners_gone, wait_for


@pytest.fixture
def sid(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-claude', 'scope': 'all'})
    B.patch_session(sid, {'lead': 'lead', 'auto': {'relay': False, 'max_hops': 0}})
    return sid


def wakes(sid):
    return B.load_session(sid).get('wakes') or []


def test_an_alarm_waits_then_wakes_the_lead_with_its_text(sid, monkeypatch):
    started = []
    monkeypatch.setattr(B, 'spawn_runner', lambda sid_, tid: started.append(tid))
    now = time.time()
    r = B.schedule_wake(sid, {'in': '30m', 'text': '看一眼训练的 loss'}, now=now)
    lead = B.load_session(sid)['lead']
    assert r['wake']['seat'] == lead and wakes(sid)[0]['text'] == '看一眼训练的 loss'
    assert B.fire_due_wakes(sid, now=now + 29 * 60) == [] and not started  # not yet
    t, = B.fire_due_wakes(sid, now=now + 31 * 60)
    e = next(e for e in B.get_log(sid) if e['seq'] == t['trigger'])
    assert started == [t['id']] and t['seat'] == lead and '看一眼训练的 loss' in e['text']
    assert e['from'] == B.act_policy(B.load_session(sid))['sender']
    assert e['re'] == r['entry']['seq'] and wakes(sid) == []  # fired once, gone
    assert B.fire_due_wakes(sid, now=now + 99 * 60) == []


def test_durations_and_limits(sid):
    assert B._parse_in('1h30m') == 5400 and B._parse_in('90s') == 90
    with pytest.raises(B.BoardError):
        B._parse_in('soon')
    now = time.time()
    w = B.schedule_wake(sid, {'in': '5s', 'text': 'x'}, now=now)['wake']
    assert B.parse_iso(w['at']) >= now + B.wake_policy()['min_sec'] - 1  # never sooner than min_sec
    for _ in range(B.wake_policy()['max_pending'] - 1):
        B.schedule_wake(sid, {'in': '1h', 'text': 'y'}, now=now)
    with pytest.raises(B.BoardError) as ex:
        B.schedule_wake(sid, {'in': '1h', 'text': 'z'}, now=now)
    assert ex.value.status == 409
    B.cancel_wake(sid, w['id'])
    assert all(x['id'] != w['id'] for x in wakes(sid))


def test_the_lead_sets_one_in_its_reply(sid, monkeypatch):
    """`[hb] wake …` in a reply is an act like `[hb] run …`: the text-only lead can use it too."""
    lead = B.load_session(sid)['lead']
    reply = B.append_entry(sid, {'kind': 'msg', 'from': lead, 'to': [B.HUMAN], 'text': 'x'})
    turn = {'id': 't-x', 'seat': lead}
    fails = B._run_reply_acts(sid, B.load_session(sid), turn, reply['seq'],
                              [('[hb] wake --in 2h --text 继续写第二章', 'wake --in 2h --text 继续写第二章', '')])
    assert fails == 0 and wakes(sid)[0]['text'] == '继续写第二章' and wakes(sid)[0]['seat'] == lead


def test_an_archived_session_keeps_its_alarms_silent(sid, monkeypatch):
    monkeypatch.setattr(B, 'start_turn', lambda *a, **k: pytest.fail('archived sessions do not wake'))
    now = time.time()
    B.schedule_wake(sid, {'in': '2m', 'text': 'x'}, now=now)
    B.update_session(sid, lambda s: s.__setitem__('status', 'archived'))
    assert B.fire_due_wakes(sid, now=now + 3600) == [] and len(wakes(sid)) == 1


@pytest.mark.parametrize('busy', [False, True])
@pytest.mark.parametrize('point', ['before_receive', 'before_close'])
def test_wake_reconciles_across_process_exit_and_repeated_scans(sid, busy, point):
    if busy:
        lead = B.start_turn(sid, 'lead', text=directive(hold='waiting', reply='first'), detach=True)
        wait_for(lambda: B.get_turn(sid, lead['id']).get('pid'))
    now = time.time()
    w = B.schedule_wake(sid, {'in': '60s', 'text': directive(reply='resumed')}, now=now)['wake']
    due_at = now + 120
    crash = """
import os, sys
import board as B
sid, point, now = sys.argv[1:]
def exit_here(*args, **kwargs):
    os._exit(73)
if point == 'before_receive':
    B.start_turn = exit_here
else:
    B._close_wake = exit_here
B.fire_due_wakes(sid, now=float(now))
"""
    result = subprocess.run([sys.executable, '-B', '-c', crash, sid, point, str(due_at)], cwd=ROOT,
                            capture_output=True, timeout=30)
    assert result.returncode == 73, result.stderr
    assert wakes(sid) == [w]
    d = B.sdir(sid)
    delivery_id = f"wake:{w['id']}"
    if busy:
        assert len(B.get_seat(sid, 'lead')['queue']) == int(point == 'before_close')
        assert len(B.list_turns(d)) == 1
    else:
        assert len(B.list_turns(d)) == int(point == 'before_close')

    receipt, = B.fire_due_wakes(sid, now=due_at)
    assert B.fire_due_wakes(sid, now=due_at) == wakes(sid) == []
    if busy:
        queued, = B.get_seat(sid, 'lead')['queue']
        assert receipt['queued'] and queued['delivery_id'] == delivery_id
        release('waiting')
    wait_for(lambda: len(B.list_turns(d)) == 1 + int(busy) and runners_gone(sid))
    received = B.list_turns(d)[-1]
    assert received['status'] == 'done' and received['delivery_ids'] == [delivery_id]
    dispatch, = [e for e in B.get_log(sid) if e['re'] == w['id']]
    assert dispatch['seq'] == received['trigger']


def test_accepted_wake_that_never_launched_is_started_by_recovery(sid):
    now = time.time()
    w = B.schedule_wake(sid, {'in': '60s', 'text': directive(reply='woken')}, now=now)['wake']
    crash = """
import os, sys
import board as B
def exit_here(*args, **kwargs):
    os._exit(73)
B.spawn_runner = exit_here
B.fire_due_wakes(sys.argv[1], now=float(sys.argv[2]))
"""
    result = subprocess.run([sys.executable, '-B', '-c', crash, sid, str(now + 120)], cwd=ROOT,
                            capture_output=True, timeout=30)
    assert result.returncode == 73, result.stderr
    d = B.sdir(sid)
    received, = B.list_turns(d)
    assert received['runner_pid'] is None and wakes(sid) == [w]
    B.recover(sid)
    wait_for(lambda: B.get_turn(sid, received['id']).get('status') == 'done' and runners_gone(sid))
    closed, = B.fire_due_wakes(sid, now + 120)
    assert closed['id'] == received['id'] and B.fire_due_wakes(sid, now + 120) == []
    assert len(B.list_turns(d)) == 1 and wakes(sid) == []


def test_cancellation_wins_after_due_snapshot_before_acceptance(sid, monkeypatch):
    now = time.time()
    w = B.schedule_wake(sid, {'in': '60s', 'text': 'cancel this'}, now=now)['wake']
    submit = B.start_turn

    def cancel_before_accept(*args, **kwargs):
        B.cancel_wake(sid, w['id'])
        return submit(*args, **kwargs)

    monkeypatch.setattr(B, 'start_turn', cancel_before_accept)
    assert B.fire_due_wakes(sid, now=now + 120) == wakes(sid) == B.list_turns(B.sdir(sid)) == []
    assert [e['kind'] for e in B.get_log(sid)] == ['wake', 'mark']
