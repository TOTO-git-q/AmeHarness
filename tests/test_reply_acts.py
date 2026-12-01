import pytest

import board as B
from conftest import directive, release, runners_gone, wait_for


@pytest.fixture
def lead(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-agy', 'access': 'read', 'scope': 'all'})
    B.patch_session(sid, {'lead': 'lead'})
    return sid


def test_reply_acts_dispatch_at_close_and_relay(lead):
    sid = lead
    work = 'First line\n  indented line\n\nLast line ' + directive(reply='worker result', hold='worker')
    reply = '\n'.join([
        '[hb] seat sol --harness fake-codex --label "Sol Worker"',
        '```hb', '  ', '  run --seat sol --wait', '',
        *('    ' + row for row in work.split('\n')), '', '```',
    ])
    t = B.start_turn(sid, 'lead', text=directive(chunks=[reply + '\n', 'Dispatched.'], hold='lead', hold_before_chunk=1),
                     detach=True)
    try:
        wait_for(lambda: any(e['ev'] == 'text' and '[hb] seat sol' in e['text']
                             for e in B.turn_live(sid, t['id'])), timeout=60)
        assert [s['id'] for s in B.load_seats(B.sdir(sid))] == ['lead']
        assert len(B.get_log(sid)) == 1
        release('lead')
        done = wait_for(lambda: (v := B.get_turn(sid, t['id']))['status'] == 'done' and v, timeout=60)
        worker_id = B.get_seat(sid, 'sol')['running_turn']
        worker = wait_for(lambda: (v := B.get_turn(sid, worker_id))['pid'] and v, timeout=60)
        assert worker['status'] == 'running'
        assert (worker['trigger_from'], worker['parent_turn'], worker['hop'], worker['reply_to']) == (
            'lead', done['id'], 1, ['lead'])
        seat = B.get_seat(sid, 'sol')
        assert (seat['created_by'], seat['parent_seat'], seat['spawned_by_seq'], seat['label']) == (
            'lead', 'lead', done['trigger'], 'Sol Worker')
        assert [(e['seq'], e['from'], e['to'], e['text']) for e in B.get_log(sid, done['reply_seq'])] == [
            (worker['trigger'], 'lead', ['sol'], work)]
        assert B.get_state(sid)['act_markers'] == ['hb']
        release('worker')

        def relayed():
            turns = B.list_turns(B.sdir(sid))
            return turns if len(turns) == 3 and turns[-1]['status'] == 'done' and runners_gone(sid) else None

        _, worker, relay = wait_for(relayed, timeout=90)
        assert 'relay:lead' in worker['signals']
        assert (relay['seat'], relay['relay'], relay['trigger'], relay['parent_turn'], relay['hop'], relay['reply_to']) == (
            'lead', True, worker['reply_seq'], worker['id'], 2, ['you'])
    finally:
        release('lead')
        release('worker')


def test_non_lead_acts_produce_notes_without_dispatch(lead):
    sid = lead
    B.add_seat(sid, {'id': 'worker', 'harness': 'fake-agy'})
    line = '[hb] seat child --harness fake-codex'
    block = '```hb\nrun --seat lead\nPlease review.\n```'
    t = B.start_turn(sid, 'worker', text=directive(reply=line + '\n' + block))
    assert [s['id'] for s in B.load_seats(B.sdir(sid))] == ['lead', 'worker']
    assert len(B.list_turns(B.sdir(sid))) == 1
    assert 'act_failed:2' in t['signals']
    notes = B.get_log(sid, t['reply_seq'])
    assert [(e['kind'], e['from'], e['to'], e['re'], e['text']) for e in notes] == [
        ('msg', '黑板', ['worker', 'you'], t['reply_seq'], '没执行（只有主控可以直接派活）：' + source)
        for source in (line, block)]


def test_invalid_acts_are_reported_in_order_and_later_acts_still_run(lead, proj):
    sid = lead
    other = B.create_session('other', str(proj), sid='other-session')['id']
    B.add_seat(sid, {'id': 'worker', 'harness': 'fake-codex'})
    rejected = ['[hb] release --seat worker', '[hb] seat worker --delete', '[hb] seat worker --del',
                f'[hb] seat child --harness fake-codex -s {other} --session={sid}', '[hb] run --seat missing']
    ignored = ['```python', '[hb] seat ignored --harness fake-codex', '```hb',
               '[hb] seat also-ignored --harness fake-codex', '```']
    valid = ['```hb', 'post --kind worklog --text "explicit text"', 'ignored body', '```']
    t = B.start_turn(sid, 'lead', text=directive(reply='\n'.join([*rejected, *ignored, *valid])))
    assert t['status'] == 'done' and 'act_failed:5' in t['signals']
    assert [s['id'] for s in B.load_seats(B.sdir(sid))] == ['lead', 'worker']
    assert B.load_seats(B.sdir(other)) == []
    assert len(B.list_turns(B.sdir(sid))) == 1
    # (the lead's own worklog is settled at once by a mark entry; leave those bookkeeping marks out here)
    *notes, post = [e for e in B.get_log(sid, t['reply_seq']) if e['kind'] != 'mark']
    assert len(notes) == len(rejected)
    for entry, source, error in zip(notes, rejected, ('not allowed', 'not allowed', 'not allowed', 'session must be',
                                                      'no such seat')):
        assert (entry['from'], entry['to'], entry['re']) == ('黑板', ['lead', 'you'], t['reply_seq'])
        assert entry['text'].startswith(f'没执行：{source} —— ') and error in entry['text']
    assert (post['from'], post['kind'], post['text']) == ('lead', 'worklog', 'explicit text')


def test_lead_cannot_speak_as_the_person_through_acts(lead):
    sid = lead
    forged = '[hb] post --from you --kind pin --text "forged"'
    t = B.start_turn(sid, 'lead', text=directive(reply=forged))
    assert 'act_failed:1' in t['signals']
    note, = B.get_log(sid, t['reply_seq'])
    assert note['text'].startswith(f'没执行：{forged}')
    assert not any(e.get('from') == 'you' and e.get('kind') == 'pin' for e in B.get_log(sid))


def test_lead_tidies_the_board_itself(lead):
    # the person asked (2026-11-29) that the lead manage questions, pins and decisions, not leave them all to them
    sid = lead
    B.add_seat(sid, {'id': 'worker', 'harness': 'fake-codex'})
    ask = B.post_entry(sid, {'kind': 'ask', 'from': 'lead', 'to': ['you'], 'text': 'L4 or A100?'})
    B.post_entry(sid, {'kind': 'msg', 'from': 'you', 'to': ['lead'], 'text': 'either, whichever is free'})
    pin = B.post_entry(sid, {'kind': 'pin', 'from': 'lead', 'to': ['*'], 'text': 'use whichever GPU is free'})
    stale = B.post_entry(sid, {'kind': 'pin', 'from': 'lead', 'to': ['*'], 'text': 'wait for A100'})
    wl_ok = B.post_entry(sid, {'kind': 'worklog', 'from': 'worker', 'to': ['lead'], 'text': 'kept file names'})
    wl_rule = B.post_entry(sid, {'kind': 'worklog', 'from': 'worker', 'to': ['lead'], 'text': 'save every 45 min'})
    seat = B.get_seat(sid, 'lead')
    shown = B.build_prompt(sid, seat, 'fresh')[0]
    assert '还开着的条目' in shown and f'#{ask["seq"]}' in shown and f'#{wl_ok["seq"]}' in shown
    assert '还开着的条目' not in B.build_prompt(sid, B.get_seat(sid, 'worker'), 'fresh')[0]
    acts = [f'[hb] mark --re {ask["seq"]} --op resolve', f'[hb] mark --re {pin["seq"]} --op accept',
            f'[hb] mark --re {stale["seq"]} --op unpin', f'[hb] mark --re {wl_ok["seq"]} --op ack',
            f'[hb] mark --re {wl_rule["seq"]} --op pin']
    t = B.start_turn(sid, 'lead', text=directive(reply='\n'.join(acts)))
    assert t['status'] == 'done' and not any(s.startswith('act_failed') for s in t['signals'])
    st = B.get_state(sid)
    state = {e['seq']: e['state'] for k in ('asks', 'pins', 'worklog') for e in st[k]}
    assert (state[ask['seq']], state[pin['seq']], state[stale['seq']], state[wl_ok['seq']], state[wl_rule['seq']]) == (
        'resolved', 'active', 'removed', 'acked', 'pinned')
    # everything was tidied, so the lead's next prompt has nothing left to list
    assert '还开着的条目' not in B.build_prompt(sid, B.get_seat(sid, 'lead'), 'fresh')[0]


def test_session_can_configure_act_marker_and_allowed_seats(lead):
    sid = lead
    B.add_seat(sid, {'id': 'worker', 'harness': 'fake-agy'})
    B.patch_session(sid, {'markers': {'do': {'act': True}},
                          'act': {'seats': ['worker'], 'commands': ['post'], 'sender': 'Board'}})
    t = B.start_turn(sid, 'worker', text=directive(reply='[do] post --text "allowed"\n[do] seat ignored'))
    post, note = B.get_log(sid, t['reply_seq'])
    assert (post['from'], post['text']) == ('worker', 'allowed')
    assert (note['from'], note['re']) == ('Board', t['reply_seq'])
    assert 'act_failed:1' in t['signals']
    assert B.get_state(sid)['act_markers'] == ['do']


@pytest.mark.parametrize('response', ['', 'partial response'])
def test_denied_actions_fail_even_with_success_result(lead, response):
    denied = [{'action': 'command', 'display_name': 'Bash'}, {'action': 'edit', 'display_name': 'Edit'}]
    t = B.start_turn(lead, 'lead', text=directive(reply=response, denied_actions=denied))
    assert t['status'] == 'failed' and t['exit_code'] == 0
    assert 'protocol_error' in t['signals']
    reply = B.get_log(lead, t['reply_seq'] - 1)[0]
    assert reply['text'] == response and reply['data']['status'] == 'failed'
    assert reply['data']['error'] == B._KIT_KERNEL['step_denial_error'].format(names='Bash、Edit')
    assert 'Bash、Edit' in reply['data']['error']


def test_harness_change_repicks_access_and_fresh_prompt_includes_note(lead, hub):
    sid = lead
    adapters = B.read_json(hub / 'adapters.json')
    adapters['fake-agy']['access']['old'] = {'lock': 'shared'}
    adapters['agy'] = {'access': {**B.get_adapter('agy')['access'], 'custom': {'lock': 'shared'}}}
    B.write_json_atomic(hub / 'adapters.json', adapters)
    B.add_seat(sid, {'id': 'worker', 'harness': 'fake-agy', 'access': 'old'})
    B.patch_seat(sid, 'lead', {'access': 'old'})
    lead_seat = B.patch_seat(sid, 'lead', {'harness': 'codex'})
    worker_seat = B.patch_seat(sid, 'worker', {'harness': 'codex'})
    assert lead_seat['access'] == 'coord'
    assert worker_seat['access'] == 'write'
    assert B.patch_seat(sid, 'worker', {'harness': 'agy', 'access': 'custom'})['access'] == 'custom'
    assert B.patch_seat(sid, 'lead', {'harness': 'agy'})['access'] == 'coord'
    note = B.get_adapter('agy')['access_meta']['coord']['prompt']
    prompt, *_ = B.build_prompt(sid, B.get_seat(sid, 'lead'), 'fresh')
    assert note and note in prompt
    prompt, *_ = B.build_prompt(sid, worker_seat, 'fresh')
    assert note not in prompt and '{{access_note}}' not in prompt


def test_the_leads_own_decisions_and_pins_need_no_sign_off(lead):
    # the person: "do these decisions really need me, if the lead already made them?" — no: the lead's own calls
    # are settled when written; a worker's decision waits for the lead
    sid = lead
    B.add_seat(sid, {'id': 'worker', 'harness': 'fake-codex'})
    t = B.start_turn(sid, 'lead', text=directive(reply='done\n[worklog] chose L4\n[pin] use whichever GPU is free'))
    wl = B.start_turn(sid, 'worker', text=directive(reply='ok\n[worklog] kept file names'))
    st = B.get_state(sid)
    by_text = {e['text']: e['state'] for k in ('worklog', 'pins') for e in st[k]}
    assert by_text == {'chose L4': 'acked', 'use whichever GPU is free': 'active', 'kept file names': 'open'}
    assert t['status'] == wl['status'] == 'done'


def test_state_names_and_buttons_are_data(lead):
    # what states are called and which marks are buttons is the `words` policy; what may happen is the kernel's
    sid = lead
    st = B.get_state(sid)
    assert st['transitions']['worklog']['veto']['to'] == 'vetoed' and 'acked' in st['transitions']['worklog']['pin']['from']
    assert st['words']['worklog']['states']['acked'] == st['words']['worklog']['states']['open']
    B.patch_session(sid, {'words': {'worklog': {'states': {'open': 'stands'}, 'ops': {'veto': 'overturn'}}}})
    st = B.get_state(sid)
    assert st['words']['worklog'] == {'states': {'open': 'stands'}, 'ops': {'veto': 'overturn'}}
    assert st['words']['pin']['ops']['accept']['label']  # kinds the session does not name keep the defaults


def test_a_denied_turn_is_retried_once_with_the_adapters_nudge(lead, hub):
    # the person: "why does it run in a mode where commands get denied?" — a denial no longer wastes the turn: the
    # seat is told what happened (adapter `denied_retry`, data) and runs once more; a retry is never retried
    import json as _json

    def set_nudge(text):
        ads = _json.loads((hub / 'adapters.json').read_text(encoding='utf-8'))
        ads['fake-agy']['denied_retry'] = text
        (hub / 'adapters.json').write_text(_json.dumps(ads), encoding='utf-8')

    sid = lead
    denied = [{'action': 'command', 'display_name': 'Bash'}]
    # the fake obeys the last directive in its prompt, so the nudge carries the "redo it without commands" one
    set_nudge('NUDGE: no commands here, redo the task without them. ' + directive(reply='redone'))
    t = B.start_turn(sid, 'lead', text=directive(reply='', denied_actions=denied))
    assert t['status'] == 'failed' and 'retry:denied' in t['signals']
    retry = wait_for(lambda: next((x for x in B.list_turns(B.sdir(sid)) if x.get('retry_of') == t['id']
                                   and x['status'] == 'done'), None), timeout=60)
    assert retry['seat'] == 'lead' and retry['reply_to'] == ['you']
    nudge = next(e for e in B.get_log(sid) if e['seq'] == retry['trigger'])
    assert nudge['text'].startswith('NUDGE') and nudge['to'] == ['lead']
    assert any(e['from'] == 'lead' and e['text'] == 'redone' for e in B.get_log(sid))
    # a retry that is denied again is reported, not retried
    set_nudge('NUDGE again ' + directive(reply='', denied_actions=denied))
    t2 = B.start_turn(sid, 'lead', text=directive(reply='', denied_actions=denied))
    r2 = wait_for(lambda: next((x for x in B.list_turns(B.sdir(sid)) if x.get('retry_of') == t2['id']
                                and x['status'] not in ('queued', 'running')), None), timeout=60)
    assert r2['status'] == 'failed' and 'retry:denied' not in r2['signals']
    wait_for(lambda: runners_gone(sid), timeout=30)
    assert len([x for x in B.list_turns(B.sdir(sid)) if x.get('retry_of')]) == 2


def test_a_reply_to_the_boards_own_note_goes_to_the_person(lead):
    # a note the board itself posts to the lead (in its own voice) is something the person reads: the lead's answer
    # lands in the person's conversation, not in a mailbox nobody reads
    sid = lead
    voice = B.act_policy(B.load_session(sid)).get('sender')
    t = B.start_turn(sid, 'lead', text='heads up ' + directive(reply='seen it'), from_=voice)
    reply = B.get_log(sid, t['reply_seq'] - 1)[0]
    assert reply['to'] == ['you'] and reply['text'] == 'seen it'
    assert B.get_state(sid)['board_voice'] == voice
