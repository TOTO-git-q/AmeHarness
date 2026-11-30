import importlib.util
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
