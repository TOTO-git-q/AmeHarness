"""One business packet may start once. Progress and evidence review never start a model."""
import json
from pathlib import Path
import sys

import pytest


def test_one_dispatch_validates_numbered_evidence_and_requires_no_progress_reply(tmp_path, monkeypatch):
    pytest.importorskip('jsonschema')
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'construction'))
    import sol
    import work_packet as work
    check = {'environment': 'local', 'observe': 'evidence contains checked result'}
    job = dict(scope='read', deliver='inspect the result', inputs=['SSOT.md'], model='gpt-6.2-sol',
               sandbox='read-only', checks={'verify': check})
    plan = tmp_path / 'plan.json'
    sol.write_json(plan, dict(source='SSOT', candidate='fixed', goal='verify', jobs={'job': job}))
    args = ['sol.py', '', str(plan), 'job', '--evidence-root', str(tmp_path), '--runs', str(tmp_path / 'runs')]
    def invoke(mode, *extra):
        monkeypatch.setattr(sys, 'argv', [args[0], mode, *args[2:], *extra])
        return sol.main()
    assert invoke('prepare') == 0
    folder, = (tmp_path / 'runs').iterdir()
    packet = work.read_json(folder / 'packet.json')
    (tmp_path / 'check.log').write_text('result observed')
    receipt = work.template(packet)
    receipt.update(result='checked')
    receipt['checks']['verify'].update(observed='result observed', outcome='pass', command='read check.log',
                                      exit_code=0, file='check.log', sha256=work.file_digest(tmp_path / 'check.log'))
    calls = []
    def execute(argv, **kwargs):
        calls.append(argv)
        assert argv[argv.index('--output-schema') + 1] == str(folder / 'receipt.schema.json')
        assert json.loads(kwargs['input'])['packet'] == packet
        sol.write_json(Path(argv[argv.index('--output-last-message') + 1]), receipt)
        return sol.subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(sol.shutil, 'which', lambda _: 'codex')
    monkeypatch.setattr(sol.subprocess, 'run', execute)
    event = tmp_path / 'event.json'
    sol.write_json(event, dict(job_id='job', packet_id=packet['packet_id'], kind='progress', detail='reading'))
    assert invoke('event', '--message', str(event)) == 0 and not calls
    assert invoke('run') == 0
    with pytest.raises(FileExistsError):
        invoke('run')
    assert len(calls) == 1
    (tmp_path / 'check.log').write_text('changed')
    assert invoke('receive', '--message', str(folder / 'receipt.json')) == 1
    assert len(calls) == 1
