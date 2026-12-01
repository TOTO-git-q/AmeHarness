import time

import board as B
from test_http import server, SSE  # noqa: F401


def test_sse_tracks_fast_and_already_settling_turns(server, sess):
    sid = sess['id']
    d = B.sdir(sid)
    # Connect after turn_end removed t-1 from busy but before next wrote its end.
    old = d / 'turns' / 't-1'
    old.mkdir()
    B.write_json_atomic(old / 'turn.json', {'id': 't-1', 'status': 'done'})
    B.write_json_atomic(d / 'settling.json', {'turns': ['t-1']})
    assert B.get_state(sid)['inflight_turns'] == ['t-1']
    sse = SSE(server['port'], f'/api/sessions/{sid}/events')
    def event(tid, kind):
        B.append_jsonl(d / 'turns' / tid / 'live.jsonl',
                       {'turn': tid, 'ev': kind, 'text': kind, 'data': {}})
    try:
        event('t-1', 'end')
        B.write_json_atomic(d / 'settling.json', {'turns': []})
        # A short turn can be picked up by the fast poll before directory discovery.
        (d / 'turns' / 't-2').mkdir()
        B.write_json_atomic(d / 'busy.json', {'turns': ['t-2']})
        event('t-2', 'start')
        sse.wait(lambda e: e[0] == 'turn' and e[1].get('ev') == 'start')
        event('t-2', 'end')
        B.write_json_atomic(d / 'busy.json', {'turns': []})
        # A turn that was never in a polled busy snapshot must also be delivered.
        (d / 'turns' / 't-3').mkdir()
        event('t-3', 'end')
        for tid in ('t-1', 't-2', 't-3'):
            sse.wait(lambda e: e[0] == 'turn' and (e[1]['turn'],e[1]['ev']) == (tid,'end'))
            event(tid, 'late')
        time.sleep(1.6)
        seen = [(e['turn'],e['ev']) for k,e,_ in sse.events if k == 'turn']
        assert sorted(seen) == [('t-1','end'),('t-2','end'),('t-2','start'),('t-3','end')]
    finally:
        sse.close()
