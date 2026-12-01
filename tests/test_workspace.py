"""§8.7 baseline without copying, §8.8 workspace write lock / worktree / attribution by path."""
import os
import subprocess

import board as B
from conftest import directive, release, wait_for


def P(p):
    return B.norm_path(p)


def blob_files(sid):
    return [p for p in (B.sdir(sid) / 'blobs').rglob('*') if p.is_file()]


def git(cwd, *args):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=cwd, check=True,
                   capture_output=True)


def test_baseline_is_stat_only_and_old_versions_resolve(hub, tmp_path):
    root = tmp_path / 'r'
    root.mkdir()
    (root / 'small.txt').write_bytes(b'small v1')
    big = os.urandom(3 * 1024 * 1024)
    (root / 'big.bin').write_bytes(big)
    s = B.create_session('b', str(root))
    sid, d = s['id'], B.sdir(s['id'])
    assert s['baseline']['state'] == 'ready' and s['baseline']['files'] == 2
    assert s['baseline']['bytes'] == 8 + len(big) and s['baseline']['stored_bytes'] == 8
    assert sum(p.stat().st_size for p in blob_files(sid)) == 8  # the 3 MB file was never copied
    step0 = B.load_steps(d)[0]
    rec = {f['path']: f for f in step0['files']}
    assert step0['baseline'] and rec[P(root / 'big.bin')]['sha'] is None and rec[P(root / 'big.bin')]['stored'] is False
    (root / 'small.txt').write_bytes(b'small v2')
    (root / 'big.bin').write_bytes(big[:-1] + b'!')
    s1 = B.manual_step(sid, 'edit')
    r = B.resolve(sid, P(root / 'small.txt'), 'live')
    assert r['version_step'] == s1['n'] and r['prev']['step'] == 0
    assert open(B.fs_locate(sid, 0, P(root / 'small.txt')), 'rb').read() == b'small v1'
    assert open(B.fs_locate(sid, s1['n'], P(root / 'small.txt')), 'rb').read() == b'small v2'
    rb = B.resolve(sid, P(root / 'big.bin'), 'live')
    assert rb['version_step'] == s1['n'] and rb['prev'] is None  # no old content to compare: honest null
    assert open(B.fs_locate(sid, s1['n'], P(root / 'big.bin')), 'rb').read()[-1:] == b'!'


def test_lazy_store_on_resolve(hub, tmp_path):
    root = tmp_path / 'r'
    root.mkdir()
    (root / 'n.txt').write_bytes(b'never inlined')
    (hub / 'defaults.json').write_text('{"probe": {"inline_budget_bytes": 0}}', encoding='utf-8')
    sid = B.create_session('z', str(root))['id']
    assert B.load_session(sid)['probe']['inline_bytes'] == 1048576  # merged over kit/defaults.json
    assert not blob_files(sid)
    assert B.resolve(sid, P(root / 'n.txt'), 'live')['sha']  # resolve stored it on the spot
    (root / 'n.txt').write_bytes(b'changed')
    B.manual_step(sid)
    r = B.resolve(sid, P(root / 'n.txt'), 'live')
    assert r['prev']['step'] == 0 and open(B.fs_locate(sid, 0, P(root / 'n.txt')), 'rb').read() == b'never inlined'


def test_git_supplies_the_pre_change_version(hub, tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    old = os.urandom(2 * 1024 * 1024)
    (repo / 'model.bin').write_bytes(old)
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'init')
    sid = B.create_session('g', str(repo))['id']
    assert not blob_files(sid)
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-text'})
    t = B.start_turn(sid, 'sol', text=directive(reply='ok', write={'path': P(repo / 'model.bin'), 'content': 'new'}))
    assert not any(signal.startswith('files_changed:') for signal in t['signals'])
    assert not (B.tdir_of(sid, t['id']) / 'diff.patch').exists()
    source = B.load_steps(B.sdir(sid))[-1]
    assert source['provenance'] == 'unknown' and source['turn'] is None and source['observed_turn'] == t['id']
    r = B.resolve(sid, P(repo / 'model.bin'), 'live')
    assert r['prev']['step'] == 0 and open(B.fs_locate(sid, 0, P(repo / 'model.bin')), 'rb').read() == old


def test_background_baseline(hub, tmp_path):
    root = tmp_path / 'r'
    root.mkdir()
    for i in range(300):
        (root / f'f{i}.txt').write_text(str(i))
    s = B.create_session('bg', str(root), background=True)
    assert s['baseline']['state'] in ('scanning', 'ready')
    wait_for(lambda: B.load_session(s['id'])['baseline'].get('inline') == 'done', timeout=60)
    b = B.load_session(s['id'])['baseline']
    assert b['state'] == 'ready' and b['files'] == 300 and b['stored_bytes'] == b['bytes'] and b['pid'] is None
    step0 = B.load_steps(B.sdir(s['id']))[0]
    assert step0['n'] == 0 and all(f['sha'] for f in step0['files'])  # fills applied


def _start(sid, seat, **kw):
    return B.start_turn(sid, seat, text=directive(**kw), detach=True)


def test_single_writer_many_readers_and_cancel(sess):
    sid = sess['id']
    for i in ('w1', 'w2'):
        B.add_seat(sid, {'id': i, 'harness': 'fake-claude'})
    B.add_seat(sid, {'id': 'r1', 'harness': 'fake-claude', 'access': 'read'})
    t1 = _start(sid, 'w1', reply='w1', hold='w1')
    wait_for(lambda: B.get_turn(sid, t1['id'])['pid'])
    t2 = _start(sid, 'w2', reply='w2')
    q = wait_for(lambda: B.get_turn(sid, t2['id']) if B.get_turn(sid, t2['id'])['status'] == 'queued' else None)
    assert q['waiting_on'] == {'cwd': P(sess['cwd']), 'session': sid, 'turn': t1['id'], 'seat': 'w1'}
    v = next(x for x in B.get_state(sid)['seats'] if x['id'] == 'w2')
    assert v['status'] == 'queued' and v['waiting_on']['turn'] == t1['id']
    tr = _start(sid, 'r1', reply='reader')
    wait_for(lambda: B.get_turn(sid, tr['id'])['status'] == 'done', timeout=20)
    assert B.get_turn(sid, t1['id'])['status'] == 'running'  # the reader did not wait for the writer
    assert B.get_turn(sid, t2['id'])['status'] == 'queued'
    release('w1')
    wait_for(lambda: B.get_turn(sid, t2['id'])['status'] == 'done', timeout=40)
    ended1 = B.parse_iso(B.get_turn(sid, t1['id'])['ended'])
    live2 = B.turn_live(sid, t2['id'])
    assert live2[0]['ev'] == 'wait' and B.parse_iso(next(e for e in live2 if e['ev'] == 'start')['ts']) >= ended1 - 1
    # cancel while queued
    t3 = _start(sid, 'w1', reply='long', sleep=30)
    wait_for(lambda: B.get_turn(sid, t3['id'])['pid'])
    t4 = _start(sid, 'w2', reply='never runs')
    wait_for(lambda: B.get_turn(sid, t4['id'])['status'] == 'queued')
    B.stop(sid, 'w2')
    t4 = B.get_turn(sid, t4['id'])
    assert t4['status'] == 'stopped' and t4['pid'] is None and B.get_turn(sid, t3['id'])['status'] == 'running'
    B.stop(sid, 'w1')
    wait_for(lambda: not list((B.hub() / 'locks').glob('*.json')), timeout=20)


def test_filesystem_root_lock_is_released_after_inline_turn(sess, monkeypatch):
    sid = sess['id']
    # Use the POSIX root identity with a small project, so this test can also run on Windows.
    root_key = B._nkey('/')
    monkeypatch.setattr(B, '_workspace_key', lambda cwd: root_key)
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-claude'})
    for reply in ('first turn', 'second turn'):
        turn = B.start_turn(sid, 'writer', text=directive(reply=reply))
        assert turn['status'] == 'done'
        assert not B._ws_file(root_key).exists()


def test_lock_spans_sessions(hub, proj):
    a = B.create_session('a', str(proj))['id']
    b = B.create_session('b', str(proj))['id']
    B.add_seat(a, {'id': 'w', 'harness': 'fake-claude'})
    B.add_seat(b, {'id': 'w', 'harness': 'fake-claude'})
    ta = _start(a, 'w', reply='a', hold='a')
    wait_for(lambda: B.get_turn(a, ta['id'])['pid'])
    tb = _start(b, 'w', reply='b')
    wait_for(lambda: B.get_turn(b, tb['id'])['status'] == 'queued')
    assert B.get_turn(b, tb['id'])['waiting_on']['session'] == a
    release('a')
    wait_for(lambda: B.get_turn(b, tb['id'])['status'] == 'done', timeout=40)


def test_nested_added_dirs_serialize_writers_and_keep_external_changes_anonymous(hub, tmp_path):
    left, right, shared = (tmp_path / p for p in ('left', 'right', 'shared'))
    for root in (left, right, shared / 'nested'):
        root.mkdir(parents=True)
    sid = B.create_session('shared plans', str(left), roots=[str(left), str(right), str(shared)])['id']
    B.add_seat(sid, {'id': 'first', 'harness': 'fake-claude', 'add_dirs': [str(shared)]})
    B.add_seat(sid, {'id': 'second', 'harness': 'fake-claude', 'cwd': str(right),
                     'add_dirs': [str(shared / 'nested')]})
    B.add_seat(sid, {'id': 'reader', 'harness': 'fake-codex', 'cwd': str(right), 'access': 'read',
                     'add_dirs': [str(shared)]})
    first, second, external = [P(shared / 'nested' / n) for n in ('first.txt', 'second.txt', 'external.txt')]
    t1 = _start(sid, 'first', hold='first-add', write={'path': first, 'content': 'one'})
    wait_for(lambda: os.path.isfile(first))
    t2 = _start(sid, 'second', write={'path': second, 'content': 'two'})
    wait_for(lambda: B.get_turn(sid, t2['id'])['status'] == 'queued')
    waiting = B.get_turn(sid, t2['id'])['waiting_on']
    assert waiting['turn'] == t1['id'] and waiting['cwd'] == P(shared / 'nested')
    B.Path(external).write_text('outside process')
    t3 = B.start_turn(sid, 'reader', text=directive(artifact={'name': 'report.md', 'content': 'report'}))
    assert t3['status'] == 'done' and B.get_turn(sid, t1['id'])['status'] == 'running'
    assert not os.path.isfile(second)
    release('first-add')
    wait_for(lambda: B.get_turn(sid, t2['id'])['status'] == 'done', timeout=40)
    steps = B.load_steps(B.sdir(sid))
    sources = {f['path']: s for s in steps for f in s['files']}
    assert sources[first]['turn'] == t1['id'] and sources[second]['turn'] == t2['id']
    assert sources[external]['provenance'] == 'unknown' and sources[external]['turn'] is None
    assert sources[external]['observed_turn'] == t1['id']
    report = P(B.tdir_of(sid, t3['id']) / 'out' / 'report.md')
    assert sources[report]['turn'] == t3['id']
    targets = {item['path']: item for item in B.targets(sid)['targets']}
    topology = {item['path']: item for item in B.topology(sid)['artifacts']}
    assert targets[external]['provenance'] == topology[external]['provenance'] == 'unknown'
    assert topology[external]['turn'] is None and topology[external]['seats'] == []


def test_added_directory_does_not_expand_session_file_access(sess, tmp_path):
    sid = sess['id']
    external = tmp_path / 'external'
    external.mkdir()
    path = P(external / 'written.txt')
    B.add_seat(sid, {'id': 'worker', 'harness': 'fake-claude', 'add_dirs': [str(external)]})
    turn = B.start_turn(sid, 'worker', text=directive(write={'path': path, 'content': 'work'}))
    assert B.turn_files(B.sdir(sid), turn['id'], turn['cwd']) == [{'path': path, 'change': 'A'}]
    assert path not in {item['path'] for item in B.targets(sid)['targets']}
    try:
        B.fs_locate(sid, 'live', path)
    except B.BoardError as exc:
        assert exc.status == 403
    else:
        raise AssertionError('the workspace grant widened session file access')


def test_worktree_seat(hub, tmp_path):
    repo = tmp_path / 'repo'
    (repo / 'pkg').mkdir(parents=True)
    (repo / 'pkg' / 'a.py').write_text('x = 1\n')
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'init')
    sid = B.create_session('w', str(repo))['id']
    B.add_seat(sid, {'id': 'iso', 'harness': 'fake-claude', 'cwd': str(repo / 'pkg'), 'worktree': True})
    B.add_seat(sid, {'id': 'main', 'harness': 'fake-claude', 'cwd': str(repo / 'pkg')})
    t = B.start_turn(sid, 'iso', text=directive(reply='ok', write={'path': 'iso.txt', 'content': 'mine'}))
    wt = B.get_seat(sid, 'iso')['worktree_dir']
    assert wt == P(B.sdir(sid) / 'worktrees' / 'iso') and t['cwd'] == P(os.path.join(wt, 'pkg'))
    assert (B.Path(wt) / 'pkg' / 'iso.txt').read_text() == 'mine' and not (repo / 'pkg' / 'iso.txt').exists()
    assert wt in B.load_session(sid)['roots'] and 'files_changed:1' in t['signals']
    assert subprocess.run(['git', 'branch', '--list', f'hb/{sid}/iso'], cwd=repo, capture_output=True,
                          text=True).stdout.strip()
    # its own lock: a writer in the main checkout runs in parallel
    t1 = _start(sid, 'iso', reply='slow', hold='iso')
    wait_for(lambda: B.get_turn(sid, t1['id'])['pid'])
    t2 = _start(sid, 'main', reply='fast')
    wait_for(lambda: B.get_turn(sid, t2['id'])['status'] == 'done', timeout=20)
    assert B.get_turn(sid, t1['id'])['status'] == 'running'
    release('iso')
    wait_for(lambda: B.get_turn(sid, t1['id'])['status'] == 'done', timeout=20)
    B.delete_session(sid, sid)
    assert not os.path.isdir(wt)
    listed = subprocess.run(['git', 'worktree', 'list'], cwd=repo, capture_output=True, text=True).stdout
    assert 'worktrees' not in listed
    # permanent destruction leaves nothing behind in the user's repository: the temporary branch goes too
    assert not subprocess.run(['git', 'branch', '--list', 'hb/*'], cwd=repo, capture_output=True,
                              text=True).stdout.strip()


def test_worktree_unavailable_outside_git(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'iso', 'harness': 'fake-claude', 'worktree': True})
    t = B.start_turn(sid, 'iso', text=directive(reply='ok'))
    assert t['status'] == 'done' and 'worktree_unavailable' in t['signals']


def test_changes_outside_the_turn_scope_are_external(sess, proj):
    sid = sess['id']
    (proj / 'sub').mkdir()
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude', 'cwd': str(proj / 'sub')})
    mine = P(proj / 'sub' / 'x.txt')
    t = B.start_turn(sid, 'sol', text=directive(reply='ok', hold='x', write={'path': mine, 'content': 'x'}),
                     detach=True)
    wait_for(lambda: os.path.isfile(mine))  # the harness wrote its file and now holds
    (proj / 'other.txt').write_text('by someone else')
    release('x')
    wait_for(lambda: B.get_turn(sid, t['id'])['status'] == 'done', timeout=30)
    steps = B.load_steps(B.sdir(sid))
    owner = {f['path']: (s['cause'], s['turn']) for s in steps[1:] for f in s['files']}
    assert owner[mine][1] == t['id'] and owner[P(proj / 'other.txt')] == ('external', None)


def test_cli_init_returns_after_stat_and_inlines_detached(hub, tmp_path):
    import json
    import sys
    root = tmp_path / 'r'
    root.mkdir()
    for i in range(50):
        (root / f'f{i}.txt').write_text(f'v{i}')
    r = subprocess.run([sys.executable, str(B.ROOT / 'board.py'), 'init', '--title', 'c', '--cwd', str(root)],
                       capture_output=True, timeout=60, env=dict(os.environ))
    s = json.loads(r.stdout.decode('utf-8'))['session']
    assert r.returncode == 0 and s['baseline']['state'] == 'ready' and s['baseline']['files'] == 50
    assert s['baseline']['inline'] in ('running', 'done')
    wait_for(lambda: B.load_session(s['id'])['baseline']['inline'] == 'done', timeout=60)
    assert B.load_session(s['id'])['baseline']['stored_bytes'] == sum(len(f'v{i}') for i in range(50))
    assert open(B.fs_locate(s['id'], 0, P(root / 'f7.txt')), 'rb').read() == b'v7'


def test_inline_skips_files_changed_since_the_stat(hub, tmp_path):
    root = tmp_path / 'r'
    root.mkdir()
    (root / 'a.txt').write_text('before')
    (root / 'b.txt').write_text('stable')
    sid = B.create_session('i', str(root), inline='none')['id']
    assert B.load_session(sid)['baseline']['inline'] == 'pending'
    (root / 'a.txt').write_text('after!!')  # changed between the stat phase and the inline phase
    B.inline_baseline(sid, 0)
    rec = {f['path']: f for f in B.load_steps(B.sdir(sid))[0]['files']}
    assert rec[P(root / 'a.txt')]['sha'] is None and rec[P(root / 'b.txt')]['sha']
    assert B.manual_step(sid)['files'][0]['change'] == 'M'
    assert B.resolve(sid, P(root / 'a.txt'), 'live')['prev'] is None  # honest: the old bytes were never seen


def test_recover_reclaims_orphaned_queued_turn(sess):
    import sys
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-claude'})
    dead = subprocess.Popen([sys.executable, '-c', 'pass'])
    dead.wait()
    td = B.sdir(sid) / 'turns' / 't-5'
    (td / 'out').mkdir(parents=True)
    me = {'session': sid, 'turn': 't-5', 'seat': 'w', 'pid': dead.pid, 'pid_ctime': 1, 'cwd': P(sess['cwd'])}
    B.write_json_atomic(td / 'turn.json', {'id': 't-5', 'seat': 'w', 'status': 'queued', 'started': B.now_iso(),
                                           'signals': [], 'runner_pid': dead.pid, 'runner_ctime': 1,
                                           'waiting_on': {'turn': 't-1'}})
    key = B.ws_key(sess['cwd'])
    (B.hub() / 'locks').mkdir(exist_ok=True)
    B.write_json_atomic(B._ws_file(key), {'cwd': me['cwd'], 'holder': None, 'waiters': [me]})
    with B.seat_txn(sid, 'w') as (_, s):
        s['running_turn'] = 't-5'
    assert B.recover(sid) == ['t-5']
    t = B.get_turn(sid, 't-5')
    assert t['status'] == 'failed' and 'orphaned' in t['signals'] and t['waiting_on'] is None
    assert not B._ws_file(key).exists() and B.get_seat(sid, 'w').get('running_turn') is None
    assert B.start_turn(sid, 'w', text=directive(reply='ok'))['status'] == 'done'
