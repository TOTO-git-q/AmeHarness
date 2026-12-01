"""§8.4 session lifecycle, §8.5 lineage and fork, §8.6 images."""
import json
import os

import pytest

import board as B
from conftest import directive, sleeper, wait_for


def call(tid):
    return json.loads((B.hub() / 'fake_store' / 'calls' / tid / 'fake_call.json').read_text(encoding='utf-8'))


def prompt_of(sid, tid):
    return (B.sdir(sid) / 'turns' / tid / 'prompt.md').read_text(encoding='utf-8')


def _status(sid, tid):
    return B.get_turn(sid, tid)['status']


def test_archive_refuses_writes_unarchive_restores(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    B.post_entry(sid, {'kind': 'ask', 'from': 'sol', 'to': ['you'], 'text': 'Q?'})
    t = B.start_turn(sid, 'sol', text=directive(reply='x', sleep=30), detach=True)
    wait_for(lambda: B.get_turn(sid, t['id'])['pid'])
    with pytest.raises(B.BoardError) as ex:
        B.archive_session(sid)
    assert ex.value.status == 409 and ex.value.extra == {'running': [t['id']]}
    s = B.archive_session(sid, stop_=True)
    assert s['status'] == 'archived' and s['archived_at'] and _status(sid, t['id']) == 'stopped'
    for fn in (lambda: B.post_entry(sid, {'text': 'no'}), lambda: B.say(sid, {'to': ['sol'], 'text': 'no'}),
               lambda: B.start_turn(sid, 'sol', text='no'), lambda: B.add_seat(sid, {'id': 'x', 'harness': 'h'}),
               lambda: B.patch_session(sid, {'title': 'no'}), lambda: B.manual_step(sid),
               lambda: B.upload(sid, 'a.png', b'x')):
        with pytest.raises(B.BoardError) as ex:
            fn()
        assert ex.value.status == 409 and str(ex.value) == 'archived'
    assert B.get_state(sid)['session']['status'] == 'archived'  # reads still work
    row = next(x for x in B.list_sessions() if x['id'] == sid)
    assert row['status'] == 'archived' and row['seats'] == 1 and row['open_asks'] == 1 and row['running'] == 0
    assert row['steps'] >= 1 and row['last_ts']
    assert B.unarchive_session(sid)['status'] == 'active'
    assert B.post_entry(sid, {'text': 'back'})['text'] == 'back'


def test_explicit_recovery_honors_stop_marker_and_preserves_queue(sess, monkeypatch):
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-agy', 'access': 'read'})
    monkeypatch.setattr(B, 'spawn_runner', lambda *_: None)
    turn = B.start_turn(sid, 'w', text='first', detach=True)
    queued = B.start_turn(sid, 'w', text='leave this queued', detach=True)
    tid = turn['id']
    (B.tdir_of(sid, tid) / 'stop').touch()
    assert B.get_state(sid)['inflight_turns'] == [tid]
    assert B.get_turn(sid, tid)['status'] == 'running'
    assert B.recover(sid) == [tid]
    assert B.recover(sid) == []
    assert B.get_turn(sid, tid)['status'] == 'stopped'
    assert [item['seq'] for item in B.get_seat(sid, 'w')['queue']] == [queued['trigger']]
    assert len(B.list_turns(B.sdir(sid))) == 1
    assert sum(ev['ev'] == 'end' for ev in B.turn_live(sid, tid)) == 1


def test_state_preserves_explicit_legacy_reclaim_without_reclaiming_by_default(sess, monkeypatch):
    sid = sess['id']
    calls = []
    monkeypatch.setattr(B, 'recover', lambda sid, throttle=0: calls.append((sid, throttle)))
    assert B.get_state(sid) == B.get_state(sid, reclaim=False)
    assert calls == []
    B.get_state(sid, reclaim=True)
    assert calls == [(sid, 3)]


def test_empty_process_success_does_not_advance_delivery_or_lease(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-claude', 'access': 'read'})
    first = B.start_turn(sid, 'w', text=directive(reply='received'))
    prior = B.get_seat(sid, 'w')['lease']['cursor']
    empty = B.start_turn(sid, 'w', text='unanswered ' + directive(reply=''))
    assert first['status'] == empty['status'] == 'done'
    assert B.turn_delivery_status(empty) == 'no_reply'
    assert B.get_seat(sid, 'w')['lease']['cursor'] == prior
    assert next(e for e in B.get_log(sid) if e['seq'] == empty['reply_seq'])['data']['delivery_status'] == 'no_reply'
    last = B.start_turn(sid, 'w', text=directive(reply='replied'))
    assert 'unanswered' in prompt_of(sid, last['id'])


def test_delete_kills_exact_pids_and_leaves_tombstone(sess, hub):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    B.start_turn(sid, 'sol', text=directive(reply='r'))
    handle = B.get_seat(sid, 'sol')['lease']['handle']
    bystander = sleeper()
    try:
        t = B.start_turn(sid, 'sol', text=directive(reply='never', sleep=60, spawn_child=True), detach=True)
        cp = hub / 'fake_store' / 'calls' / t['id'] / 'child.pid'
        wait_for(lambda: cp.exists())
        tj = B.get_turn(sid, t['id'])
        child = int(cp.read_text())
        with pytest.raises(B.BoardError) as ex:
            B.delete_session(sid, 'wrong')
        assert ex.value.status == 400 and B.sdir(sid).is_dir()
        r = B.delete_session(sid, sid)
        assert r['deleted'] == sid and tj['runner_pid'] in r['killed']
        assert not (hub / 'sessions' / sid).exists()
        wait_for(lambda: not B.pid_alive(tj['pid']) and not B.pid_alive(child) and not B.pid_alive(tj['runner_pid']),
                 timeout=15)
        assert B.pid_alive(bystander.pid)
        tomb = [json.loads(x) for x in (hub / 'trash.jsonl').read_text(encoding='utf-8').splitlines()]
        assert tomb[-1]['id'] == sid and tomb[-1]['seats'][0]['id'] == 'sol'
        assert handle in tomb[-1]['seats'][0]['handles']
        assert not [x for x in B.list_sessions() if x['id'] == sid]
        assert not list((hub / 'locks').glob('*.json'))  # its workspace lock went with it
        with pytest.raises(B.BoardError):
            B.sdir(sid)
    finally:
        bystander.kill()


def test_lineage_fields(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-claude'})
    lead = B.get_seat(sid, 'lead')
    assert lead['created_by'] == 'you' and lead['parent_seat'] is None and lead['forked_from'] is None
    assert lead['spawned_by_seq'] is None and lead['created']
    t = B.start_turn(sid, 'lead', text='hire ' + directive(reply='ok', cli=[
        ['seat', 'kid', '--harness', 'fake-claude'],
        ['seat', 'adopted', '--harness', 'fake-claude', '--json', '{"parent_seat": null}']]))
    kid, adopted = B.get_seat(sid, 'kid'), B.get_seat(sid, 'adopted')
    assert (kid['created_by'], kid['parent_seat'], kid['spawned_by_seq']) == ('lead', 'lead', t['trigger'])
    assert adopted['created_by'] == 'lead' and adopted['parent_seat'] is None  # explicit at creation wins
    B.patch_seat(sid, 'kid', {'parent_seat': 'x', 'created_by': 'x', 'label': 'Kid'})
    kid = B.get_seat(sid, 'kid')
    assert kid['parent_seat'] == 'lead' and kid['created_by'] == 'lead' and kid['label'] == 'Kid'


def test_fork_continues_native_conversation(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude', 'model': 'm1', 'extra_args': ['--x']})
    B.start_turn(sid, 'sol', text='OLD-CONTEXT ' + directive(reply='r1'))
    src = B.get_seat(sid, 'sol')
    f = B.fork_seat(sid, 'sol', {'id': 'sol2', 'model': 'm2'})
    assert f['forked_from'] == {'seat': 'sol', 'handle': src['lease']['handle'], 'seq': src['lease']['cursor']}
    assert f['harness'] == 'fake-claude' and f['model'] == 'm2' and f['extra_args'] == ['--x'] and f['lease'] is None
    assert f['label'] == 'sol2'
    assert B.preview(sid, 'sol2')['mode'] == 'fork'
    t = B.start_turn(sid, 'sol2', text='TRY-OTHER-WAY ' + directive(reply='forked'))
    assert t['status'] == 'done' and t['mode'] == 'fork' and 'fork_fresh' not in t['signals']
    argv = call(t['id'])['argv']
    assert argv[argv.index('--resume') + 1] == src['lease']['handle'] and '--fork-session' in argv
    new = argv[argv.index('--session-id') + 1]
    p = prompt_of(sid, t['id'])
    assert 'TRY-OTHER-WAY' in p and 'OLD-CONTEXT' not in p
    s2 = B.get_seat(sid, 'sol2')
    assert s2['lease']['handle'] == new and s2['lease']['turns'] == 1
    assert B.start_turn(sid, 'sol2', text=directive(reply='again'))['mode'] == 'resume'
    assert B.get_seat(sid, 'sol')['lease']['handle'] == src['lease']['handle']  # the source is untouched
    edge = next(e for e in B.topology(sid)['edges'] if e['kind'] == 'fork')
    assert (edge['from'], edge['to'], edge['seq']) == ('sol', 'sol2', src['lease']['cursor'])


def test_fork_falls_back_to_fresh(sess, hub):
    sid = sess['id']
    B.add_seat(sid, {'id': 'a', 'harness': 'fake-claude-nofork'})
    B.start_turn(sid, 'a', text='CTX-A ' + directive(reply='r'))
    B.fork_seat(sid, 'a', {'id': 'a2'})
    t = B.start_turn(sid, 'a2', text=directive(reply='f'))
    assert t['mode'] == 'fresh' and 'fork_fresh' in t['signals'] and 'CTX-A' in prompt_of(sid, t['id'])
    # template present but the source handle is gone: the fork attempt fails, then a fresh lease
    B.add_seat(sid, {'id': 'b', 'harness': 'fake-claude'})
    B.start_turn(sid, 'b', text=directive(reply='r'))
    B.fork_seat(sid, 'b', {'id': 'b2'})
    os.remove(hub / 'fake_store' / B.get_seat(sid, 'b')['lease']['handle'])
    t = B.start_turn(sid, 'b2', text=directive(reply='f'))
    assert t['status'] == 'done' and t['mode'] == 'fresh' and 'fork_fresh' in t['signals']
    # a never-run source has no handle: fresh as well
    B.add_seat(sid, {'id': 'c', 'harness': 'fake-claude'})
    assert B.fork_seat(sid, 'c', {'id': 'c2'})['forked_from']['handle'] is None
    assert B.preview(sid, 'c2')['reason'] == 'fork_fresh'


def test_images_expand_and_upload(sess, proj):
    sid = sess['id']
    tpl = ['x', ['-i', '{image}'], ['--add-dir', '{image_dir}'], ['--img={image}']]
    assert B.expand_args(tpl, {'image': ['C:/a/1.png', 'C:/a/2.png'], 'image_dir': ['C:/a']}) == [
        'x', '-i', 'C:/a/1.png', '-i', 'C:/a/2.png', '--add-dir', 'C:/a', '--img=C:/a/1.png', '--img=C:/a/2.png']
    assert B.expand_args(tpl, {'image': [], 'image_dir': []}) == ['x']
    up = B.upload(sid, '截图 1.png', b'\x89PNG fake')
    assert up['path'].startswith(B.norm_path(B.sdir(sid) / 'uploads')) and up['size'] == 9
    assert up['url'] == B.fs_url(sid, 'live', up['path']) and open(B.fs_locate(sid, 'live', up['path']), 'rb').read()
    assert B.upload(sid, '截图 1.png', b'\x89PNG fake')['path'] == up['path']
    shot = proj / 'shots' / 'b.jpg'
    shot.parent.mkdir()
    shot.write_bytes(b'jpg')
    B.add_seat(sid, {'id': 'cx', 'harness': 'fake-codex'})
    r = B.say(sid, {'to': ['cx'], 'text': 'look ' + directive(reply='seen'), 'detach': False,
                    'refs': [{'path': B.norm_path(proj / 'a.txt'), 'locator': 'L1', 'image': up['path']},
                             {'path': B.norm_path(shot)}, {'path': B.norm_path(proj / 'a.txt')}]})
    t = r['turns'][0]
    imgs = [up['path'], B.norm_path(shot)]
    assert t['images'] == imgs
    argv = call(t['id'])['argv']
    assert [argv[i + 1] for i, x in enumerate(argv) if x == '-i'] == imgs
    assert [argv[i + 1] for i, x in enumerate(argv) if x == '--image-dir'] == [B.norm_path(B.sdir(sid) / 'uploads'),
                                                                               B.norm_path(shot.parent)]
    p = prompt_of(sid, t['id'])
    assert f'({up["path"]})' in p and f'({B.norm_path(shot)})' in p
    t2 = B.start_turn(sid, 'cx', text=directive(reply='no images'))
    assert t2['images'] == [] and '-i' not in call(t2['id'])['argv']
