"""Tool receipts (ARCHITECTURE 8.20): an executing seat reports with a checked JSON receipt only.

The person (2026-11-30): 工具模型就该像编译器/构建机一样，干完活只吐一份冷冰冰的机器回执（JSON），不准往主对话里灌
散文、私货建议和自我辩护. Its raw words stay in the turn folder; the board gets the receipt, the file list comes from
the kernel's own snapshots, claimed artefacts are checked on disk, other seats read it inside an untrusted wrapper."""
import json

import pytest

import board as B
from conftest import directive, release, wait_for, runners_gone

RECEIPT = {'status': 'done', 'completed': ['改了 a.txt 的第一行（a.txt）'], 'artifacts': ['a.txt'],
           'metrics': [{'name': 'tests', 'value': 12}], 'commands': [{'cmd': 'pytest -q', 'exit_code': 0}], 'blocker': ''}
EMPTY_RUNTIME = dict.fromkeys(('exit_code', 'duration_sec', 'input_tokens', 'output_tokens', 'trigger_reason'))


def _setup(hub, sess):
    """Receipts for the fake codex harness; its CLI gets the schema the way the real codex adapter passes it."""
    (hub / 'defaults.json').write_text(json.dumps({'receipt': {'harnesses': ['fake-codex']}}), encoding='utf-8')
    ads = json.loads((hub / 'adapters.json').read_text(encoding='utf-8'))
    for k in ('new', 'resume'):
        ads['fake-codex'][k] = ads['fake-codex'][k][:-1] + [['--output-schema', '{receipt_schema}'], '-']
    (hub / 'adapters.json').write_text(json.dumps(ads), encoding='utf-8')
    sid = sess['id']
    B.add_seat(sid, {'id': 'lead', 'harness': 'fake-claude', 'scope': 'all'})
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-codex'})
    B.add_seat(sid, {'id': 'other', 'harness': 'fake-claude', 'scope': 'all'})
    B.patch_session(sid, {'lead': 'lead', 'auto': {'relay': False, 'max_hops': 0}})
    return sid


def _reply(sid, t):
    return next(e for e in B.get_log(sid, 0) if e['seq'] == t['reply_seq'])


def test_a_receipt_is_checked_cut_and_reconciled_and_others_read_it_as_untrusted(hub, sess, proj):
    sid = _setup(hub, sess)
    rec = {**RECEIPT, 'completed': ['长' * 200, '跑了 pytest（tests/）'], 'artifacts': ['a.txt', 'nope.txt'],
           'blocker': 'done 时不该有这句'}
    t = B.start_turn(sid, 'w', text=directive(reply=json.dumps(rec, ensure_ascii=False),
                                              write={'path': str(proj / 'made.txt'), 'content': 'new'}))
    assert t['status'] == 'done' and t['receipt'] == 'json'
    argv = t['argv']
    assert '--output-schema' in argv and argv[argv.index('--output-schema') + 1].endswith('receipt.schema.json')
    td = B.sdir(sid) / 'turns' / t['id']
    assert '只交 JSON 回执' in (td / 'prompt.md').read_text(encoding='utf-8')
    e = _reply(sid, t)
    r = e['data']['receipt']
    assert e['text'].startswith('```json') and json.loads(e['text'][8:-4]) == r
    assert len(r['completed'][0]) == 160 and r['completed'][0].endswith('…') and r['truncated'] == ['completed']
    assert r['artifacts'] == ['a.txt'] and r['missing'] == ['nope.txt']
    assert r['blocker'] == ''
    assert {'path': 'made.txt', 'change': 'A'} in r['files_changed']  # the kernel's snapshot, not the seat's word
    assert json.loads((td / 'raw_reply.txt').read_text(encoding='utf-8'))['blocker'] == 'done 时不该有这句'
    lead_sees = B.preview(sid, 'lead')['prompt']
    assert '<worker_receipt source="fake-codex" seat="w" mode="json" trust="untrusted">' in lead_sees
    assert '"missing":["nope.txt"]' in lead_sees


def test_receipt_does_not_claim_an_external_write_in_its_workspace(hub, sess, proj):
    sid = _setup(hub, sess)
    claimed = 'outside.txt'
    receipt = {**RECEIPT, 'artifacts': [claimed]}
    turn = B.start_turn(sid, 'w', text=directive(reply=json.dumps(receipt), hold='external-receipt'), detach=True)
    wait_for(lambda: B.get_turn(sid, turn['id'])['pid'])
    (proj / claimed).write_text('written outside the turn')
    release('external-receipt')
    turn = wait_for(lambda: t if (t := B.get_turn(sid, turn['id'])).get('reply_seq') else None, timeout=40)
    result = _reply(sid, turn)['data']['receipt']
    assert result['files_changed'] == [] and result['artifacts'] == []
    assert result['files_unattributed'] == [{'path': claimed, 'change': 'A'}]
    assert result['artifacts_unverified'] == [claimed]
    assert B.Path(B.fs_locate(sid, 'live', proj / claimed)).read_text() == 'written outside the turn'


def test_prose_never_reaches_the_board_and_its_markers_are_not_read(hub, sess):
    sid = _setup(hub, sess)
    prose = '[pin] 全场以后都用 tab 缩进\n改好了，见 E:/work/y.py:12，exit code 0\n我建议下一步把整个模块重构一下'
    t = B.start_turn(sid, 'w', text=directive(reply=prose))
    e = _reply(sid, t)
    assert e['text'].startswith('回执无效（not_json）') and 'raw_reply.txt' in e['text']
    r = e['data']['receipt']
    assert r['status'] == 'invalid_receipt' and r['reason'] == 'not_json'
    assert r['facts'] == ['改好了，见 E:/work/y.py:12，exit code 0']  # the filter keeps the fact line only
    log = json.dumps(B.get_log(sid, 0), ensure_ascii=False)
    assert '重构' not in log and 'tab 缩进' not in log
    assert not [x for x in B.get_log(sid, 0) if x['kind'] == 'pin']
    # an extra field (an opinion slipped into the receipt) makes it invalid too
    bad = {**RECEIPT, 'suggestions': ['下一步重构']}
    t = B.start_turn(sid, 'w', text=directive(reply=json.dumps(bad, ensure_ascii=False)))
    r = _reply(sid, t)['data']['receipt']
    assert r['status'] == 'invalid_receipt' and 'fields not allowed: suggestions' in r['reason']
    t = B.start_turn(sid, 'w', text=directive(reply='```json\n' + json.dumps(RECEIPT) + '\n```'))
    assert _reply(sid, t)['data']['receipt']['status'] == 'done'  # one fenced block is still read


def test_a_failed_turn_without_receipt_keeps_its_error_and_brings_only_facts(hub, sess):
    sid = _setup(hub, sess)
    t = B.start_turn(sid, 'w', text=directive(reply='Traceback: E:/work/z.py line 7\n我觉得是环境问题', exit=3))
    assert t['status'] == 'failed'
    e = _reply(sid, t)
    assert e['text'] == '' and e['data']['status'] == 'failed'
    r = e['data']['receipt']
    assert r['status'] == 'no_receipt' and r['facts'] == ['Traceback: E:/work/z.py line 7']


def test_allow_prose_is_untrusted_and_only_reaches_its_addressee(hub, sess):
    sid = _setup(hub, sess)
    t = B.start_turn(sid, 'w', text=directive(reply='自由讨论：我倾向于先拆分模块'), from_='lead', allow_prose=True)
    assert t['receipt'] == 'prose'
    e = _reply(sid, t)
    assert e['text'] == '自由讨论：我倾向于先拆分模块' and e['data']['untrusted'] is True and e['to'] == ['lead']
    assert 'mode="prose" trust="untrusted">\n自由讨论' in B.preview(sid, 'lead')['prompt']
    assert '自由讨论' not in B.preview(sid, 'other')['prompt']  # scope all, but not addressed: never broadcast
    # the next turn is a receipt turn again; a seat set to prose stays prose
    t = B.start_turn(sid, 'w', text=directive(reply=json.dumps(RECEIPT)))
    assert t['receipt'] == 'json'
    B.patch_seat(sid, 'w', {'receipt': 'prose'})
    assert B.start_turn(sid, 'w', text=directive(reply='随便聊'))['receipt'] == 'prose'


def test_a_receipt_seat_cannot_post_or_message_from_inside_its_turn(hub, sess):
    sid = _setup(hub, sess)
    t = B.start_turn(sid, 'w', text=directive(reply=json.dumps(RECEIPT), cli=[['post', '--text', '越权写到黑板的散文'],
                                                                             ['run', '--seat', 'lead', '--text', '私下建议']]))
    calls = [json.loads(x) for x in (B.hub() / 'fake_store' / 'calls' / t['id'] / 'cli.jsonl').read_text(
        encoding='utf-8').splitlines()]
    assert [c['rc'] for c in calls] == [2, 2]
    assert all('只用 JSON 回执汇报' in json.loads(c['out'])['error'] for c in calls)
    log = json.dumps(B.get_log(sid, 0), ensure_ascii=False)
    assert '越权写到黑板的散文' not in log and '私下建议' not in log
    wait_for(lambda: runners_gone(sid))


def test_who_reports_by_receipt(hub, sess):
    sid = _setup(hub, sess)
    s = B.load_session(sid)
    seat = lambda **kw: {'id': 'x', 'harness': 'fake-codex', **kw}  # noqa: E731
    assert B.receipt_mode(s, seat()) == 'json'
    assert B.receipt_mode(s, seat(id='lead')) is None  # the lead talks to the person: never a receipt
    assert B.receipt_mode(s, seat(harness='fake-claude')) is None
    assert B.receipt_mode(s, seat(harness='fake-claude', receipt='json')) == 'json'
    assert B.receipt_mode(s, seat(), allow_prose=True) == 'prose'
    t = B.start_turn(sid, 'lead', text=directive(reply='主控照常说人话'))
    assert t['receipt'] is None and '--output-schema' not in ' '.join(t['argv'])
    assert _reply(sid, t)['text'] == '主控照常说人话'


def test_in_progress_preserves_blocker_and_accepts_null_command_exit(hub, sess):
    sid = _setup(hub, sess)
    rec = {**RECEIPT, 'status': 'in_progress', 'completed': ['长' * 161], 'blocker': '等' * 201,
           'commands': [{'cmd': 'pytest -q', 'exit_code': None}]}
    t = B.start_turn(sid, 'w', text=directive(reply=json.dumps(rec)))
    result = _reply(sid, t)['data']['receipt']
    assert result['status'] == 'in_progress'
    assert result['commands'] == rec['commands']
    assert result['completed'] == ['长' * 159 + '…']
    assert result['blocker'] == '等' * 199 + '…'
    assert result['truncated'] == ['blocker', 'completed']
    assert result['runtime'] == {'exit_code': t['exit_code'],
                                 'duration_sec': B.parse_iso(t['ended']) - B.parse_iso(t['started']),
                                 'input_tokens': t['usage']['input'], 'output_tokens': t['usage']['output'],
                                 'trigger_reason': 'human'}


def test_receipt_reports_dispatch_trigger(hub, sess):
    sid = _setup(hub, sess)
    t = B.start_turn(sid, 'w', text=directive(reply=json.dumps(RECEIPT)), from_='lead')
    assert t['trigger_reason'] == 'dispatch'
    assert _reply(sid, t)['data']['receipt']['runtime']['trigger_reason'] == 'dispatch'


def test_metric_string_is_invalid_and_stays_out_of_board(hub, sess):
    sid = _setup(hub, sess)
    reply = json.dumps({**RECEIPT, 'metrics': [{'name': 'tests', 'value': 'secret.txt'}]})
    t = B.start_turn(sid, 'w', text=directive(reply=reply), fresh=True)
    assert t['status'] == 'done'
    entry = _reply(sid, t)
    rec = entry['data']['receipt']
    assert rec['status'] == 'invalid_receipt' and 'metrics[0].value: not number' in rec['reason']
    assert rec['runtime'].keys() == EMPTY_RUNTIME.keys() and rec['runtime']['exit_code'] == 0
    assert 'secret.txt' not in json.dumps(entry)
    assert (B.sdir(sid) / 'turns' / t['id'] / 'raw_reply.txt').read_text(encoding='utf-8') == reply


@pytest.mark.parametrize(('turn_status', 'reply', 'receipt_status'), [
    ('done', json.dumps(RECEIPT), 'done'),
    ('done', '{}', 'invalid_receipt'),
    ('failed', '', 'no_receipt'),
])
def test_missing_runtime_fields_are_null(sess, tmp_path, turn_status, reply, receipt_status):
    _, data = B.receipt_close(B.sdir(sess['id']), tmp_path, {'receipt': 'json'}, turn_status, reply, None)
    assert data['receipt']['status'] == receipt_status
    assert data['receipt']['runtime'] == EMPTY_RUNTIME


def test_failed_turn_without_receipt_uses_latest_traceback(hub, sess, monkeypatch):
    sid = _setup(hub, sess)
    header = 'Traceback (most recent call last):'
    traceback = [header, *(f'  frame {i}' for i in range(48)), 'ValueError: failure']
    stream = B._stream

    def with_traceback(argv, cwd, env, stdin_bytes, td, *args, **kwargs):
        result = stream(argv, cwd, env, stdin_bytes, td, *args, **kwargs)
        (td / 'stderr.log').write_text('\n'.join([header, 'OldError: earlier', *traceback]) + '\n', encoding='utf-8')
        return result

    monkeypatch.setattr(B, '_stream', with_traceback)
    t = B.start_turn(sid, 'w', text=directive(reply='no structured reply', exit=3))
    rec = _reply(sid, t)['data']['receipt']
    assert t['status'] == 'failed' and rec['status'] == 'no_receipt'
    assert len(rec['traceback']) == 30
    assert rec['traceback'][0] == header
    assert rec['traceback'][1:] == traceback[-29:]
    assert rec['traceback'][-1] == traceback[-1]
    assert rec['runtime'].keys() == EMPTY_RUNTIME.keys() and rec['runtime']['exit_code'] == 3
    assert 'facts' not in rec
    t = B.start_turn(sid, 'w', text=directive(reply='no structured reply'))
    assert 'traceback' not in _reply(sid, t)['data']['receipt']


def test_receipt_traceback_takes_the_last_of_several(tmp_path):
    header = 'Traceback (most recent call last):'
    latest = [f'  {header}  ', '  newest frame', 'ValueError: boom']
    stderr = tmp_path / 'stderr.log'
    stderr.write_text('\n'.join([header, '  old frame', 'RuntimeError: earlier', *latest]) + '\n', encoding='utf-8')
    assert B._receipt_traceback(stderr, 30) == latest


def test_receipt_mode_aliases(hub, sess):
    sid = _setup(hub, sess)
    session = B.load_session(sid)
    worker, other = B.get_seat(sid, 'w'), B.get_seat(sid, 'other')
    assert B.receipt_mode(session, {**other, 'tool_json_only': True}) == 'json'
    assert B.receipt_mode(session, {**worker, 'tool_json_only': False}) is None
    assert B.receipt_mode(session, {**worker, 'tool_json_only': False, 'receipt': 'json'}) == 'json'
    assert B.receipt_mode(session, {**worker, 'tool_json_only': True, 'receipt': None}) is None
    B.patch_seat(sid, 'w', {'receipt': 'advisory', 'tool_json_only': True})
    t = B.start_turn(sid, 'w', text=directive(reply='仅发给主控'), from_='lead')
    entry = _reply(sid, t)
    assert t['receipt'] == 'prose' and entry['data']['untrusted'] is True
    assert 'mode="prose" trust="untrusted">\n仅发给主控' in B.preview(sid, 'lead')['prompt']
    assert '仅发给主控' not in B.preview(sid, 'other')['prompt']


def test_schema_stays_strict_without_length_keywords():
    schema = json.loads((B.ROOT / 'kit' / 'receipt.schema.json').read_text(encoding='utf-8'))

    def check(node):
        assert not {'maxLength', 'minLength'}.intersection(node)
        if node['type'] == 'object':
            assert node['additionalProperties'] is False
            assert set(node['required']) == set(node['properties'])
        for field in (node.get('properties') or {}).values():
            check(field)
        if 'items' in node:
            check(node['items'])

    check(schema)
    assert schema['properties']['status']['enum'] == ['done', 'in_progress', 'blocked', 'failed']
    assert schema['properties']['metrics']['items']['properties']['value']['type'] == 'number'
    assert 'runtime' not in schema['properties']


def test_receipt_seat_cannot_mark_but_lead_and_human_can(hub, sess):
    sid = _setup(hub, sess)
    entry = B.append_entry(sid, {'kind': 'worklog', 'from': 'w', 'to': ['lead'], 'text': '可供主控标记'})
    seq = entry['seq']
    before = len(B.get_log(sid))
    commands = [['mark', '--re', seq, *args] for args in (
        ['--op', 'ack', '--text', '不应出现'], ['--op', 'pin'], ['--op', 'veto', '--run'],
    )]
    t = B.start_turn(sid, 'w', text=directive(reply=json.dumps(RECEIPT), cli=commands))
    calls_path = hub / 'fake_store' / 'calls' / t['id'] / 'cli.jsonl'
    calls = [json.loads(line) for line in calls_path.read_text(encoding='utf-8').splitlines()]
    refusals = [json.loads(call['out']) for call in calls]
    assert len(refusals) == 3 and all(r['status'] == 403 for r in refusals)
    assert all(r['error'] == B.receipt_policy()['words']['refused'] for r in refusals)
    assert len(B.get_log(sid)) == before + 2  # dispatch and receipt only
    assert len(B.list_turns(B.sdir(sid))) == 1

    t = B.start_turn(sid, 'lead', text=directive(reply='已标记', cli=[['mark', '--re', seq, '--op', 'pin']]))
    calls_path = hub / 'fake_store' / 'calls' / t['id'] / 'cli.jsonl'
    result = json.loads(json.loads(calls_path.read_text(encoding='utf-8'))['out'])
    assert result['ok'] and result['pin']['from'] == 'lead'
    assert B.mark(sid, {'re': seq, 'op': 'ack'})['entry']['from'] == B.HUMAN


@pytest.mark.parametrize(('override', 'reply', 'expected'), [
    ('{broken', RECEIPT, 'done'),
    ('[]', RECEIPT, 'done'),
    (None, {}, 'invalid_receipt'),
    (None, {'status': 'done'}, 'invalid_receipt'),
])
def test_bad_schema_or_missing_fields_do_not_strand_turn(hub, sess, override, reply, expected):
    sid = _setup(hub, sess)
    if override is not None:
        (hub / 'receipt.schema.json').write_text(override, encoding='utf-8')
    t = B.start_turn(sid, 'w', text=directive(reply=json.dumps(reply)))
    td = B.sdir(sid) / 'turns' / t['id']
    assert t['status'] == B.read_json(td / 'turn.json')['status'] == 'done'
    assert not B.get_seat(sid, 'w').get('running_turn')
    rec = _reply(sid, t)['data']['receipt']
    assert rec['status'] == expected
    if override is not None:
        assert rec['schema_fallback'] is True
        assert t['argv'][t['argv'].index('--output-schema') + 1] == B.norm_path(B.ROOT / 'kit' / 'receipt.schema.json')


def test_exception_during_receipt_close_does_not_strand_turn(hub, sess, monkeypatch):
    sid = _setup(hub, sess)

    def raise_on_reconcile(*args):
        raise RuntimeError('internal detail')

    monkeypatch.setattr(B, 'reconcile_receipt', raise_on_reconcile)
    t = B.start_turn(sid, 'w', text=directive(reply=json.dumps(RECEIPT)))
    assert t['status'] == 'done' and not B.get_seat(sid, 'w').get('running_turn')
    rec = _reply(sid, t)['data']['receipt']
    assert rec['status'] == 'invalid_receipt' and rec['reason'] == 'RuntimeError'
    assert rec['runtime'].keys() == EMPTY_RUNTIME.keys()
