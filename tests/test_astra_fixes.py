"""Regression tests for the cross-audit findings (numbers = the audit's item numbers) and the four design decisions
taken with them: handshake token, destroy = worktree + branch gone, lead access never bypasses the write lock."""
import datetime
import http.client
import json
import os
import re
import shutil
import socket
import string
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import board as B
import hub_server as H
from conftest import ROOT, directive, release, runners_gone, sleeper, wait_for


def P(p):
    return B.norm_path(p)


def git(cwd, *args):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=cwd, check=True,
                   capture_output=True)


def turn(sid, tid):
    return B.get_turn(sid, tid)


def all_turns(sid):
    return B.list_turns(B.sdir(sid))


def settled(sid):
    ts = all_turns(sid)
    return ts and all(t['status'] not in B.BUSY for t in ts) and \
        not any(s.get('running_turn') for s in B.load_seats(B.sdir(sid)))


@pytest.fixture
def live_server(hub):
    """An in-process facade (same code path as `serve`, on a free port)."""
    srv = H.make_server(0)
    th = threading.Thread(target=lambda: srv.serve_forever(poll_interval=0.05), daemon=True)
    th.start()
    yield srv
    srv.stopping = True
    srv.shutdown()
    srv.server_close()


def req(port, method, path, body=None, headers=None, raw=False):
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
    data = json.dumps(body).encode('utf-8') if body is not None else b''
    h = {'Content-Type': 'application/json', **(headers or {})} if body is not None else dict(headers or {})
    c.request(method, path, body=data if body is not None else None, headers=h)
    r = c.getresponse()
    out = r.read()
    c.close()
    if raw:
        return r.status, r.headers, out
    return r.status, (json.loads(out.decode('utf-8')) if out else None)


def raw_http(port, payload: bytes, shut=True, timeout=10) -> bytes:
    s = socket.create_connection(('127.0.0.1', port), timeout=timeout)
    s.sendall(payload)
    if shut:
        s.shutdown(socket.SHUT_WR)
    out = b''
    try:
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            out += chunk
    except OSError:
        pass
    s.close()
    return out


# ---- #1 restore never leaves the session's current roots; [] is not "everything" -----------------------------------

def test_restore_respects_current_roots_and_explicit_empty_list(hub, tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir()
    b.mkdir()
    (a / 'x.txt').write_text('a v1')
    (b / 'y.txt').write_text('b v1')
    sid = B.create_session('r', str(a), roots=[str(a), str(b)])['id']
    (a / 'x.txt').write_text('a v2 changed')
    (b / 'y.txt').write_text('b v2 changed')
    B.manual_step(sid, 'v2')
    # an explicit empty list restores nothing at all
    r = B.restore(sid, 0, paths=[])
    assert r == {'step': None, 'restored': [], 'deleted': [], 'skipped': []}
    assert (a / 'x.txt').read_text() == 'a v2 changed' and (b / 'y.txt').read_text() == 'b v2 changed'
    # root b leaves the session; the user keeps working there outside of it
    B.patch_session(sid, {'roots': [str(a)]})
    (b / 'y.txt').write_text('b v3 mine now')
    (b / 'new.txt').write_text('made outside the session')
    r = B.restore(sid, 0)
    assert r['restored'] == [P(a / 'x.txt')] and (a / 'x.txt').read_text() == 'a v1'
    assert P(b / 'y.txt') in r['skipped']
    assert (b / 'y.txt').read_text() == 'b v3 mine now' and (b / 'new.txt').exists()
    # an explicit path outside the roots rejects the whole call before anything is written
    (a / 'x.txt').write_text('a v4')
    with pytest.raises(B.BoardError) as ex:
        B.restore(sid, 0, paths=[P(a / 'x.txt'), P(b / 'y.txt')])
    assert ex.value.status == 403
    assert (a / 'x.txt').read_text() == 'a v4' and (b / 'y.txt').read_text() == 'b v3 mine now'


# ---- #2 / #3 hub location: portable default, one root per operation, migration re-points what the session owns -----

def _missing_drive():
    present = {d[0].upper() for d in (os.listdrives() if hasattr(os, 'listdrives') else [])}
    return next((c for c in reversed(string.ascii_uppercase) if c not in present), None)


def test_hub_config_on_a_missing_volume_falls_back_to_default(tmp_path, monkeypatch):
    letter = _missing_drive()
    if not (B.IS_WIN and letter):
        pytest.skip('needs a drive letter that does not exist')
    cfg = tmp_path / 'hub_location.json'
    cfg.write_text(json.dumps({'hub_dir': f'{letter}:/harness_hub'}), encoding='utf-8')
    monkeypatch.delenv('HARNESS_HUB_DIR', raising=False)
    monkeypatch.setattr(B, 'hub_config_path', lambda: cfg)
    assert B.hub() == B.default_hub()
    info = B.hub_info()
    assert info['source'] == 'default' and info['config_unavailable'] is True
    assert info['configured'] == f'{letter}:/harness_hub'
    # a config whose volume exists is used as before
    cfg.write_text(json.dumps({'hub_dir': str(tmp_path / 'here')}), encoding='utf-8')
    assert B.hub() == tmp_path / 'here' and B.hub_info()['source'] == 'config'


def test_hub_pin_holds_one_root_for_the_whole_operation(tmp_path, monkeypatch):
    cfg = tmp_path / 'hub_location.json'
    monkeypatch.delenv('HARNESS_HUB_DIR', raising=False)
    monkeypatch.setattr(B, 'hub_config_path', lambda: cfg)
    B.set_hub_dir(str(tmp_path / 'one'))
    with B.hub_pinned() as pinned:
        assert pinned == tmp_path / 'one'
        seen = []
        th = threading.Thread(target=lambda: (B.set_hub_dir(str(tmp_path / 'two')), seen.append(B.hub())))
        th.start()
        th.join(30)
        assert seen == [tmp_path / 'two']          # other threads see the new root at once
        assert B.hub() == tmp_path / 'one'          # this operation keeps the root it started on
    assert B.hub() == tmp_path / 'two'


def test_hub_switch_refuses_busy_and_migration_relocates(tmp_path, monkeypatch):
    cfg = tmp_path / 'hub_location.json'
    hub_a, hub_b = tmp_path / 'hub_a', tmp_path / 'hub_b'
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'a.py').write_text('x = 1\n')
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'init')
    monkeypatch.delenv('HARNESS_HUB_DIR', raising=False)
    monkeypatch.setattr(B, 'hub_config_path', lambda: cfg)
    B.set_hub_dir(str(hub_a))
    sid = B.create_session('mig', str(repo))['id']
    d_a = B.sdir(sid)
    up = B.upload(sid, 'shot.png', b'\x89PNG fake')
    B.post_entry(sid, {'text': 'see', 'refs': [{'path': P(repo / 'a.py'), 'image': up['path']}]})
    # a worktree recorded inside the old session directory
    wt = P(d_a / 'worktrees' / 'iso')
    assert B.run_git(['worktree', 'add', '-b', B.worktree_branch(sid, 'iso'), wt], repo).returncode == 0
    B.write_json_atomic(d_a / 'seats.json', {'seats': [{'id': 'iso', 'harness': 'x', 'worktree': True,
                                                         'worktree_dir': wt, 'cwd': P(repo), 'queue': []}]})
    B.update_session(sid, lambda s: s.__setitem__('roots', s['roots'] + [wt]))
    # a turn that is really busy (runner = this live process) blocks the switch, whatever state.json says
    td = d_a / 'turns' / 't-1'
    td.mkdir(parents=True)
    B.write_json_atomic(td / 'turn.json', {'id': 't-1', 'seat': 'iso', 'status': 'running', 'runner_pid': os.getpid(),
                                           'runner_ctime': B.process_create_time(os.getpid()),
                                           'started': B.now_iso()})
    B.write_json_atomic(d_a / 'busy.json', {'turns': ['t-1']})
    (d_a / 'state.json').write_text(json.dumps({'turns': []}))  # a stale digest claiming nothing runs
    with pytest.raises(B.BoardError) as ex:
        B.set_hub_dir(str(hub_b), migrate=True)
    assert ex.value.status == 409 and ex.value.extra['running'] == [sid] and B.hub() == hub_a
    B.update_turn(td, status='done')
    res = B.set_hub_dir(str(hub_b), migrate=True)
    assert res['migrated'] == [sid] and res['previous'] == P(hub_a) and B.hub() == hub_b
    d_b = B.sdir(sid)
    seat = B.get_seat(sid, 'iso')
    assert seat['worktree_dir'] is None                       # never the old root's worktree
    assert not (d_b / 'worktrees').exists()                   # nor a stale copy of it
    assert B.load_session(sid)['roots'] == [P(repo)]
    ref = B.get_log(sid)[0]['refs'][0]
    assert ref['image'] == P(d_b / 'uploads' / Path(up['path']).name) and os.path.isfile(ref['image'])
    assert B.fs_locate(sid, 'live', ref['image'])              # the copy serves its own upload
    # destroying the copy leaves the original's worktree and branch alone
    B.delete_session(sid, sid)
    assert os.path.isdir(wt)
    assert B.run_git(['rev-parse', '--verify', '--quiet', 'refs/heads/' + B.worktree_branch(sid, 'iso')],
                     repo).returncode == 0
    B.remove_worktree(wt, branch=B.worktree_branch(sid, 'iso'))


def test_event_stream_ends_when_the_hub_epoch_moves(live_server, hub, proj):
    port = live_server.server_address[1]
    sid = B.create_session('e', str(proj))['id']
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=20)
    c.request('GET', f'/api/sessions/{sid}/events')
    r = c.getresponse()
    assert r.status == 200
    assert r.fp.readline().startswith(b'retry:')
    live_server.hub_epoch += 1  # what POST /api/hub does after a switch
    t0 = time.time()
    while r.fp.readline():
        assert time.time() - t0 < 10
    assert time.time() - t0 < 10  # the stream ended on its own; the client reconnects onto the new root
    c.close()


# ---- #4 handshake token (decision 1) ------------------------------------------------------------------------------

def test_token_only_for_top_level_page_and_required_for_browser_writes(live_server, hub, proj):
    port = live_server.server_address[1]
    origin = {'Origin': f'http://127.0.0.1:{port}'}
    meta = re.compile(r'<meta name="hb-token" content="([^"]+)">')
    top = req(port, 'GET', '/', headers={'Sec-Fetch-Dest': 'document'}, raw=True)[2].decode('utf-8')
    token = meta.search(top).group(1)
    assert token == H.TOKEN and len(token) >= 40
    # the same URL asked for by a frame or by script (how embedded content could ask) carries no token
    for dest in ('iframe', 'empty', 'script', 'embed'):
        page = req(port, 'GET', '/', headers={'Sec-Fetch-Dest': dest}, raw=True)[2].decode('utf-8')
        assert '<div id="app">' in page and not meta.search(page) and token not in page
    for path in ('/ui/index.html', '/lenses/_sdk/lens.js', '/ui/api.js', '/api/health'):
        assert token not in req(port, 'GET', path, raw=True)[2].decode('utf-8', 'replace')
    sid = B.create_session('tok', str(proj))['id']
    up = B.upload(sid, 'page.html', b'<script>fetch("/api/sessions",{method:"POST"})</script>')
    assert token not in req(port, 'GET', B.fs_url(sid, 'live', up['path']), raw=True)[2].decode('utf-8')
    n0 = len(B.list_sessions())
    # browser-originated writes: no token / wrong token -> 403, on every write method
    assert req(port, 'POST', '/api/sessions', {'title': 'x'}, headers=origin)[0] == 403
    assert req(port, 'POST', '/api/sessions', {'title': 'x'}, headers={**origin, 'X-HB-Token': 'nope'})[0] == 403
    assert req(port, 'PATCH', f'/api/sessions/{sid}/session', {'title': 'x'}, headers=origin)[0] == 403
    assert req(port, 'DELETE', f'/api/sessions/{sid}?confirm={sid}', headers=origin)[0] == 403
    assert req(port, 'PUT', '/api/kit/_tok.md', {'text': 'x'}, headers=origin)[0] == 403
    assert len(B.list_sessions()) == n0 and not (ROOT / 'kit' / '_tok.md').exists()
    assert req(port, 'POST', '/api/sessions', {'title': 'x'}, headers={**origin, 'X-HB-Token': token})[0] == 200
    # no Origin = local CLI / scripts / seed: zero configuration, as before
    assert req(port, 'POST', '/api/sessions', {'title': 'y'})[0] == 200
    # reads never need it
    assert req(port, 'GET', '/api/sessions', headers=origin)[0] == 200


def test_frontend_token_and_shell_guards_are_in_place():
    api = (ROOT / 'ui' / 'api.js').read_text(encoding='utf-8')
    assert 'meta[name="hb-token"]' in api and '.remove()' in api and "'X-HB-Token'" in api
    main = (ROOT / 'app' / 'main.js').read_text(encoding='utf-8')
    for handler in ('hb:capture', 'hb:pickDir'):
        body = main[main.index(f"ipcMain.handle('{handler}'"):]
        first = body[body.index('{') + 1:].strip().splitlines()[0]
        assert 'e.senderFrame !== e.sender.mainFrame' in first and 'return null' in first, handler
    sdk = (ROOT / 'lenses' / '_sdk' / 'lens.js').read_text(encoding='utf-8')
    assert 'e.source !== window.parent' in sdk


# ---- #5 process identity ------------------------------------------------------------------------------------------

def test_kill_tree_needs_a_verified_creation_time():
    p = sleeper()
    try:
        ct = B.process_create_time(p.pid)
        assert B.pid_alive(p.pid) and B.pid_alive(p.pid, ct)      # liveness stays conservative
        assert not B.pid_is(p.pid, None) and not B.pid_is(p.pid, ct + 1) and B.pid_is(p.pid, ct)
        assert B.kill_tree(p.pid) is False                         # no identity: refuse
        assert B.kill_tree(p.pid, None) is False
        assert B.kill_tree(p.pid, 0) is False and B.kill_tree(p.pid, -1) is False
        assert B.kill_tree(p.pid, ct + 10_000_000) is False        # "another process that got this PID"
        time.sleep(0.2)
        assert p.poll() is None
        assert B.kill_tree(p.pid, ct) is True
        assert p.wait(timeout=20) is not None
    finally:
        if p.poll() is None:
            p.kill()


def test_turn_records_harness_ctime_and_stop_kills_exactly_it(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    bystander = sleeper()
    try:
        t = B.start_turn(sid, 'sol', text=directive(reply='x', sleep=60), detach=True)
        wait_for(lambda: turn(sid, t['id'])['pid'])
        tt = turn(sid, t['id'])
        assert tt['pid_ctime'] and B.pid_is(tt['pid'], tt['pid_ctime'])
        B.stop(sid, 'sol')
        wait_for(lambda: turn(sid, t['id'])['status'] == 'stopped', timeout=30)
        wait_for(lambda: not B.pid_alive(tt['pid'], tt['pid_ctime']), timeout=20)
        assert bystander.poll() is None
    finally:
        bystander.kill()


def test_shell_only_removes_its_own_profile_and_forgets_exited_children():
    main = (ROOT / 'app' / 'main.js').read_text(encoding='utf-8')
    assert re.search(r'if \(ownProfile\)[^\n]*rmSync\(userData', main)
    assert not re.search(r'^\s*try \{ fs\.rmSync\(userData', main, re.M)   # never unconditionally
    assert "child.on('exit'" in main and 'disown(' in main
    assert 'exitCode' in main[main.index('function killOwned'):main.index('function hubDir')]


# ---- #7 / #20 destroy and seat removal clean up worktree + temporary branch (decision 2) --------------------------

def test_delete_seat_refuses_busy_and_removes_its_worktree_and_branch(hub, tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'a.py').write_text('x = 1\n')
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'init')
    sid = B.create_session('w', str(repo))['id']
    B.add_seat(sid, {'id': 'iso', 'harness': 'fake-claude', 'worktree': True})
    t = B.start_turn(sid, 'iso', text=directive(reply='held', hold='iso'), detach=True)
    wait_for(lambda: turn(sid, t['id'])['pid'])
    with pytest.raises(B.BoardError) as ex:
        B.delete_seat(sid, 'iso')
    assert ex.value.status == 409 and ex.value.extra['running'] == [t['id']]
    assert B.get_seat(sid, 'iso')['id'] == 'iso'
    release('iso')
    wait_for(lambda: settled(sid), timeout=40)
    wait_for(lambda: runners_gone(sid), timeout=30)
    wt = B.get_seat(sid, 'iso')['worktree_dir']
    branch = B.worktree_branch(sid, 'iso')
    assert os.path.isdir(wt) and wt in B.load_session(sid)['roots']
    (Path(wt) / 'uncommitted.txt').write_text('scratch')
    r = B.delete_seat(sid, 'iso')
    assert r['worktree_removed'] == wt and not os.path.isdir(wt)
    assert wt not in B.load_session(sid)['roots']
    assert B.run_git(['rev-parse', '--verify', '--quiet', f'refs/heads/{branch}'], repo).returncode != 0
    assert 'worktrees' not in subprocess.run(['git', 'worktree', 'list'], cwd=repo, capture_output=True,
                                             text=True).stdout


def test_destroy_never_removes_a_directory_outside_the_session(sess, tmp_path):
    sid = sess['id']
    foreign = tmp_path / 'somebody_elses'
    foreign.mkdir()
    (foreign / 'keep.txt').write_text('keep')
    B.add_seat(sid, {'id': 's', 'harness': 'fake-claude'})
    doc = B.read_json(B.sdir(sid) / 'seats.json')
    doc['seats'][0]['worktree_dir'] = P(foreign)   # e.g. carried over from another data root
    B.write_json_atomic(B.sdir(sid) / 'seats.json', doc)
    B.delete_session(sid, sid)
    assert (foreign / 'keep.txt').read_text() == 'keep'


# ---- #8 a late baseline fill never files newer bytes under the baseline step --------------------------------------

def test_late_inline_baseline_does_not_store_a_newer_version_as_step_0(hub, tmp_path):
    root = tmp_path / 'r'
    root.mkdir()
    (root / 'same.txt').write_bytes(b'untouched')
    (root / 'moved.txt').write_bytes(b'version-1')
    sid = B.create_session('b', str(root), inline='none')['id']   # phase 1 only: the fill comes late
    d = B.sdir(sid)
    step0 = B.load_steps(d)[0]
    assert all(f.get('mtime_ns') for f in step0['files'])           # the baseline's own immutable record
    time.sleep(0.05)
    (root / 'moved.txt').write_bytes(b'version-2')                  # same size, new content
    st = os.stat(root / 'moved.txt')
    os.utime(root / 'moved.txt', ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    s1 = B.probe(sid, cause='manual', label='after change')
    assert s1 and [f['path'] for f in s1['files']] == [P(root / 'moved.txt')]
    B.inline_baseline(sid, 0)   # what the detached process / recover() runs: no in-memory candidates
    steps = B.load_steps(d)
    rec0 = {f['path']: f for f in steps[0]['files']}
    assert rec0[P(root / 'same.txt')]['sha']                         # proven unchanged: stored
    assert not rec0[P(root / 'moved.txt')].get('sha')                # cannot be proven: stays "not stored"
    with pytest.raises(B.BoardError) as ex:
        B.fs_locate(sid, 0, P(root / 'moved.txt'))
    assert ex.value.status == 404 and 'not stored' in str(ex.value)
    assert Path(B.fs_locate(sid, 1, P(root / 'moved.txt'))).read_bytes() == b'version-2'


# ---- #9 archive is atomic with turn creation ----------------------------------------------------------------------

def test_archived_session_gets_no_new_turn_by_any_path(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    t1 = B.start_turn(sid, 'sol', text=directive(reply='one', hold='a1'), detach=True)
    wait_for(lambda: turn(sid, t1['id'])['pid'])
    q = B.start_turn(sid, 'sol', text='QUEUED ' + directive(reply='never'))
    assert q['queued']
    with pytest.raises(B.BoardError) as ex:
        B.archive_session(sid)
    assert ex.value.status == 409 and ex.value.extra['running'] == [t1['id']]
    s = B.archive_session(sid, stop_=True)
    assert s['status'] == 'archived' and not B._busy_turns(B.sdir(sid))
    wait_for(lambda: runners_gone(sid), timeout=30)
    assert len(all_turns(sid)) == 1                                              # the queue did not continue
    assert [x['seq'] for x in B.get_seat(sid, 'sol')['queue']] == [q['trigger']]  # and is kept
    # the internal paths (relay / continuation) that skip the entry check are refused where turns are created
    with pytest.raises(B.BoardError) as ex:
        B.start_turn(sid, 'sol', trigger=q['trigger'], internal=True, detach=True)
    assert ex.value.status == 409 and str(ex.value) == 'archived'
    with B.seat_txn(sid, 'sol') as (_, seat):
        assert B._settle_seat(sid, B.sdir(sid), seat, seat.get('running_turn'), True) is None
    assert len(all_turns(sid)) == 1 and len(B.get_seat(sid, 'sol')['queue']) == 1
    assert not [n for n in os.listdir(B.sdir(sid) / 'turns') if n != t1['id']]   # not even an empty turn dir


def test_archive_races_with_starts_never_leave_a_busy_turn_behind(sess):
    sid = sess['id']
    for i in range(4):
        B.add_seat(sid, {'id': f's{i}', 'harness': 'fake-text', 'access': 'read'})
    errors, started = [], []

    def start(i):
        try:
            started.append(B.start_turn(sid, f's{i}', text=directive(reply='r', sleep=0.3), detach=True))
        except B.BoardError as ex:
            errors.append(str(ex))

    ths = [threading.Thread(target=start, args=(i,)) for i in range(4)]
    for th in ths:
        th.start()
    arch = None
    for _ in range(200):
        try:
            arch = B.archive_session(sid, stop_=True)
            break
        except B.BoardError:
            time.sleep(0.05)
    for th in ths:
        th.join(60)
    assert arch and arch['status'] == 'archived'
    wait_for(lambda: runners_gone(sid), timeout=40)
    assert not B._busy_turns(B.sdir(sid))
    assert all(t['status'] not in B.BUSY for t in all_turns(sid))
    assert set(errors) <= {'archived'}


# ---- #10 a seats.json that cannot be read is never replaced by an empty table --------------------------------------

def test_seat_transaction_aborts_on_damaged_or_unreadable_table(sess, monkeypatch):
    sid = sess['id']
    B.add_seat(sid, {'id': 'keep', 'harness': 'fake-claude'})
    f = B.sdir(sid) / 'seats.json'
    good = f.read_bytes()
    for bad in (b'{"seats": [{"id": "keep"', b'[]', b'{"seats": 3}'):
        f.write_bytes(bad)
        with pytest.raises(B.BoardError):
            B.add_seat(sid, {'id': 'new', 'harness': 'fake-claude'})
        assert f.read_bytes() == bad                     # untouched, not rewritten as [new]
    f.write_bytes(good)
    real_open = open

    def locked(path, *a, **kw):
        if str(path) == str(f) and 'r' in (a[0] if a else kw.get('mode', 'r')):
            raise PermissionError(13, 'sharing violation')
        return real_open(path, *a, **kw)
    import builtins
    with monkeypatch.context() as m:
        m.setattr(builtins, 'open', locked)
        m.setattr(B, 'read_json', lambda path, default=None, patience=5.0, strict=False, _r=B.read_json:
                  _r(path, default, 0.2, strict))
        with pytest.raises(B.BoardError) as ex:
            B.add_seat(sid, {'id': 'new', 'harness': 'fake-claude'})
        assert ex.value.status == 503
    assert f.read_bytes() == good and [s['id'] for s in B.load_seats(B.sdir(sid))] == ['keep']
    assert B.add_seat(sid, {'id': 'new', 'harness': 'fake-claude'})['id'] == 'new'   # a missing/healthy table works


# ---- #11 / #12 the lead preset is data; a lock-free profile can never write the workspace (decision 4) ------------

WRITE_CAPABLE = re.compile(r'workspace-write|danger|accept-?edits|bypass|skip-permissions|\b(Write|Edit|MultiEdit)\b',
                           re.I)


def test_shared_lock_profiles_cannot_write_workspace_files():
    ads = json.loads((ROOT / 'kit' / 'adapters.json').read_text(encoding='utf-8'))
    seen = 0
    for name, ad in ads.items():
        if name.startswith('_'):
            continue
        for acc, spec in (ad.get('access') or {}).items():
            if spec.get('lock') == 'shared':
                seen += 1
                assert not WRITE_CAPABLE.search(json.dumps(spec)), (name, acc, spec)
            else:
                # the exclusive ones are the writers: by their flags, or declared (agy's default mode has no flag)
                assert WRITE_CAPABLE.search(json.dumps(spec)) or spec.get('writes') is True, (name, acc)
    assert seen >= 4
    # the coordinating profile: shell for the blackboard CLI, no file-writing tool, no lock
    coord = ads['claude']['access']['coord']
    tools = coord['args'][coord['args'].index('--allowedTools') + 1].split(',')
    assert {'Read', 'Bash', 'PowerShell'} <= set(tools) and not {'Write', 'Edit'} & set(tools)
    assert B.needs_ws_lock(ads['claude'], {'access': 'coord'}) is False
    assert B.needs_ws_lock(ads['claude'], {'access': 'write'}) is True
    # codex / agy cannot run the CLI from a lock-free profile, so their coord is read-only and the lead dispatches by
    # writing reply acts (ARCHITECTURE 8.14); the prompt note tells it so
    for other in ('codex', 'agy'):
        assert B.needs_ws_lock(ads[other], {'access': 'coord'}) is False
        assert '[hb]' in ads[other]['access_meta']['coord']['prompt']


def test_lead_preset_comes_from_kit_data(hub):
    ix = B.kit_list()
    kit = json.loads((ROOT / 'kit' / 'defaults.json').read_text(encoding='utf-8'))
    assert ix['lead_seat'] == kit['lead_seat'] and ix['lead_seat']['access_prefer'][0] == 'coord'
    assert isinstance(B.adapters_public()['fake-claude']['access'], list)   # an array: the form must use includes()
    (hub / 'defaults.json').write_text(json.dumps({'lead_seat': {'id': 'boss', 'access_prefer': ['full']}}))
    assert B.kit_list()['lead_seat']['id'] == 'boss' and B.kit_list()['lead_seat']['access_prefer'] == ['full']
    wins = (ROOT / 'ui' / 'wins.js').read_text(encoding='utf-8')
    assert "'coord' in" not in wins and '.includes(' in wins and 'lead_seat' in wins


# ---- #13 a synchronous run that would wait on its caller's own write lock is refused ------------------------------

def test_sync_run_inside_a_turn_holding_the_same_write_lock_is_refused(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'boss', 'harness': 'fake-claude'})     # write access: holds the cwd lock while it runs
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})      # same cwd, also needs the lock
    B.add_seat(sid, {'id': 'ro', 'harness': 'fake-claude', 'access': 'read'})
    wait_cmd = ['run', '--seat', 'sol', '--wait', '--text', 'sync child ' + directive(reply='child')]
    ro_cmd = ['run', '--seat', 'ro', '--wait', '--text', 'sync reader ' + directive(reply='reader done')]
    t = B.start_turn(sid, 'boss', text='go ' + directive(reply='parent done', cli=[wait_cmd, ro_cmd]), timeout=90)
    assert t['status'] == 'done'                                   # no deadlock: the parent finished
    recs = [json.loads(x) for x in
            (B.hub() / 'fake_store' / 'calls' / t['id'] / 'cli.jsonl').read_text().splitlines()]
    refused = json.loads(recs[0]['out'])
    assert recs[0]['rc'] == 2 and refused['status'] == 409 and 'write lock' in refused['error']
    assert '--wait' in refused['error'] and refused['waiting_on']['turn'] == t['id']
    assert not [x for x in all_turns(sid) if x['seat'] == 'sol']   # nothing was started or queued for it
    assert B.get_seat(sid, 'sol')['queue'] == []
    ok = json.loads(recs[1]['out'])                                # a lock-free child may be awaited
    assert recs[1]['rc'] == 0 and ok['turn']['status'] == 'done' and ok['turn']['seat'] == 'ro'
    wait_for(lambda: runners_gone(sid), timeout=30)


# ---- #14 queue: trigger and causal fields come from one record ----------------------------------------------------

def test_queue_continuation_takes_every_causal_field_from_the_trigger_record(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    e = B.post_entry(sid, {'from': 'first', 'to': ['sol'], 'text': 'task from first'})
    with B.seat_txn(sid, 'sol') as (_, seat):
        seat['queue'] = [
            {'seq': e['seq'], 'from': 'first', 'ts': B.now_iso(), 'hop': 2, 'parent_turn': 't-7', 'relay': True,
             'reply_to': ['first']},
            {'seq': None, 'from': 'second', 'ts': B.now_iso(), 'hop': 0, 'parent_turn': None, 'model': 'm2'}]
        tid = B._turn_from_queue(B.sdir(sid), seat)
    t = turn(sid, tid)
    assert (t['trigger'], t['trigger_from'], t['drained']) == (e['seq'], 'first', [e['seq']])
    assert (t['hop'], t['parent_turn'], t['relay'], t['reply_to']) == (2, 't-7', True, ['first'])
    assert t['model'] == 'm2'                                       # options still: the last one given
    B.update_turn(B.sdir(sid) / 'turns' / tid, status='failed')
    with B.seat_txn(sid, 'sol') as (_, seat):
        seat['running_turn'] = None
        seat['queue'] = [{'seq': None, 'from': 'second', 'hop': 3, 'parent_turn': 't-9'}]
        tid2 = B._turn_from_queue(B.sdir(sid), seat)                # nothing with a seq: the item itself is the origin
    t2 = turn(sid, tid2)
    assert (t2['trigger'], t2['trigger_from'], t2['hop'], t2['parent_turn']) == (None, 'second', 3, 't-9')
    B.update_turn(B.sdir(sid) / 'turns' / tid2, status='failed')


# ---- #15 a crashed runner's seat continues its queue --------------------------------------------------------------

def test_recover_after_runner_crash_continues_the_queue(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    bystander = sleeper()
    try:
        t1 = B.start_turn(sid, 'sol', text=directive(reply='never', sleep=120), detach=True)
        wait_for(lambda: turn(sid, t1['id'])['pid'])
        q = B.start_turn(sid, 'sol', text='NEXT ' + directive(reply='continued after crash'))
        assert q['queued']
        tt = turn(sid, t1['id'])
        runner = (tt['runner_pid'], tt['runner_ctime'])
        # the runner dies without closing its turn (crash); its harness child is left behind
        assert B.pid_is(*runner)
        subprocess.run(['taskkill', '/PID', str(runner[0]), '/F'], capture_output=True) if B.IS_WIN \
            else os.kill(runner[0], 9)
        wait_for(lambda: not B.pid_alive(*runner), timeout=20)
        assert turn(sid, t1['id'])['status'] == 'running'
        assert B.recover(sid) == [t1['id']]
        dead = turn(sid, t1['id'])
        assert dead['status'] == 'failed' and 'orphaned' in dead['signals']
        wait_for(lambda: not B.pid_alive(tt['pid'], tt['pid_ctime']), timeout=20)   # the left-over harness too
        wait_for(lambda: len(all_turns(sid)) == 2 and settled(sid), timeout=60)
        t2 = all_turns(sid)[1]
        assert t2['status'] == 'done' and t2['trigger'] == q['trigger'] and t2['drained'] == [q['trigger']]
        assert B.get_seat(sid, 'sol')['queue'] == []
        assert B.turn_live(sid, t1['id'])[-1]['data'].get('next_turn') == t2['id']
        assert B.recover(sid) == []                                                   # idempotent
        assert bystander.poll() is None
    finally:
        bystander.kill()


def test_stop_of_an_orphan_keeps_the_queue_waiting(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    e = B.post_entry(sid, {'to': ['sol'], 'text': 'later'})
    with B.seat_txn(sid, 'sol') as (_, seat):
        tid = B._new_turn(B.sdir(sid), seat, None, 'you')
        seat['queue'] = [{'seq': e['seq'], 'from': 'you', 'hop': 0, 'parent_turn': None}]
    td = B.sdir(sid) / 'turns' / tid
    B.update_turn(td, runner_pid=999999, runner_ctime=1, started='2000-01-01T00:00:00+00:00')
    B.stop(sid, tid=tid)                       # a person's stop: the turn ends, the queue does not continue
    assert turn(sid, tid)['status'] == 'stopped' and len(all_turns(sid)) == 1
    assert [x['seq'] for x in B.get_seat(sid, 'sol')['queue']] == [e['seq']]


# ---- #16 the entry cache notices a log re-created under the same name ---------------------------------------------

def test_entry_cache_survives_a_session_recreated_by_another_process(hub, proj):
    sid = B.create_session('gen-one', str(proj), sid='same-id')['id']
    for i in range(3):
        B.post_entry(sid, {'text': f'old generation entry number {i} ' + 'x' * 40})
    d = B.sdir(sid)
    assert [e['seq'] for e in B.load_entries(d)] == [1, 2, 3]          # cached in this process
    # "another process" destroys the session and creates one with the same id (this process's cache is untouched)
    gone = d.with_name('.deleting-same-id-zz')
    os.replace(d, gone)
    shutil.rmtree(gone)
    (d / 'turns').mkdir(parents=True)
    B.write_json_atomic(d / 'session.json', {'id': sid, 'title': 'gen-two', 'roots': [], 'status': 'active'})
    B.write_json_atomic(d / 'seats.json', {'seats': []})
    fresh = [{'seq': 1, 'ts': B.now_iso(), 'from': 'you', 'to': [], 're': None, 'kind': 'msg',
              'text': 'NEW generation, deliberately longer than everything the old log held ' + 'y' * 400,
              'refs': [], 'data': {}}]
    with open(d / 'log.jsonl', 'wb') as f:
        f.write((json.dumps(fresh[0]) + '\n').encode('utf-8'))
    rows = B.load_entries(d)
    assert len(rows) == 1 and rows[0]['text'].startswith('NEW generation')
    assert B.append_entry(sid, {'text': 'second'})['seq'] == 2          # numbering continues from the new log


# ---- #18 request framing is checked before anything is routed -----------------------------------------------------

def test_bad_request_bodies_are_rejected_not_routed(live_server, hub):
    port = live_server.server_address[1]
    head = f'Host: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n'
    n0 = len(B.list_sessions())
    r = raw_http(port, (f'POST /api/sessions HTTP/1.1\r\n{head}Transfer-Encoding: chunked\r\n\r\n'
                        '11\r\n{"title":"sneak"}\r\n0\r\n\r\n').encode())
    assert r.startswith(b'HTTP/1.1 411') and b'Connection: close' in r
    for cl in ('abc', '-5', '1e3'):
        r = raw_http(port, f'POST /api/sessions HTTP/1.1\r\n{head}Content-Length: {cl}\r\n\r\n{{}}'.encode())
        assert r.startswith(b'HTTP/1.1 400'), (cl, r[:60])
    r = raw_http(port, f'POST /api/sessions HTTP/1.1\r\n{head}Content-Length: 3\r\nContent-Length: 2\r\n\r\n{{}}'.encode())
    assert r.startswith(b'HTTP/1.1 400')
    r = raw_http(port, f'POST /api/sessions HTTP/1.1\r\n{head}Content-Length: 500\r\n\r\n{{"title":"cut'.encode())
    assert r.startswith(b'HTTP/1.1 400') and b'truncated' in r
    big = H.BODY_LIMIT + 1
    r = raw_http(port, f'POST /api/sessions HTTP/1.1\r\n{head}Content-Length: {big}\r\n\r\n'.encode(), shut=False)
    assert r.startswith(b'HTTP/1.1 413')
    assert len(B.list_sessions()) == n0                               # none of them created a session from `{}`
    # the upload route has its own (larger) limit, still a limit
    sid = B.create_session('u', str(hub))['id']
    r = raw_http(port, (f'POST /api/sessions/{sid}/uploads?name=a.bin HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n'
                        f'Content-Length: {H.UPLOAD_LIMIT + 1}\r\n\r\n').encode(), shut=False)
    assert r.startswith(b'HTTP/1.1 413')
    body = os.urandom(H.BODY_LIMIT + 4096)                             # larger than a JSON body may be: fine here
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=60)
    c.request('POST', f'/api/sessions/{sid}/uploads?name=a.bin', body=body)
    up = json.loads(c.getresponse().read())
    assert up['ok'] and up['size'] == len(body)
    # refusals decided from the headers do not read (or act on) the body; a small one is drained, keep-alive lives
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
    c.request('POST', '/api/sessions', body=b'{"title":"evil"}', headers={'Origin': 'http://evil.example'})
    r1 = c.getresponse()
    assert r1.status == 403 and r1.read()
    c.request('GET', '/api/health')
    assert c.getresponse().status == 200
    c.close()
    assert len(B.list_sessions()) == n0 + 1


def test_slow_body_times_out(live_server, hub, monkeypatch):
    monkeypatch.setattr(H, 'BODY_TIMEOUT', 0.5)
    port = live_server.server_address[1]
    t0 = time.time()
    r = raw_http(port, (f'POST /api/sessions HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: 50\r\n\r\n'
                        '{"ti').encode(), shut=False, timeout=15)
    assert r.startswith(b'HTTP/1.1 408') and time.time() - t0 < 10
    assert not B.list_sessions()


# ---- #19 concurrent identical uploads ------------------------------------------------------------------------------

def test_concurrent_identical_uploads_all_succeed(sess):
    sid = sess['id']
    data = os.urandom(256 * 1024)
    results, errors = [], []
    gate = threading.Barrier(12)

    def go():
        try:
            gate.wait(10)
            results.append(B.upload(sid, 'same.bin', data))
        except Exception as ex:   # noqa: BLE001
            errors.append(repr(ex))
    ths = [threading.Thread(target=go) for _ in range(12)]
    for th in ths:
        th.start()
    for th in ths:
        th.join(60)
    assert not errors and len(results) == 12 and len({r['path'] for r in results}) == 1
    files = list((B.sdir(sid) / 'uploads').iterdir())
    assert [f.name for f in files] == [Path(results[0]['path']).name] and files[0].read_bytes() == data


# ---- #23 each lens reports the revision of its own files -----------------------------------------------------------

def test_lens_revision_changes_with_its_implementation_files(hub):
    for name in ('one', 'two'):
        d = hub / 'lenses' / name
        d.mkdir(parents=True)
        (d / 'lens.json').write_text(json.dumps({'id': name, 'entry': 'view.html', 'match': {'ext': ['.zz']}}))
        (d / 'view.html').write_text('<script src="view.js"></script>')
        (d / 'view.js').write_text('// v1')
    rev0, lenses = B.lenses_scan()
    r0 = {m['id']: m['rev'] for m in lenses}
    assert r0['one'] and r0['two'] and all(m.get('rev') for m in lenses)   # built-in ones too
    time.sleep(0.02)
    (hub / 'lenses' / 'one' / 'view.js').write_text('// v2 with a change')
    rev1, lenses = B.lenses_scan()
    r1 = {m['id']: m['rev'] for m in lenses}
    assert rev1 != rev0 and r1['one'] != r0['one']
    assert {k: v for k, v in r1.items() if k != 'one'} == {k: v for k, v in r0.items() if k != 'one'}
    stage = (ROOT / 'ui' / 'stage.js').read_text(encoding='utf-8')
    assert 'lens.rev' in stage   # the mounted frame's signature / URL follows it


# ---- #24 the blackboard CLI is callable from every shell a seat may be given ---------------------------------------

def test_turn_env_exports_interpreter_and_script_and_the_wrapper_dir(hub, proj):
    code = ("import os,shutil;print('|'.join([os.environ['HARNESS_BOARD_PY'],os.environ['HARNESS_BOARD_SCRIPT'],"
            "str(bool(shutil.which('hb')))]))")
    ads = json.loads((hub / 'adapters.json').read_text(encoding='utf-8'))
    ads['env-echo'] = {'exe': [[sys.executable, '-c', code]], 'new': [], 'parser': 'text',
                       'access': {'read': {'lock': 'shared'}}}
    (hub / 'adapters.json').write_text(json.dumps(ads), encoding='utf-8')
    sid = B.create_session('env', str(proj))['id']
    B.add_seat(sid, {'id': 'e', 'harness': 'env-echo', 'access': 'read'})
    t = B.start_turn(sid, 'e', text='hi')
    reply = next(x for x in B.get_log(sid) if x['seq'] == t['reply_seq'])['text'].strip()
    py, script, has_hb = reply.split('|')
    assert os.path.samefile(py, sys.executable) and os.path.samefile(script, ROOT / 'board.py') and has_hb == 'True'


def _shell_env(sid):
    env = dict(os.environ, HARNESS_BOARD_SESSION=sid, HARNESS_BOARD_PY=sys.executable,
               HARNESS_BOARD_SCRIPT=str(ROOT / 'board.py'), PYTHONIOENCODING='utf-8')
    env['PATH'] = str(ROOT) + os.pathsep + env.get('PATH', '')
    return env


SHELL_LINES = {
    # (shell, command line exactly as kit/convention.md teaches it)
    'bash-pair': ('bash', '"$HARNESS_BOARD_PY" "$HARNESS_BOARD_SCRIPT" post --kind worklog --text "{t}"'),
    'bash-hb': ('bash', 'hb post --kind worklog --text "{t}"'),
    'ps-pair': ('powershell', '& $env:HARNESS_BOARD_PY $env:HARNESS_BOARD_SCRIPT post --kind worklog --text "{t}"'),
    'ps-hb': ('powershell', 'hb post --kind worklog --text "{t}"'),
    'cmd-hb': ('cmd', 'hb post --kind worklog --text "{t}"'),
}


@pytest.mark.skipif(os.name != 'nt', reason='native Windows shell forwarding')
def test_powershell_multiline_preserves_recipient_and_json(sess, tmp_path):
    env = _shell_env(sess['id'])
    (tmp_path / 'details.json').write_text('{"quoted":"a b"}', encoding='utf-8')
    script = """$msg = "first`n  second"
hb post --text $msg --to reviewer --data '@details.json'
exit $LASTEXITCODE"""
    result = subprocess.run(['powershell', '-NoProfile', '-Command', script],
                            capture_output=True, cwd=tmp_path, env=env, timeout=30)
    assert result.returncode == 0, result.stderr
    entry = json.loads(result.stdout)['entry']
    assert (entry['text'], entry['to'], entry['data']) == ('first\n  second', ['reviewer'], {'quoted': 'a b'})


def _find_shell(shell: str):
    if shell == 'bash' and os.name == 'nt':
        git_exe = shutil.which('git')
        if git_exe:
            cand = Path(git_exe).resolve().parent.parent / 'bin' / 'bash.exe'
            if cand.is_file():
                return str(cand)
        found = shutil.which('bash')
        if found and 'windowsapps' in found.lower():
            return None
        return found
    return shutil.which('bash' if shell == 'bash' else 'powershell' if shell == 'powershell' else 'cmd')


@pytest.mark.parametrize('name', sorted(SHELL_LINES))
def test_documented_cli_lines_really_run_in_each_shell(sess, name, tmp_path):
    shell, line = SHELL_LINES[name]
    exe = _find_shell(shell)
    if not exe:
        pytest.skip(f'no {shell} here')
    text = f'decided in {name} a b'
    line = line.format(t=text)
    argv = {'bash': [exe, '-c', line], 'powershell': [exe, '-NoProfile', '-Command', line]}.get(shell)
    r = subprocess.run(argv if argv else line, shell=argv is None, capture_output=True, env=_shell_env(sess['id']),
                       cwd=str(tmp_path), timeout=120)
    assert r.returncode == 0, r.stderr.decode('utf-8', 'replace')[-800:]
    assert json.loads(r.stdout.decode('utf-8'))['entry']['text'] == text
    assert [e['text'] for e in B.get_log(sess['id']) if e['kind'] == 'worklog'] == [text]


def test_convention_and_charter_teach_lines_that_exist():
    conv = (ROOT / 'kit' / 'convention.md').read_text(encoding='utf-8')
    lead = (ROOT / 'kit' / 'lead.md').read_text(encoding='utf-8')
    for doc in (conv, lead):
        assert '"$HARNESS_BOARD_PY" "$HARNESS_BOARD_SCRIPT"' in doc
        assert '& $env:HARNESS_BOARD_PY $env:HARNESS_BOARD_SCRIPT' in doc
        assert '%HARNESS_BOARD_CLI%' not in doc and '$HARNESS_BOARD_CLI' not in doc
    assert (ROOT / 'hb.cmd').is_file() and (ROOT / 'hb').is_file()
    arch = (ROOT / 'ARCHITECTURE.md').read_text(encoding='utf-8')
    assert '%HARNESS_BOARD_CLI%' not in arch and 'HARNESS_BOARD_PY' in arch


# ---- #26 / decision 3: the state names the markers so the UI strips exactly those ----------------------------------

def test_state_lists_marker_names_for_display(sess):
    sid = sess['id']
    assert B.get_state(sid)['markers'] == ['ask', 'pin', 'propose', 'worklog']
    B.patch_session(sid, {'markers': {'todo': {'kind': 'todo'}}})
    assert B.get_state(sid)['markers'] == ['todo']
    util = (ROOT / 'ui' / 'util.js').read_text(encoding='utf-8')
    assert 'export function splitMarkers(text, names' in util


def test_split_markers_matches_kernel_extraction_when_node_is_around(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('no node')
    version = subprocess.check_output([node, '--version'], text=True, timeout=60).strip()
    if int(version.lstrip('v').split('.', 1)[0]) < 20:
        pytest.skip('node < 20 cannot import ESM without "type": "module"')
    text = ('[INFO] started the job\nplain line\n[worklog] chose 3 digits\n```\n[worklog] inside a fence\n```\n'
            '    [ask] indented code\n- [ask] really a question?\n[pin]\n[Worklog] caps count too')
    names = ['worklog', 'ask', 'pin', 'propose']
    script = tmp_path / 'm.mjs'
    script.write_text(
        "import { splitMarkers } from " + json.dumps((ROOT / 'ui' / 'util.js').as_uri()) + ";\n"
        "const [text, names] = JSON.parse(process.argv[2]);\n"
        "console.log(JSON.stringify([splitMarkers(text, names), splitMarkers(text, []), splitMarkers(text)]));\n",
        encoding='utf-8')
    r = subprocess.run([node, str(script), json.dumps([text, names])], capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr.decode('utf-8', 'replace')[-600:]
    known, none, legacy = json.loads(r.stdout.decode('utf-8'))
    kernel = B.MarkerScanner(names).block(text)
    assert [(m['tag'].lower(), m['text']) for m in known['markers']] == kernel
    assert kernel == [('worklog', 'chose 3 digits'), ('ask', 'really a question?'), ('worklog', 'caps count too')]
    for kept in ('[INFO] started the job', '[worklog] inside a fence', '    [ask] indented code', '[pin]'):
        assert kept in known['body']
    assert '[worklog] chose 3 digits' not in known['body']
    assert none['markers'] == [] and none['body'] == text.strip()      # no configured names: nothing is stripped
    assert legacy['markers'] == [] and legacy['body'] == text.strip()   # and never "any bracketed word"
