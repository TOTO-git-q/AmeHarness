"""Alarms a seat sets to carry on later by itself (ARCHITECTURE 8.22)."""
import json
import time

import pytest

import board as B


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
    monkeypatch.setattr(B, 'start_turn', lambda sid_, seat, **kw: started.append((seat, kw)) or {'seat': seat})
    now = time.time()
    r = B.schedule_wake(sid, {'in': '30m', 'text': '看一眼训练的 loss'}, now=now)
    lead = B.load_session(sid)['lead']
    assert r['wake']['seat'] == lead and wakes(sid)[0]['text'] == '看一眼训练的 loss'
    assert B.fire_due_wakes(sid, now=now + 29 * 60) == [] and not started  # not yet
    assert len(B.fire_due_wakes(sid, now=now + 31 * 60)) == 1
    seat, kw = started[0]
    assert seat == lead and '看一眼训练的 loss' in kw['text'] and kw['from_'] == B.act_policy(B.load_session(sid))['sender']
    assert kw['re_'] == r['entry']['seq'] and wakes(sid) == []  # fired once, gone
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
