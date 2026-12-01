import pytest

import board as B
from conftest import directive, release, runners_gone, wait_for


def test_web_access_presets_and_legacy_seats(sess):
    sid = sess['id']
    web = B.add_seat(sid, {'id': 'web', 'harness': 'gemini-web'})
    ad = B.get_adapter('gemini-web')
    assert web['access'] == 'read'
    assert not B.needs_ws_lock(ad, {**web, 'access': 'write'})
    for op in (lambda: B.add_seat(sid, {'id': 'bad', 'harness': 'gemini-web', 'access': 'write'}),
               lambda: B.patch_seat(sid, 'web', {'access': 'write'}),
               lambda: B.patch_seat(sid, 'web', {'preset': 'worker'})):
        with pytest.raises(B.BoardError, match='unsupported access'):
            op()
    assert B.get_seat(sid, 'web') == web
    cloud = B.patch_seat(sid, 'web', {'preset': 'web-linux'})
    assert 'cloud-linux' in B.dispatch_info(ad, cloud)['capabilities']
    assert B.seat_args(ad, cloud) == ['--bundle'] and B.receipt_mode(sess, cloud) == 'json'
    review = B.patch_seat(sid, 'web', {'preset': 'web-review'})
    assert 'cloud-linux' not in B.dispatch_info(ad, review)['capabilities']
    assert B.seat_args(ad, review) == [] and B.receipt_mode(sess, review) == 'prose'


def test_readonly_adapter_and_writer_run_together(sess, hub):
    sid = sess['id']
    adapters = B.read_json(hub / 'adapters.json')
    adapters['read-only'] = {**adapters['fake-text'], 'access': {'read': {'lock': 'shared'}}, 'default_access': 'read'}
    B.write_json_atomic(hub / 'adapters.json', adapters)
    B.add_seat(sid, {'id': 'reader', 'harness': 'read-only'})
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-codex'})
    reading = B.start_turn(sid, 'reader', text=directive(hold='reading', reply='ok'), detach=True)
    try:
        wait_for(lambda: B.get_turn(sid, reading['id']).get('pid'))
        writing = B.start_turn(sid, 'writer', text=directive(reply='ok'), detach=True)
        wait_for(lambda: B.get_turn(sid, writing['id'])['status'] == 'done')
        assert B.get_turn(sid, reading['id'])['status'] == 'running'
    finally:
        release('reading')
        wait_for(lambda: runners_gone(sid))


def test_lead_handoff_survives_preview_and_is_acknowledged_on_success(sess):
    sid = sess['id']
    for seat in ['outgoing', 'incoming']:
        B.add_seat(sid, {'id': seat, 'harness': 'fake-text', 'access': 'read'})
    B.patch_session(sid, {'lead': 'outgoing'})
    B.post_entry(sid, {'to': ['outgoing'], 'text': 'Compare the two parsers'})
    B.patch_session(sid, {'lead': 'incoming'})
    assert 'Compare the two parsers' in B.preview(sid, 'incoming')['prompt']
    assert 'source_cwd' in B.preview(sid, 'incoming')['prompt']
    turn = B.start_turn(sid, 'incoming', text=directive(reply='received'))
    assert turn['status'] == 'done'
    assert 'source_cwd' not in B.preview(sid, 'incoming')['prompt']


def test_cross_harness_fork_does_not_use_foreign_handle(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'source', 'harness': 'fake-codex'})
    with B.seat_txn(sid, 'source') as (_, seat):
        seat['lease'] = {'handle': 'foreign', 'turns': 1, 'cursor': 0}
    child = B.fork_seat(sid, 'source', {'id': 'branch', 'harness': 'fake-claude'})
    assert child['forked_from']['handle'] is None
    assert B.preview(sid, 'branch')['reason'] == 'fork_fresh'
    assert 'source_cwd' in B.preview(sid, 'branch')['prompt']


def test_dispatch_distinguishes_a_blocked_receipt_from_a_working_transport():
    seat = {'id': 'a', 'harness': 'cli', 'created': '2026-01-01'}
    turn = {'id': 't-2', 'seat': 'a', 'harness': 'cli', 'started': '2026-01-02', 'exit_code': 0,
            'status': 'done', 'mode': 'resume', 'reply_seq': 2}
    rows = [{'seq': 2, 'from': 'a', 'data': {'turn': 't-2', 'receipt': {'status': 'blocked'}}}]
    history = B.dispatch_history([turn], rows, [seat])
    info = B.dispatch_info({'resume': ['resume']}, seat, history)
    assert info['last'] == {'turn': 't-2', 'receipt': 'blocked', 'status': 'done'}
    assert info['observed'] == {'resume': 't-2'} and not info['fork_ready']


def test_switch_uses_incoming_adapter_model_defaults(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'changing', 'harness': 'fake-claude', 'model': 'old-model', 'effort': 'low'})
    switched = B.fork_seat(sid, 'changing', {'id': 'fork-new', 'harness': 'fake-codex', 'model': 'new-model'})
    assert switched['model'] == 'new-model' and switched['effort'] is None
    switched = B.patch_seat(sid, 'changing', {'harness': 'fake-codex'})
    assert switched['model'] is None and switched['effort'] is None
