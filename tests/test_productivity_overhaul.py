import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import board as B
from conftest import directive, release, runners_gone, wait_for


def test_public_adapter_catalog(hub, tmp_path):
    raw_kit = json.loads((Path(B.ROOT) / 'kit' / 'adapters.json').read_text(encoding='utf-8'))
    for name, vendor, label in (('claude', 'Anthropic', 'Claude Code'), ('codex', 'OpenAI', 'Codex CLI'),
                                ('agy', 'Google', 'Antigravity (AGY)')):
        cfg = raw_kit[name]
        assert (cfg['vendor'], cfg['label'], cfg['default_access']) == (vendor, label, 'write')
        assert isinstance(cfg.get('model_discovery'), dict)
        assert 'models' not in cfg and 'model_catalog' not in cfg

    cat_file = tmp_path / 'cli_catalog.json'
    cat_file.write_text(json.dumps({
        'models': [
            {'slug': 'hidden-m', 'display_name': 'Hidden', 'visibility': 'hide'},
            {'slug': 'm-alpha', 'display_name': 'Alpha Model', 'description': 'Main alpha',
             'context_window': 500000, 'default_reasoning_level': 'medium',
             'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'medium'}]},
            {'slug': 'm-plain', 'display_name': 'Plain Model', 'context_window': 200000,
             'supported_reasoning_levels': None},
        ]
    }), encoding='utf-8')
    tsv_script = tmp_path / 'list_models.py'
    tsv_script.write_text("import sys\nprint('t-one\\tTier One')\nprint('t-two\\tTier Two')\n", encoding='utf-8')
    grp_script = tmp_path / 'list_grouped.py'
    grp_script.write_text(
        "print('m-pro-high\\tPro Model (High)')\n"
        "print('m-pro-low\\tPro Model (Low)')\n"
        "print('m-pro-medium\\tPro Model (Medium)')\n"
        "print('m-mini-medium\\tMini Model (Medium)')\n"
        "print('m-orch\\tOrchestrator')\n",
        encoding='utf-8',
    )
    existing = json.loads((hub / 'adapters.json').read_text(encoding='utf-8')) if (hub / 'adapters.json').exists() else {}
    (hub / 'adapters.json').write_text(json.dumps({
        **existing,
        'json-cli': {
            'vendor': 'Acme', 'label': 'Json CLI', 'default_access': 'write',
            'access': {'read': {'lock': 'shared'}, 'write': {}},
            'access_meta': {'read': {'label': '只读', 'desc': 'read', 'lock': 'shared'}, 'write': {'label': '写', 'desc': 'write'}},
            'model_discovery': {
                'kind': 'json-file', 'paths': [str(cat_file)], 'items_path': 'models',
                'exclude': {'visibility': 'hide'},
                'fields': {'id': 'slug', 'label': 'display_name', 'desc': 'description',
                           'ctx_window': 'context_window', 'efforts': 'supported_reasoning_levels',
                           'efforts_item_key': 'effort', 'default_effort': 'default_reasoning_level'},
            },
        },
        'tsv-cli': {
            'vendor': 'Beta', 'label': 'TSV CLI', 'default_access': 'read',
            'exe': [[sys.executable, str(tsv_script)]],
            'access': {'read': {'lock': 'shared'}}, 'efforts': [],
            'model_discovery': {'kind': 'cli-tsv', 'args': []},
        },
        'grouped-cli': {
            'vendor': 'Gamma', 'label': 'Grouped CLI', 'default_access': 'write',
            'exe': [[sys.executable, str(grp_script)]],
            'access': {'read': {'lock': 'shared'}, 'write': {}}, 'efforts': [],
            'model_discovery': {
                'kind': 'cli-tsv', 'args': [],
                'tier_order': ['medium', 'low'],
                'effort_suffix_regex': r'-(low|medium|high|xhigh|max|ultra)$',
                'label_suffix_regex': r'\s*\((Low|Medium|High|XHigh|Max|Ultra)\)$',
            },
        },
        'broken-cli': {
            'vendor': 'Ghost', 'model_discovery': {'kind': 'json-file', 'paths': [str(tmp_path / 'missing-*.json')]},
        },
    }), encoding='utf-8')

    public = B.adapters_public(refresh=True)
    adapters = B.load_adapters()
    jc = public['json-cli']
    assert 'exe' not in jc and 'model_discovery' not in jc
    assert jc['access'] == sorted(jc['access_meta'])
    assert jc['models'] == ['m-alpha', 'm-plain']
    assert jc['efforts'] == ['low', 'medium']
    assert jc['model_catalog'][0]['default_effort'] == 'medium'
    assert jc['model_catalog'][1]['efforts'] == []

    tc = public['tsv-cli']
    assert tc['models'] == ['t-one', 't-two']
    assert tc['model_catalog'] == [
        {'id': 't-one', 'label': 'Tier One'},
        {'id': 't-two', 'label': 'Tier Two'},
    ]
    gc = public['grouped-cli']
    assert [m['label'] for m in gc['model_catalog']] == ['Pro Model', 'Mini Model', 'Orchestrator']
    assert gc['model_catalog'][0]['efforts'] == ['medium', 'low', 'high']
    assert gc['model_catalog'][0]['default_effort'] == 'high'
    assert gc['model_catalog'][0]['effort_models'] == {'low': 'm-pro-low', 'medium': 'm-pro-medium', 'high': 'm-pro-high'}
    assert gc['model_catalog'][1]['efforts'] == ['medium']
    assert gc['model_catalog'][2]['efforts'] == []
    assert raw_kit['agy']['model_discovery'].get('effort_suffix_regex') and raw_kit['agy']['efforts'] == []
    assert 'model_catalog' not in public['broken-cli']

    cat_file.write_text(json.dumps({'models': [{'slug': 'm-beta', 'display_name': 'Beta Model'}]}), encoding='utf-8')
    assert public['json-cli']['models'] == ['m-alpha', 'm-plain']
    assert B.adapters_public(refresh=False)['json-cli']['models'] == ['m-alpha', 'm-plain']
    assert B.adapters_public(refresh=True)['json-cli']['models'] == ['m-beta']

    for mode in ('new', 'resume', 'fork'):
        args = adapters['claude'][mode]
        assert args[args.index('--verbose') + 1] == '--include-partial-messages'
    assert 'model_catalog' not in public['fake-text']


def test_discovery_keeps_last_catalog_per_clear_env(monkeypatch):
    monkeypatch.setattr(B, '_MODEL_DISCOVER_CACHE', {})
    monkeypatch.setenv('CATALOG_MODE', 'custom')
    ad = {'exe': [[sys.executable]], 'model_discovery': {'kind': 'cli-json'}}
    good = subprocess.CompletedProcess([], 0, '[{"id": "custom"}]')
    default = subprocess.CompletedProcess([], 0, '[{"id": "default"}]')
    outcomes = iter([good, default, subprocess.CompletedProcess([], 1, ''),
                     subprocess.TimeoutExpired([], 1), subprocess.CompletedProcess([], 0, '{'),
                     subprocess.CompletedProcess([], 0, '[]')])
    cleared = []

    def run(argv, *, env, **kwargs):
        cleared.append('CATALOG_MODE' not in env)
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(B.subprocess, 'run', run)
    name = 'catalog'
    assert B.discover_models(name, ad) == [{'id': 'custom'}]
    clean_ad = {**ad, 'clear_env': ['UNUSED', 'CATALOG_MODE']}
    assert B.discover_models(name, clean_ad) == [{'id': 'default'}]
    assert B.discover_models(name, {**clean_ad, 'clear_env': ['CATALOG_MODE', 'UNUSED']}) == [{'id': 'default'}]
    for _ in range(4):
        assert B.discover_models(name, ad, refresh=True) == [{'id': 'custom'}]
    assert cleared == [False, True, False, False, False, False]


def test_discovery_skips_corrupt_and_unreadable_candidates(tmp_path, monkeypatch):
    good, corrupt, unreadable = (tmp_path / f'{name}.json' for name in ('good', 'corrupt', 'unreadable'))
    good.write_text('[{"id": "good"}]', encoding='utf-8')
    corrupt.write_text('{', encoding='utf-8')
    unreadable.write_text('[]', encoding='utf-8')
    for i, path in enumerate((good, corrupt, unreadable), start=1):
        os.utime(path, (i, i))
    read_json = B.read_json
    reads = []

    def read(path):
        reads.append(path)
        if path == unreadable:
            raise PermissionError('candidate is unreadable')
        return read_json(path)

    monkeypatch.setattr(B, 'read_json', read)
    ad = {'model_discovery': {'kind': 'json-file', 'paths': [str(tmp_path / '*.json')]}}
    assert B.discover_models('file-catalog', ad) == [{'id': 'good'}]
    assert reads == [unreadable, corrupt, good]


def stream_result(monkeypatch, events, rc=0, stderr=b''):
    def stream(argv, cwd, env, stdin_bytes, td, timeout, on_line, on_start, live_in=None):
        for event in events:
            on_line(json.dumps(event))
        with (td / 'stderr.log').open('ab') as f:
            f.write(stderr)
        return rc, False, False

    monkeypatch.setattr(B, '_stream', stream)


def assistant(*blocks):
    return {'type': 'assistant', 'message': {'content': [{'type': kind, kind: value} for kind, value in blocks]}}


def content_delta(kind, value):
    return {'type': 'stream_event', 'event': {'type': 'content_block_delta',
                                               'delta': {'type': f'{kind}_delta', kind: value}}}


def reply(sid, turn):
    return next(e for e in B.get_log(sid) if e['seq'] == turn['reply_seq'])


def test_stream_deltas_deduplicate_blocks_and_markers(sess, monkeypatch):
    sid = sess['id']
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-claude'})
    stream_result(monkeypatch, [
        content_delta('thinking', 'partial thought'),
        content_delta('text', 'Hello\n[work'),
        content_delta('text', 'log] recorded'),
        assistant(('thinking', 'partial thought'), ('text', 'Hello\n[worklog] recorded')),
        assistant(('text', 'Separate block')),
    ])
    turn = B.start_turn(sid, 'writer', text='start')
    assert turn['status'] == 'done'
    live = B.turn_live(sid, turn['id'])
    assert [(e['text'], e['data']) for e in live if e['ev'] == 'thinking'] == [
        ('partial thought', {'delta': True})]
    assert [(e['text'], e['data']) for e in live if e['ev'] == 'text'] == [
        ('Hello\n[work', {'delta': True}), ('log] recorded', {'delta': True}), ('Separate block', {})]
    assert reply(sid, turn)['text'] == 'Hello\n[worklog] recorded\n\nSeparate block'
    assert [e['text'] for e in B.get_log(sid) if e['kind'] == 'worklog'] == ['recorded']


def test_stream_deduplicates_each_index_across_text_thinking_and_tool_blocks():
    parser = B.make_parser({'parser': 'claude-stream', 'file_tools': ['Write']})

    def stream(event, **data):
        return {'type': 'stream_event', 'event': {'type': event, **data}}

    tool = {'type': 'tool_use', 'id': 'tool-1', 'name': 'Write', 'input': {'file_path': 'a.txt'}}
    final = assistant(('thinking', 'fallback thought'), ('text', 'first text'), ('thinking', 'second thought'),
                      ('text', 'second text'), ('text', 'fallback text'))
    final['message']['content'].insert(2, tool)
    events = [stream('message_start'),
              stream('content_block_start', index=1, content_block={'type': 'text', 'text': 'first '}),
              stream('content_block_delta', index=1, delta={'type': 'text_delta', 'text': 'text'}),
              stream('content_block_stop', index=1),
              stream('content_block_start', index=2, content_block={**tool, 'input': {}}),
              stream('content_block_stop', index=2),
              stream('content_block_delta', index=3, delta={'type': 'thinking_delta', 'thinking': 'second thought'}),
              stream('content_block_stop', index=3),
              stream('content_block_delta', index=4, delta={'type': 'text_delta', 'text': 'second text'}),
              stream('content_block_stop', index=4), final,
              {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'tool-1'}]}},
              assistant(('thinking', 'new message'))]
    assert [item for event in events for item in parser.feed(event)] == [
        ('text', 'first ', {'delta': True}), ('text', 'text', {'delta': True}),
        ('thinking', 'second thought', {'delta': True}), ('text', 'second text', {'delta': True}),
        ('thinking', 'fallback thought', {}), ('tool', 'Write a.txt', {'tool': 'Write', 'id': 'tool-1'}),
        ('text', 'fallback text', {}), ('tool_end', 'Write ok', {'tool': 'Write', 'id': 'tool-1', 'is_error': False}),
        ('file', 'a.txt', {'tool': 'Write'}), ('thinking', 'new message', {}),
    ]


@pytest.mark.parametrize(('rc', 'protocol_error', 'error'), [
    (1, False, 'CLI stderr failure'),
    (0, True, 'Protocol failure'),
])
def test_failed_turn_reports_errors_and_keeps_lease_cursor(sess, monkeypatch, rc, protocol_error, error):
    sid = sess['id']
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-claude'})
    first = B.start_turn(sid, 'writer', text=directive(reply='ok'))
    assert first['status'] == 'done'
    lease = B.get_seat(sid, 'writer')['lease']
    events = [{'type': 'result', 'subtype': 'success', 'is_error': True, 'result': error}] if protocol_error else []
    stderr = b'' if protocol_error else b'x' * 1200 + b'\n' + error.encode() + b'\n'
    stream_result(monkeypatch, events, rc, stderr)
    turn = B.start_turn(sid, 'writer', text='fail this turn')
    data = reply(sid, turn)['data']
    assert turn['status'] == data['status'] == 'failed'
    assert turn['exit_code'] == data['exit_code'] == rc
    assert data['error'].endswith(error) and len(data['error']) <= 600
    assert ('protocol_error' in turn['signals']) is protocol_error
    assert B.get_seat(sid, 'writer')['lease'] == lease


def test_turn_end_probe_failure_closes_turn_and_releases_lock(sess, monkeypatch):
    sid = sess['id']
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-text'})
    probe = B.probe

    def fail_turn_end(sid, *args, **kwargs):
        if kwargs.get('cause') == 'turn_end':
            raise OSError('final probe failed')
        return probe(sid, *args, **kwargs)

    monkeypatch.setattr(B, 'probe', fail_turn_end)
    turn = B.start_turn(sid, 'writer', text=directive(reply='ok'))
    assert turn['status'] == 'failed'
    assert 'final probe failed' in reply(sid, turn)['data']['error']
    assert B.get_seat(sid, 'writer')['running_turn'] is None
    assert B.ws_key(sess['cwd']) and not B._ws_file(B.ws_key(sess['cwd'])).exists()


def test_patch_seat_rotates_lease_and_blocks_busy_config_changes(sess, hub):
    adapters = B.read_json(hub / 'adapters.json')
    adapters['fake-claude']['access']['coord'] = {'lock': 'shared'}
    B.write_json_atomic(hub / 'adapters.json', adapters)
    sid = sess['id']
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-claude', 'access': 'coord', 'model': 'm', 'effort': 'high'})
    first = B.start_turn(sid, 'writer', text=directive(reply='ok'))
    assert first['status'] == 'done'
    before = B.get_seat(sid, 'writer')['lease']
    assert before['harness'] == 'fake-claude'
    with B.seat_txn(sid, 'writer') as (_, seat):
        seat['metrics']['compacted'] = True
        seat['forked_from'] = {'handle': 'old'}
    patched = B.patch_seat(sid, 'writer', {'harness': 'fake-codex', 'model': '', 'effort': None})
    assert patched['lease'] is patched['forked_from'] is patched['model'] is patched['effort'] is None
    assert patched['access'] == 'write' and patched['metrics']['compacted'] is False
    assert patched['past_leases'][-1]['reason'] == 'config_changed'
    assert patched['past_leases'][-1]['handle'] == before['handle']
    assert B.plan_mode({**patched, 'lease': before}) == ('fresh', 'config_changed')
    turn = B.start_turn(sid, 'writer', text=directive(hold='config', reply='ok'), detach=True)
    try:
        wait_for(lambda: B.get_turn(sid, turn['id'])['pid'])
        with pytest.raises(B.BoardError) as ex:
            B.patch_seat(sid, 'writer', {'access': 'read'})
        assert ex.value.status == 409
        assert B.patch_seat(sid, 'writer', {'access': 'write', 'model': 'next'})['model'] == 'next'
    finally:
        release('config')
        wait_for(lambda: runners_gone(sid))
    assert B.get_turn(sid, turn['id'])['model'] is None


@pytest.mark.parametrize(('effort', 'expected'), [('', None), (None, 'high')])
def test_turn_effort_clear_and_inherit(hub, sess, effort, expected):
    sid = sess['id']
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-text', 'effort': 'high'})
    turn = B.start_turn(sid, 'writer', text=directive(reply='ok'), effort=effort)
    assert turn['status'] == 'done' and turn['effort'] == expected
    call = json.loads((hub / 'fake_store' / 'calls' / turn['id'] / 'fake_call.json').read_text(encoding='utf-8'))
    argv = call['argv']
    if expected is None:
        assert '--effort' not in argv
    else:
        assert argv[argv.index('--effort') + 1] == expected
    assert B.get_seat(sid, 'writer')['effort'] == 'high'


def test_queued_turn_keeps_explicit_effort_clear(sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-text', 'effort': 'high'})
    first = B.start_turn(sid, 'writer', text=directive(hold='effort', reply='ok'), detach=True)
    try:
        wait_for(lambda: B.get_turn(sid, first['id'])['pid'])
        assert B.start_turn(sid, 'writer', effort='medium', detach=True)['queued']
        assert B.start_turn(sid, 'writer', effort='', detach=True)['queued']
        assert B.start_turn(sid, 'writer', effort=None, detach=True)['queued']
    finally:
        release('effort')
        wait_for(lambda: runners_gone(sid))
    turns = B.list_turns(B.sdir(sid))
    assert [t['effort'] for t in sorted(turns, key=lambda t: t['id'])] == ['high', None]


def git(repo, *args):
    result = B.run_git(['-c', 'user.name=test', '-c', 'user.email=test@example.invalid', *args], repo)
    assert result.returncode == 0, result.stderr.decode('utf-8', 'replace')
    return result.stdout


def test_patch_worktree_seat_cwd_stays_in_its_repository(hub, proj, tmp_path):
    git(proj, 'init', '-q')
    git(proj, 'add', '-A')
    git(proj, 'commit', '-qm', 'initial')
    sid = B.create_session('worktree', str(proj))['id']
    B.add_seat(sid, {'id': 'iso', 'harness': 'fake-text', 'worktree': True})
    wt, _ = B.effective_cwd(sid, B.get_seat(sid, 'iso'))
    subdir = proj / 'subdir'
    subdir.mkdir()
    assert B.patch_seat(sid, 'iso', {'cwd': str(subdir)})['cwd'] == B.norm_path(subdir)
    outside = tmp_path / 'other'
    outside.mkdir()
    git(outside, 'init', '-q')
    for path in (outside, Path(wt), tmp_path):
        with pytest.raises(B.BoardError) as ex:
            B.patch_seat(sid, 'iso', {'cwd': str(path)})
        assert ex.value.status == 409
    assert B.get_seat(sid, 'iso')['cwd'] == B.norm_path(subdir)


def test_force_delete_reassigns_lead(sess):
    sid = sess['id']
    for seat in ('first', 'lead-seat', 'other'):
        B.add_seat(sid, {'id': seat, 'harness': 'fake-text'})
    B.patch_session(sid, {'lead': 'lead-seat'})
    B.delete_seat(sid, 'other', force=True)
    assert B.load_session(sid)['lead'] == 'lead-seat'
    B.delete_seat(sid, 'lead-seat', force=True)
    assert B.load_session(sid)['lead'] == 'first'
    B.delete_seat(sid, 'first', force=True)
    assert B.load_session(sid)['lead'] is None


def test_worktree_status_merge_and_guarded_delete(hub, proj):
    git(proj, 'init', '-q')
    git(proj, 'add', '-A')
    git(proj, 'commit', '-qm', 'initial')
    main_index = (proj / '.git' / 'index').read_bytes()
    sid = B.create_session('worktree', str(proj))['id']
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-text', 'worktree': True})
    assert B.worktree_status(sid, 'writer')['dir'] is None
    turn = B.start_turn(sid, 'writer', text=directive(reply='ok'))
    assert turn['status'] == 'done'
    st = B.worktree_status(sid, 'writer')
    assert st['enabled'] and not st['dirty'] and st['ahead'] == 0
    assert st['repo'] == B.norm_path(proj) and st['base'] == git(proj, 'rev-parse', 'HEAD').decode().strip()
    wt = Path(st['dir'])
    (wt / 'a.txt').write_bytes(b'committed edit\n')
    git(wt, 'add', 'a.txt')
    git(wt, 'commit', '-qm', 'edit')
    # A merge that passes the default check writes the same line endings as a Git checkout.
    checked_out = git(wt, 'cat-file', '--filters', 'HEAD:a.txt')
    payload = b'\x00\xff\x00'
    (wt / 'new.bin').write_bytes(payload)
    st = B.worktree_status(sid, 'writer')
    assert st['dirty'] and st['uncommitted'] == ['new.bin'] and st['ahead'] == 1
    assert '+committed edit' in st['patch'] and 'new.bin' in st['diff_stat'] and not st['merged']
    with pytest.raises(B.BoardError) as ex:
        B.delete_seat(sid, 'writer', force=False)
    assert ex.value.status == 409 and ex.value.extra == {'dirty': True, 'ahead': 1}

    result = B.worktree_merge(sid, 'writer')
    assert result['merged'] and result['files_changed'] == 2
    assert (proj / 'a.txt').read_bytes() == checked_out and (proj / 'new.bin').read_bytes() == payload
    assert (proj / '.git' / 'index').read_bytes() == main_index
    assert B.worktree_status(sid, 'writer')['merged']
    assert B.worktree_merge(sid, 'writer')['reason'] == 'no changes'
    assert B.load_steps(B.sdir(sid))[-1]['label'] == 'merge worktree'

    (wt / 'a.txt').write_bytes(b'new worktree edit\n')
    (proj / 'a.txt').write_bytes(b'conflicting main edit\n')
    with pytest.raises(B.BoardError) as ex:
        B.worktree_merge(sid, 'writer')
    assert ex.value.status == 409
    assert (proj / 'a.txt').read_bytes() == b'conflicting main edit\n'
    assert not B.worktree_status(sid, 'writer')['merged']
    (proj / 'a.txt').write_bytes(checked_out)
    assert B.worktree_merge(sid, 'writer')['files_changed'] == 1
    assert (proj / 'a.txt').read_bytes() == b'new worktree edit' + checked_out[len(b'committed edit'):]
    assert B.delete_seat(sid, 'writer', force=False)['worktree_removed'] == B.norm_path(wt)


@pytest.mark.parametrize('fallback', [False, True])
def test_worktree_merge_uses_default_for_crlf_and_retries_failed_check(hub, proj, monkeypatch, fallback):
    lines = b'\n' if fallback else b'\r\n'
    git(proj, 'init', '-q')
    git(proj, 'config', 'core.autocrlf', 'false' if fallback else 'true')
    (proj / 'a.txt').write_bytes(b'base' + lines)
    git(proj, 'add', '-A')
    git(proj, 'commit', '-qm', 'initial')
    sid = B.create_session('worktree', str(proj))['id']
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-text', 'worktree': True})
    wt, _ = B.effective_cwd(sid, B.get_seat(sid, 'writer'))
    (Path(wt) / 'a.txt').write_bytes(b'edit' + lines)
    worktree_git = B._worktree_git
    calls = []

    def apply(args, cwd, **kwargs):
        if 'apply' in args:
            calls.append(args)
            if fallback and args[0] == 'apply':
                raise B.BoardError('patch check failed', 409)
        return worktree_git(args, cwd, **kwargs)

    monkeypatch.setattr(B, '_worktree_git', apply)
    assert B.worktree_merge(sid, 'writer')['files_changed'] == 1
    assert (proj / 'a.txt').read_bytes() == b'edit' + lines
    default = ['apply', '--whitespace=nowarn']
    selected = ['-c', 'core.autocrlf=false', *default] if fallback else default
    assert calls == [[*default, '--check', '-']] + ([[*selected, '--check', '-']] if fallback else []) + [[*selected, '-']]


def test_stop_all_stops_running_and_waiting_turns(sess):
    sid = sess['id']
    for name, access in (('first', 'write'), ('waiting', 'write'), ('reader', 'read')):
        B.add_seat(sid, {'id': name, 'harness': 'fake-text', 'access': access})
    first = B.start_turn(sid, 'first', text=directive(hold='stop-first'), detach=True)
    try:
        wait_for(lambda: B.get_turn(sid, first['id'])['pid'])
        waiting = B.start_turn(sid, 'waiting', text=directive(hold='stop-waiting'), detach=True)
        wait_for(lambda: B.get_turn(sid, waiting['id'])['waiting_on'])
        reader = B.start_turn(sid, 'reader', text=directive(hold='stop-reader'), detach=True)
        wait_for(lambda: B.get_turn(sid, reader['id'])['pid'])
        assert B.start_turn(sid, 'first', text='follow-up', detach=True)['queued']
        with pytest.raises(B.BoardError) as ex:
            B.restore(sid, 0)
        assert ex.value.status == 409
        assert B.stop_all(sid, clear_queues=True) == {'stopped': [first['id'], waiting['id'], reader['id']], 'pending': []}
        turns = B.list_turns(B.sdir(sid))
        assert len(turns) == 3 and all(t['status'] == 'stopped' for t in turns)
        assert B.get_turn(sid, waiting['id'])['pid'] is None
        assert all(not s['queue'] and not s.get('running_turn') for s in B.load_seats(B.sdir(sid)))
    finally:
        for name in ('first', 'waiting', 'reader'):
            release(f'stop-{name}')
        wait_for(lambda: runners_gone(sid))


def test_stop_all_reports_observed_stopped_and_pending_turns(sess, monkeypatch):
    sid = sess['id']
    monkeypatch.setattr(B, 'spawn_runner', lambda *_: None)
    statuses = ('stopped', 'running', 'stopping', 'queued', 'done')
    expected = {}
    for status in statuses:
        B.add_seat(sid, {'id': status, 'harness': 'fake-text'})
        expected[B.start_turn(sid, status, detach=True)['id']] = status

    def stop(sid, tid):
        td = B.tdir_of(sid, tid)
        assert (td / 'stop').exists()
        B.update_turn(td, status=expected[tid])
        return {'stopped': [tid]}

    monkeypatch.setattr(B, 'stop', stop)
    assert B.stop_all(sid) == {'stopped': ['t-1'], 'pending': ['t-2', 't-3', 't-4']}


def test_restore_holds_workspace_locks_for_probe_and_releases_on_error(sess, proj, tmp_path, monkeypatch):
    sid = sess['id']
    added = tmp_path / 'added'
    added.mkdir()
    B.patch_session(sid, {'roots': [str(proj), str(added)]})
    keys = [B._workspace_key(root) for root in (proj, added)]

    pid = os.getpid()
    competitor = {'session': 'another-session', 'turn': 't-1', 'pid': pid, 'pid_ctime': B.process_create_time(pid)}

    def fail_probe(sid, **kwargs):
        assert kwargs == {'cause': 'external', 'label': 'before restore'}
        holders = []
        for key in keys:
            try:
                acquired, owner = B.ws_try(key, {**competitor, 'cwd': key})
                assert not acquired and owner['session'] == sid
                holders.append(owner['turn'])
            finally:
                B.ws_release(key, competitor['session'], competitor['turn'])
        assert holders[0] == holders[1]
        raise OSError('pre-restore probe failed')

    monkeypatch.setattr(B, 'probe', fail_probe)
    with pytest.raises(OSError, match='pre-restore probe failed'):
        B.restore(sid, 0)
    assert not B._ws_all()


def test_restore_keeps_later_roots_untracked_files_and_session_outputs(sess, proj, tmp_path):
    sid = sess['id']
    added = tmp_path / 'added'
    added.mkdir()
    baseline_file = added / 'baseline.txt'
    baseline_file.write_bytes(b'added root')
    B.patch_session(sid, {'roots': [B.norm_path(proj), B.norm_path(added)]})
    added_later = added / 'new.txt'
    added_later.write_bytes(b'created after the root was added')
    tracked = proj / 'tracked.txt'
    tracked.write_bytes(b'known to the board')
    B.manual_step(sid, 'track new files')
    external = proj / 'external.txt'
    external.write_bytes(b'not yet observed')
    original = proj / 'a.txt'
    original.write_bytes(b'changed')
    B.add_seat(sid, {'id': 'writer', 'harness': 'fake-text'})
    turn = B.start_turn(sid, 'writer', text=directive(reply='ok', artifact={'name': 'out.txt', 'content': 'keep'}))
    artifact = B.sdir(sid) / 'turns' / turn['id'] / 'out' / 'out.txt'
    # Create the untracked file after the turn's external probes.
    untracked = proj / 'untracked.txt'
    untracked.write_bytes(b'keep untracked')
    restored = B.restore(sid, 0)
    assert original.read_bytes() == b'alpha v1'
    assert B.norm_path(tracked) in restored['deleted'] and not tracked.exists()
    assert baseline_file.is_file() and added_later.is_file()
    assert artifact.read_bytes() == b'keep' and untracked.read_bytes() == b'keep untracked'
    assert external.exists() is False  # the turn recorded this file before restore
    B.restore(sid, 0)
    assert untracked.read_bytes() == b'keep untracked'


def test_stream_does_not_repeat_text_sent_as_its_own_payload_after_a_thinking_block():
    # What claude -p --include-partial-messages really sends: one assistant payload per finished block, each numbered
    # from 0, while the stream numbered the text block 1 (the thinking block was 0). The reply must show once.
    parser = B.make_parser({'parser': 'claude-stream'})

    def stream(event, **data):
        return {'type': 'stream_event', 'event': {'type': event, **data}}

    events = [stream('message_start'),
              stream('content_block_delta', index=0, delta={'type': 'thinking_delta', 'thinking': 'plan'}),
              stream('content_block_stop', index=0), assistant(('thinking', 'plan')),
              stream('content_block_delta', index=1, delta={'type': 'text_delta', 'text': 'Look first '}),
              stream('content_block_delta', index=1, delta={'type': 'text_delta', 'text': '(read only).'}),
              stream('content_block_stop', index=1), assistant(('text', 'Look first (read only).'))]
    texts = [item for event in events for item in parser.feed(event) if item[0] in ('text', 'thinking')]
    assert texts == [('thinking', 'plan', {'delta': True}), ('text', 'Look first ', {'delta': True}),
                     ('text', '(read only).', {'delta': True})]
