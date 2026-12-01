"""Prepare a worker packet and reconcile returned evidence. Python 3.8+, stdlib only."""
import argparse
import hashlib
import json
import sys
from pathlib import Path


def mapping(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label}: expected an object")
    return value


def string(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}: expected non-empty text")
    return value


def strings(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label}: expected an array")
    return [string(item, label) for item in value]


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path):
    return mapping(json.loads(path.read_text(encoding="utf-8-sig"),
                              object_pairs_hook=unique_object), str(path))


def load_plan(path):
    plan = read_json(path)
    for field in ("goal", "source", "candidate"):
        string(plan.get(field), field)
    jobs = mapping(plan.get("jobs"), "jobs")
    if not jobs:
        raise ValueError("jobs is empty")
    for key, job in jobs.items():
        string(key, "job id")
        mapping(job, key)
        for field in ("deliver", "scope"):
            string(job.get(field), f"{key}.{field}")
        if not strings(job.get("inputs"), f"{key}.inputs"):
            raise ValueError(f"{key}: missing inputs")
        deps = strings(job.get("after", []), f"{key}.after")
        if set(deps) - jobs.keys():
            raise ValueError(f"{key}: unknown predecessor")
        checks = mapping(job.get("checks"), f"{key}.checks")
        if not checks:
            raise ValueError(f"{key}: missing acceptance criteria")
        for name, spec in checks.items():
            string(name, "check id")
            mapping(spec, name)
            for field in ("environment", "observe"):
                string(spec.get(field), f"{key}.{name}.{field}")
    return plan


def fingerprint(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def packet(plan, job_id, predecessors):
    job = plan["jobs"][job_id]
    data = {k: plan[k] for k in ("source", "goal", "candidate")}
    data.update(job_id=job_id, assignment=job, predecessors=predecessors)
    data["packet_id"] = fingerprint(data)
    return data


def template(data):
    return dict(job_id=data["job_id"], packet_id=data["packet_id"], result="",
                limitations=[], checks={key: dict(environment=spec["environment"],
                observed="", outcome="unverified", command="", exit_code=None,
                file="", sha256="") for key, spec in data["assignment"]["checks"].items()})


def file_digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def assess(data, receipt, root):
    issues = []
    if receipt.get("packet_id") != data["packet_id"]:
        return ["receipt belongs to a different assignment, candidate or predecessor result"]
    string(receipt.get("result"), "result")
    strings(receipt.get("limitations"), "limitations")
    returned = mapping(receipt.get("checks"), "receipt.checks")
    for key, spec in data["assignment"]["checks"].items():
        check = returned.get(key)
        if not isinstance(check, dict):
            issues.append(f"{key}: missing result")
            continue
        if check.get("outcome") != "pass":
            issues.append(f"{key}: {check.get('outcome', 'unverified')}")
            continue
        if check.get("environment") != spec["environment"]:
            issues.append(f"{key}: wrong environment")
        if type(check.get("exit_code")) is not int or check["exit_code"] != 0:
            issues.append(f"{key}: unsuccessful or missing exit status")
        for field in ("command", "observed", "file", "sha256"):
            string(check.get(field), f"{key}.{field}")
        relative = Path(check["file"])
        path = (root / relative).resolve()
        if relative.is_absolute() or root not in path.parents:
            issues.append(f"{key}: evidence must be inside evidence root")
        elif not path.is_file() or path.stat().st_size == 0:
            issues.append(f"{key}: evidence missing or empty")
        elif file_digest(path) != check["sha256"].lower():
            issues.append(f"{key}: evidence content changed")
    if returned.keys() - data["assignment"]["checks"].keys():
        issues.append("unexpected check id; match results to the issued criteria")
    return issues


def reconcile(plan, paths, root, approvals):
    jobs = plan["jobs"]
    receipts = {}
    for path in paths:
        row = read_json(path)
        key = string(row.get("job_id"), "receipt.job_id")
        if key not in jobs or key in receipts:
            raise ValueError(f"unknown or duplicate receipt: {key}")
        receipts[key] = row
    if approvals.keys() - jobs.keys():
        raise ValueError("approval names an unknown job")
    states, packets, accepted = {}, {}, {}
    while len(states) < len(jobs):
        before = len(states)
        for key, job in jobs.items():
            if key in states or any(dep not in states for dep in job.get("after", [])):
                continue
            deps = job.get("after", [])
            waiting = [dep for dep in deps if dep not in accepted]
            if waiting:
                states[key] = dict(status="waiting", needs=waiting)
                continue
            data = packet(plan, key, {dep: accepted[dep] for dep in deps})
            packets[key] = data
            if key not in receipts:
                states[key] = dict(status="ready_to_assign")
                continue
            try:
                issues = assess(data, receipts[key], root)
            except (ValueError, OSError) as exc:
                issues = [str(exc)]
            if issues:
                states[key] = dict(status="needs_evidence", issues=issues)
            else:
                digest = fingerprint(receipts[key])
                status = "ready_for_review"
                if key in approvals:
                    if approvals[key] != digest:
                        raise ValueError(f"{key}: approval digest does not match this receipt")
                    accepted[key] = receipts[key]
                    status = "reviewed"
                states[key] = dict(status=status, receipt_id=digest, result=receipts[key]["result"],
                                   limitations=receipts[key]["limitations"])
        if len(states) == before:
            raise ValueError("cycle in job dependencies")
    return states, packets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    for name in ("dispatch", "review"):
        cmd = commands.add_parser(name)
        cmd.add_argument("plan", type=Path)
        if name == "dispatch":
            cmd.add_argument("job")
        cmd.add_argument("--receipt", type=Path, action="append", default=[])
        cmd.add_argument("--accept", action="append", default=[], metavar="JOB=RECEIPT_ID",
                         help="Coordinator has reviewed this exact receipt")
        cmd.add_argument("--evidence-root", type=Path,
                         help="Root for relative evidence paths (default: plan's directory)")
    args = parser.parse_args()
    try:
        plan = load_plan(args.plan)
        root = (args.evidence_root or args.plan.parent).resolve()
        approvals = {}
        for item in args.accept:
            key, sep, digest = item.partition("=")
            if not sep or not digest or key in approvals:
                raise ValueError("--accept expects a unique JOB=RECEIPT_ID")
            approvals[key] = digest
        states, packets = reconcile(plan, args.receipt, root, approvals)
        if args.mode == "review":
            output = {"jobs": states}
            code = int(any(v["status"] != "reviewed" for v in states.values()))
        else:
            if args.job not in states:
                raise ValueError(f"unknown job: {args.job}")
            state = states[args.job]
            if state["status"] == "waiting":
                output = state
                code = 1
            else:
                data = packets[args.job]
                output = {"input": data, "return_template": template(data)}
                code = 0
    except (ValueError, OSError) as exc:
        output, code = {"error": str(exc)}, 2
    sys.stdout.buffer.write((json.dumps(output, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
