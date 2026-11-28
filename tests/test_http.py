import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import quote

import pytest

import board as B
from conftest import ROOT, directive, wait_for


@pytest.fixture
def server(hub):
    errlog = open(hub / 'server.stderr.log', 'wb')
    p = subprocess.Popen([sys.executable, str(ROOT / 'board.py'), 'serve', '--port', '0'], stdout=subprocess.PIPE,
                         stderr=errlog, env=dict(os.environ))
    ctime = B.process_create_time(p.pid)  # exact PID + creation time: the only identity kill_tree accepts
    info = json.loads(p.stdout.readline().decode('utf-8'))
    assert info['ok'] and info['pid'] == p.pid and info['url'].endswith(str(info['port']))
    yield info
    if not B.kill_tree(p.pid, ctime):
        p.kill()
    p.wait(timeout=20)
    errlog.close()


def req(port, method, path, body=None, headers=None, raw=False):
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=60)
    h = {'Content-Type': 'application/json'} if body is not None else {}
    h.update(headers or {})
    skip_host = 'Host' in h
    c.putrequest(method, path, skip_host=skip_host)
    data = json.dumps(body).encode('utf-8') if body is not None else b''
    for k, v in h.items():
        c.putheader(k, v)
    c.putheader('Content-Length', str(len(data)))
    c.endheaders(data)
    r = c.getresponse()
    out = r.read()
    c.close()
    if raw:
        return r.status, r.headers, out
    return r.status, json.loads(out.decode('utf-8')) if out else None


class SSE:
    def __init__(self, port, path):
        self.events = []
        self.conn = http.client.HTTPConnection('127.0.0.1', port, timeout=120)
        self.conn.request('GET', path)
        self.resp = self.conn.getresponse()
        assert self.resp.status == 200 and self.resp.headers['Content-Type'].startswith('text/event-stream')
        self.th = threading.Thread(target=self._read, daemon=True)
        self.th.start()

    def _read(self):
        ev, data, id_ = None, None, None
        try:
            for raw in iter(self.resp.fp.readline, b''):
                line = raw.decode('utf-8').rstrip('\n')
                if line.startswith('event: '):
                    ev = line[7:]
                elif line.startswith('data: '):
                    data = json.loads(line[6:])
                elif line.startswith('id: '):
                    id_ = line[4:]
                elif line == '' and ev:
                    self.events.append((ev, data, id_))
                    ev, data, id_ = None, None, None
        except Exception:
            pass

    def wait(self, pred, timeout=30):
        return wait_for(lambda: [e for e in list(self.events) if pred(e)], timeout=timeout)

    def close(self):
        try:
            self.conn.sock.shutdown(2)
        except Exception:
            pass
        self.conn.close()


def fsu(sid, step, path):
    return f'/fs/{sid}/{step}/' + quote(B.norm_path(path), safe='/:')


def test_http_full_surface_and_sse(server, hub, proj, tmp_path):
    port = server['port']
    assert req(port, 'GET', '/api/health')[1]['ok']
    srv = json.loads((hub / 'server.json').read_text(encoding='utf-8'))
    assert srv['port'] == port and srv['pid'] == server['pid'] and srv['pid_ctime']
    st, r = req(port, 'POST', '/api/sessions', {'title': 'web', 'cwd': str(proj)})
    sid = r['session']['id']
    assert st == 200 and req(port, 'GET', '/api/sessions')[1]['sessions'][0]['id'] == sid
    api = f'/api/sessions/{sid}'
    sse = SSE(port, f'{api}/events?after=0')
    try:
        assert req(port, 'POST', f'{api}/seats', {'id': 'sol', 'harness': 'fake-claude'})[0] == 200
        assert req(port, 'POST', f'{api}/seats', {'id': 'sol', 'harness': 'fake-claude'})[0] == 409
        assert req(port, 'PATCH', f'{api}/seats/sol', {'label': 'Sol'})[1]['seat']['label'] == 'Sol'
        assert req(port, 'GET', f'{api}/seats')[1]['seats'][0]['cache'] == 'none'
        pv = req(port, 'GET', f'{api}/seats/sol/preview?text=' + quote('你好'))[1]
        assert pv['mode'] == 'fresh' and pv['est_tokens'] > 0 and pv['idle_sec'] is None
        a = B.norm_path(proj / 'a.txt')
        st, r = req(port, 'POST', f'{api}/say', {'to': ['sol'], 'text': 'go ' + directive(
            reply='done\n[worklog] picked v2', sleep=1.0, write={'path': a, 'content': 'alpha v2'})})
        assert st == 200 and r['entry']['to'] == ['sol']
        tid = r['turns'][0]['id']
        wait_for(lambda: req(port, 'GET', f'{api}/turns/{tid}')[1]['turn']['status'] == 'done', timeout=60)
        sse.wait(lambda e: e[0] == 'entry' and e[1]['seq'] == r['entry']['seq'] and e[2] == str(e[1]['seq']))
        sse.wait(lambda e: e[0] == 'turn' and e[1]['ev'] == 'start' and e[1]['turn'] == tid)
        sse.wait(lambda e: e[0] == 'turn' and e[1]['ev'] == 'end')
        sse.wait(lambda e: e[0] == 'step' and e[1]['turn'] == tid)
        sse.wait(lambda e: e[0] == 'seats')
        sse.wait(lambda e: e[0] == 'entry' and e[1]['kind'] == 'worklog')

        state = req(port, 'GET', f'{api}/state')[1]
        assert state['ok'] and state['seats'][0]['lease']['turns'] == 1 and len(state['worklog']) == 1
        assert state['steps_head'] >= 1 and state['lenses_rev'] and state['turns'][-1]['id'] == tid
        assert len(req(port, 'GET', f'{api}/log?after=0&limit=2')[1]['entries']) == 2
        live = req(port, 'GET', f'{api}/turns/{tid}/live?after=0')[1]['events']
        assert live[0]['ev'] in ('start', 'file') and live[-1]['ev'] == 'end'
        assert req(port, 'GET', f'{api}/turns/{tid}/live?after={live[-2]["i"]}')[1]['events'] == live[-1:]

        wl = state['worklog'][0]
        r = req(port, 'POST', f'{api}/mark', {'re': wl['seq'], 'op': 'pin'})[1]
        assert r['pin']['data']['source'] == wl['seq']
        assert req(port, 'POST', f'{api}/entries', {'kind': 'note', 'text': 'n', 'refs': [{'path': a}]})[1]['entry']

        steps = req(port, 'GET', f'{api}/steps?after=-1')[1]['steps']
        assert steps[0]['n'] == 0
        assert req(port, 'GET', f'{api}/steps?after=0')[1]['steps'][0]['n'] == 1
        tg = req(port, 'GET', f'{api}/targets')[1]['targets']
        assert tg[0]['path'] == a and tg[0]['url'] == fsu(sid, 'live', a)
        rs = req(port, 'GET', f'{api}/resolve?path={quote(a)}&step=live')[1]
        assert rs['prev']['step'] == 0 and rs['prev']['url'] == fsu(sid, 0, a)
        st, h, body = req(port, 'GET', fsu(sid, 0, a), raw=True)
        assert st == 200 and body == b'alpha v1' and h['Content-Type'].startswith('text/plain')
        assert req(port, 'GET', fsu(sid, 'live', a), raw=True)[2] == b'alpha v2'
        st, h, body = req(port, 'GET', fsu(sid, 'live', a), headers={'Range': 'bytes=0-4'}, raw=True)
        assert st == 206 and body == b'alpha' and h['Content-Range'] == 'bytes 0-4/8'
        outside = tmp_path / 'secret.txt'
        outside.write_text('x')
        assert req(port, 'GET', fsu(sid, 'live', outside), raw=True)[0] == 403
        assert req(port, 'GET', f'/fs/{sid}/live/' + quote(B.norm_path(proj), safe='/:') + '/../secret.txt',
                   raw=True)[0] == 403
        assert req(port, 'GET', fsu(sid, 'live', proj / 'missing.txt'), raw=True)[0] == 404

        n = req(port, 'POST', f'{api}/steps', {'label': 'bookmark'})[1]['step']['n']
        r = req(port, 'POST', f'{api}/steps/0/restore', {})[1]
        assert r['step']['cause'] == 'restore' and (proj / 'a.txt').read_bytes() == b'alpha v1' and n >= 1
        sse.wait(lambda e: e[0] == 'step' and e[1]['cause'] == 'restore')

        assert req(port, 'POST', f'{api}/seats/sol/stop', {})[1]['stopped'] == []
        assert req(port, 'POST', f'{api}/seats/sol/release', {'reason': 'test'})[1]['seat']['lease'] is None
        assert req(port, 'PATCH', f'{api}/session', {'lead': 'sol'})[1]['session']['lead'] == 'sol'
        st, r = req(port, 'POST', f'{api}/seats/sol/run', {'text': 'again ' + directive(reply='r2')})
        assert st == 200 and r['turn']['status'] == 'running'
        wait_for(lambda: req(port, 'GET', f'{api}/turns/{r["turn"]["id"]}')[1]['turn']['status'] == 'done', 60)
        assert req(port, 'DELETE', f'{api}/seats/sol')[1]['deleted'] == 'sol'
        assert req(port, 'GET', '/api/sessions/nope/state')[0] == 404
    finally:
        sse.close()

    # Last-Event-ID resumes after the given seq
    head = req(port, 'GET', f'{api}/state')[1]['seq']
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
    c.request('GET', f'{api}/events', headers={'Last-Event-ID': str(head - 1)})
    resp = c.getresponse()
    lines = []
    while not any(x.startswith(b'id: ') for x in lines):
        lines.append(resp.fp.readline())
    c.close()
    assert lines[-2:] == [b'event: entry\n', f'id: {head}\n'.encode()]


def test_kit_static_mime_and_guards(server):
    port = server['port']
    st, r = req(port, 'GET', '/api/kit/adapters.json')
    assert st == 200 and '"claude"' in r['text']
    name = '_hb_test_tmp.md'
    try:
        assert req(port, 'PUT', f'/api/kit/{name}', {'text': '档案 ok'})[0] == 200
        assert req(port, 'GET', f'/api/kit/{name}')[1]['text'] == '档案 ok'
    finally:
        (ROOT / 'kit' / name).unlink(missing_ok=True)
    assert req(port, 'GET', '/api/kit/..%2Fboard.py')[0] in (400, 404)
    st, h, _ = req(port, 'GET', '/lenses/_sdk/lens.js', raw=True)
    assert st == 200 and h['Content-Type'].startswith('text/javascript')
    if (ROOT / 'ui' / 'api.js').exists():
        st, h, _ = req(port, 'GET', '/ui/api.js', raw=True)
        assert st == 200 and h['Content-Type'].startswith('text/javascript')
    assert req(port, 'GET', '/ui/../board.py', raw=True)[0] == 404
    # DNS-rebinding and cross-origin write guards
    assert req(port, 'GET', '/api/health', headers={'Host': 'evil.example:80'})[0] == 403
    assert req(port, 'GET', '/api/health', headers={'Host': f'localhost:{port}'})[0] == 200
    assert req(port, 'POST', '/api/sessions', {'title': 'x'}, headers={'Origin': 'http://evil.example'})[0] == 403
    assert req(port, 'POST', '/api/sessions', {'title': 'x'}, headers={'Origin': 'null'})[0] == 403
    # a write that carries an Origin (= a browser page) also needs the handshake token of this process
    same = {'Origin': f'http://127.0.0.1:{port}'}
    assert req(port, 'POST', '/api/sessions', {'title': 'x'}, headers=same)[0] == 403
    page = req(port, 'GET', '/', raw=True)[2].decode('utf-8')
    token = re.search(r'<meta name="hb-token" content="([^"]+)">', page).group(1)
    assert req(port, 'POST', '/api/sessions', {'title': 'x'}, headers={**same, 'X-HB-Token': token})[0] == 200


def test_lens_hot_reload_and_mime(server, hub):
    port = server['port']
    sid = req(port, 'POST', '/api/sessions', {'title': 'l', 'cwd': str(hub)})[1]['session']['id']
    rev0 = req(port, 'GET', '/api/lenses')[1]['rev']
    sse = SSE(port, f'/api/sessions/{sid}/events')
    try:
        ld = hub / 'lenses' / 'my-lens'
        ld.mkdir(parents=True)
        (ld / 'view.html').write_text('<p>hi</p>')
        (ld / 'mod.mjs').write_text('export default 1')
        (ld / 'w.wasm').write_bytes(b'\0asm')
        (ld / 'm.glb').write_bytes(b'glTF')
        (ld / 'i.svg').write_text('<svg/>')
        (ld / 'lens.json').write_text(json.dumps({'id': 'my-lens', 'name': 'Mine', 'entry': 'view.html',
                                                  'priority': 99, 'match': {'ext': ['.foo']}}))
        ev = sse.wait(lambda e: e[0] == 'lenses' and any(x['id'] == 'my-lens' for x in e[1]['lenses']))[0]
        mine = next(x for x in ev[1]['lenses'] if x['id'] == 'my-lens')
        assert mine['origin'] == 'hub' and mine['base'] == '/lenses/my-lens/' and ev[1]['rev'] != rev0
        for f, mt in (('mod.mjs', 'text/javascript'), ('w.wasm', 'application/wasm'), ('m.glb', 'model/gltf-binary'),
                      ('i.svg', 'image/svg+xml'), ('view.html', 'text/html')):
            st, h, _ = req(port, 'GET', f'/lenses/my-lens/{f}', raw=True)
            assert st == 200 and h['Content-Type'].startswith(mt), (f, h['Content-Type'])
        n = len(sse.events)
        time.sleep(0.05)
        (ld / 'view.html').write_text('<p>changed</p>')
        os.utime(ld / 'view.html', (time.time() + 5, time.time() + 5))
        sse.wait(lambda e: e[0] == 'lenses' and sse.events.index(e) >= n)
        n = len(sse.events)
        shutil.rmtree(ld)
        sse.wait(lambda e: e[0] == 'lenses' and sse.events.index(e) >= n and
                 not any(x['id'] == 'my-lens' for x in e[1]['lenses']))
    finally:
        sse.close()


def test_inbox_drop(server, hub, proj):
    port = server['port']
    sid = req(port, 'POST', '/api/sessions', {'title': 'i', 'cwd': str(proj)})[1]['session']['id']
    req(port, 'POST', f'/api/sessions/{sid}/seats', {'id': 'sol', 'harness': 'fake-text'})
    ib = hub / 'sessions' / sid / 'inbox'
    (ib / 'a.json').write_text(json.dumps({'action': 'entry', 'kind': 'msg', 'text': 'from superame'}),
                               encoding='utf-8')
    (ib / 'b.json').write_text(json.dumps({'action': 'run', 'seat': 'sol', 'text': directive(reply='ran')}),
                               encoding='utf-8')
    (ib / 'c.json').write_text(json.dumps({'action': 'teleport'}), encoding='utf-8')
    res = {n: wait_for(lambda n=n: B.read_json(ib / 'done' / f'{n}.result.json'), timeout=30) for n in 'abc'}
    assert res['a']['ok'] and res['a']['result']['text'] == 'from superame'
    assert res['b']['ok'] and res['c'] == {'ok': False, 'error': "unknown action 'teleport'"}
    assert not list(ib.glob('*.json')) and (ib / 'done' / 'a.json').exists()
    tid = res['b']['result']['id']
    wait_for(lambda: B.get_turn(sid, tid)['status'] == 'done', timeout=30)
    assert any(e['text'] == 'ran' and e['from'] == 'sol' for e in B.get_log(sid))
