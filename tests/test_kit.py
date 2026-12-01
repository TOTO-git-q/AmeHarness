"""§8.0: policy is data (kit/defaults.json + HUB/defaults.json) and prompt wording is template text."""
import json
import re
from pathlib import Path

import board as B
from conftest import ROOT, directive


def test_custom_marker_from_defaults(hub, proj):
    (hub / 'defaults.json').write_text(json.dumps({'markers': {'todo': {'kind': 'todo', 'to': ['*']},
                                                               'pin': None}}), encoding='utf-8')
    sid = B.create_session('m', str(proj))['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-text'})
    t = B.start_turn(sid, 'sol', text=directive(reply='ok\n[todo] buy milk\n[worklog] kept\n[pin] not a marker now'))
    log = B.get_log(sid)
    todo = next(e for e in log if e['kind'] == 'todo')
    assert todo['text'] == 'buy milk' and todo['to'] == ['*'] and todo['from'] == 'sol'
    assert todo['data'] == {'turn': t['id'], 'live': True}
    assert [e['text'] for e in log if e['kind'] == 'worklog'] == ['kept']  # merged over the kit markers
    assert not [e for e in log if e['kind'] == 'pin']  # null removed it
    assert set(B.marker_specs(B.load_session(sid))) == {'worklog', 'ask', 'propose', 'todo'}


def test_session_markers_override(sess):
    sid = sess['id']
    B.patch_session(sid, {'markers': {'note': {'kind': 'note'}}})
    assert 'note' in B.marker_specs(B.load_session(sid))
    assert B.extract_markers('[note] hi\n[NOTE] caps', B.marker_specs(B.load_session(sid)))[:2] == [
        ('note', 'hi'), ('note', 'caps')]


def test_prompt_templates_are_data(hub, sess):
    sid = sess['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    B.post_entry(sid, {'kind': 'pin', 'text': 'PIN-X'})
    B.post_entry(sid, {'to': ['sol'], 'text': 'WORK-Y'})
    p = B.preview(sid, 'sol')['prompt']
    assert '## Pins' in p and '## 待你回应' in p and '- sol · fake-claude · write' in p
    assert '#2 you → sol：WORK-Y' in p
    (hub / 'prompt.fresh.md').write_text('<<{{me}}>>\n{{#pins}}P: {{pins}}{{/pins}}\n{{#discussion}}D{{/discussion}}\n'
                                         'TODO: {{pending}}\n', encoding='utf-8')
    p = B.preview(sid, 'sol')['prompt']
    assert p.startswith('<<sol>>\nP: #1') and 'TODO: #2' in p and 'WORK-Y' in p
    for old in ('## Pins', '## 待你回应', '## 相关讨论', '在场席位', '| 席位'):
        assert old not in p
    assert '\nD\n' not in p  # empty section dropped
    B.start_turn(sid, 'sol', text=directive(reply='x'))
    (hub / 'prompt.resume.md').write_text('NEW>> {{new}}', encoding='utf-8')
    B.post_entry(sid, {'kind': 'pin', 'text': 'PIN-Z'})
    p = B.preview(sid, 'sol', text='more')['prompt']
    assert p.startswith('NEW>> #') and '## Pins 变动' not in p and 'PIN-Z' not in p


def test_render_formats_are_data(hub, proj):
    (hub / 'defaults.json').write_text(json.dumps({'prompt': {'formats': {'entry': '[{seq}] {from}: {text}{re}',
                                                                          're': ' <- {re}'}}}), encoding='utf-8')
    sid = B.create_session('f', str(proj))['id']
    B.add_seat(sid, {'id': 'sol', 'harness': 'fake-claude'})
    a = B.post_entry(sid, {'to': ['sol'], 'text': 'one', 'refs': [{'path': B.norm_path(proj / 'a.txt'),
                                                                   'locator': 'L1', 'excerpt': 'alpha'}]})
    B.post_entry(sid, {'to': ['sol'], 're': a['seq'], 'text': 'two'})
    p = B.preview(sid, 'sol')['prompt']
    assert '[1] you: one\n  ↳ a.txt @ L1 「alpha」' in p and '[2] you: two <- 1' in p  # other keys still from kit


def test_render_template_rules():
    order = ('a', 'b', 'c')
    assert B.render_template('', {'a': 'A', 'b': '', 'c': 'C'}, order) == 'A\n\nC'  # no template: blank-line join
    tpl = 'X {{a}}\n\n{{#b}}\n## B\n\n{{b}}\n{{/b}}\n\n\n{{c}}\n'
    assert B.render_template(tpl, {'a': '1', 'b': '', 'c': '3'}, order) == 'X 1\n\n3'
    assert B.render_template(tpl, {'a': '1', 'b': 'two\n\n\n\nlines', 'c': ''}, order) == \
        'X 1\n\n## B\n\ntwo\n\n\n\nlines'  # board content is never re-flowed
    assert B.render_template('{{a}} {{zzz}}', {'a': '{{b}}', 'b': 'no'}, order) == '{{b}}'


def test_defaults_copied_at_creation_then_session_wins(hub, proj):
    sess = B.create_session('d', str(proj))
    kit = json.loads((ROOT / 'kit' / 'defaults.json').read_text(encoding='utf-8'))
    for k in ('trust', 'probe', 'prompt', 'auto'):
        assert sess[k] == kit[k]
    (hub / 'defaults.json').write_text(json.dumps({'auto': {'max_hops': 2}, 'seat': {'scope': 'all'}}),
                                       encoding='utf-8')
    assert B.load_session(sess['id'])['auto']['max_hops'] == 8  # already copied
    assert B.add_seat(sess['id'], {'id': 's', 'harness': 'fake-claude'})['scope'] == 'all'
    assert B.create_session('d2', str(proj))['auto'] == {'relay': True, 'max_hops': 2}


KERNEL_FILES = ('board.py', 'hub_server.py', *sorted(str(p.relative_to(ROOT)).replace('\\', '/') for p in (ROOT / 'kernel').glob('*.py')))
NAMES = ['claude', 'codex', 'agy', 'gemini', 'gpt', 'opus', 'sonnet', 'haiku', 'fable']
WORDING = ('## Pins', '待你回应', '相关讨论', '（回 #', '「', '↳', '席位')
PROMPT_FUNCS = ('build_prompt', 'render_entry', 'render_ref', 'roster', 'render_template', 'formats_of')


def _lens_ids():
    ids = {p.name for p in (ROOT / 'lenses').iterdir() if p.is_dir() and not p.name.startswith('_')}
    for f in (ROOT / 'lenses').glob('*/lens.json'):
        ids.add(str(json.loads(f.read_text(encoding='utf-8')).get('id') or f.parent.name))
    return sorted(ids)


def _role_names():
    """Seat ids / labels used as roles by the bundled demo and samples (data, never kernel branches)."""
    out = set()
    for f in list((ROOT / 'demo').glob('*.py')) + list((ROOT / 'samples').rglob('*.json')):
        out.update(re.findall(r"'id':\s*'([a-z][a-z0-9_-]{2,})'", f.read_text(encoding='utf-8', errors='replace')))
    return sorted(out - {'you'})


def audit(name, src):
    """Violations of 'mechanism, not policy' in one kernel source (PARSERS dialect names and the contract's default
    data path excepted).  Comments and docstrings are audited too."""
    src = re.sub(r"PARSERS = \{.*?\}\n", '', src)
    src = re.sub(r'class (ClaudeStream|CodexJsonl|AgyStream)', '', src)
    src = src.replace("'.gemini' / 'harness_hub'", '')
    low = src.lower()
    bad = [(name, n) for n in NAMES if n in low]
    bad += [(name, n) for n in _lens_ids() if f"'{n}'" in src or f'"{n}"' in src]
    bad += [(name, n) for n in _role_names() if re.search(rf"""['"]{re.escape(n)}['"]""", src)]
    bad += [(name, h) for h in WORDING if h in src]
    return bad


def test_no_hardcoded_names_in_kernel():
    """Mechanism, not policy: no harness/model/lens/role names, no prompt wording in code — in both kernel files."""
    sizes = {}
    for f in KERNEL_FILES:
        src = (ROOT / f).read_text(encoding='utf-8')
        sizes[f] = len(src)
        assert audit(f, src) == []
    assert sizes['hub_server.py'] > 5000 and sum(v for k, v in sizes.items() if k.startswith('kernel/')) > 50000  # really read both, not an empty stub
    import inspect
    for fn in PROMPT_FUNCS:  # prompt assembly never shortens/marks text itself (clip's '…' is display-only)
        assert 'clip(' not in inspect.getsource(getattr(B, fn)), fn


def test_audit_catches_planted_policy():
    """The audit is not vacuous: each class of violation is caught when planted into the real hub_server.py."""
    src = (ROOT / 'hub_server.py').read_text(encoding='utf-8')
    lens = _lens_ids()[0]
    for plant in ("if seat == 'claude':\n", "M = 'gpt-5'\n", f"L = '{lens}'\n", "H = '## Pins'\n",
                  "x = '（回 #1）'\n"):
        assert audit('hub_server.py', src + plant), plant
    roles = _role_names()
    if roles:
        assert audit('hub_server.py', src + f"if s['id'] == '{roles[0]}': pass\n")


def test_adapters_carry_safe_mode_and_fork():
    ad = json.loads((ROOT / 'kit' / 'adapters.json').read_text(encoding='utf-8'))
    # every Claude tier starts without the person's own setup except "max" (full power, 2026-12-01); same for Codex
    for tier, spec in ad['claude']['access'].items():
        assert ('--safe-mode' in spec['args']) == (tier != 'max'), tier
    for tier, spec in ad['codex']['access'].items():
        assert ('--ignore-user-config' in spec['args']) == (tier != 'max'), tier
    for name in ('claude', 'codex', 'agy'):
        assert set(ad[name]['access']) == set(ad[name]['access_meta']), name
    assert ad['claude']['fork'][-4:] == ['--resume', '{handle}', '--fork-session', '--session-id', '{new_handle}'][1:] \
        or '--fork-session' in ad['claude']['fork']
    assert ['-i', '{image}'] in ad['codex']['new'] and ['-i', '{image}'] in ad['codex']['resume']
    assert ['--add-dir', '{image_dir}'] in ad['claude']['new'] and ['--add-dir', '{image_dir}'] in ad['agy']['resume']
    for name in ('claude', 'codex', 'agy'):
        assert ad[name]['access']['read'].get('lock') == 'shared' and 'lock' not in ad[name]['access']['write']
    assert set(ad['claude']['file_tools']) >= {'Edit', 'Write'}
    assert Path(ROOT / 'kit' / 'prompt.fresh.md').is_file() and Path(ROOT / 'kit' / 'prompt.resume.md').is_file()
