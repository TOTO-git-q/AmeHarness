"""Seat presets expand through the kernel, CLI and HTTP with a temporary hub."""

import json

import pytest

import board as B
from test_http import req, server  # noqa: F401 (fixture)


@pytest.fixture
def custom_preset(hub):
    preset = {
        'access': 'read',
        'receipt': 'prose',
        'capabilities': ['review'],
        'mcp_tools': ['read_entries'],
        'auto_policy': {'meta': True, 'no_relay': True, 'no_trigger_meta': True, 'hidden_when_ok': True},
        'prefer_harnesses': ['fake-codex'],
    }
    (hub / 'defaults.json').write_text(json.dumps({'seat_presets': {'review': preset}}), encoding='utf-8')
    return preset


@pytest.mark.parametrize(('name', 'access', 'receipt'), [
    ('lead', 'coord', None),
    ('worker', 'write', 'json'),
    ('analyst', 'read', 'prose'),
    ('curator', 'read', 'json'),
    ('critic', 'read', 'json'),
])
def test_builtin_presets_are_expanded_on_disk(sess, name, access, receipt):
    sid = sess['id']
    seat = B.add_seat(sid, {'id': 'new', 'harness': 'codex', 'preset': name})
    assert seat['preset'] == name
    assert seat['access'] == access and seat['receipt'] == receipt
    assert B.receipt_mode(sess, seat) == receipt
    template = B.load_defaults()['seat_presets'][name]
    assert {field: seat[field] for field in template} == template
    meta = name in ('curator', 'critic')
    fields = {'access', 'receipt', 'capabilities', 'mcp_tools', 'auto_policy'}
    assert set(template) == fields | ({'prefer_harnesses'} if meta else set())
    assert seat['capabilities'] == seat['mcp_tools'] == []
    assert seat['auto_policy'] == dict.fromkeys(('meta', 'no_relay', 'no_trigger_meta', 'hidden_when_ok'), meta)
    if meta:
        assert seat['prefer_harnesses'] == []
    assert B.read_json(B.sdir(sid) / 'seats.json')['seats'] == [seat]


def test_custom_preset_and_cli_overrides(sess, custom_preset):
    results = []
    args = B.build_parser().parse_args([
        'seat', 'cli', '--harness', 'fake-codex', '--preset', 'review', '--access', 'write',
        '--json', '{"auto_policy":{"no_relay":false},"capabilities":[]}',
    ])
    assert B._execute_cli(args, results.append, sid=sess['id']) == 0
    seat = results[0]['seat']
    assert seat['preset'] == 'review'
    assert seat['access'] == 'write'
    assert seat['capabilities'] == []
    assert seat['auto_policy'] == {**custom_preset['auto_policy'], 'no_relay': False}
    for field in ('receipt', 'mcp_tools', 'prefer_harnesses'):
        assert seat[field] == custom_preset[field]
    assert B.get_seat(sess['id'], 'cli') == seat

    args = B.build_parser().parse_args(['seat', 'cli', '--preset', 'analyst', '--access', 'write'])
    assert B._execute_cli(args, results.append, sid=sess['id']) == 0
    assert results[-1]['seat']['preset'] == 'analyst'
    assert results[-1]['seat']['access'] == 'write'


def test_custom_preset_and_http_overrides(sess, custom_preset, server):
    sid = sess['id']
    api = f'/api/sessions/{sid}/seats'
    status, result = req(server['port'], 'POST', api, {
        'id': 'web', 'harness': 'codex', 'preset': 'review', 'receipt': None, 'mcp_tools': [],
    })
    assert status == 200
    seat = result['seat']
    assert seat['preset'] == 'review'
    assert seat['receipt'] is None and B.receipt_mode(sess, seat) is None
    assert seat['mcp_tools'] == []
    for field in ('access', 'capabilities', 'auto_policy', 'prefer_harnesses'):
        assert seat[field] == custom_preset[field]
    assert B.read_json(B.sdir(sid) / 'seats.json')['seats'] == [seat]


def test_unknown_preset_at_each_entry_point(hub, sess, server, capsys):
    sid = sess['id']
    (hub / 'defaults.json').write_text(json.dumps({
        'words': {'seat': {'unknown_preset': 'Preset unavailable: {preset}'}},
    }), encoding='utf-8')
    error = "Preset unavailable: 'missing'"
    with pytest.raises(B.BoardError, match=error) as exc:
        B.add_seat(sid, {'id': 'new', 'harness': 'codex', 'preset': 'missing'})
    assert exc.value.status == 400
    assert B.main(['seat', 'new', '--session', sid, '--harness', 'codex', '--preset', 'missing']) == 2
    assert json.loads(capsys.readouterr().out)['error'] == error
    status, result = req(server['port'], 'POST', f'/api/sessions/{sid}/seats', {
        'id': 'new', 'harness': 'codex', 'preset': 'missing',
    })
    assert status == 400 and result['error'] == error
    assert B.load_seats(B.sdir(sid)) == []


def test_no_preset_uses_legacy_harness_receipt_policy(sess):
    sid = sess['id']
    lead = B.add_seat(sid, {'id': 'lead', 'harness': 'codex', 'access': 'coord'})
    session = B.patch_session(sid, {'lead': lead['id']})
    assert 'preset' not in lead and B.receipt_mode(session, lead) is None
    worker = B.add_seat(sid, {'id': 'new', 'harness': 'codex', 'access': 'read'})
    assert 'preset' not in worker and worker['access'] == 'read'
    assert 'receipt' not in worker and B.receipt_mode(session, worker) == 'json'
    assert B.read_json(B.sdir(sid) / 'seats.json')['seats'] == [lead, worker]


def test_existing_seats_keep_stored_fields_without_migration(sess):
    sid = sess['id']
    B.patch_session(sid, {'lead': 'chief'})
    path = B.sdir(sid) / 'seats.json'
    legacy = [
        {'id': 'chief', 'harness': 'codex', 'access': 'coord'},
        {'id': 'old', 'harness': 'codex', 'access': 'read', 'receipt': 'prose', 'metrics': {'turns': 5}},
        {'id': 'old-json', 'harness': 'codex', 'access': 'write'},
        {'id': 'old-null', 'harness': 'codex', 'receipt': None},
        {'id': 'other', 'harness': 'fake-claude', 'access': 'write'},
    ]
    B.write_json_atomic(path, {'seats': legacy})
    assert B.load_seats(B.sdir(sid)) == legacy
    session = B.load_session(sid)
    assert [B.receipt_mode(session, seat) for seat in B.load_seats(B.sdir(sid))] == [
        None, 'prose', 'json', 'json', None,
    ]
    assert B.read_json(path)['seats'] == legacy


def test_tool_json_only_patch_overrides_a_preset_receipt(sess):
    sid = sess['id']
    seat = B.add_seat(sid, {'id': 'reviewer', 'harness': 'codex', 'preset': 'analyst'})
    assert seat['receipt'] == 'prose'
    seat = B.patch_seat(sid, seat['id'], {'tool_json_only': True})
    assert B.receipt_mode(sess, seat) == 'json'
