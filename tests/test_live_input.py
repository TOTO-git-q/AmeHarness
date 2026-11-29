"""§8.16 live input: a message to a seat whose running CLI reads input mid-turn goes into that turn, not the queue.

The person (2026-11-29): "我中途给主控发信息他不理我" — the lead was deep in a long turn and the message sat in the
queue until that turn ended."""
import json

import pytest

import board as B
from conftest import directive, release, runners_gone, wait_for


@pytest.fixture
def lead(sess, hub):
    ads = json.loads((hub / 'adapters.json').read_text(encoding='utf-8'))
    ads['fake-agy']['live_input'] = True
    (hub / 'adapters.json').write_text(json.dumps(ads), encoding='utf-8')
    sid = sess['id']
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-agy', 'access': 'read', 'scope': 'all'})
    B.patch_session(sid, {'lead': 'lead'})
    return sid


def _open(sid, tid):
    return wait_for(lambda: B.get_turn(sid, tid).get('input_open'), timeout=60)


def _turns(sid):
    return B.list_turns(B.sdir(sid))


def test_a_message_to_a_busy_seat_goes_into_its_running_turn(lead):
    sid = lead
    t = B.start_turn(sid, 'lead', text=directive(reply='first', hold='L'), detach=True)
    _open(sid, t['id'])
    q = B.start_turn(sid, 'lead', text='one more thing ' + directive(reply='second'))
    assert q['queued'] and q['injected'] and q['turn'] == t['id']
    assert B.get_seat(sid, 'lead')['queue'] == []
    wait_for(lambda: q['trigger'] in (B.get_turn(sid, t['id']).get('injected') or []), timeout=30)
    assert any(e['ev'] == 'inject' and e['data']['seq'] == q['trigger'] for e in B.turn_live(sid, t['id']))
    release('L')
    done = wait_for(lambda: (v := B.get_turn(sid, t['id']))['status'] == 'done' and v, timeout=60)
    wait_for(lambda: runners_gone(sid), timeout=30)
    reply = B.get_log(sid, done['reply_seq'] - 1)[0]
    assert reply['text'] == 'first\n\nsecond'  # the CLI answered it right after, in the same process
    assert len(_turns(sid)) == 1 and not done.get('input_open')  # no follow-up turn for a message already answered
    lease = B.get_seat(sid, 'lead')['lease']
    assert q['trigger'] in lease['seen']
    prompt = B.build_prompt(sid, B.get_seat(sid, 'lead'), 'resume')[0]
    assert 'one more thing' not in prompt  # already read: not "new" next time


def test_a_cli_that_reads_it_mid_turn_answers_in_one_reply(lead):
    sid = lead
    t = B.start_turn(sid, 'lead', text=directive(reply='first', hold='L', absorb=True), detach=True)
    _open(sid, t['id'])
    q = B.start_turn(sid, 'lead', text='btw ' + directive(reply='also that'))
    wait_for(lambda: q['trigger'] in (B.get_turn(sid, t['id']).get('injected') or []), timeout=30)
    release('L')
    done = wait_for(lambda: (v := B.get_turn(sid, t['id']))['status'] == 'done' and v, timeout=60)
    assert B.get_log(sid, done['reply_seq'] - 1)[0]['text'] == 'first\nalso that'
    wait_for(lambda: runners_gone(sid), timeout=30)
    assert len(_turns(sid)) == 1


def test_a_message_the_turn_did_not_answer_goes_back_to_the_queue(lead):
    sid = lead
    t = B.start_turn(sid, 'lead', text=directive(reply='', hold='L', exit=3), detach=True)
    _open(sid, t['id'])
    q = B.start_turn(sid, 'lead', text='are you there ' + directive(reply='yes'))
    wait_for(lambda: q['trigger'] in (B.get_turn(sid, t['id']).get('injected') or []), timeout=30)
    release('L')
    wait_for(lambda: B.get_turn(sid, t['id'])['status'] == 'failed', timeout=60)
    nxt = wait_for(lambda: next((x for x in _turns(sid) if x['id'] != t['id'] and x['status'] == 'done'), None),
                   timeout=60)
    assert nxt['trigger'] == q['trigger']  # it was not lost with the failed turn
    assert B.get_log(sid, nxt['reply_seq'] - 1)[0]['text'] == 'yes'


def test_a_call_that_asks_for_its_own_turn_still_queues(lead):
    sid = lead
    t = B.start_turn(sid, 'lead', text=directive(reply='first', hold='L'), detach=True)
    _open(sid, t['id'])
    q = B.start_turn(sid, 'lead', text='with another model ' + directive(reply='x'), model='other-model')
    assert q['queued'] and not q.get('injected')
    assert [i['seq'] for i in B.get_seat(sid, 'lead')['queue']] == [q['trigger']]
    release('L')
    wait_for(lambda: runners_gone(sid) and len(_turns(sid)) == 2
             and all(x['status'] == 'done' for x in _turns(sid)), timeout=60)


def test_no_live_input_without_the_adapter_flag(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-agy', 'access': 'read'})
    t = B.start_turn(sid, 'w', text=directive(reply='first', hold='W'), detach=True)
    wait_for(lambda: B.get_turn(sid, t['id'])['status'] == 'running' and B.get_turn(sid, t['id']).get('pid'),
             timeout=60)
    q = B.start_turn(sid, 'w', text='queued ' + directive(reply='later'))
    assert q['queued'] and not q.get('injected')
    release('W')
    wait_for(lambda: runners_gone(sid) and len(_turns(sid)) == 2
             and all(x['status'] == 'done' for x in _turns(sid)), timeout=60)


# §8.17 — the person stopped the lead after 46 minutes and the next turn had forgotten all of it: the lease stayed on
# the record from before that turn.  A CLI whose record of a stopped turn can be resumed (adapter `resume_partial`)
# now goes on from there.

def _claude_seat(sess, hub, keep):
    ads = json.loads((hub / 'adapters.json').read_text(encoding='utf-8'))
    ads['fake-claude']['resume_partial'] = keep
    (hub / 'adapters.json').write_text(json.dumps(ads), encoding='utf-8')
    sid = sess['id']
    B.add_seat(sid, {'id': 'c', 'harness': 'fake-claude'})
    assert B.start_turn(sid, 'c', text=directive(reply='ok'))['status'] == 'done'
    return sid


def _stop_mid_work(sid, text):
    t = B.start_turn(sid, 'c', text=text + ' ' + directive(chunks=['working', 'more'], hold='S', hold_before_chunk=1),
                     detach=True)
    wait_for(lambda: any(e['ev'] == 'text' and 'working' in e['text'] for e in B.turn_live(sid, t['id'])), timeout=60)
    B.stop(sid, 'c')
    release('S')
    return wait_for(lambda: (v := B.get_turn(sid, t['id']))['status'] == 'stopped' and v, timeout=60)


def _session_id(turn):
    return turn['argv'][turn['argv'].index('--session-id') + 1]


def test_a_stopped_turn_is_where_the_next_one_goes_on(sess, hub):
    sid = _claude_seat(sess, hub, True)
    stopped = _stop_mid_work(sid, 'long job')
    assert 'kept_partial' in stopped['signals']
    lease = B.get_seat(sid, 'c')['lease']
    assert lease['handle'] == _session_id(stopped) and lease['turns'] == 2
    nxt = B.start_turn(sid, 'c', text='what now ' + directive(reply='going on'))
    assert nxt['status'] == 'done' and nxt['mode'] == 'resume'
    assert nxt['argv'][nxt['argv'].index('--resume') + 1] == _session_id(stopped)
    prompt = (B.sdir(sid) / 'turns' / nxt['id'] / 'prompt.md').read_text(encoding='utf-8')
    assert 'what now' in prompt and 'long job' not in prompt  # the stopped turn's own input is in its record


def test_without_the_flag_a_stopped_turn_leaves_the_lease_alone(sess, hub):
    sid = _claude_seat(sess, hub, False)
    before = B.get_seat(sid, 'c')['lease']
    stopped = _stop_mid_work(sid, 'long job')
    assert 'kept_partial' not in stopped['signals']
    assert B.get_seat(sid, 'c')['lease'] == before
