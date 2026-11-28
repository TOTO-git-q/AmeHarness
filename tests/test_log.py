import json
import subprocess
import sys

import board as B
from conftest import ROOT


def test_concurrent_append_multiprocess(sess, hub):
    sid = sess['id']
    code = ('import sys; sys.path.insert(0, %r); import board\n'
            'for i in range(25): board.post_entry(%r, {"text": sys.argv[1] + "-" + str(i)})') % (str(ROOT), sid)
    procs = [subprocess.Popen([sys.executable, '-c', code, f'p{k}']) for k in range(4)]
    for p in procs:
        assert p.wait(timeout=120) == 0
    rows = B.read_jsonl(hub / 'sessions' / sid / 'log.jsonl')
    seqs = [r['seq'] for r in rows]
    assert seqs == list(range(1, 101))
    assert sorted(r['text'] for r in rows) == sorted(f'p{k}-{i}' for k in range(4) for i in range(25))
    st = json.loads((hub / 'sessions' / sid / 'state.json').read_text(encoding='utf-8'))
    assert st['seq'] == 100


def _state(sid, seq):
    return {e['seq']: e for e in B.get_log(sid)}[seq]['state']


def test_reduce_and_every_mark_op(sess):
    sid = sess['id']
    pin_you = B.post_entry(sid, {'kind': 'pin', 'text': 'P1'})
    pin_sol = B.post_entry(sid, {'kind': 'pin', 'from': 'sol', 'text': 'P2'})
    assert _state(sid, pin_you['seq']) == 'active'
    assert _state(sid, pin_sol['seq']) == 'proposed'
    B.mark(sid, {'re': pin_sol['seq'], 'op': 'accept'})
    assert _state(sid, pin_sol['seq']) == 'active'
    B.mark(sid, {'re': pin_you['seq'], 'op': 'unpin'})
    assert _state(sid, pin_you['seq']) == 'removed'

    ask = B.post_entry(sid, {'kind': 'ask', 'from': 'sol', 'to': ['you'], 'text': 'Q?'})
    assert _state(sid, ask['seq']) == 'open'
    B.post_entry(sid, {'from': 'astra', 're': ask['seq'], 'text': 'not the asked one'})
    assert _state(sid, ask['seq']) == 'open'
    B.post_entry(sid, {'re': ask['seq'], 'text': 'answer'})
    assert _state(sid, ask['seq']) == 'resolved'
    ask2 = B.post_entry(sid, {'kind': 'ask', 'from': 'sol', 'to': ['you'], 'text': 'Q2?'})
    B.mark(sid, {'re': ask2['seq'], 'op': 'resolve'})
    assert _state(sid, ask2['seq']) == 'resolved'

    wl = B.post_entry(sid, {'kind': 'worklog', 'from': 'sol', 'text': 'bound Esc'})
    r = B.mark(sid, {'re': wl['seq'], 'op': 'pin'})
    assert _state(sid, wl['seq']) == 'pinned'
    assert r['pin']['kind'] == 'pin' and r['pin']['data']['source'] == wl['seq']
    assert _state(sid, r['pin']['seq']) == 'active'
    wl2 = B.post_entry(sid, {'kind': 'worklog', 'from': 'sol', 'text': 'dropped 2 rows'})
    v = B.mark(sid, {'re': wl2['seq'], 'op': 'veto', 'text': 'keep them'})
    assert _state(sid, wl2['seq']) == 'vetoed'
    assert v['entry']['to'] == ['sol']  # veto is addressed to the original author

    prop = B.post_entry(sid, {'from': 'sol', 'text': 'x', 'data': {'propose': {'label': 'go', 'action': None}}})
    B.mark(sid, {'re': prop['seq'], 'op': 'done'})
    prop2 = B.post_entry(sid, {'from': 'sol', 'text': 'y', 'data': {'propose': {'label': 'no', 'action': None}}})
    B.mark(sid, {'re': prop2['seq'], 'op': 'dismiss'})
    note = B.post_entry(sid, {'kind': 'note', 'text': 'fix this', 'refs': [{'path': 'a.txt', 'locator': 'L1'}]})
    B.mark(sid, {'re': note['seq'], 'op': 'resolve'})
    note2 = B.post_entry(sid, {'kind': 'note', 'text': 'meh'})
    B.mark(sid, {'re': note2['seq'], 'op': 'dismiss'})

    # unknown kinds and ops are stored and forwarded untouched
    odd = B.post_entry(sid, {'kind': 'telemetry', 'text': 't', 'data': {'x': 1}, 'custom': 'kept'})
    B.mark(sid, {'re': odd['seq'], 'op': 'frobnicate'})
    st = B.get_state(sid)
    assert {p['seq']: p['state'] for p in st['proposals']} == {prop['seq']: 'done', prop2['seq']: 'dismissed'}
    assert {n['seq']: n['state'] for n in st['notes']} == {note['seq']: 'resolved', note2['seq']: 'dismissed'}
    assert [p['state'] for p in st['pins']] == ['removed', 'active', 'active']
    assert {w['seq']: w['state'] for w in st['worklog']} == {wl['seq']: 'pinned', wl2['seq']: 'vetoed'}
    raw = {e['seq']: e for e in B.get_log(sid)}[odd['seq']]
    assert raw['custom'] == 'kept' and raw['kind'] == 'telemetry' and raw['state'] is None
    on_disk = json.loads((B.sdir(sid) / 'state.json').read_text(encoding='utf-8'))
    assert on_disk['seq'] == st['seq'] and len(on_disk['pins']) == 3


def test_trust_list_is_data(sess):
    sid = sess['id']
    B.patch_session(sid, {'trust': ['you', 'lead']})
    p = B.post_entry(sid, {'kind': 'pin', 'from': 'lead', 'text': 'trusted seat pin'})
    assert _state(sid, p['seq']) == 'active'


def test_markers():
    text = '\n'.join([
        'Done.',
        '[worklog] bound Esc to close',
        '- [ask] drop the 2 rows?',
        '[pin] p-values to 3 sig figs',
        '[propose] review it => @astra: read-only review of cox.py',
        '[propose] just an idea',
        '```',
        '[worklog] inside a fence must not count',
        '```',
        '    [pin] indented code must not count',
        '~~~~',
        '[ask] tilde fence',
        '~~~~',
        'text [worklog] mid-line is not a marker',
        '[worklog]',
    ])
    m = B.extract_markers(text)
    assert m == [('worklog', 'bound Esc to close'), ('ask', 'drop the 2 rows?'), ('pin', 'p-values to 3 sig figs'),
                 ('propose', 'review it => @astra: read-only review of cox.py'), ('propose', 'just an idea')]
    assert B.extract_markers('') == [] and B.extract_markers('no markers at all') == []
    e = B.marker_entry('propose', m[3][1], 'sol', ['you'], 9)
    assert e['data']['propose'] == {'label': 'review it', 'action': {'method': 'POST', 'path': '/seats/astra/run',
                                                                     'body': {'text': 'read-only review of cox.py'}}}
    assert B.marker_entry('propose', 'just an idea', 'sol', ['you'], 9)['data']['propose']['action'] is None
    assert B.marker_entry('pin', 'x', 'sol', ['you'], 9)['to'] == ['*']


def test_expand_args():
    tpl = ['-p', ['--model', '{model}'], ['--effort', '{effort}'], ['--add-dir', '{add_dir}'], '{extra_args}',
           '--sid', '{new_handle}', 'lit={unknown}', ['-c', 'roots={add_dirs_json}']]
    v = {'model': 'm-1', 'effort': None, 'add_dir': ['C:/a', 'C:/b'], 'add_dirs_json': '["C:/a","C:/b"]',
         'new_handle': 'h', 'extra_args': ['--x', 'y'], 'access_args': ['--ro']}
    assert B.expand_args(tpl, v) == ['-p', '--model', 'm-1', '--add-dir', 'C:/a', '--add-dir', 'C:/b', '--x', 'y',
                                     '--sid', 'h', 'lit={unknown}', '-c', 'roots=["C:/a","C:/b"]', '--ro']
