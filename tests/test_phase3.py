"""Phase-3 fixes: keep-alive body framing, reads racing atomic replaces, /fs never serving wrong bytes, targets()
paging, the busy-turn index behind recover(), top-level `fork`, live clip lengths as data, inline baseline locks."""
import http.client
import json
import os
import subprocess
import sys
import threading
import time

import pytest

import board as B
from conftest import ROOT, directive, release, wait_for
from test_http import server  # noqa: F401  (fixture)


def P(p):
    return B.norm_path(p)


# ---- 1. reads racing atomic rewrites ---------------------------------------------------------------------------

def test_keepalive_body_never_leaks_into_next_request(server, hub, proj):
    """Root cause of the 'GET /api/sessions right after unarchive' failure: POST /unarchive ignored its `{}` body,
    which then prefixed the next request on the same keep-alive connection ('{}GET …' -> 501)."""
    c = http.client.HTTPConnection('127.0.0.1', server['port'], timeout=60)

    def rq(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers={'Content-Type': 'application/json'} if data else {})
        r = c.getresponse()
        return r.status, json.loads(r.read() or b'null')
    try:
        assert rq('POST', '/api/sessions', {'cwd': str(proj), 'id': 'ka'})[0] == 200
        for path in ('/api/sessions/ka/archive', '/api/sessions/ka/unarchive'):
            assert rq('POST', path, {})[0] == 200
            st, r = rq('GET', '/api/sessions')
            assert st == 200 and [s['id'] for s in r['sessions']] == ['ka']
        assert rq('POST', '/api/sessions/ka/seats', {'id': 'sol', 'harness': 'fake-claude'})[0] == 200
        assert rq('DELETE', '/api/sessions/ka/seats/sol/queue', {'ignored': True})[0] == 200
        assert rq('GET', '/api/sessions/ka/targets?all=1&q=a.txt&limit=5')[1]['total'] == 1
        assert rq('POST', '/api/sessions/nope/unarchive', {'x': 1})[0] == 404  # error path drains too
        assert rq('GET', '/api/health')[0] == 200
    finally:
        c.close()


def test_reads_survive_concurrent_atomic_rewrites(hub, proj):
    sid = B.create_session('race', str(proj))['id']
    other = B.create_session('race2', str(proj))['id']
    d = B.sdir(sid)
    stop = threading.Event()
    errors, seen = [], {'list': 0, 'state': 0}

    def writer():
        i = 0
        while not stop.is_set():
            i += 1
            B.update_session(sid, lambda s: s.update(title=f'race {i}', pad='x' * (i % 7) * 500))
            B.save_state(sid)
            B.write_json_atomic(d / 'state.json', B.read_json(d / 'state.json'))

    def reader():
        while not stop.is_set():
            try:
                ids = {s['id'] for s in B.list_sessions()}
                if ids != {sid, other}:
                    errors.append(f'lost sessions: {ids}')
                seen['list'] += 1
                st = B.get_state(sid)
                if st['session'].get('id') != sid:
                    errors.append('empty session in state')
                seen['state'] += 1
            except Exception as ex:  # noqa: BLE001 — any exception is the failure we test for
                errors.append(repr(ex))
    # a second process rewrites the same files, as a runner does while the hub serves reads
    code = ('import sys, time; sys.path.insert(0, sys.argv[1]); import board as B\n'
            'end = time.time() + float(sys.argv[3])\n'
            'while time.time() < end:\n'
            '    B.update_session(sys.argv[2], lambda s: s.update(by="proc")); B.save_state(sys.argv[2])\n')
    proc = subprocess.Popen([sys.executable, '-c', code, str(ROOT), sid, '4'], env=dict(os.environ))
    ths = [threading.Thread(target=writer), threading.Thread(target=writer), threading.Thread(target=reader),
           threading.Thread(target=reader)]
    for t in ths:
        t.start()
    time.sleep(4)
    stop.set()
    for t in ths:
        t.join(timeout=60)
    assert proc.wait(timeout=60) == 0
    assert not errors, errors[:5]
    assert seen['list'] > 20 and seen['state'] > 20


def test_read_json_rides_out_a_locked_target(tmp_path):
    """Windows refuses to open a file mid-replace; read_json waits it out instead of reporting 'absent'."""
    p = tmp_path / 'x.json'
    B.write_json_atomic(p, {'v': 1})
    calls = {'n': 0}
    real_open = open

    def flaky_open(path, *a, **kw):
        if str(path) == str(p) and calls['n'] < 5:
            calls['n'] += 1
            raise PermissionError(13, 'sharing violation')
        return real_open(path, *a, **kw)
    import builtins
    builtins.open = flaky_open
    try:
        assert B.read_json(p) == {'v': 1} and calls['n'] == 5
    finally:
        builtins.open = real_open
    assert B.read_json(tmp_path / 'missing.json', 'dflt') == 'dflt'


# ---- 2. /fs never serves wrong bytes for a past step --------------------------------------------------------------

def test_fs_past_step_needs_proof(hub, tmp_path):
    (hub / 'defaults.json').write_text(json.dumps({'probe': {'inline_bytes': 10, 'max_file_bytes': 10}}))
    root = tmp_path / 'r'
    root.mkdir()
    big = root / 'big.bin'
    big.write_bytes(b'B' * 100)  # over inline_bytes and max_file_bytes: never stored
    sid = B.create_session('fs', str(root))['id']
    bp = P(big)
    assert open(B.fs_locate(sid, 0, bp), 'rb').read() == b'B' * 100  # disk provably still step 0's version
    r = B.resolve(sid, bp, 0)
    assert r['stored'] is True and r['exists'] is True
    big.write_bytes(b'C' * 100)  # same size, new mtime, not probed yet
    st0 = os.stat(big)
    os.utime(big, ns=(st0.st_atime_ns, st0.st_mtime_ns + 10 ** 9))
    with pytest.raises(B.BoardError) as ex:
        B.fs_locate(sid, 0, bp)
    assert ex.value.status == 404 and str(ex.value) == 'not stored'
    assert B.resolve(sid, bp, 0)['stored'] is False
    s1 = B.manual_step(sid, 'edit')
    assert s1['files'][0]['stored'] is False  # still too big to keep
    with pytest.raises(B.BoardError):
        B.fs_locate(sid, 0, bp)  # a later version exists: the disk can never be step 0's
    assert open(B.fs_locate(sid, s1['n'], bp), 'rb').read() == b'C' * 100
    assert B.resolve(sid, bp, s1['n'])['stored'] is True and B.resolve(sid, bp, 'live')['stored'] is True
    # uploads are content-addressed: any step may show them
    up = B.upload(sid, 'shot.png', b'\x89PNG')
    assert open(B.fs_locate(sid, 0, up['path']), 'rb').read() == b'\x89PNG'
    assert B.resolve(sid, up['path'], 0)['stored'] is True


def test_fs_http_not_stored(server, hub, tmp_path):
    from test_http import req
    from urllib.parse import quote
    (hub / 'defaults.json').write_text(json.dumps({'probe': {'inline_bytes': 1}}))
    root = tmp_path / 'r'
    root.mkdir()
    (root / 'f.txt').write_text('one')
    port = server['port']
    sid = req(port, 'POST', '/api/sessions', {'cwd': str(root)})[1]['session']['id']
    wait_for(lambda: req(port, 'GET', f'/api/sessions/{sid}/state')[1]['session']['baseline']['state'] == 'ready')
    (root / 'f.txt').write_text('two!')
    url = f'/fs/{sid}/0/' + quote(P(root / 'f.txt'), safe='/:')
    st, _, body = req(port, 'GET', url, raw=True)
    assert st == 404 and json.loads(body) == {'ok': False, 'error': 'not stored'}


# ---- 3. targets ---------------------------------------------------------------------------------------------------

def test_targets_default_is_small_and_all_pages(hub, tmp_path):
    root = tmp_path / 'r'
    root.mkdir()
    for i in range(400):
        (root / f'f{i:03d}.txt').write_text(str(i))
    sid = B.create_session('tg', str(root))['id']
    B.patch_session(sid, {'targets': ['http://127.0.0.1:9/app']})
    (root / 'f007.txt').write_text('changed')
    B.manual_step(sid, 'one')
    (root / 'f123.txt').write_text('changed too')
    B.manual_step(sid, 'two')
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-text'})
    t = B.start_turn(sid, 'sol', text=directive(reply='art', artifact={'name': 'plot.svg', 'content': '<svg/>'}))
    art = P(B.sdir(sid) / 'turns' / t['id'] / 'out' / 'plot.svg')
    out = B.targets(sid)
    files = [x['path'] for x in out['targets'] if x['kind'] == 'file']
    assert files == [art, P(root / 'f123.txt'), P(root / 'f007.txt')]  # most recent change first, no baseline
    assert out['total'] == 3 and out['targets'][-1] == {'kind': 'url', 'url': 'http://127.0.0.1:9/app'}
    assert all(x['exists'] and x['url'] for x in out['targets'][:3])
    allr = B.targets(sid, all_=True)
    assert allr['total'] == 401 and len(allr['targets']) == 200  # targets.page from kit/defaults.json
    q = B.targets(sid, all_=True, q='F01', limit=4)
    assert q['total'] == 10 and [x['name'] for x in q['targets']] == ['f010.txt', 'f011.txt', 'f012.txt',
                                                                      'f013.txt']
    assert B.targets(sid, all_=True, q='f123')['targets'][0]['last_step'] is not None


# ---- 4. recover() reads the busy index, not every turn.json ------------------------------------------------------

def test_recover_uses_busy_index(sess, monkeypatch):
    sid = sess['id']
    d = B.sdir(sid)
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    for i in range(1, 301):  # a long history of finished turns
        td = d / 'turns' / f't-{i}'
        (td / 'out').mkdir(parents=True)
        B.write_json_atomic(td / 'turn.json', {'id': f't-{i}', 'seat': 'sol', 'status': 'done'})
    reads = []
    real = B.read_json

    def counting(path, *a, **kw):
        if str(path).endswith('turn.json'):
            reads.append(str(path))
        return real(path, *a, **kw)
    monkeypatch.setattr(B, 'read_json', counting)
    assert B.recover(sid) == [] and len(reads) <= 2
    t = B.start_turn(sid, 'sol', text=directive(reply='held', hold='h'), detach=True)
    assert t['id'] == 't-301'
    wait_for(lambda: B.get_turn(sid, t['id'])['pid'])
    assert real(d / 'busy.json')['turns'] == ['t-301']
    reads.clear()
    assert B.recover(sid) == [] and len(reads) <= 3
    release('h')
    wait_for(lambda: B.get_turn(sid, t['id'])['status'] == 'done', timeout=30)
    assert real(d / 'busy.json')['turns'] == []
    # an orphan known only to the index (no seat points at it) is still reclaimed
    td = d / 'turns' / 't-400'
    (td / 'out').mkdir(parents=True)
    dead = subprocess.Popen([sys.executable, '-c', 'pass'])
    dead.wait()
    B._busy_mark(d, 't-400', True)
    B.write_json_atomic(td / 'turn.json', {'id': 't-400', 'seat': 'sol', 'status': 'running', 'signals': [],
                                           'runner_pid': dead.pid, 'runner_ctime': 1, 'started': B.now_iso()})
    assert B.recover(sid) == ['t-400'] and real(d / 'busy.json')['turns'] == []
    # a session from before the index: built once by a full scan
    os.remove(d / 'busy.json')
    B.write_json_atomic(td / 'turn.json', {**real(td / 'turn.json'), 'status': 'running'})
    assert B.recover(sid) == ['t-400'] and real(d / 'busy.json') == {'turns': []}


# ---- 5. CLI: top-level fork ---------------------------------------------------------------------------------------

def cli(*args):
    r = subprocess.run([sys.executable, str(ROOT / 'board.py'), *args], capture_output=True, timeout=60,
                       env=dict(os.environ))
    return r.returncode, json.loads(r.stdout.decode('utf-8'))


def test_cli_fork_and_a_seat_named_fork(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude', 'model': 'm1'})
    rc, r = cli('fork', '-s', sid, '--seat', 'sol', '--id', 'sol2', '--label', 'Sol II')
    assert rc == 0 and r['seat']['forked_from']['seat'] == 'sol' and r['seat']['model'] == 'm1'
    assert r['seat']['label'] == 'Sol II'
    rc, r = cli('seat', 'fork', '-s', sid, '--harness', 'fake-text')  # a seat literally named "fork"
    assert rc == 0 and r['seat']['id'] == 'fork' and r['seat']['harness'] == 'fake-text'
    rc, r = cli('seat', 'fork', '-s', sid, '--label', 'renamed')
    assert rc == 0 and B.get_seat(sid, 'fork')['label'] == 'renamed'
    rc, r = cli('fork', '-s', sid, '--seat', 'fork', '--id', 'fork2')
    assert rc == 0 and r['seat']['forked_from']['seat'] == 'fork' and r['seat']['harness'] == 'fake-text'
    rc, r = cli('seat', 'fork', '-s', sid, '--seat', 'sol', '--id', 'sol3')  # legacy spelling still works
    assert rc == 0 and r['seat']['forked_from']['seat'] == 'sol'
    rc, r = cli('fork', '-s', sid, '--seat', 'nope', '--id', 'x')
    assert rc == 2 and r['status'] == 404


# ---- 6. live clip lengths are data ---------------------------------------------------------------------------------

def test_live_clip_lengths_from_defaults(hub, proj):
    (hub / 'defaults.json').write_text(json.dumps({'turn': {'live_text_chars': 12, 'live_tool_chars': 8,
                                                            'step_label_chars': 5}}))
    sid = B.create_session('c', str(proj))['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    long = 'x' * 50
    t = B.start_turn(sid, 'sol', text=directive(reply=long, write={'path': P(proj / 'deep' / 'name.txt'),
                                                                   'content': 'y'}))
    live = B.turn_live(sid, t['id'])
    texts = [e['text'] for e in live if e['ev'] == 'text']
    tools = [e['text'] for e in live if e['ev'] in ('tool', 'tool_end')]
    assert texts and all(len(x) <= 12 for x in texts) and texts[0].startswith('xxxxxxxxxxx')
    assert tools and all(len(x) <= 8 for x in tools)
    assert next(e for e in B.get_log(sid) if e['seq'] == t['reply_seq'])['text'] == long  # the log is never clipped
    labels = [s['label'] for s in B.load_steps(B.sdir(sid)) if s.get('turn') == t['id']]
    assert labels and all(len(x) <= 5 for x in labels if x not in ('turn end',))
    (hub / 'defaults.json').write_text(json.dumps({'turn': {'live_text_chars': 0}}))  # 0 = no limit
    t = B.start_turn(sid, 'sol', text=directive(reply='z' * 5000))
    assert any(e['text'] == 'z' * 5000 for e in B.turn_live(sid, t['id']) if e['ev'] == 'text')


# ---- 7. the small-file inline phase never blocks turns or probes -------------------------------------------------

def test_inline_baseline_holds_no_blocking_lock(hub, tmp_path, monkeypatch):
    root = tmp_path / 'r'
    root.mkdir()
    for i in range(20):
        (root / f'f{i}.txt').write_text(f'v{i}')
    sid = B.create_session('il', str(root), inline='none')['id']
    entered, gate = threading.Event(), threading.Event()
    inline_thread = {}
    real_store = B.store_blob

    def slow_store(d, data):
        if threading.current_thread() is inline_thread.get('t'):
            entered.set()
            gate.wait(60)  # the inline phase is "reading" a file
        return real_store(d, data)
    monkeypatch.setattr(B, 'store_blob', slow_store)
    th = threading.Thread(target=B.inline_baseline, args=(sid, 0))
    inline_thread['t'] = th
    th.start()
    try:
        assert entered.wait(30)
        t0 = time.monotonic()
        (root / 'f3.txt').write_text('changed while inlining')
        assert B.probe(sid)['files'][0]['path'] == P(root / 'f3.txt')
        B.add_seat(sid, {'id': 'sol', 'harness': 'fake-text'})
        assert B.start_turn(sid, 'sol', text=directive(reply='ran'))['status'] == 'done'
        assert time.monotonic() - t0 < 30 and th.is_alive()  # all of it while the inline phase was mid-read
    finally:
        gate.set()
        th.join(timeout=60)
    b = B.load_session(sid)['baseline']
    assert b['inline'] == 'done' and b['pid'] is None
