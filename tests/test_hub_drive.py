"""Tests for user-selectable Hub storage drive/directory, kit/lead.md charter, and CLI turn delegation."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import board as B
from conftest import ROOT, directive, release, runners_gone, wait_for


def test_hub_location_config_and_migration(tmp_path, monkeypatch):
    cfg_file = tmp_path / 'hub_location.json'
    hub_a = tmp_path / 'drive_c_hub'
    hub_b = tmp_path / 'drive_e_hub'
    proj = tmp_path / 'proj'
    proj.mkdir()
    (proj / 'hello.txt').write_text('hi', encoding='utf-8')

    monkeypatch.delenv('HARNESS_HUB_DIR', raising=False)
    monkeypatch.setattr(B, 'hub_config_path', lambda: cfg_file)

    res1 = B.set_hub_dir(str(hub_a), migrate=False)
    assert res1['hub'] == B.norm_path(hub_a)
    assert res1['source'] == 'config'
    assert B.hub() == hub_a

    sid = B.create_session('migrated-sess', str(proj))['id']
    B.post_entry(sid, {'text': 'keep me across drives'})

    res2 = B.set_hub_dir(str(hub_b), migrate=True)
    assert res2['hub'] == B.norm_path(hub_b)
    assert sid in res2['migrated']
    assert B.hub() == hub_b
    assert any(s['id'] == sid for s in B.list_sessions())
    assert B.get_log(sid)[0]['text'] == 'keep me across drives'


def test_env_locks_hub_switch(hub, tmp_path):
    info = B.hub_info()
    assert info['locked_by_env'] is True
    try:
        B.set_hub_dir(str(tmp_path / 'other'))
        assert False, 'expected 409 when HARNESS_HUB_DIR env is set'
    except B.BoardError as ex:
        assert ex.status == 409


def test_lead_charter_mount_and_compact_rotation(sess):
    sid = sess['id']
    kl = B.kit_list()
    assert 'lead.md' in kl['files'] and 'harnesses.md' in kl['files']
    assert 'kit/lead.md' in kl['lead_mounts']

    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-claude', 'access': 'read', 'scope': 'all',
                     'mounts': kl['lead_mounts'], 'lease_policy': {'rotate_on_compact': True}})
    p = B.preview(sid, 'lead', text='build x')['prompt']
    assert '# 主控席位' in p and '# 全员 Harness 特征档案' in p
    # Static mounts appear before dynamic seats/discussion; Pins appear right above pending
    B.post_entry(sid, {'kind': 'pin', 'text': 'NO-HARDCODE'})
    B.post_entry(sid, {'from': 'you', 'to': ['*'], 'text': 'old chat'})
    p2 = B.preview(sid, 'lead', text='do task')['prompt']
    assert p2.index('# 主控席位') < p2.index('在场席位')
    assert p2.index('## 相关讨论') < p2.index('## Pins') < p2.index('## 待你回应')

    # Simulate native CLI compaction (ctx drops on resume) -> rotate_on_compact triggers fresh lease next turn
    B.start_turn(sid, 'lead', text=directive(reply='r1', usage={'input': 50000, 'cache_read': 0, 'cache_write': 0, 'output': 1000}))
    t2 = B.start_turn(sid, 'lead', text=directive(reply='r2', usage={'input': 8000, 'cache_read': 0, 'cache_write': 0, 'output': 500}))
    assert 'ctx_dropped' in t2['signals']
    mode, reason = B.plan_mode(B.get_seat(sid, 'lead'))
    assert (mode, reason) == ('fresh', 'policy:compacted')


def test_cli_run_inside_turn_auto_detaches_and_preserves_re_and_signals(sess, proj):
    sid = sess['id']
    B.patch_session(sid, {'lead': 'lead'})
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-claude', 'access': 'read', 'scope': 'all'})
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    target = B.norm_path(proj / 'out.txt')
    sol_cmd = ['run', '--seat', 'sol', '--re', '1',
               '--refs', json.dumps([{'path': target, 'locator': 'L5'}]),
               '--text', 'edit file ' + directive(reply='done editing', write={'path': target, 'content': 'v2'})]
    # Notice: NO --detach passed! Inside a seat's turn, CLI `run` auto-detaches so lead doesn't block or double-receive
    B.say(sid, {'to': ['lead'], 'text': 'user req ' + directive(reply='delegated', cli=[sol_cmd])})
    wait_for(lambda: len(B.list_turns(B.sdir(sid))) == 3 and
             all(t['status'] == 'done' for t in B.list_turns(B.sdir(sid))), timeout=60)
    turns = B.list_turns(B.sdir(sid))
    t_sol, t_relay = turns[1], turns[2]
    trig_entry = next(e for e in B.get_log(sid) if e['seq'] == t_sol['trigger'])
    assert trig_entry['re'] == 1
    assert trig_entry['refs'][0]['locator'] == 'L5'
    relay_prompt = (B.sdir(sid) / 'turns' / t_relay['id'] / 'prompt.md').read_text(encoding='utf-8')
    assert 'files_changed:1' in relay_prompt


@pytest.mark.parametrize('point', ['before_action', 'before_result'])
def test_inbox_recovers_claim_and_reconciles_accepted_action(sess, point):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    block = B.start_turn(sid, 'sol', text=directive(hold='drop', reply='first'), detach=True)
    wait_for(lambda: B.get_turn(sid, block['id']).get('pid'))
    d = B.sdir(sid)
    ib = d / 'inbox'
    request = ib / 'req.json'
    raw = json.dumps({'action': 'run', 'seat': 'sol', 'text': directive(reply='later')})

    def submit():
        request.write_text(raw, encoding='utf-8')
        then = time.time() - 1
        os.utime(request, (then, then))

    submit()
    crash = """
import os, sys
import board as B
sid, point = sys.argv[1:]
if point == 'before_action':
    def action(*args, **kwargs):
        os._exit(73)
    B.do_action = action
else:
    remember = B._InboxEffect.remember
    def before_result(self, key, value):
        if key == 'result':
            os._exit(73)
        return remember(self, key, value)
    B._InboxEffect.remember = before_result
B.ingest_inbox(sid)
"""
    result = subprocess.run([sys.executable, '-B', '-c', crash, sid, point], cwd=ROOT, capture_output=True, timeout=30)
    assert result.returncode == 73, result.stderr
    assert not request.exists() and B.inbox_has_work(d)
    assert len(B.get_seat(sid, 'sol')['queue']) == int(point == 'before_result')

    assert B.ingest_inbox(sid) == [request.name]
    assert B.ingest_inbox(sid) == []
    q, = B.get_seat(sid, 'sol')['queue']
    result_path = ib / 'done' / 'req.result.json'
    receipt = B.read_json(result_path)['result']
    assert receipt['queued'] and (receipt['delivery_id'], receipt['trigger']) == (q['delivery_id'], q['seq'])
    release('drop')
    wait_for(lambda: len(B.list_turns(d)) == 2 and runners_gone(sid))
    for _ in range(2):
        submit()
        assert B.ingest_inbox(sid) == [request.name]
        assert B.read_json(result_path)['result'] == receipt
    assert B.ingest_inbox(sid) == []
    assert not B.inbox_has_work(d)
    assert len(B.list_turns(d)) == 2
    assert B.list_turns(d)[1]['delivery_ids'] == [q['delivery_id']]
    assert sum(e['text'] == directive(reply='later') for e in B.get_log(sid)) == 1


def test_inbox_does_not_repeat_a_legacy_claim_with_unknown_outcome(sess):
    sid = sess['id']
    d = B.sdir(sid)
    done = d / 'inbox' / 'done'
    done.mkdir()
    (done / 'old.json').write_text(json.dumps({'action': 'entry', 'text': 'maybe already written'}), encoding='utf-8')
    assert B.inbox_has_work(d)
    assert B.ingest_inbox(sid) == ['old.json'] and B.ingest_inbox(sid) == []
    receipt = B.read_json(done / 'old.result.json')
    assert not receipt['ok'] and receipt['uncertain']
    assert B.get_log(sid) == []
