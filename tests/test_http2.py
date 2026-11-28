"""HTTP surface of §8: queue/run shapes, fork, queue clear, uploads, topology, lifecycle, session-private lenses."""
import http.client
import json

import board as B
from conftest import directive, wait_for
from test_http import SSE, req, server  # noqa: F401  (fixture)


def raw_post(port, path, data: bytes):
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=60)
    c.request('POST', path, body=data, headers={'Content-Type': 'application/octet-stream'})
    r = c.getresponse()
    out = json.loads(r.read().decode('utf-8'))
    c.close()
    return r.status, out


def test_http_phase2_surface(server, hub, proj):
    port = server['port']
    st, r = req(port, 'POST', '/api/sessions', {'title': 'p2', 'cwd': str(proj)})
    sid = r['session']['id']
    api = f'/api/sessions/{sid}'
    wait_for(lambda: req(port, 'GET', f'{api}/state')[1]['session']['baseline']['state'] == 'ready')
    req(port, 'POST', f'{api}/seats', {'id': 'sol', 'harness': 'fake-claude'})
    st, r = req(port, 'POST', f'{api}/seats/sol/run', {'text': directive(reply='one', sleep=20)})
    tid = r['turn']['id']
    wait_for(lambda: B.get_turn(sid, tid)['pid'])
    st, r = req(port, 'POST', f'{api}/say', {'to': ['sol'], 'text': 'while busy'})
    assert st == 200 and r['turns'] == [{'queued': True, 'seat': 'sol', 'trigger': r['entry']['seq']}]
    st, r = req(port, 'POST', f'{api}/seats/sol/run', {'text': 'again'})
    assert st == 200 and r['queued'] is True and r['turn'] is None and r['seat'] == 'sol'
    seats = req(port, 'GET', f'{api}/seats')[1]['seats']
    assert seats[0]['status'] == 'running' and len(seats[0]['queue']) == 2
    assert len(req(port, 'DELETE', f'{api}/seats/sol/queue')[1]['cleared']) == 2

    topo = req(port, 'GET', f'{api}/topology')[1]
    assert topo['ok'] and topo['seats'][0]['status'] == 'running' and topo['seats'][0]['running_turn'] == tid
    assert any(e['kind'] == 'dispatch' and e['live'] for e in topo['edges'])

    st, r = req(port, 'POST', f'{api}/archive', {})
    assert st == 409 and r['running'] == [tid]
    st, r = req(port, 'POST', f'{api}/archive', {'stop': True})
    assert st == 200 and r['session']['status'] == 'archived'
    st, r = req(port, 'POST', f'{api}/entries', {'text': 'x'})
    assert st == 409 and r['error'] == 'archived'
    assert req(port, 'PATCH', f'{api}/session', {'title': 'x'})[0] == 409
    assert req(port, 'GET', f'{api}/state')[0] == 200
    lst = req(port, 'GET', '/api/sessions')[1]['sessions']
    assert next(x for x in lst if x['id'] == sid)['status'] == 'archived'
    assert req(port, 'POST', f'{api}/unarchive', {})[1]['session']['status'] == 'active'

    st, up = raw_post(port, f'{api}/uploads?name=shot.png', b'\x89PNG\r\n')
    assert st == 200 and up['size'] == 6 and up['path'].endswith('-shot.png')
    st, h, body = req(port, 'GET', up['url'], raw=True)
    assert st == 200 and body == b'\x89PNG\r\n' and h['Content-Type'] == 'image/png'

    B.start_turn(sid, 'sol', text=directive(reply='r'))
    st, r = req(port, 'POST', f'{api}/seats/sol/fork', {'id': 'sol2', 'label': 'Sol II'})
    assert st == 200 and r['seat']['forked_from']['seat'] == 'sol' and r['seat']['label'] == 'Sol II'
    assert req(port, 'GET', f'{api}/seats/sol2/preview')[1]['mode'] == 'fork'

    st, r = req(port, 'DELETE', f'/api/sessions/{sid}?confirm=nope')
    assert st == 400
    st, r = req(port, 'DELETE', f'/api/sessions/{sid}?confirm={sid}')
    assert st == 200 and r['deleted'] == sid
    assert req(port, 'GET', f'{api}/state')[0] == 404


def test_session_private_lenses(server, hub, proj):
    port = server['port']
    sid = req(port, 'POST', '/api/sessions', {'title': 'l', 'cwd': str(proj)})[1]['session']['id']
    sse = SSE(port, f'/api/sessions/{sid}/events')
    try:
        ld = hub / 'sessions' / sid / 'lenses' / 'only-here'
        ld.mkdir(parents=True)
        (ld / 'view.html').write_text('<script src="../_sdk/lens.js"></script>')
        (ld / 'lens.json').write_text(json.dumps({'id': 'only-here', 'entry': 'view.html', 'priority': 5}))
        ov = hub / 'sessions' / sid / 'lenses' / 'fallback'
        ov.mkdir(parents=True)
        (ov / 'lens.json').write_text(json.dumps({'id': 'fallback', 'name': 'mine', 'entry': 'view.html'}))
        (ov / 'view.html').write_text('<p>session fallback</p>')
        sse.wait(lambda e: e[0] == 'lenses' and any(x['id'] == 'only-here' for x in e[1]['lenses']))
    finally:
        sse.close()
    lenses = {x['id']: x for x in req(port, 'GET', f'/api/lenses?session={sid}')[1]['lenses']}
    assert lenses['only-here']['origin'] == 'session' and lenses['only-here']['base'] == f'/lenses/~{sid}/only-here/'
    assert lenses['fallback']['origin'] == 'session' and lenses['fallback']['name'] == 'mine'
    glob = {x['id']: x for x in req(port, 'GET', '/api/lenses')[1]['lenses']}
    assert 'only-here' not in glob and glob['fallback']['origin'] == 'builtin'
    assert req(port, 'GET', f'/lenses/~{sid}/only-here/view.html', raw=True)[2].startswith(b'<script')
    assert req(port, 'GET', f'/lenses/~{sid}/fallback/view.html', raw=True)[2] == b'<p>session fallback</p>'
    st, h, body = req(port, 'GET', f'/lenses/~{sid}/_sdk/lens.js', raw=True)  # ../_sdk from a session lens
    assert st == 200 and h['Content-Type'].startswith('text/javascript') and body
    assert req(port, 'GET', '/lenses/fallback/view.html', raw=True)[2] != b'<p>session fallback</p>'
    assert req(port, 'GET', f'/lenses/~{sid}/../session.json', raw=True)[0] == 404
    assert req(port, 'GET', f'/lenses/~{sid}/only-here/../../session.json', raw=True)[0] == 404
    st = req(port, 'GET', f'/api/sessions/{sid}/state')[1]
    assert st['lenses_rev'] == req(port, 'GET', f'/api/lenses?session={sid}')[1]['rev']
