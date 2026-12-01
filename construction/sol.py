"""Issue a checked packet once, stream its CLI events to disk, and verify the final receipt."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess

import jsonschema
import work_packet as work


def closed(fields):
    return dict(type='object', properties=fields, required=list(fields), additionalProperties=False)


def receipt_schema(packet):
    text = {'type': 'string'}
    check = closed(dict(environment=text, observed=text, outcome={'enum': ['pass', 'fail', 'unverified'], 'type': 'string'},
                        command=text, exit_code={'type': ['integer', 'null']}, file=text, sha256=text))
    return closed(dict(job_id={'type': 'string', 'enum': [packet['job_id']]},
                       packet_id={'type': 'string', 'enum': [packet['packet_id']]}, result=text,
                       limitations={'type': 'array', 'items': text},
                       checks=closed({key: check for key in packet['assignment']['checks']})))


def coordination_schema(packet):
    return closed(dict(job_id={'type': 'string', 'enum': [packet['job_id']]},
                       packet_id={'type': 'string', 'enum': [packet['packet_id']]},
                       kind={'type': 'string', 'enum': ['progress', 'question', 'blocked', 'scope_change', 'decision']},
                       detail={'type': 'string', 'minLength': 1}))


def write_json(path, data):
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['prepare', 'run', 'receive', 'event'])
    parser.add_argument('plan', type=Path)
    parser.add_argument('job')
    parser.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--evidence-root', type=Path, required=True)
    parser.add_argument('--runs', type=Path, required=True)
    parser.add_argument('--message', type=Path, help='JSON receipt or coordination event for receive/event')
    parser.add_argument('--receipt', action='append', type=Path, default=[])
    parser.add_argument('--approvals', type=Path, help='Reviewed upstream job IDs mapped to exact receipt fingerprints')
    args = parser.parse_args()
    plan = work.load_plan(args.plan)
    evidence = args.evidence_root.resolve()
    _, packets = work.reconcile(plan, args.receipt, evidence, work.read_json(args.approvals) if args.approvals else {})
    if args.job not in packets:
        raise ValueError('unknown job or dependency awaiting verified receipt')
    packet = packets[args.job]
    job = packet['assignment']
    work.string(job.get('model'), 'model')
    if job.get('sandbox') not in ('read-only', 'workspace-write'):
        raise ValueError('job sandbox must be read-only or workspace-write')
    out = args.runs.resolve() / packet['packet_id']
    out.mkdir(parents=True, exist_ok=True)
    schema = receipt_schema(packet)
    if args.mode == 'event':
        event = work.read_json(args.message)
        jsonschema.validate(event, coordination_schema(packet))
        with (out / 'coordination.jsonl').open('a', encoding='utf-8') as f:
            f.write(json.dumps(event, ensure_ascii=False) + '\n')
        print(json.dumps({'logged': event['kind'], 'requires_decision': event['kind'] in ('blocked', 'scope_change')}))
        return 0
    write_json(out / 'packet.json', packet)
    write_json(out / 'receipt.schema.json', schema)
    if args.mode == 'prepare':
        print(out)
        return 0
    if args.mode == 'run':
        cli = shutil.which('codex.exe' if os.name == 'nt' else 'codex')
        if not cli:
            raise ValueError('Codex CLI unavailable')
        # Exclusive creation prevents double dispatch across concurrent controllers or a restart.
        with (out / 'dispatch.json').open('x', encoding='utf-8') as f:
            json.dump({'packet_id': packet['packet_id'], 'model': job['model']}, f)
        command = [cli, '-a', 'never', 'exec', '--model', job['model'], '--sandbox', job['sandbox'],
                   '--json', '--output-schema', str(out / 'receipt.schema.json'),
                   '--output-last-message', str(out / 'receipt.json'), '-']
        prompt = dict(packet=packet, evidence_root=str(evidence),
                      instructions='Carry out this assignment once. Log ordinary progress locally. Return the final receipt matching the supplied output schema. List blockers and unverified work honestly. Do not delegate or send progress messages to the coordinator.')
        with (out / 'events.jsonl').open('wb') as events, (out / 'stderr.log').open('wb') as errors:
            result = subprocess.run(command, cwd=args.repo.resolve(), input=json.dumps(prompt).encode(),
                                    stdout=events, stderr=errors)
        write_json(out / 'exit.json', {'exit_code': result.returncode})
        if result.returncode:
            return result.returncode
        path = out / 'receipt.json'
    else:
        path = args.message
    if path is None:
        raise ValueError('receive requires --message')
    receipt = work.read_json(path)
    jsonschema.validate(receipt, schema)
    issues = work.assess(packet, receipt, evidence)
    summary = {'job_id': args.job, 'packet_id': packet['packet_id'], 'receipt_id': work.fingerprint(receipt),
               'state': 'needs_evidence' if issues else 'ready_for_review', 'issues': issues}
    write_json(out / 'review.json', summary)
    if args.mode == 'receive':
        write_json(out / 'received.json', receipt)
    print(json.dumps(summary, ensure_ascii=False))
    return int(bool(issues))


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, jsonschema.ValidationError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        raise SystemExit(2)
