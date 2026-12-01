import os
import subprocess

import pytest

import board as B
from conftest import directive


def P(p):
    return B.norm_path(p)


def test_baseline_steps_fs_prev_restore_non_git(sess, proj):
    sid = sess['id']
    d = B.sdir(sid)
    a, b = P(proj / 'a.txt'), P(proj / 'sub' / 'b.txt')
    steps = B.load_steps(d)
    assert steps[0]['n'] == 0 and [f['path'] for f in steps[0]['files']] == [a]
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    t = B.start_turn(sid, 'sol', text=directive(reply='wrote', write={'path': a, 'content': 'alpha v2'}))
    assert 'files_changed:1' in t['signals'] and t['steps']
    s = B.load_steps(d)[t['steps'][0]]
    assert s['turn'] == t['id'] and s['seat'] == 'sol' and s['cause'] in ('tool', 'turn_end')
    assert s['files'] == [{'path': a, 'change': 'M', 'sha': s['files'][0]['sha'], 'size': 8}]
    n_v2 = s['n']
    (proj / 'sub').mkdir()
    (proj / 'sub' / 'b.txt').write_text('beta', encoding='utf-8')
    (proj / 'a.txt').write_text('alpha v3', encoding='utf-8')
    s3 = B.manual_step(sid, 'mine')
    assert s3['cause'] == 'manual' and {f['path']: f['change'] for f in s3['files']} == {a: 'M', b: 'A'}

    assert open(B.fs_locate(sid, 0, a), 'rb').read() == b'alpha v1'
    assert open(B.fs_locate(sid, n_v2, a), 'rb').read() == b'alpha v2'
    assert open(B.fs_locate(sid, 'live', a), 'rb').read() == b'alpha v3'
    with pytest.raises(B.BoardError) as ex:  # b did not exist at step 0: never today's bytes for a past step
        B.fs_locate(sid, 0, b)
    assert ex.value.status == 404 and str(ex.value) == 'not stored'
    assert B.resolve(sid, b, 0)['stored'] is False and B.resolve(sid, b, s3['n'])['stored'] is True
    r = B.resolve(sid, a, s3['n'])
    assert r['version_step'] == s3['n'] and r['prev'] == {'url': B.fs_url(sid, n_v2, a), 'step': n_v2}
    r = B.resolve(sid, a, 'live')
    assert r['version_step'] == s3['n'] and r['prev']['step'] == n_v2
    (proj / 'a.txt').write_text('alpha v4 unsnapshotted', encoding='utf-8')
    r = B.resolve(sid, a, 'live')
    assert r['version_step'] is None and r['prev']['step'] == s3['n']
    assert B.resolve(sid, a, 0)['prev'] is None

    tg = B.targets(sid)['targets']
    assert [x['path'] for x in tg[:2]] == sorted([a, b]) and tg[0]['steps'][-1] == s3['n']

    res = B.restore(sid, n_v2)
    assert (proj / 'a.txt').read_text(encoding='utf-8') == 'alpha v2'
    assert not (proj / 'sub' / 'b.txt').exists() and b in res['deleted']
    assert res['step']['cause'] == 'restore'
    os.remove(proj / 'a.txt')
    sd = B.manual_step(sid, 'deleted')
    assert sd['files'] == [{'path': a, 'change': 'D', 'sha': None, 'size': 0}]
    with pytest.raises(B.BoardError) as ex:
        B.fs_locate(sid, sd['n'], a)
    assert ex.value.status == 404
    B.restore(sid, 0, paths=[a])
    assert (proj / 'a.txt').read_text(encoding='utf-8') == 'alpha v1'


def test_blobs_dedup_and_budget(hub, tmp_path):
    root = tmp_path / 'r'
    root.mkdir()
    for n in ('x1.txt', 'x2.txt', 'x3.txt'):
        (root / n).write_text('same', encoding='utf-8')
    (root / 'big.bin').write_bytes(b'z' * 5000)
    (root / 'node_modules').mkdir()
    (root / 'node_modules' / 'ignored.js').write_text('nope')
    sid = B.create_session('t', str(root))['id']
    d = B.sdir(sid)
    blobs = [p for p in (d / 'blobs').rglob('*') if p.is_file()]
    assert len(blobs) == 2  # three identical files share one blob, plus big.bin
    assert not any('node_modules' in f['path'] for f in B.load_steps(d)[0]['files'])
    (root / 'x1.txt').write_text('other', encoding='utf-8')
    (root / 'x1.txt').write_text('same', encoding='utf-8')  # mtime changed, content not
    assert B.probe(sid) is None

    B.patch_session(sid, {'probe': {'inline_bytes': 100}})  # merged into the session's probe settings
    root2 = tmp_path / 'r2'
    root2.mkdir()
    (root2 / 'large.bin').write_bytes(b'q' * 1000)
    (root2 / 'small.txt').write_text('s')
    B.patch_session(sid, {'roots': [str(root), str(root2)]})
    files = {f['path']: f for f in B.load_steps(d)[-1]['files']}
    large = files[P(root2 / 'large.bin')]
    assert large.get('stored') is False and files[P(root2 / 'small.txt')].get('stored') is None
    # the baseline never reads files above inline_bytes: /fs serves the live file, proven unchanged since that step
    assert B.fs_locate(sid, B.load_steps(d)[-1]['n'], P(root2 / 'large.bin')) == P(root2 / 'large.bin')


def test_path_bounds(sess, proj, tmp_path):
    sid = sess['id']
    outside = tmp_path / 'outside.txt'
    outside.write_text('secret')
    for p in (str(outside), str(proj / '..' / 'outside.txt'), 'C:/Windows/win.ini'):
        with pytest.raises(B.BoardError) as ex:
            B.fs_locate(sid, 'live', p)
        assert ex.value.status == 403


def git(cwd, *args):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=cwd, check=True,
                   capture_output=True)


def test_git_dir_diff_patch(hub, tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'a.py').write_text('x = 1\n', encoding='utf-8')
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'init')
    index_before = (repo / '.git' / 'index').read_bytes()
    sid = B.create_session('g', str(repo))['id']
    assert not any('/.git/' in f['path'] for f in B.load_steps(B.sdir(sid))[0]['files'])
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-codex'})
    t = B.start_turn(sid, 'sol', text=directive(reply='ok', write={'path': P(repo / 'a.py'), 'content': 'x = 2\n'}))
    patch = (B.sdir(sid) / 'turns' / t['id'] / 'diff.patch').read_text(encoding='utf-8')
    assert '-x = 1' in patch and '+x = 2' in patch
    assert (repo / '.git' / 'index').read_bytes() == index_before  # real index untouched
    assert 'files_changed:1' in t['signals']
    n = t['steps'][-1]
    assert open(B.fs_locate(sid, n, P(repo / 'a.py')), 'rb').read() == b'x = 2\n'
    assert B.resolve(sid, P(repo / 'a.py'), n)['prev']['step'] == 0


def test_same_size_and_mtime_write_keeps_exact_versions_and_patch(hub, tmp_path):
    import sys

    repo = tmp_path / 'repo'
    repo.mkdir()
    path = repo / 'metadata.txt'
    path.write_bytes(b'old')
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'init')
    sid = B.create_session('content evidence', str(repo))['id']
    code = """
import json, os, sys
from pathlib import Path
sys.stdin.read()
path = Path(sys.argv[1])
before = path.stat()
path.write_bytes(b'new')
os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
print(json.dumps({'type': 'item.completed', 'item': {'type': 'file_change', 'status': 'completed',
      'changes': [{'path': path.name, 'kind': 'update'}]}}))
bad = path.with_name('failed.txt')
bad.write_bytes(b'unverified')
print(json.dumps({'type': 'item.completed', 'item': {'type': 'file_change', 'status': 'failed',
      'changes': [{'path': bad.name, 'kind': 'add'}]}}))
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}}))
"""
    adapters = B.read_json(hub / 'adapters.json')
    adapters['mtime-tool'] = {'exe': [[sys.executable, '-c', code]], 'new': [str(path)],
                             'parser': 'codex-jsonl'}
    B.write_json_atomic(hub / 'adapters.json', adapters)
    B.add_seat(sid, {'id': 'worker', 'harness': 'mtime-tool'})
    before = path.stat()
    turn = B.start_turn(sid, 'worker', text='keep metadata')
    after = path.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert B.turn_files(B.sdir(sid), turn['id'], turn['cwd']) == [{'path': path.name, 'change': 'M'}]
    assert B.Path(B.fs_locate(sid, 0, path)).read_bytes() == b'old'
    assert B.Path(B.fs_locate(sid, turn['steps'][-1], path)).read_bytes() == b'new'
    patch = (B.tdir_of(sid, turn['id']) / 'diff.patch').read_text(encoding='utf-8')
    assert '-old' in patch and '+new' in patch and 'failed.txt' not in patch
    source = next(s for s in B.load_steps(B.sdir(sid)) if s.get('observed_turn') == turn['id'])
    assert source['provenance'] == 'unknown' and source['files'][0]['path'] == P(path.with_name('failed.txt'))
    path.write_bytes(b'hmm')
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert B.resolve(sid, path)['version_step'] is None


def test_turn_artifacts_are_targets(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-text'})
    t = B.start_turn(sid, 'sol', text=directive(reply='made a chart', artifact={'name': 'chart.svg',
                                                                                 'content': '<svg/>'}))
    art = B.norm_path(B.sdir(sid) / 'turns' / t['id'] / 'out' / 'chart.svg')
    assert 'files_changed:1' in t['signals']
    assert any(x.get('path') == art for x in B.targets(sid)['targets'])
    n = t['steps'][-1]
    assert open(B.fs_locate(sid, n, art), 'rb').read() == b'<svg/>'
