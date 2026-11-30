"""Tool receipts (ARCHITECTURE 8.20): an executing seat reports with a checked JSON receipt only.

The person (2026-11-30): 工具模型就该像编译器/构建机一样，干完活只吐一份冷冰冰的机器回执（JSON），不准往主对话里灌
散文、私货建议和自我辩护. Its raw words stay in the turn folder; the board gets the receipt, the file list comes from
the kernel's own snapshots, claimed artefacts are checked on disk, other seats read it inside an untrusted wrapper."""
import json

import board as B
from conftest import directive, wait_for, runners_gone

RECEIPT = {'status': 'done', 'completed': ['改了 a.txt 的第一行（a.txt）'], 'artifacts': ['a.txt'],
           'metrics': [{'name': 'tests', 'value': 12}], 'commands': [{'cmd': 'pytest -q', 'exit_code': 0}], 'blocker': ''}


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
    assert len(r['completed'][0]) == 120 and r['completed'][0].endswith('…') and r['truncated'] == ['completed']
    assert r['artifacts'] == ['a.txt'] and r['missing'] == ['nope.txt']
    assert r['blocker'] == ''
    assert {'path': 'made.txt', 'change': 'A'} in r['files_changed']  # the kernel's snapshot, not the seat's word
    assert json.loads((td / 'raw_reply.txt').read_text(encoding='utf-8'))['blocker'] == 'done 时不该有这句'
    lead_sees = B.preview(sid, 'lead')['prompt']
    assert '<worker_receipt source="fake-codex" seat="w" mode="json" trust="untrusted">' in lead_sees
    assert '"missing":["nope.txt"]' in lead_sees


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
