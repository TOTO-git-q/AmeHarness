"""Worker rotation (换班) from what the CLI itself records.

The person (2026-11-29): "施工agent的轮换没生效，一直都是那一个工人在干活" — the worker ran one Codex thread for seven
hours: it had no lease policy, and Codex reports its whole thread's running total, so the context gauge read 86M of a
475k window and the CLI's own compaction never reached the board."""
import json

import board as B
from conftest import directive


def _codex_like(hub, **extra):
    ads = json.loads((hub / 'adapters.json').read_text(encoding='utf-8'))
    ads['fake-codex'].update({
        'usage_cumulative': True,
        'session_log': {'glob': [str(hub / 'fake_store' / 'logs' / '{handle}.jsonl')], 'ctx': ['info', 'ctx'],
                        'window': ['info', 'win'], 'compacted': {'type': 'compacted'}},
        **extra})
    (hub / 'adapters.json').write_text(json.dumps(ads), encoding='utf-8')


def _usage(i, c, o):
    return {'input': i, 'cache_read': c, 'cache_write': 0, 'output': o}


def _turn(sid, seat='w', **kw):
    t = B.start_turn(sid, seat, text=directive(reply=kw.pop('reply', 'ok'), **kw))
    assert t['status'] == 'done'
    return t


def test_running_totals_become_per_turn_usage_and_the_log_gives_the_real_context(sess, hub):
    _codex_like(hub)
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-codex'})
    _turn(sid, usage=_usage(100, 50, 10), log=[{'info': {'ctx': 1000, 'win': 10000}}])
    m = B.get_seat(sid, 'w')['metrics']
    assert (m['ctx_tokens'], m['ctx_window']) == (1000, 10000)
    first = dict(m)
    t2 = _turn(sid, usage=_usage(300, 150, 25), log=[{'info': {'ctx': 2000, 'win': 10000}}])
    assert t2['mode'] == 'resume'
    m = B.get_seat(sid, 'w')['metrics']
    assert m['ctx_tokens'] == 2000
    # this turn's share, not the thread's total
    assert m['output'] == 15 and m['output'] < first['output'] + 15
    reply = B.get_log(sid, t2['reply_seq'] - 1)[0]
    assert reply['data']['usage']['output'] == 15


def test_the_clis_own_compaction_rotates_the_worker(sess, hub):
    _codex_like(hub)
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-codex'})
    _turn(sid, log=[{'info': {'ctx': 1000, 'win': 10000}}])
    _turn(sid, log=[{'type': 'compacted'}, {'info': {'ctx': 800, 'win': 10000}}])
    nxt = _turn(sid)
    assert nxt['mode'] == 'fresh'
    assert B.get_seat(sid, 'w')['past_leases'][-1]['reason'] == 'policy:compacted'


def test_a_worker_near_its_window_rotates_before_it_degrades(sess, hub):
    _codex_like(hub)
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-codex'})
    _turn(sid, log=[{'info': {'ctx': 7000, 'win': 10000}}])  # past the kit default of 60 %
    nxt = _turn(sid)
    assert nxt['mode'] == 'fresh'
    assert B.get_seat(sid, 'w')['past_leases'][-1]['reason'] == 'policy:max_ctx_ratio'


def test_a_seat_can_opt_out_and_the_default_is_data(sess, hub):
    _codex_like(hub)
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-codex'})
    assert B.get_seat(sid, 'w')['lease_policy'] == B.dflt('seat', 'lease_policy')
    B.patch_seat(sid, 'w', {'lease_policy': {}})
    _turn(sid, log=[{'info': {'ctx': 9000, 'win': 10000}}])
    _turn(sid, log=[{'type': 'compacted'}])
    assert _turn(sid)['mode'] == 'resume'
    # a seat made before the default existed (no policy of its own) follows the kit's
    seat = {**B.get_seat(sid, 'w'), 'lease_policy': None}
    assert B.lease_policy_of(seat) == B.dflt('seat', 'lease_policy')
