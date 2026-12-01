"""§8.1 queue + continuation, §8.2 callback relay, §8.3 live markers, §8.9 topology."""
import json

import pytest

import board as B
from conftest import directive, release, runners_gone, wait_for
from test_receipt import RECEIPT, _setup as receipt_session


def turn(sid, tid):
    return B.get_turn(sid, tid)


def prompt_of(sid, tid):
    return (B.sdir(sid) / 'turns' / tid / 'prompt.md').read_text(encoding='utf-8')


def all_turns(sid):
    return B.list_turns(B.sdir(sid))


def settled(sid):
    ts = all_turns(sid)
    return ts and all(t['status'] not in B.BUSY for t in ts) and \
        not any(s.get('running_turn') for s in B.load_seats(B.sdir(sid)))


def test_busy_say_queues_and_one_turn_digests_all(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    t1 = B.start_turn(sid, 'sol', text='long job ' + directive(reply='first done', hold='t1'), detach=True)
    wait_for(lambda: turn(sid, t1['id'])['pid'])
    r1 = B.say(sid, {'to': ['sol'], 'text': 'QUEUED-ONE'})
    r2 = B.say(sid, {'to': ['sol'], 'text': 'QUEUED-TWO ' + directive(reply='digested')})
    assert r1['turns'] == [{'queued': True, 'seat': 'sol', 'trigger': r1['entry']['seq']}]
    assert r2['turns'][0]['queued'] and B.get_state(sid)['seats'][0]['queue'][1]['seq'] == r2['entry']['seq']
    release('t1')
    wait_for(lambda: len(all_turns(sid)) == 2 and settled(sid), timeout=60)
    t1d, t2 = all_turns(sid)
    assert t1d['status'] == 'done' and t2['status'] == 'done'
    assert t2['trigger'] == r2['entry']['seq'] and t2['drained'] == [r1['entry']['seq'], r2['entry']['seq']]
    p2 = prompt_of(sid, t2['id'])
    assert 'QUEUED-ONE' in p2 and 'QUEUED-TWO' in p2 and t2['mode'] == 'resume'
    assert B.get_seat(sid, 'sol')['queue'] == []
    reply = next(e for e in B.get_log(sid) if e['seq'] == t2['reply_seq'])
    assert reply['text'] == 'digested'
    live = B.turn_live(sid, t1['id'])
    assert live[-1]['data'].get('next_turn') == t2['id']


@pytest.mark.parametrize('timeout,allow_prose', [(None, False), (30, True)])
def test_qualified_busy_request_keeps_its_deadline_receipt_and_reply_destination(
        hub, sess, monkeypatch, timeout, allow_prose):
    sid = receipt_session(hub, sess)
    hold = B.start_turn(sid, 'w', text=directive(hold='qualified', reply=json.dumps(RECEIPT)), detach=True)
    wait_for(lambda: turn(sid, hold['id']).get('pid'))
    original_inject = B.try_inject
    attempted = []

    def record_injection(d, tid, item, entry):
        attempted.append(item['seq'])
        return original_inject(d, tid, item, entry)

    monkeypatch.setattr(B, 'try_inject', record_injection)
    reply = 'allowed prose' if allow_prose else json.dumps(RECEIPT)
    special = B.start_turn(sid, 'w', text='ONLY-THIS-TURN ' + directive(reply=reply),
                           timeout=timeout, allow_prose=allow_prose, reply_to=['lead'],
                           delivery_id='test:special', detach=True)
    ordinary = B.start_turn(sid, 'w', text='LATER-REQUEST ' + directive(reply=json.dumps(RECEIPT)), detach=True)
    assert special['queued'] and ordinary['queued']
    assert attempted == [ordinary['trigger']]
    release('qualified')
    t = B.wait_for_delivery(sid, 'w', special)
    assert t['timeout_sec'] == timeout and t['receipt'] == ('prose' if allow_prose else 'json')
    assert t['reply_to'] == ['lead']
    assert t['drained'] == [special['trigger']] and 'LATER-REQUEST' not in prompt_of(sid, t['id'])
    wait_for(lambda: len(all_turns(sid)) == 3 and settled(sid) and runners_gone(sid))
    next_t = all_turns(sid)[-1]
    assert next_t['timeout_sec'] is None and next_t['receipt'] == 'json' and next_t['reply_to'] == [B.HUMAN]
    assert next_t['trigger'] == ordinary['trigger'] and 'LATER-REQUEST' in prompt_of(sid, next_t['id'])


def test_wait_for_bare_request_recognizes_queue_clear(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    running = B.start_turn(sid, 'sol', text=directive(hold='clear', reply='ok'), detach=True)
    wait_for(lambda: turn(sid, running['id']).get('pid'))
    queued = B.start_turn(sid, 'sol', delivery_id='test:bare', detach=True)
    assert queued['queued'] and queued['trigger'] is None
    B.clear_queue(sid, 'sol')
    with pytest.raises(B.BoardError, match='no longer has a receiver'):
        B.wait_for_delivery(sid, 'sol', queued)
    release('clear')
    wait_for(lambda: settled(sid) and runners_gone(sid))
    assert len(all_turns(sid)) == 1


def test_refs_only_run_posts_and_passes_the_image(sess, proj):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    picture = proj / 'reference.png'
    picture.write_bytes(b'reference')
    refs = [{'path': B.norm_path(picture)}]
    t = B.start_turn(sid, 'sol', refs=refs)
    trigger = next(e for e in B.get_log(sid) if e['seq'] == t['trigger'])
    assert trigger['to'] == ['sol'] and trigger['text'] == '' and trigger['refs'] == refs
    assert t['images'] == [B.norm_path(picture)]


def test_stop_keeps_queue_manual_continue_and_clear(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    t1 = B.start_turn(sid, 'sol', text=directive(reply='x', sleep=30), detach=True)
    wait_for(lambda: turn(sid, t1['id'])['pid'])
    q = B.start_turn(sid, 'sol', text='LATER ' + directive(reply='continued'))
    assert q['queued']
    B.stop(sid, 'sol')
    wait_for(lambda: turn(sid, t1['id'])['status'] == 'stopped', timeout=30)
    wait_for(lambda: runners_gone(sid), timeout=30)  # the stopped runner is gone: it can no longer continue
    assert len(all_turns(sid)) == 1 and [x['seq'] for x in B.get_seat(sid, 'sol')['queue']] == [q['trigger']]
    t2 = B.start_turn(sid, 'sol')  # run without text = manual continue of the queue
    assert t2['status'] == 'done' and t2['trigger'] == q['trigger'] and t2['drained'] == [q['trigger']]
    assert 'LATER' in prompt_of(sid, t2['id']) and B.get_seat(sid, 'sol')['queue'] == []
    t3 = B.start_turn(sid, 'sol', text=directive(reply='y', sleep=30), detach=True)
    wait_for(lambda: turn(sid, t3['id'])['pid'])
    B.start_turn(sid, 'sol', text='drop me')
    assert len(B.clear_queue(sid, 'sol')['cleared']) == 1 and B.get_seat(sid, 'sol')['queue'] == []
    B.stop(sid, 'sol')


def _cli_run(seat, text):
    return ['run', '--seat', seat, '--text', text, '--detach']


def test_dispatch_callback_relay_topology(sess, proj):
    sid = sess['id']
    B.patch_session(sid, {'lead': 'lead'})
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-claude', 'scope': 'all'})
    out_file = B.norm_path(proj / 'made_by_sol.txt')
    sol_text = 'please do it ' + directive(reply='SOL-RESULT', write={'path': out_file, 'content': 'from sol'})
    r = B.say(sid, {'to': ['lead'], 'text': 'boss ' + directive(
        reply='dispatched', cli=[['seat', 'sol', '--harness', 'fake-claude'], _cli_run('sol', sol_text)])})
    wait_for(lambda: len(all_turns(sid)) == 3 and settled(sid), timeout=90)
    t_lead, t_sol, t_relay = all_turns(sid)
    assert (t_lead['seat'], t_lead['hop'], t_lead['parent_turn'], t_lead['trigger_from']) == ('lead', 0, None, 'you')
    assert (t_sol['seat'], t_sol['hop'], t_sol['parent_turn'], t_sol['trigger_from']) == ('sol', 1, t_lead['id'],
                                                                                          'lead')
    assert 'relay:lead' in t_sol['signals'] and t_sol['reply_to'] == ['lead']
    assert t_relay['seat'] == 'lead' and t_relay['relay'] and t_relay['hop'] == 2
    assert t_relay['parent_turn'] == t_sol['id'] and t_relay['trigger'] == t_sol['reply_seq']
    assert t_relay['reply_to'] == ['you'] and not any(s.startswith('relay') for s in t_relay['signals'])
    assert 'SOL-RESULT' in prompt_of(sid, t_relay['id'])
    sol = B.get_seat(sid, 'sol')
    assert sol['created_by'] == 'lead' and sol['parent_seat'] == 'lead'
    assert sol['spawned_by_seq'] == r['entry']['seq']

    topo = B.topology(sid)
    assert topo['root'] == 'lead' and topo['auto'] == {'relay': True, 'max_hops': 8}
    nodes = {n['id']: n for n in topo['seats']}
    assert nodes['sol']['parent_seat'] == 'lead' and nodes['sol']['status'] == 'idle'
    assert nodes['lead']['leases'][-1]['current'] is True
    edges = {(e['kind'], e['from'], e['to']): e for e in topo['edges']}
    assert edges[('spawn', 'lead', 'sol')]['seq'] == r['entry']['seq']
    assert edges[('dispatch', 'you', 'lead')]['count'] == 1
    assert edges[('dispatch', 'lead', 'sol')]['turn'] == t_sol['id']
    assert edges[('reply', 'sol', 'lead')]['seq'] == t_sol['reply_seq']
    assert edges[('reply', 'lead', 'you')]['count'] == 2 and not any(e['live'] for e in topo['edges'])
    art = next(a for a in topo['artifacts'] if a['path'] == out_file)
    assert art['name'] == 'made_by_sol.txt' and art['seats'][0]['seat'] == 'sol' and art['live_turn'] is None


def test_relay_hop_cap_and_pause(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-claude'})
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    B.patch_session(sid, {'auto': {'max_hops': 1}})
    assert B.load_session(sid)['auto'] == {'relay': True, 'max_hops': 1}  # merged, not replaced
    B.say(sid, {'to': ['lead'], 'text': directive(reply='d', cli=[_cli_run('sol', directive(reply='s'))])})
    wait_for(lambda: len(all_turns(sid)) == 2 and settled(sid), timeout=60)
    t_sol = all_turns(sid)[1]
    assert 'relay_paused:max_hops' in t_sol['signals']
    wait_for(lambda: runners_gone(sid), timeout=30)
    assert len(all_turns(sid)) == 2
    edge = next(e for e in B.topology(sid)['edges'] if (e['kind'], e['from'], e['to']) == ('reply', 'sol', 'lead'))
    assert edge['held'] is True

    B.patch_session(sid, {'auto': {'relay': False, 'max_hops': 8}})
    B.say(sid, {'to': ['lead'], 'text': directive(reply='d', cli=[_cli_run('sol', directive(reply='s2'))])})
    wait_for(lambda: len(all_turns(sid)) == 4 and settled(sid), timeout=60)
    assert 'relay_held' in all_turns(sid)[3]['signals']
    wait_for(lambda: runners_gone(sid), timeout=30)
    assert len(all_turns(sid)) == 4

    def held():
        return next(e for e in B.topology(sid)['edges']
                    if (e['kind'], e['from'], e['to']) == ('reply', 'sol', 'lead'))['held']
    assert held() is True
    t = B.start_turn(sid, 'lead')  # the "continue" button: a plain run of the dispatcher
    assert t['status'] == 'done' and 's2' in prompt_of(sid, t['id'])
    assert held() is False  # the receiver picked the reply up, so the hold is over


def test_markers_surface_live_and_are_not_repeated(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    chunks = ['step one\n[worklog] picked A\n', 'step two\n[worklog] picked A\n```\n[ask] fenced\n```\n']
    t = B.start_turn(sid, 'sol', text=directive(chunks=chunks, hold='mk', hold_before_chunk=1,
                                                reply=''.join(chunks) + '[ask] only at the end'), detach=True)

    def wl():
        return [e for e in B.get_log(sid) if e['kind'] == 'worklog']
    first = wait_for(lambda: wl(), timeout=20)
    assert turn(sid, t['id'])['status'] == 'running'  # surfaced before the turn ended
    assert first[0]['re'] == t['trigger'] and first[0]['data'] == {'turn': t['id'], 'live': True}
    release('mk')
    wait_for(lambda: turn(sid, t['id'])['status'] == 'done', timeout=30)
    tt = turn(sid, t['id'])
    assert [e['text'] for e in wl()] == ['picked A', 'picked A']  # said twice = two entries; none repeated at the end
    asks = [e for e in B.get_log(sid) if e['kind'] == 'ask']
    assert [(a['text'], a['re']) for a in asks] == [('only at the end', tt['reply_seq'])]


def test_markers_from_deltas_split_mid_line(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'g', 'harness': 'fake-agy'})
    t = B.start_turn(sid, 'g', text=directive(chunks=['ok\n[work', 'log] split across deltas\n', 'tail [pin] no']))
    assert t['status'] == 'done'
    wl = [e for e in B.get_log(sid) if e['kind'] == 'worklog']
    assert [(e['text'], e['data'].get('live')) for e in wl] == [('split across deltas', True)]
    assert not [e for e in B.get_log(sid) if e['kind'] == 'pin']


def test_cli_run_inside_turn_reports_queue(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'a', 'harness': 'fake-claude', 'access': 'read'})  # shared: not behind b's write lock
    B.add_seat(sid, {'id': 'b', 'harness': 'fake-claude'})
    tb = B.start_turn(sid, 'b', text=directive(reply='busy', hold='b'), detach=True)
    wait_for(lambda: turn(sid, tb['id'])['pid'])
    ta = B.start_turn(sid, 'a', text=directive(reply='sent', cli=[_cli_run('b', directive(reply='later'))]))
    rec = json.loads((B.hub() / 'fake_store' / 'calls' / ta['id'] / 'cli.jsonl').read_text().splitlines()[0])
    res = json.loads(rec['out'])
    assert rec['rc'] == 0 and res['queued'] is True and res['seat'] == 'b' and res['turn'] is None
    q = B.get_seat(sid, 'b')['queue'][0]
    assert q['from'] == 'a' and q['hop'] == 1 and q['parent_turn'] == ta['id']
    release('b')
    wait_for(lambda: settled(sid) and len(all_turns(sid)) >= 3, timeout=60)
    drained = [t for t in all_turns(sid) if t['seat'] == 'b'][1]
    assert drained['hop'] == 1 and drained['parent_turn'] == ta['id'] and drained['trigger_from'] == 'a'
