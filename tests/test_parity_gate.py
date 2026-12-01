import importlib.util
import io
import json
from pathlib import Path
import subprocess

import pytest


def module(name):
    file = Path(__file__).resolve().parents[1] / 'tools' / (name + '.py')
    spec = importlib.util.spec_from_file_location(name, file)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def side(reason=None, error=None):
    t = {'status':'done','reply_seq':2,'argv':['<FAKE>']}
    if reason is not None:
        t['trigger_reason'] = reason
    return {'error':error,'files':['turns/t-1/turn.json'],'data':{'turns/t-1/turn.json':t}}


def test_compatibility_exception_is_field_and_value_specific():
    p = module('parity')
    assert p.compare('plain-reply', side(), side('human'), {})
    with pytest.raises(ValueError, match='trigger_reason'):
        p.compare('plain-reply', side(), side('queue'), {})
    changed = side('human')
    changed['data']['turns/t-1/turn.json']['model'] = 'other'
    assert not p.compare('plain-reply', side(), changed, {})
    with pytest.raises(ValueError, match='timeout'):
        p.compare('plain-reply', side(error='timeout'), side(error='timeout'), {})


@pytest.mark.parametrize(('rc','out','expected'), [(0,'PARITY 12/12 same',(True,False)),
    (1,'PARITY 0/12 same',(False,True)), (2,'PARITY ERROR bad scenario',(False,False)),
    (0,'no summary',(False,False)), (0,'PARITY 0/0 same',(False,False)),
    (1,'PARITY 2/4 same',(False,False)), (0,'PARITY 0/12 same',(False,False)), (1,'traceback',(False,False))])
def test_gate_reports_only_completed_comparisons(monkeypatch, rc, out, expected):
    gate = module('gate')
    monkeypatch.setattr(gate.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess([], rc, out, ''))
    assert gate.run_parity()[:2] == expected


def test_normalization_respects_path_boundaries(tmp_path):
    p = module('parity_side')
    root = tmp_path / 'project'
    paths = [str(root/'board.py'), str(tmp_path/'project-v2'/'board.py'), str(p.ROOT/'tests'/'fake_harness.py')]
    norm = p.normalize(paths, tmp_path/'hub', tmp_path/'proj', root, 'session-id')
    assert norm == ['<ROOT>' + paths[0][len(str(root)):], paths[1], '<FAKE>']


@pytest.mark.parametrize('card', ['R2b', 'R6-01'])
def test_gate_keeps_the_complete_seat_card_id(monkeypatch, card):
    gate = module('gate')
    selected = []
    def record(card_id, commit):
        selected.append((card_id, commit))
        return False, 'FAIL'
    monkeypatch.setattr(gate, 'gate', record)
    monkeypatch.setattr(gate.sys, 'argv', ['gate.py'])
    prompt = io.TextIOWrapper(io.BytesIO(f'GATE:R1 then GATE:{card}'.encode()))
    monkeypatch.setattr(gate.sys, 'stdin', prompt)
    assert gate.main() == 0  # seat protocol: the returned report carries the decision
    assert selected == [(card, True)]


@pytest.mark.parametrize(('rc', 'outer_ok', 'suite_ok', 'expected'), [
    (7, True, True, False), (0, False, True, False), (0, True, False, False), (0, True, True, True),
])
def test_desktop_gate_checks_process_and_report(monkeypatch, rc, outer_ok, suite_ok, expected):
    gate = module('gate')
    report = {'ok': outer_ok, 'selftest': {'ok': suite_ok, 'checks': [{'name': 'sample', 'ok': True}]}}
    result = subprocess.CompletedProcess([], rc, json.dumps(report), '')
    monkeypatch.setattr(gate.subprocess, 'run', lambda *args, **kwargs: result)
    assert gate.run_selftest()[0] is expected


def test_desktop_gate_accepts_legacy_flat_report(monkeypatch):
    gate = module('gate')
    result = subprocess.CompletedProcess([], 0, '{"checks":[{"name":"old","ok":true}]}', '')
    monkeypatch.setattr(gate.subprocess, 'run', lambda *args, **kwargs: result)
    assert gate.run_selftest() == (True, '1 checks passed')


def test_desktop_gate_rejects_a_missing_or_duplicate_named_check(monkeypatch):
    gate = module('gate')
    result = subprocess.CompletedProcess([], 0, '{"checks":[{"name":"open","ok":true},{"name":"open","ok":true}]}', '')
    monkeypatch.setattr(gate.subprocess, 'run', lambda *args, **kwargs: result)
    assert gate.run_selftest(expected=['open', 'resume'])[0] is False


def test_gate_tests_and_commits_only_the_frozen_tree(tmp_path, monkeypatch):
    gate = module('gate')
    repo, cards = tmp_path / 'repo', tmp_path / 'cards'
    repo.mkdir()
    cards.mkdir()
    (repo / 'tools').mkdir()
    (repo / 'tools' / 'contract_dump.py').write_text("import sys\nsys.stdout.buffer.write(b'contract\\n')")
    (repo / 'CONTRACT.md').write_bytes(b'contract\n')
    (repo / 'delivery.txt').write_text('baseline')
    for args in [('init', '-q'), ('config', 'user.name', 'test'), ('config', 'user.email', 'test@local'),
                 ('add', '.'), ('commit', '-qm', 'original')]:
        subprocess.run(['git', *args], cwd=repo, check=True)
    (cards / 'R6.md').write_text('# Acceptance\ngate-allow: delivery.txt\n', encoding='utf-8')
    monkeypatch.setattr(gate, 'ROOT', repo)
    monkeypatch.setattr(gate, 'CARDS', cards)
    edited = repo / 'delivery.txt'
    edited.write_text('candidate')
    def change_during_test(snapshot):
        assert snapshot != repo and (snapshot / edited.name).read_text() == 'candidate'
        edited.write_text('edited during test')
        return True, 'checks ran'
    monkeypatch.setattr(gate, 'run_pytest', change_during_test)
    ok, report = gate.gate('R6', True)
    assert not ok and 'candidate changed' in report
    assert gate.checked_git('show', 'HEAD:delivery.txt') == 'baseline'
    monkeypatch.setattr(gate, 'run_pytest', lambda snapshot: (True, 'checks ran'))
    ok, report = gate.gate('R6', True)
    assert ok, report
    assert gate.checked_git('show', 'HEAD:delivery.txt') == 'edited during test'
    assert not gate.changed_files()
