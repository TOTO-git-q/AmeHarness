"""Durable project progression, deterministic heartbeat and read-only meta seats."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import threading
import time
from uuid import uuid4

from . import adapters, config, store, workspace
from .contracts import BoardError, HUMAN, INFLIGHT, INFLIGHT_SQL, now_iso


_SYSTEM = "harness-engine"
_ROLES = {"curator": 7200, "critic": 14400}
_HOOK_OUTPUT_LIMIT = 64 * 1024
_SUCCESS = {"done", "completed", "finished", "ok"}


def _epoch(value=None):
    if value is None:
        return time.time()
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        value = (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("nonfinite timestamp")
    return value


def _stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="microseconds")


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def _session(db, session_id):
    session = store._select_one(db, "SELECT * FROM sessions WHERE id=?", session_id)
    if session is None:
        raise BoardError("session not found", 404)
    return session


def _project(db, project_id, session_id=None):
    project = store._select_one(db, "SELECT * FROM projects WHERE id=?", project_id)
    if project is None or session_id is not None and project["session_id"] != session_id:
        raise BoardError("project not found", 404)
    return project


def _seat(db, session_id, seat_id):
    return store._select_one(db, "SELECT * FROM seats WHERE session_id=? AND id=?", session_id, seat_id)


def _meta_role(seat):
    if seat:
        role = seat.get("meta_role") or seat.get("preset")
        if role in _ROLES and (seat.get("auto_policy") or {}).get("meta"):
            return role
    return None


def _is_meta(seat):
    return bool(seat and (seat.get("auto_policy") or {}).get("meta"))


def create_project(hub_dir, session_id, goal, *, project_id=None, owner_seat=None, acceptance=None,
                   stage=None, max_auto_turns=20, max_retries=5, max_quota_ratio=None, conn=None):
    """Create a project with stable criterion IDs used by gate receipts."""
    if not isinstance(goal, str) or not goal.strip():
        raise BoardError("project goal is required")
    if any(type(n) is not int or n < 0 for n in (max_auto_turns, max_retries)):
        raise BoardError("project budgets must be nonnegative integers")
    if max_quota_ratio is not None and (type(max_quota_ratio) not in (float, int) or not 0 <= max_quota_ratio <= 1):
        raise BoardError("max_quota_ratio must be between zero and one")
    if acceptance is not None and not isinstance(acceptance, (list, tuple)):
        raise BoardError("acceptance must be a list of criteria")
    criteria = [_criterion(value) for value in acceptance or ()]
    if len({item["id"] for item in criteria}) != len(criteria):
        raise BoardError("duplicate acceptance criterion")
    with store.write_transaction(hub_dir, conn=conn) as db:
        session = _session(db, session_id)
        if session["status"] != "active":
            raise BoardError("session archived", 409)
        if project_id is not None and db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
            raise BoardError("project ID already exists", 409)
        owner_seat = owner_seat or session["lead_seat"]
        if _is_meta(_seat(db, session_id, owner_seat)):
            raise BoardError("meta seats cannot own projects", 403)
        return store.create_project(hub_dir, session_id, goal, project_id=project_id, owner_seat=owner_seat,
                                    acceptance=criteria, stage=stage, max_auto_turns=max_auto_turns,
                                    max_retries=max_retries, max_quota_ratio=max_quota_ratio, conn=db)


def _criterion(value):
    if isinstance(value, str):
        value = {"id": value}
    if isinstance(value, dict):
        key = value.get("id") or value.get("criterion_id")
        if isinstance(key, str) and key.strip():
            return {**value, "id": key}
    raise BoardError("acceptance criterion requires an ID")


def get_project(hub_dir, project_id, *, session_id=None, conn=None):
    with store._read_snapshot(hub_dir, conn) as db:
        project = _project(db, project_id, session_id)
        gates = _project_gates(db, project)
        final = _final_turn(db, project)
    captures = {}
    views = [_gate_view(hub_dir, gate, project, final, captures) for gate in gates]
    latest = {gate["criterion_id"]: gate for gate in views if gate["attempt_id"] == (final or {}).get("attempt_id")}
    project["gate_evidence"] = views
    project["stale"] = any(gate["stale"] for gate in latest.values())
    if project["checkpoint"] is not None:
        project["checkpoint"]["gate_evidence"] = views
        project["checkpoint"]["stale"] = project["stale"]
    return project


def _set_paused(hub_dir, project_id, paused, session_id, conn):
    with store.write_transaction(hub_dir, conn=conn) as db:
        project = _project(db, project_id, session_id)
        if project["status"] != "active":
            raise BoardError("project is not active", 409)
        if project["paused"] != paused:
            reason = "project_paused" if paused else None
            db.execute("UPDATE projects SET paused=?, blocked_reason=?, updated_at=? WHERE id=?",
                       (paused, reason, now_iso(), project_id))
            db.execute("UPDATE turn_queue SET blocked_reason=? WHERE project_id=?", (reason, project_id))
            db.execute("UPDATE wakes SET blocked_reason=? WHERE project_id=? AND status='pending'", (reason, project_id))
            store._defer_projection(db, hub_dir, project["session_id"])
        return _project(db, project_id)


def pause_project(hub_dir, project_id, *, session_id=None, conn=None):
    return _set_paused(hub_dir, project_id, True, session_id, conn)


def resume_project(hub_dir, project_id, *, session_id=None, conn=None):
    """Unpause the project and reclaim queued work on idle seats."""
    with store.write_transaction(hub_dir, conn=conn) as db:
        project = _set_paused(hub_dir, project_id, False, session_id, db)
        sid = project["session_id"]
        promoted = reconcile_paused_queues(hub_dir, sid, project_id=project_id, conn=db)
        project = _project(db, project_id, sid)
    if conn is None and promoted:
        from . import runner

        for admission in promoted:
            runner.spawn_admitted(hub_dir, sid, admission)
    return {**project, "promoted": promoted}


def reconcile_paused_queues(root, sid, *, project_id=None, conn=None) -> list[dict]:
    """Reclaim idle project queues in FIFO order without replaying a delivery."""
    with store.write_transaction(root, conn=conn) as db:
        if project_id is not None:
            _project(db, project_id, sid)
        if _session(db, sid)["status"] != "active":
            return []
        queues = store._queue_by_seat(db, sid)
        promoted = []
        for seat, items in queues.items():
            head = items[0]["project_id"]
            if head is not None and (project_id is None or head == project_id):
                admission = store.promote_queue(root, sid, seat, conn=db, project_id=head)
                if admission:
                    promoted.append(admission)
        return promoted


def record_checkpoint(hub_dir, project_id, checkpoint, *, stage=None, owner_seat=None,
                      expected_version=None, session_id=None, conn=None):
    """Merge progress fields into the current checkpoint using optional compare-and-swap."""
    if not isinstance(checkpoint, dict):
        raise BoardError("checkpoint must be an object")
    with store.write_transaction(hub_dir, conn=conn) as db:
        project = _project(db, project_id, session_id)
        if expected_version is not None and project["checkpoint_version"] != expected_version:
            raise BoardError("checkpoint version changed", 409, checkpoint_version=project["checkpoint_version"])
        if owner_seat is not None:
            seat = _seat(db, project["session_id"], owner_seat)
            if seat is None or _is_meta(seat):
                raise BoardError("project owner must be an ordinary session seat")
        previous = project["checkpoint"] or {}
        content = {**previous, **checkpoint, "goal": project["goal"],
                   "acceptance": project["acceptance"], "stage": project["stage"] if stage is None else stage,
                   "owner_seat": project["owner_seat"] if owner_seat is None else owner_seat}
        gates = store._select_all(db, "SELECT id, criterion_id, attempt_id, command, cwd, exit_code, passed, "
                                  "content_sha256, verified_execution, checkpoint_version, stale, git_commit FROM gate_evidence "
                                  "WHERE project_id=? ORDER BY created_at, rowid", project_id)
        content["gate_evidence"] = gates
        last = content.get("last_turn")
        attempt = last.get("attempt_id") if isinstance(last, dict) else None
        latest = {gate["criterion_id"]: gate for gate in gates if gate["attempt_id"] == attempt}
        content["gate_summary"] = [
            {"criterion_id": gate["criterion_id"], "passed": bool(gate["passed"]),
             "verified_execution": True, "head_commit": gate["git_commit"]}
            for gate in latest.values() if gate["verified_execution"]
        ]
        if content == previous:
            return project
        metadata = {"gate_evidence", "gate_summary"}
        changed = any(key not in previous or previous[key] != content[key] for key in content.keys() - metadata)
        db.execute("UPDATE projects SET checkpoint_version=checkpoint_version+?, checkpoint_json=?, "
                   "stage=?, owner_seat=?, updated_at=? WHERE id=?",
                   (int(changed), store.dumps(content), content["stage"], content["owner_seat"], now_iso(), project_id))
        return _project(db, project_id)


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=15, check=False)


def _gate_git(cwd):
    try:
        root = _git(cwd, "rev-parse", "--show-toplevel")
    except FileNotFoundError:
        if any(os.path.lexists(parent / ".git") for parent in (cwd, *cwd.parents)):
            raise BoardError("git is required to fingerprint this workspace", 409) from None
        return cwd, None, b""
    if root.returncode:
        if b"not a git repository" in root.stderr:
            return cwd, None, b""
        raise BoardError("could not identify the gate repository", 409)
    root = Path(os.fsdecode(root.stdout.rstrip(b"\r\n"))).resolve()
    head = _git(root, "rev-parse", "--verify", "HEAD")
    index = _git(root, "ls-files", "--stage", "-z")
    if index.returncode or head.returncode and _git(root, "symbolic-ref", "-q", "HEAD").returncode:
        raise BoardError("could not fingerprint the gate repository", 409)
    return root, head.stdout.decode("ascii").strip() or None, index.stdout


def _gate_paths(root, ignore, hub_dir):
    """Watch lexical paths so changing an alias is observable even when both targets exist."""
    def unreadable(error):
        raise BoardError("gate input directory could not be read", 409, path=error.filename) from error

    hub_key = workspace.ws_key(hub_dir)
    for current, directories, filenames in os.walk(config.native_path(root), onerror=unreadable):
        for name in directories[:]:
            path = Path(workspace._ordinary_path(os.path.join(current, name)))
            if workspace._ignored(name, True, ignore) or workspace.ws_key(path) == hub_key:
                directories.remove(name)
            elif path.is_symlink() or path.is_junction():
                directories.remove(name)
                yield path
        for name in filenames:
            if not workspace._ignored(name, False, ignore):
                yield Path(workspace._ordinary_path(os.path.join(current, name)))


def capture_gate_inputs(hub_dir, cwd, *, inputs=(), ignore=None):
    """Fingerprint the repository/workspace and any explicit extra inputs before running a gate."""
    cwd = Path(cwd).resolve()
    if not cwd.is_dir():
        raise BoardError("gate workspace is unavailable", 409)
    root, commit, index = _gate_git(cwd)
    hub_dir = config.hub(hub_dir)
    if ignore is None:
        defaults = config.load_defaults(hub_dir)
        ignore = sorted(set(defaults.get("probe", {}).get("ignore", []) + defaults.get("rail", {}).get("ignore", [])))
    if isinstance(inputs, (str, os.PathLike)):
        inputs = [inputs]
    explicit = sorted({str(Path(cwd, path).absolute()) for path in inputs})
    paths = set(_gate_paths(root, [".git", *ignore], hub_dir))
    for path in map(Path, explicit):
        paths.add(path)
        if path.is_dir():
            paths.update(_gate_paths(path.resolve(), [".git"], hub_dir))
    for entry in index.split(b"\0"):
        if entry:
            paths.add(root / os.fsdecode(entry.split(b"\t", 1)[1]))
    manifest = {}
    for path in sorted(paths):
        native = config.native_path(path)
        if native.is_symlink() or native.is_junction():
            target = os.readlink(native)
            manifest[str(path)] = {"link": target}
            if native.is_dir():
                continue
        elif native.is_dir():
            continue
        if not native.exists():
            manifest.setdefault(str(path), None)
            continue
        snapshot = workspace._file_snapshot(path)
        if snapshot is None:
            raise BoardError("gate input changed during capture or could not be read", 409, path=str(path))
        manifest[str(path)] = {**(manifest.get(str(path)) or {}), "sha256": snapshot[1],
                               "mode": snapshot[0].st_mode & 0o777}
    if _gate_git(cwd) != (root, commit, index):
        raise BoardError("git state changed during gate capture", 409)
    snapshot = {"cwd": str(cwd), "root": str(root), "git_commit": commit, "inputs": explicit,
                "ignore": list(ignore), "index_sha256": hashlib.sha256(index).hexdigest(), "files": manifest}
    return {"input_manifest": snapshot, "content_sha256": _digest(snapshot)}


def record_gate_evidence(hub_dir, project_id, criterion_id, command, exit_code, cwd, *,
                         evidence_id=None, attempt_id=None, inputs=(), output_tail="", passed=None,
                         input_manifest=None, content_sha256=None, git_commit=None, session_id=None):
    """Insert immutable evidence. Supply the pre-command capture to detect edits during the gate."""
    if (type(exit_code) is not int or not isinstance(command, str) or not command.strip()
            or not isinstance(criterion_id, str) or not criterion_id.strip()):
        raise BoardError("gate evidence requires a command and integer exit code")
    if passed is not None and type(passed) is not bool:
        raise BoardError("gate passed must be a boolean")
    if input_manifest is not None:
        if not isinstance(input_manifest, dict) or not {"inputs", "ignore"} <= input_manifest.keys():
            raise BoardError("invalid gate input manifest")
        inputs = input_manifest["inputs"]
    current = capture_gate_inputs(hub_dir, cwd, inputs=inputs,
                                  ignore=input_manifest["ignore"] if input_manifest is not None else None)
    manifest, digest = current["input_manifest"], current["content_sha256"]
    if (input_manifest is not None and input_manifest != manifest
            or content_sha256 is not None and content_sha256 != digest
            or git_commit is not None and git_commit != manifest["git_commit"]):
        raise BoardError("gate inputs changed since verification", 409)
    with store.write_transaction(hub_dir) as db:
        project = _project(db, project_id, session_id)
        return _save_gate(db, project, criterion_id, command, current, exit_code, output_tail,
                          evidence_id=evidence_id, attempt_id=attempt_id, passed=exit_code == 0 and passed is not False)


def _save_gate(db, project, criterion_id, command, capture, exit_code, output_tail, *, evidence_id=None,
               attempt_id=None, passed=False, verified=False, stale=False, turn_id=None):
    evidence_id = evidence_id or f"gate-{uuid4().hex}"
    manifest = capture["input_manifest"]
    row = {"id": evidence_id, "project_id": project["id"], "session_id": project["session_id"],
           "attempt_id": attempt_id, "criterion_id": criterion_id, "command": command, "exit_code": exit_code,
           "cwd": manifest["cwd"], "git_commit": manifest["git_commit"], "input_manifest_json": store.dumps(manifest),
           "content_sha256": capture["content_sha256"], "passed": int(passed), "verified_execution": int(verified),
           "checkpoint_version": project["checkpoint_version"] if verified else None, "stale": int(stale),
           "turn_id": turn_id, "output_tail": str(output_tail)[-_HOOK_OUTPUT_LIMIT:]}
    prior = db.execute("SELECT * FROM gate_evidence WHERE id=?", (evidence_id,)).fetchone()
    if prior is None:
        store._insert(db, "gate_evidence", {**row, "created_at": now_iso()})
    elif any(prior[key] != value for key, value in row.items()):
        raise BoardError("gate evidence is immutable", 409)
    saved = store._select_one(db, "SELECT * FROM gate_evidence WHERE id=?", evidence_id)
    return {**saved, "verified_execution": bool(saved["verified_execution"])}


def run_project_gate(root, sid, pid, *, criterion_id, command, cwd, input_paths=None, timeout_sec=300, conn=None) -> dict:
    """Execute a gate against a specific project checkpoint and fingerprinted workspace."""
    shell = isinstance(command, str)
    if shell and command.strip() and "\0" not in command:
        command_text = command
    elif (isinstance(command, (list, tuple)) and command
          and all(isinstance(arg, str) and "\0" not in arg for arg in command) and command[0].strip()):
        command_text = (subprocess.list2cmdline if os.name == "nt" else shlex.join)(command)
    else:
        raise BoardError("gate command must be nonempty text or argv")
    if type(timeout_sec) not in (float, int) or not math.isfinite(timeout_sec) or timeout_sec <= 0:
        raise BoardError("gate timeout must be positive and finite")
    if not isinstance(criterion_id, str) or not criterion_id.strip():
        raise BoardError("gate criterion ID is required")
    with store._read_snapshot(root, conn) as db:
        project = _project(db, pid, sid)
        if project["status"] != "active" or project["paused"] or _session(db, sid)["status"] != "active":
            raise BoardError("gate requires an active, unpaused project", 409)
        if criterion_id not in {_criterion(item)["id"] for item in project["acceptance"] or []}:
            raise BoardError(f"unknown acceptance criterion {criterion_id!r}", 404)
        final = _final_turn(db, project) or {}
        if final.get("status") in INFLIGHT:
            raise BoardError("wait for the project turn to finish before running a gate", 409)
    capture = capture_gate_inputs(root, cwd, inputs=input_paths or ())
    manifest = capture["input_manifest"]
    result = _run_local_command(command, manifest["cwd"], timeout_sec, shell=shell, tail=True)
    stale = not _gate_inputs_current(root, {**capture, "cwd": manifest["cwd"], "git_commit": manifest["git_commit"]}, {})
    exit_code = result["exit_code"]
    with store.write_transaction(root, conn=conn) as db:
        _project(db, pid, sid)
        row = _save_gate(db, project, criterion_id, command_text, capture, exit_code,
                         result.get("error") or result["output"], attempt_id=final.get("attempt_id"),
                         passed=result["ok"] and not stale, verified=exit_code is not None,
                         stale=stale, turn_id=final.get("id"))
    return {**row, "stale": stale, "passed": bool(row["passed"]), "timed_out": result["timed_out"]}


def _gate_inputs_current(hub_dir, evidence, captures):
    if evidence.get("stale"):
        return False
    try:
        manifest = evidence["input_manifest"]
        if (_digest(manifest) != evidence["content_sha256"] or manifest["cwd"] != evidence["cwd"]
                or manifest["git_commit"] != evidence["git_commit"]):
            return False
        key = (evidence["cwd"], tuple(manifest["inputs"]), tuple(manifest["ignore"]))
        if key not in captures:
            captures[key] = capture_gate_inputs(hub_dir, key[0], inputs=key[1], ignore=key[2])
        return captures[key]["content_sha256"] == evidence["content_sha256"]
    except (OSError, BoardError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False


def _gate_valid(hub_dir, evidence, captures):
    return bool(evidence and evidence["passed"] and evidence["exit_code"] == 0
                and _gate_inputs_current(hub_dir, evidence, captures))


def _gate_version_current(gate, project, final):
    return (gate["checkpoint_version"] == project["checkpoint_version"]
            and gate["turn_id"] == (final or {}).get("id"))


def _gate_view(hub_dir, gate, project, final, captures):
    stale = (not _gate_inputs_current(hub_dir, gate, captures)
             or bool(gate["verified_execution"]) and not _gate_version_current(gate, project, final))
    return {**gate, "stale": stale, "verified_execution": bool(gate["verified_execution"])}


def _project_gates(db, project):
    return store._select_all(db, "SELECT * FROM gate_evidence WHERE project_id=? AND session_id=? "
                             "ORDER BY created_at, rowid", project["id"], project["session_id"])


def _final_turn(db, project):
    return store._select_one(db, """
        SELECT t.* FROM turns t LEFT JOIN settle_effects effect
        ON effect.session_id=t.session_id AND effect.turn_id=t.id AND effect.effect_key='engine:finished'
        WHERE t.session_id=? AND t.project_id=? AND COALESCE(json_extract(effect.result_json, '$.checkpoint_unchanged'), 0)=0
        ORDER BY t.turn_num DESC LIMIT 1
        """, project["session_id"], project["id"])


def is_gate_valid(hub_dir, evidence_id, *, project_id=None, session_id=None):
    with store._read_snapshot(hub_dir) as db:
        evidence = store._select_one(db, "SELECT * FROM gate_evidence WHERE id=?", evidence_id)
    return bool(evidence and (project_id is None or evidence["project_id"] == project_id)
                and (session_id is None or evidence["session_id"] == session_id)
                and _gate_valid(hub_dir, evidence, {}))


def _receipt_status(turn, entry=None):
    outcome = turn.get("frozen_outcome") or {}
    data = (entry or {}).get("data") or {}
    for source in (outcome, data, turn):
        if source.get("receipt_status"):
            return source["receipt_status"]
        receipt = source.get("receipt")
        if isinstance(receipt, dict) and receipt.get("status"):
            return receipt["status"]
    if turn["status"] in {"blocked", "invalid_receipt", "failed"}:
        return turn["status"]
    return None


def _turn_result(turn, entry=None):
    outcome = turn.get("frozen_outcome") or {}
    return {"turn_id": turn["id"], "turn_num": turn["turn_num"], "seat_id": turn["seat_id"],
            "attempt_id": turn["attempt_id"], "cwd": turn["cwd"], "status": turn["status"],
            "exit_code": turn["exit_code"] if turn["exit_code"] is not None else outcome.get("exit_code", outcome.get("rc")),
            "receipt_status": _receipt_status(turn, entry), "error": turn["error_text"]}


def can_close_project(hub_dir, project_id, *, session_id=None, attempt_id=None, conn=None, details=False):
    """Check the current final receipt and the latest verified evidence for every criterion."""
    with store._read_snapshot(hub_dir, conn) as db:
        project = _project(db, project_id, session_id)
        sid = project["session_id"]
        session = _session(db, sid)
        reasons = []
        gates = []
        if project["paused"]:
            reasons.append("project_paused")
        if project["status"] != "active" or session["status"] != "active":
            reasons.append("project_inactive")
        if db.execute("SELECT 1 FROM continuations WHERE project_id=? AND status='pending'", (project_id,)).fetchone():
            reasons.append("pending_continuations")
        if db.execute("SELECT 1 FROM turn_queue WHERE project_id=? AND session_id=?", (project_id, sid)).fetchone():
            reasons.append("queued_turn")
        if db.execute(f"SELECT 1 FROM turns WHERE project_id=? AND session_id=? AND status IN ({INFLIGHT_SQL})",
                      (project_id, sid, *INFLIGHT)).fetchone():
            reasons.append("inflight_turn")
        final = _final_turn(db, project)
        evidence = _project_gates(db, project)
        if final:
            if attempt_id is not None and final["attempt_id"] != attempt_id:
                reasons.append("attempt_mismatch")
            if attempt_id is None:
                attempt_id = final["attempt_id"]
            if final["status"] not in INFLIGHT:
                entry = store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", sid, final["reply_seq"])
                result = _turn_result(final, entry)
                if result["exit_code"] != 0 or result["status"] not in _SUCCESS:
                    reasons.append("failed_turn")
                elif result["receipt_status"] != "done":
                    reasons.append(result["receipt_status"] if result["receipt_status"] in
                                   {"blocked", "invalid_receipt", "failed"} else "incomplete_receipt")
        seat = _seat(db, sid, project["owner_seat"])
        fallback_cwd = (seat or {}).get("worktree_dir") or (seat or {}).get("cwd") or session["cwd"]
    criteria = [_criterion(item) for item in project["acceptance"] or ()]
    if not criteria and not final:
        reasons.append("missing_final_turn")
    captures = {}
    for criterion in criteria:
        gate = next((row for row in reversed(evidence) if row["criterion_id"] == criterion["id"]
                     and (final is None and attempt_id is None or row["attempt_id"] == attempt_id)), None)
        base = final["cwd"] if final and final["cwd"] else fallback_cwd
        expected_cwd = Path(base, criterion.get("cwd") or ".").resolve()
        if gate is None:
            reason = "missing_gate"
        elif (criterion.get("command", gate["command"]) != gate["command"]
              or workspace.ws_key(expected_cwd) != workspace.ws_key(gate["cwd"])):
            reason = "gate_mismatch"
        elif not _gate_inputs_current(hub_dir, gate, captures):
            reason = "stale_inputs"
        elif not gate["verified_execution"]:
            reason = "unverified_gate"
        elif not _gate_version_current(gate, project, final):
            reason = "stale_checkpoint"
        elif not gate["passed"] or gate["exit_code"] != 0:
            reason = "failed_gate"
        else:
            continue
        reasons.append(reason)
        gates.append({"criterion_id": criterion["id"], "evidence_id": gate["id"] if gate else None, "reason": reason})
    reasons = list(dict.fromkeys(reasons))
    return {"can_close": not reasons, "blocking_reasons": reasons, "gates": gates} if details else not reasons


def close_project(root, sid, pid, *, force=False, conn=None) -> dict:
    """Transition to completed only when the project closure checks pass or are overridden."""
    if type(force) is not bool:
        raise BoardError("force must be a boolean")
    with store.write_transaction(root, conn=conn) as db:
        project = _project(db, pid, sid)
        if project["status"] == "completed":
            closure = project["closure"] or {"can_close": True, "blocking_reasons": [], "gates": [], "forced": False}
            return {"ok": True, "closed": True, "status": "completed", "project": project, **closure}
        check = can_close_project(root, pid, session_id=sid, conn=db, details=True)
        closed = check["can_close"] or force
        decision = {**check, "forced": force and not check["can_close"]}
        if closed:
            stamp = now_iso()
            decision.update(closed_at=stamp, checkpoint_version=project["checkpoint_version"])
            db.execute("UPDATE projects SET status='completed', paused=0, blocked_reason=NULL, closure_json=?, "
                       "updated_at=? WHERE id=?", (store.dumps(decision), stamp, pid))
            project = _project(db, pid, sid)
        return {"ok": closed, "closed": closed, "status": project["status"], "project": project, **decision}


def _condition(kind, value):
    if not isinstance(value, dict):
        raise BoardError("continuation condition must be an object")
    value = dict(value)
    if kind == "time":
        try:
            value["fire_at"] = _epoch(value["fire_at"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise BoardError("time continuation requires a valid fire_at") from None
    elif kind in {"after_turn", "external_event"}:
        key = "turn_id" if kind == "after_turn" else "event"
        if not isinstance(value.get(key), str) or not value[key]:
            raise BoardError(f"{kind} continuation requires {key}")
        if kind == "external_event" and ("event_id" in value and
                                        (not isinstance(value["event_id"], str) or not value["event_id"])):
            raise BoardError("external event ID must be a nonempty string")
    else:
        raise BoardError("unsupported continuation kind")
    if value.get("retry_of") is not None and not isinstance(value["retry_of"], str):
        raise BoardError("retry_of must identify a project turn")
    if {"received_event", "blocked_reason"} & value.keys():
        raise BoardError("reserved continuation condition field")
    return value


def register_continuation(hub_dir, project_id, seat_id, kind, condition, prompt_text, *,
                          continuation_id=None, attempt_id=None, session_id=None, actor=HUMAN, conn=None):
    """Register a time, after_turn or external_event condition. A seat can register for itself."""
    if not isinstance(kind, str):
        raise BoardError("continuation kind must be text")
    kind = {"at": "time", "turn_finished": "after_turn", "event": "external_event"}.get(kind, kind)
    condition = _condition(kind, condition)
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        raise BoardError("continuation prompt is required")
    continuation_id = continuation_id or f"c-{uuid4().hex}"
    if not isinstance(continuation_id, str) or not continuation_id.strip():
        raise BoardError("invalid continuation ID")
    delivery_id = f"continuation:{continuation_id}"
    with store.write_transaction(hub_dir, conn=conn) as db:
        project = _project(db, project_id, session_id)
        sid = project["session_id"]
        session, seat = _session(db, sid), _seat(db, sid, seat_id)
        if not seat:
            raise BoardError("seat not found", 404)
        if _is_meta(seat) or actor not in {HUMAN, seat_id, session["lead_seat"]}:
            raise BoardError("cannot register a continuation for this seat", 403)
        if (actor not in {HUMAN, session["lead_seat"], project["owner_seat"]}
                and not db.execute("SELECT 1 FROM turns WHERE session_id=? AND project_id=? AND seat_id=? "
                                   "LIMIT 1", (sid, project_id, seat_id)).fetchone()):
            raise BoardError("this seat is not assigned to the project", 403)
        for field in ("turn_id", "retry_of"):
            if field not in condition or condition[field] is None:
                continue
            turn = store.get_turn(hub_dir, sid, condition[field], conn=db)
            if _is_meta(_seat(db, sid, turn["seat_id"])) or turn.get("no_trigger_meta"):
                raise BoardError("continuations require an ordinary turn", 409)
            if field == "retry_of" and turn["project_id"] != project_id:
                raise BoardError("retry must reference a turn in the same project", 409)
        row = {"id": continuation_id, "project_id": project_id, "session_id": sid, "seat_id": seat_id,
               "attempt_id": attempt_id, "kind": kind, "condition_json": store.dumps(condition),
               "prompt_text": prompt_text, "delivery_id": delivery_id}
        prior = store._select_one(db, "SELECT * FROM continuations WHERE id=?", continuation_id)
        if prior:
            prior_condition = {key: val for key, val in prior["condition"].items()
                               if key not in {"received_event", "blocked_reason"}}
            if (prior_condition != condition
                    or any(prior[key] != value for key, value in row.items() if key != "condition_json")):
                raise BoardError("continuation ID already has a different registration", 409)
            return prior
        if project["status"] != "active" or session["status"] != "active":
            raise BoardError("project or session is not active", 409)
        if kind == "external_event" and condition.get("event_id"):
            event_id = condition["event_id"]
            prior_event = store._select_one(db, "SELECT kind, result_json FROM deliveries WHERE session_id=? "
                                             "AND delivery_id=?", sid, _event_key(event_id))
            if prior_event and prior_event["kind"] == "external_event":
                payload = prior_event["result"]
                if payload["event"] == condition["event"] and payload["project_id"] in {None, project_id}:
                    row["condition_json"] = store.dumps({**condition, "received_event": event_id})
        store._insert(db, "continuations", {**row, "created_at": now_iso()})
        return store._select_one(db, "SELECT * FROM continuations WHERE id=?", continuation_id)


def list_continuations(hub_dir, project_id, *, session_id=None, status=None, conn=None):
    with store._read_snapshot(hub_dir, conn) as db:
        _project(db, project_id, session_id)
        return store._select_all(db, "SELECT * FROM continuations WHERE project_id=? "
                                 "AND (? IS NULL OR status=?) ORDER BY created_at, id", project_id, status, status)


def _continuation_receipt(db, row):
    receipt = store._select_one(db, "SELECT * FROM deliveries WHERE session_id=? AND delivery_id=?",
                                row["session_id"], row["delivery_id"])
    if receipt is None:
        return None
    if (receipt["project_id"] != row["project_id"] or receipt["attempt_id"] != row["attempt_id"]
            or receipt["kind"] != "dispatch"):
        raise BoardError("continuation delivery ID has conflicting provenance", 409)
    result = receipt["result"] or {}
    bound = result.get("turn") or result.get("queued_item") or {}
    if bound and (bound.get("seat_id") != row["seat_id"] or bound.get("project_id") != row["project_id"]):
        raise BoardError("continuation receipt identifies a different turn or queue", 409)
    return receipt


def _received(receipt):
    return bool(receipt and (receipt["target_turn_id"] is not None or receipt["target_queue_id"] is not None)
                and receipt["status"] not in {"approval_pending", "rejected", "cancelled"})


def _mark_fired(db, row, stamp):
    condition = {key: value for key, value in row["condition"].items() if key != "blocked_reason"}
    db.execute("UPDATE continuations SET status='fired', fired_at=?, condition_json=? WHERE id=?",
               (stamp, store.dumps(condition), row["id"]))


def cancel_continuation(hub_dir, project_id, continuation_id, *, session_id=None, actor=HUMAN, conn=None):
    with store.write_transaction(hub_dir, conn=conn) as db:
        project = _project(db, project_id, session_id)
        row = store._select_one(db, "SELECT * FROM continuations WHERE project_id=? AND id=?",
                                project_id, continuation_id)
        if row is None:
            raise BoardError("continuation not found", 404)
        if actor not in {HUMAN, row["seat_id"], _session(db, project["session_id"])["lead_seat"]}:
            raise BoardError("cannot cancel this continuation", 403)
        if row["status"] == "pending":
            if _received(_continuation_receipt(db, row)):
                _mark_fired(db, row, now_iso())
            else:
                db.execute("UPDATE continuations SET status='cancelled' WHERE id=?", (continuation_id,))
        return store._select_one(db, "SELECT * FROM continuations WHERE id=?", continuation_id)


def _continuation_due(db, row, now):
    condition = row["condition"]
    if row["kind"] == "time":
        return condition["fire_at"] <= now
    if row["kind"] == "external_event":
        return "received_event" in condition
    turn = store._select_one(db, "SELECT status FROM turns WHERE session_id=? AND id=?",
                             row["session_id"], condition["turn_id"])
    return bool(turn and turn["status"] not in INFLIGHT)


def _project_blocked(db, project, session, seat, retry_of, now):
    if session["status"] != "active":
        return "session_inactive"
    if not seat or _is_meta(seat):
        return "continuation seat is unavailable"
    reason = store.project_dispatch_block(db, project, session, seat, automatic=True, now=now)
    if reason:
        return reason
    # Queue items consume their budget on claim. Reserve the remaining headroom here.
    queued = store._select_all(db, "SELECT q.from_seat, d.result_json FROM turn_queue q LEFT JOIN deliveries d "
                               "ON d.session_id=q.session_id AND d.target_queue_id=q.id "
                               "WHERE q.session_id=? AND q.project_id=?", session["id"], project["id"])
    options = [(row["from_seat"], (row["result"] or {}).get("queued_item") or {}) for row in queued]
    if retry_of and project["retries_used"] + sum(bool(item.get("retry_of")) for _, item in options) >= project["max_retries"]:
        return "project retry budget exhausted"
    if project["auto_turns_used"] + sum(sender != HUMAN or item.get("relay", False)
                                        for sender, item in options) >= project["max_auto_turns"]:
        return "project automatic turn budget exhausted"
    return None


def _record_continuation_block(hub_dir, db, row, session, reason):
    if row["condition"].get("blocked_reason") != reason:
        condition = {**row["condition"], "blocked_reason": reason}
        db.execute("UPDATE continuations SET condition_json=? WHERE id=?", (store.dumps(condition), row["id"]))
        if "budget" in reason or "quota" in reason:
            store.append_entry(hub_dir, session["id"], kind="note", from_seat=_SYSTEM, to=[session["lead_seat"]],
                               text=reason, data={"project_id": row["project_id"], "continuation_id": row["id"]}, conn=db)


def _fire_continuation(hub_dir, db, row, now):
    receipt = _continuation_receipt(db, row)
    if _received(receipt):
        _mark_fired(db, row, _stamp(now))
        return {**receipt["result"], "continuation_id": row["id"], "dedup": True}
    if receipt is not None or not _continuation_due(db, row, now):
        return None
    sid = row["session_id"]
    session, project = _session(db, sid), _project(db, row["project_id"], sid)
    seat = _seat(db, sid, row["seat_id"])
    retry_of = row["condition"].get("retry_of")
    reason = _project_blocked(db, project, session, seat, retry_of, now)
    if reason:
        _record_continuation_block(hub_dir, db, row, session, reason)
        return None
    result = store.admit_turn(hub_dir, sid, row["seat_id"], text=row["prompt_text"], from_seat=_SYSTEM,
                              project_id=project["id"], attempt_id=row["attempt_id"], retry_of=retry_of,
                              delivery_id=row["delivery_id"], separate=True, conn=db, now=now)
    if _received(_continuation_receipt(db, row)):
        _mark_fired(db, row, _stamp(now))
        return {**result, "continuation_id": row["id"]}
    return None


def fire_due_continuations(hub_dir, session_id, now=None, *, conn=None):
    """Sweep due subscriptions and commit admission and acknowledgement together."""
    now = _epoch(now)
    fired = reconcile_paused_queues(hub_dir, session_id, conn=conn)
    with store._read_snapshot(hub_dir, conn) as db:
        _session(db, session_id)
        ids = [row[0] for row in db.execute("SELECT id FROM continuations WHERE session_id=? "
                                           "AND status='pending' ORDER BY created_at, id", (session_id,))]
    for cid in ids:
        with store.write_transaction(hub_dir, conn=conn) as db:
            row = store._select_one(db, "SELECT * FROM continuations WHERE id=? AND status='pending'", cid)
            if row:
                result = _fire_continuation(hub_dir, db, row, now)
                if result:
                    fired.append(result)
    return fired


def emit_external_event(hub_dir, session_id, event, event_id, *, project_id=None, data=None, now=None, conn=None):
    """Persist an external event and latch matching subscriptions, even during pause."""
    if any(not isinstance(value, str) or not value.strip() for value in (event, event_id)):
        raise BoardError("external event requires a name and stable ID")
    now = _epoch(now)
    key = _event_key(event_id)
    payload = {"event": event, "event_id": event_id, "project_id": project_id, "data": data}
    with store.write_transaction(hub_dir, conn=conn) as db:
        _session(db, session_id)
        if project_id is not None:
            _project(db, project_id, session_id)
        prior = store._select_one(db, "SELECT * FROM deliveries WHERE session_id=? AND delivery_id=?", session_id, key)
        if prior and (prior["kind"] != "external_event" or prior["result"] != payload):
            raise BoardError("external event ID already has another payload", 409)
        if not prior:
            store._insert(db, "deliveries", {"session_id": session_id, "delivery_id": key, "kind": "external_event",
                                            "project_id": project_id, "status": "recorded",
                                            "result_json": store.dumps(payload), "created_at": _stamp(now)})
            rows = store._select_all(db, "SELECT * FROM continuations WHERE session_id=? AND kind='external_event' "
                                     "AND status='pending' AND (? IS NULL OR project_id=?)",
                                     session_id, project_id, project_id)
            for row in rows:
                condition = row["condition"]
                if ("received_event" not in condition and condition["event"] == event
                        and condition.get("event_id", event_id) == event_id):
                    condition["received_event"] = event_id
                    db.execute("UPDATE continuations SET condition_json=? WHERE id=?", (store.dumps(condition), row["id"]))
    return {"dedup": bool(prior), "fired": fire_due_continuations(hub_dir, session_id, now, conn=conn)}


def _event_key(event_id):
    return "external-event:" + _digest(event_id)


def _hook_paths(hub_dir):
    root = config.hub(hub_dir)
    return config.native_path(root / "health_hooks.json"), root / "health_hooks.lock"


def _normalize_hook(hook):
    if not isinstance(hook, dict):
        raise BoardError("health hook must be an object")
    identity = config.path_component(hook.get("id"))
    argv = hook.get("argv")
    if (not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) or "\0" in arg for arg in argv) or not argv[0].strip()):
        raise BoardError("health hook requires an argv list")
    try:
        timeout = float(hook.get("timeout_sec", 15))
    except (ValueError, TypeError, OverflowError):
        raise BoardError("invalid health hook timeout") from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise BoardError("invalid health hook timeout")
    cwd = hook.get("cwd")
    if cwd is not None and (not isinstance(cwd, str) or not Path(cwd).is_absolute()):
        raise BoardError("health hook cwd must be absolute")
    if type(hook.get("enabled", True)) is not bool:
        raise BoardError("health hook enabled must be a boolean")
    return {"id": identity, "argv": argv, "timeout_sec": min(timeout, 30), "cwd": cwd,
            "enabled": hook.get("enabled", True)}


def _read_hooks(path):
    doc = config.read_json(path, {"hooks": []})
    hooks = doc.get("hooks") if isinstance(doc, dict) else doc
    if not isinstance(hooks, list):
        raise BoardError("health_hooks.json must contain a hooks array")
    result = []
    for raw in hooks:
        hook = _normalize_hook(raw)
        failures = raw.get("consecutive_failures", 0)
        if type(failures) is not int or failures < 0:
            raise BoardError("invalid health hook failure count")
        result.append({**hook, "consecutive_failures": failures, "enabled": hook["enabled"] and failures < 3})
    return result


def _write_hooks(path, hooks):
    config.atomic_write(path, (store.dumps({"hooks": hooks}) + "\n").encode("utf-8"))


def set_health_hooks(hub_dir, hooks, *, actor):
    """Replace the hub's shell-free hook definitions using a trusted human identity."""
    if actor != HUMAN:
        raise BoardError("only the human may configure health hooks", 403)
    if not isinstance(hooks, list):
        raise BoardError("health hooks must be a list")
    hooks = [_normalize_hook(hook) for hook in hooks]
    if len({hook["id"] for hook in hooks}) != len(hooks):
        raise BoardError("duplicate health hook ID")
    path, lock = _hook_paths(hub_dir)
    with store._projection_lock(lock):
        _write_hooks(path, hooks)
    return hooks


class _HookProcessTree:
    """Own the exact process group on POSIX and an assigned job on Windows."""

    def __init__(self, argv, **kwargs):
        self.job = None
        if os.name != "nt":
            self.process = subprocess.Popen(argv, start_new_session=True, **kwargs)
            return

        # A suspended process cannot launch children before it is assigned to the job.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._close_job = kernel.CloseHandle
        self._close_job.argtypes = (wintypes.HANDLE,)
        self._terminate_job = kernel.TerminateJobObject
        self._terminate_job.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        resume = ctypes.WinDLL("ntdll").NtResumeProcess
        resume.argtypes = (wintypes.HANDLE,)
        resume.restype = wintypes.LONG

        self.job = kernel.CreateJobObjectW(None, None)
        if not self.job:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self.process = subprocess.Popen(argv, creationflags=0x00000004 | subprocess.CREATE_NO_WINDOW, **kwargs)
            handle = int(self.process._handle)
            try:
                if not kernel.AssignProcessToJobObject(self.job, handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                if resume(handle) != 0:
                    raise OSError("could not resume health hook")
            except BaseException:
                self.process.kill()
                self.process.wait()
                self.process.stdout.close()
                raise
        except BaseException:
            self._close_job(self.job)
            raise

    def terminate(self):
        if self.job is not None:
            self._terminate_job(self.job, 1)
            self._close_job(self.job)
            self.job = None
        elif os.name != "nt":
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _run_local_command(command, cwd, timeout, *, env=None, shell=False, tail=False):
    try:
        tree = _HookProcessTree(command, cwd=cwd, env=env, shell=shell,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as error:
        return {"ok": False, "error": str(error), "output": "", "timed_out": False, "exit_code": None}
    process = tree.process
    output = bytearray()
    truncated = False

    def read_output():
        nonlocal truncated
        for chunk in iter(lambda: process.stdout.read1(8192), b""):
            room = _HOOK_OUTPUT_LIMIT - len(output)
            if tail:
                if len(chunk) > room:
                    del output[:len(chunk) - room]
                output.extend(chunk)
            else:
                output.extend(chunk[:room])
            truncated |= len(chunk) > room

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        tree.terminate()
        process.wait()
        reader.join()
        process.stdout.close()
    rendered = output.decode("utf-8", "replace").encode("utf-8")[:_HOOK_OUTPUT_LIMIT].decode("utf-8", "ignore")
    return {"ok": not timed_out and process.returncode == 0, "timed_out": timed_out,
            "exit_code": process.returncode, "output": rendered, "truncated": truncated}


def _run_hook(hook, root):
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("HARNESS_")}
    return _run_local_command(hook["argv"], hook["cwd"] or root, hook["timeout_sec"], env=env)


def run_health_hooks(hub_dir):
    """Run enabled human-defined checks with bounded output and persist failure streaks."""
    root = config.hub(hub_dir)
    path, lock = _hook_paths(root)
    if not path.exists():
        return []
    with store._projection_lock(lock):
        try:
            hooks = _read_hooks(path)
        except (OSError, BoardError, ValueError) as error:
            return [{"id": "health_hooks.json", "ok": False, "error": str(error), "enabled": False}]
        results = []
        for hook in hooks:
            if not hook["enabled"]:
                results.append({"id": hook["id"], "enabled": False,
                                "consecutive_failures": hook["consecutive_failures"]})
                continue
            result = _run_hook(hook, root)
            hook["consecutive_failures"] = 0 if result["ok"] else hook["consecutive_failures"] + 1
            hook["enabled"] = hook["consecutive_failures"] < 3
            _write_hooks(path, hooks)
            results.append({"id": hook["id"], "enabled": hook["enabled"],
                            "consecutive_failures": hook["consecutive_failures"], **result})
        return results


def _health_tick(root):
    path = config.native_path(config.hub(root) / "health_hook_tick.json")
    try:
        tick = config.read_json(path)
    except (OSError, ValueError):
        return {}
    return tick if isinstance(tick, dict) else {}


def run_hub_health_hooks(root, *, now=None, conn=None) -> list[dict]:
    """Claim the hub's interval across processes before running its checks."""
    root = config.hub(root)
    settings = config.load_defaults(root)["heartbeat"]
    interval = float(settings["interval_sec"])
    if not settings.get("enabled", True) or interval <= 0 or not _hook_paths(root)[0].exists():
        return []
    now = _epoch(now)
    path = root / "health_hook_tick.json"
    lock = root / "health_hook_tick.lock"
    with store._projection_lock(lock):
        tick = _health_tick(root)
        previous = tick.get("started_at")
        if isinstance(previous, (int, float)) and now < previous + interval:
            return []
        tick["started_at"] = now
        config.atomic_write(path, store.dumps(tick).encode("utf-8"))
    results = run_health_hooks(root)
    with store._projection_lock(lock):
        if _health_tick(root).get("started_at") == now:
            config.atomic_write(path, store.dumps({**tick, "results": results}).encode("utf-8"))
    return results


def _ordinary_entries(entries, seats, turns):
    meta_seats = {seat["id"] for seat in seats if _is_meta(seat)}
    meta_turns = {turn["id"] for turn in turns if turn["seat_id"] in meta_seats or turn.get("no_trigger_meta")}
    hidden = set()
    for entry in entries:
        data = entry.get("data") or {}
        turn = data.get("turn")
        if (entry["from"] in meta_seats or entry.get("re") in hidden or entry["kind"] in {"meta_report", "heartbeat_notice"}
                or entry["to"] and set(entry["to"]) <= meta_seats
                or isinstance(turn, str) and turn in meta_turns
                or entry.get("no_trigger_meta") or data.get("no_trigger_meta")):
            hidden.add(entry["seq"])
        else:
            yield entry


def _consensus(entries):
    entries = list(entries)
    human_accepts = {entry["re"] for entry in entries if entry["kind"] == "mark" and entry["from"] == HUMAN
                     and (entry["data"] or {}).get("op") == "accept"}
    return [{**entry, "accepted_by_human": entry["seq"] in human_accepts}
            for entry in entries if (entry["kind"] == "pin" and entry["state"] == "active")
            or (entry["kind"] == "worklog" and entry["state"] == "pinned")]


def _collect_turns(turns, latest_live, entries, now):
    active, terminal = [], []
    token_count = 0
    for turn in turns:
        if turn["status"] in INFLIGHT:
            started = _epoch(turn["started_at"]) if turn["started_at"] else now
            last = max(started, _epoch(latest_live[turn["id"]])) if latest_live.get(turn["id"]) else started
            elapsed = max(0, now - started)
            eta = turn["eta_min"] * 60 if turn["eta_min"] is not None else None
            active.append({"id": turn["id"], "seat_id": turn["seat_id"], "status": turn["status"],
                           "elapsed_sec": elapsed, "silence_sec": max(0, now - last), "eta_sec": eta,
                           "eta_remaining_sec": None if eta is None else eta - elapsed})
            continue
        if not turn["ended_at"]:
            continue
        ended = _epoch(turn["ended_at"])
        if ended > now:
            continue
        terminal.append((ended, turn["turn_num"], turn))
        if ended >= now - 3600:
            usage = turn["usage"] or {}
            total = usage.get("total_tokens")
            if usage.get("scope", "turn") == "turn":
                token_count += total if isinstance(total, (float, int)) else sum(
                    value for key in ("input", "output", "cache_read", "cache_write")
                    if isinstance(value := usage.get(key), (float, int)))
    failures = []
    for _, _, turn in sorted(terminal, reverse=True):
        receipt = _receipt_status(turn, entries.get(turn["reply_seq"]))
        if (turn["status"] in {"failed", "timeout", "timed_out", "error", "orphaned", "invalid_receipt", "blocked"}
                or receipt in {"failed", "invalid_receipt", "blocked"} or turn["exit_code"] not in (None, 0)):
            failures.append(turn)
        else:
            break
    return active, token_count, failures


def heartbeat_settings(hub_dir, session=None, cfg=None):
    """The heartbeat's settings as one document: kit data, the hub's overrides, the session's own, then the caller's.
    Every threshold, notice text and tier is read from here (kit/defaults.json: heartbeat); none lives in code."""
    defaults = config.load_defaults(hub_dir)
    settings = config.merge_defaults(defaults["heartbeat"], defaults.get("meta_seats", {}))
    auto = (session or {}).get("auto_cfg") or {}
    settings = config.merge_defaults(settings, auto.get("heartbeat") or {})
    if "auto_wake" in auto:
        settings["auto_wake"] = auto["auto_wake"]
    return config.merge_defaults(settings, cfg or {})


def _stop_loss_at(rule, turn, task):
    """How many failures in a row stop a model family: the rule's own count, or its sooner one for the cases it lists."""
    def applies(case):
        return ((not case.get("harness") or case["harness"] == turn["harness"])
                and (not case.get("model") or re.search(case["model"], turn["model"] or "", re.IGNORECASE))
                and (not case.get("task") or re.search(case["task"], task, re.IGNORECASE)))

    sooner = rule.get("sooner") or {}
    return sooner["at"] if any(applies(case) for case in sooner.get("when") or ()) else rule["at"]


def _failure_streak(failures, entries, definitions, rule):
    if not failures:
        return {"count": 0, "threshold": rule["at"]}
    latest = failures[0]

    def family(turn):
        harness = turn["harness"] or "unknown"
        return (definitions.get(harness, {}).get("vendor") or harness).casefold()

    vendor = family(latest)
    count = 0
    for turn in failures:
        if family(turn) != vendor or turn["project_id"] != latest["project_id"]:
            break
        count += 1
    trigger = entries.get(latest["trigger_seq"], {})
    tags = store.dumps([latest.get("task_kind"), latest.get("category"), latest.get("profile"),
                        trigger.get("text"), trigger.get("data")])
    return {"count": count, "threshold": _stop_loss_at(rule, latest, tags), "family": vendor,
            "turn_id": latest["id"], "project_id": latest["project_id"]}


def collect(hub_dir, session_id, now=None, *, cfg=None):
    """Gather heartbeat observations using persisted adapter telemetry and local hooks."""
    now = _epoch(now)
    definitions = adapters.load_adapters(hub_dir)
    with store._read_snapshot(hub_dir) as db:
        session = _session(db, session_id)
        seats = store._select_all(db, "SELECT * FROM seats WHERE session_id=?", session_id)
        turns = store._select_all(db, "SELECT * FROM turns WHERE session_id=? ORDER BY turn_num", session_id)
        entries = list(_ordinary_entries(store.get_log(hub_dir, session_id, conn=db), seats, turns))
        meta_ids = {seat["id"] for seat in seats if _is_meta(seat)}
        turns = [turn for turn in turns if turn["seat_id"] not in meta_ids and not turn.get("no_trigger_meta")]
        latest_live = dict(db.execute("SELECT turn_id, MAX(ts) FROM turn_live_events WHERE session_id=? GROUP BY turn_id",
                                      (session_id,)).fetchall())
        pools = adapters.get_quotas(hub_dir, conn=db)
    by_seq = {entry["seq"]: entry for entry in entries}
    active, token_count, failures = _collect_turns(turns, latest_live, by_seq, now)
    counts = Counter(" ".join(entry["text"].casefold().split()) for entry in _consensus(entries) if entry["text"].strip())
    total = sum(counts.values())
    entropy = -sum((count / total) * math.log2(count / total) for count in counts.values())
    by_vendor = {
        definition["vendor"]: [] for definition in definitions.values()
        if definition.get("vendor") and (definition.get("capabilities") or {}).get("quota")
    }
    for row in pools:
        if row["vendor"] in by_vendor:
            by_vendor[row["vendor"]].append(row)
    quotas = {}
    for vendor, rows in by_vendor.items():
        ratio = None
        if vendor.casefold() == "google":
            gemini = [r for r in rows if (r.get("window_name") or "").casefold().startswith("gemini models ")]
            if gemini:
                ratio = store.active_quota_ratio(gemini, now)
        if ratio is None:
            ratio = store.active_quota_ratio(rows, now)
        if ratio is not None:
            quotas[vendor] = {"used_ratio": ratio, "status_state": adapters.quota_status(ratio), "pools": rows}
        else:
            quotas[vendor] = {"used_ratio": None, "status_state": "unknown", "pools": rows}
    session_quota_vendors = sorted({
        definitions[seat["harness"]]["vendor"] for seat in seats
        if seat.get("harness") in definitions and definitions[seat["harness"]].get("vendor")
        and (definitions[seat["harness"]].get("capabilities") or {}).get("quota")
    })
    return {"session_id": session_id, "ts": _stamp(now), "consensus_entropy": max(0.0, entropy),
            "consensus_count": total, "consensus_duplicates": total - len(counts), "turns": active,
            "tokens_1h": token_count, "consecutive_failures": len(failures), "quotas": quotas,
            "session_quota_vendors": session_quota_vendors,
            "fail_streak": _failure_streak(failures, by_seq, definitions,
                                           heartbeat_settings(hub_dir, session, cfg)["rules"]["fail_streak"]),
            "health_hooks": _health_tick(hub_dir).get("results", []) if session["status"] == "active" else []}


def rules(metrics, cfg=None):
    """Evaluate local observations against the rule catalogue (settings: heartbeat.rules). Each rule's thresholds,
    wording and tier are data; this function only knows how each observation is measured. A rule switched off in
    the catalogue says nothing. Only consensus and health events can request meta review."""
    catalogue = config.merge_defaults(config.read_json(config.KIT / "defaults.json")["heartbeat"]["rules"],
                                      (cfg or {}).get("rules") or {})
    events = []

    def add(name, *, role=None, severity="warning", scope=None, **facts):
        rule = catalogue[name]
        events.append({"rule": name, "text": rule["text"].format(**facts), "role": role, "severity": severity,
                       "scope": scope, "tier": rule["tier"]})

    def on(name):
        rule = catalogue[name]
        return rule if rule.get("enabled", True) else None

    if (rule := on("consensus")) and (metrics["consensus_entropy"] >= rule["entropy"]
                                      or metrics["consensus_duplicates"] >= rule["duplicates"]):
        add("consensus", role="curator")
    for turn in metrics["turns"]:
        if ((rule := on("turn_silence")) and turn["status"] in {"starting", "running"}
                and turn["silence_sec"] > rule["over_sec"]):
            add("turn_silence", scope=turn["id"], turn=turn["id"], seconds=f"{turn['silence_sec']:.0f}")
        remaining = turn["eta_remaining_sec"]
        if (rule := on("turn_eta")) and remaining is not None and remaining < -rule["grace_sec"]:
            add("turn_eta", scope=turn["id"], turn=turn["id"], seconds=f"{-remaining:.0f}")
    if (rule := on("tokens_1h")) and metrics["tokens_1h"] >= rule["at"]:
        add("tokens_1h", tokens=metrics["tokens_1h"])
    if (rule := on("turn_failures")) and metrics["consecutive_failures"] >= rule["at"]:
        add("turn_failures", count=metrics["consecutive_failures"])
    streak = metrics.get("fail_streak", {})
    if on("fail_streak") and streak and streak["count"] >= streak["threshold"]:
        add("fail_streak", scope=f"{streak['project_id'] or metrics['session_id']}:{streak['family']}",
            family=streak["family"], count=streak["count"])
    active_vendors = metrics.get("session_quota_vendors")
    for vendor, quota in metrics["quotas"].items():
        if active_vendors is not None and vendor not in active_vendors:
            continue
        ratio = quota["used_ratio"]
        if (rule := on("quota")) and ratio is not None and ratio >= rule["at"]:
            add("quota", scope=vendor, vendor=vendor, percent=f"{ratio:.0%}")
    for hook in metrics["health_hooks"]:
        if on("health_hook") and hook.get("ok") is False:
            severity = "critical" if not hook["enabled"] else "warning"
            add("health_hook", role="critic", severity=severity, scope=hook["id"], hook=hook["id"])
    return events


def _available_harnesses(definitions):
    available = []
    for name, definition in definitions.items():
        try:
            adapters.resolve_exe(name, definition)
        except BoardError:
            continue
        available.append(name)
    return available


def _choose_meta_harness(definitions, lead_harness, candidates, blocked):
    lead_vendor = definitions.get(lead_harness, {}).get("vendor")
    choices = []
    for name in candidates:
        read = definitions.get(name, {}).get("access", {}).get("read")
        if name not in blocked and read is not None and not read.get("writes"):
            choices.append(name)
    return next((name for name in choices if definitions[name].get("vendor") and
                 definitions[name].get("vendor") != lead_vendor), choices[0] if choices else None)


def select_meta_harness(hub_dir, lead_harness, preferred=(), *, candidates=None, blocked=()):
    """Choose a configured read-capable harness, with a different vendor first."""
    definitions = adapters.load_adapters(hub_dir)
    if candidates is None:
        choices = dict.fromkeys([*preferred, *_available_harnesses(definitions)])
    else:
        available = list(candidates)
        choices = dict.fromkeys([*(name for name in preferred if name in available), *available])
    return _choose_meta_harness(definitions, lead_harness, choices, blocked)


def _guard(db, sid, role):
    db.execute("INSERT OR IGNORE INTO meta_guards (session_id, seat_role) VALUES (?, ?)", (sid, role))
    return store._select_one(db, "SELECT * FROM meta_guards WHERE session_id=? AND seat_role=?", sid, role)


def _quiet_hour(now, cfg):
    start, end = cfg["quiet_hours"]
    offset = cfg.get("utc_offset_min")
    hour = datetime.fromtimestamp(now).hour if offset is None else datetime.fromtimestamp(
        now + offset * 60, timezone.utc).hour
    return start <= hour < end if start <= end else hour >= start or hour < end


def _meta_prompt(role, template, hub_dir, db, sid, metrics, events):
    seats = store._select_all(db, "SELECT * FROM seats WHERE session_id=?", sid)
    turns = store._select_all(db, "SELECT * FROM turns WHERE session_id=?", sid)
    entries = list(_ordinary_entries(store.get_log(hub_dir, sid, conn=db), seats, turns))
    context = {"events": events}
    if role == "curator":
        context["consensus"] = [{"seq": row["seq"], "text": row["text"], "human_pinned": _human_pinned(row)}
                                for row in _consensus(entries)]
    else:
        context.update(metrics=metrics, recent_entries=[{"seq": row["seq"], "kind": row["kind"],
                                                          "text": row["text"][:2000]} for row in entries[-20:]])
    return template + "\n\nObservations (JSON data)\n" + store.dumps(context)


def build_meta_turn_prompt(root, sid, turn, *, conn=None):
    """Render a meta turn from its frozen request without the ordinary board convention."""
    if turn.get("meta_role") not in _ROLES:
        return None
    with store._read_snapshot(root, conn) as db:
        entry = store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", sid, turn["trigger_seq"])
    if not entry or entry["from_seat"] != _SYSTEM or turn["seat_id"] not in entry["to"]:
        raise BoardError("meta turn is missing its review request", 409)
    return entry["text"] + "\n", entry["seq"], [], []


def _wake_meta(hub_dir, db, session, role, metrics, events, now, cfg, template, definitions, candidates, preset):
    sid = session["id"]
    guard = _guard(db, sid, role)
    day = _stamp(now)[:10]
    count = guard["day_count"] if day == guard["day_str"] else 0
    role_cfg = cfg.get(role, {})
    cooldown = max(_ROLES[role], role_cfg.get("cooldown_sec", _ROLES[role]))
    if ((guard["last_run_at"] is not None and now - guard["last_run_at"] < cooldown)
            or count >= min(4, role_cfg.get("max_per_day", 4))):
        return None
    seats = store._select_all(db, "SELECT * FROM seats WHERE session_id=? ORDER BY created_at, id", sid)
    existing = next((seat for seat in seats if _meta_role(seat) == role), None)
    pools = adapters.get_quotas(hub_dir, conn=db)
    over_limit = set()
    for harness in {row["harness"] for row in pools}:
        ratio = store.active_quota_ratio((row for row in pools if row["harness"] == harness), now)
        if ratio is not None and ratio > min(0.95, role_cfg.get("max_quota_ratio", 0.95)):
            over_limit.add(harness)
    if existing:
        if (existing["harness"] in over_limit or existing["running_turn"]
                or db.execute(f"SELECT 1 FROM turns WHERE session_id=? AND seat_id=? AND status IN ({INFLIGHT_SQL})",
                              (sid, existing["id"], *INFLIGHT)).fetchone()
                or db.execute("SELECT 1 FROM turn_queue WHERE session_id=? AND seat_id=?",
                              (sid, existing["id"])).fetchone()):
            return None
        policy = existing.get("auto_policy") or {}
        if existing["access"] != "read" or not policy.get("no_relay") or not policy.get("no_trigger_meta"):
            return None
        seat_id = existing["id"]
    else:
        lead = next((seat for seat in seats if seat["id"] == session["lead_seat"]), {})
        harness = _choose_meta_harness(definitions, lead.get("harness"), candidates, over_limit)
        if harness is None:
            return None
        occupied = {seat["id"] for seat in seats}
        seat_id = role if role not in occupied else f"meta-{role}-{uuid4().hex[:8]}"
        store.add_seat(hub_dir, sid, seat_id, harness, conn=db, access="read", scope="addressed",
                       preset=role, meta_role=role, receipt_override=preset.get("receipt", "json"),
                       capabilities=[], mcp_tools=preset.get("mcp_tools", []),
                       auto_policy={**preset.get("auto_policy", {}), "meta": True,
                                    "no_relay": True, "no_trigger_meta": True})
    if existing and not existing["mcp_tools"] and preset.get("mcp_tools"):
        db.execute("UPDATE seats SET mcp_tools_json=? WHERE session_id=? AND id=?",
                   (store.dumps(preset["mcp_tools"]), sid, seat_id))
    delivery_id = f"heartbeat:{role}:{_stamp(now)}"
    text = _meta_prompt(role, template, hub_dir, db, sid, metrics, events)
    result = store.admit_turn(hub_dir, sid, seat_id, from_seat=_SYSTEM, text=text, fresh=True,
                              timeout_sec=300, allow_prose=True, relay=False, delivery_id=delivery_id, conn=db)
    turn = result.get("turn")
    if turn:
        flags = {"meta_role": role, "no_relay": True, "no_trigger_meta": True}
        db.execute("UPDATE turns SET extra_json=json_patch(extra_json,?) WHERE session_id=? AND id=?",
                   (store.dumps(flags), sid, turn["id"]))
        db.execute("UPDATE meta_guards SET last_run_at=?, day_str=?, day_count=? WHERE session_id=? AND seat_role=?",
                   (now, day, count + 1, sid, role))
        return {"role": role, "seat_id": seat_id, "turn": {**turn, **flags}}
    return None


def run_heartbeat_once(hub_dir, session_id, now=None, *, cfg=None):
    """Log every tick, apply notice cooldowns, and optionally admit one review per role."""
    now = _epoch(now)
    defaults = config.load_defaults(hub_dir)
    metrics = collect(hub_dir, session_id, now, cfg=cfg)
    with store._read_snapshot(hub_dir) as db:
        session = _session(db, session_id)
        lead = _seat(db, session_id, session["lead_seat"])
    settings = heartbeat_settings(hub_dir, session, cfg)
    events = rules(metrics, settings)
    prepared = {}
    roles = {event["role"] for event in events if event["role"] in _ROLES}
    if settings.get("auto_wake") is True and roles:
        definitions = adapters.load_adapters(hub_dir)
        available = _available_harnesses(definitions)
        if lead:
            available.append(lead["harness"])
        for role in roles:
            preset = defaults.get("seat_presets", {}).get(role, {})
            preferred = settings.get(role, {}).get("prefer_harnesses", preset.get("prefer_harnesses", []))
            candidates = dict.fromkeys([*preferred, *available])
            template = (config.KIT / f"prompt.{role}.md").read_text(encoding="utf-8").strip()
            prepared[role] = (template, definitions, candidates, preset)
    notices, wakes = [], []
    with store.write_transaction(hub_dir) as db:
        session = _session(db, session_id)
        log = store._insert(db, "heartbeat_log", {"session_id": session_id, "ts": _stamp(now),
                                                  "metrics_json": store.dumps(metrics),
                                                  "events_json": store.dumps(events)}).lastrowid
        if session["status"] != "active" or not events:
            return {"id": log, "metrics": metrics, "events": events, "notices": notices, "wakes": wakes}
        guard = _guard(db, session_id, "heartbeat")
        last_notice = guard["last_notice_by_rule"] or {}
        role_events = defaultdict(list)

        def condition(event):
            return store.dumps([event["rule"], event["scope"], event["severity"]])

        # A notice says that a condition began. While the condition keeps holding (it was already there at the
        # previous tick) it is not said again; the cooldown only keeps a condition that comes and goes from chattering.
        previous = store._select_one(db, "SELECT events_json FROM heartbeat_log WHERE session_id=? AND id<? "
                                     "ORDER BY id DESC LIMIT 1", session_id, log)
        standing = {condition(event) for event in (previous or {}).get("events") or ()}
        for event in events:
            rule = settings["rules"][event["rule"]]
            quiet_suppressed = bool(_quiet_hour(now, settings) and event["tier"] == "os_tray_alert")
            key = condition(event)
            cooldown = rule.get("cooldown_sec", settings["notice_cooldown_sec"])
            if key not in standing and (key not in last_notice or now - last_notice[key] >= cooldown):
                notices.append(store.append_entry(
                    hub_dir, session_id, kind="note", from_seat=_SYSTEM, to=[session["lead_seat"]],
                    text=event["text"],
                    data={**event, "kind": "heartbeat_notice",
                          "quiet_suppressed": quiet_suppressed, "no_trigger_meta": True},
                    conn=db))
                last_notice[key] = now
            role = event["role"]
            if role in prepared and not (role == "critic" and event["severity"] == "critical" and _quiet_hour(now, settings)):
                role_events[role].append(event)
        db.execute("UPDATE meta_guards SET last_notice_by_rule_json=? WHERE session_id=? AND seat_role='heartbeat'",
                   (store.dumps(last_notice), session_id))
        live_auto = session["auto_cfg"] or {}
        live_wake = live_auto.get("auto_wake", (live_auto.get("heartbeat") or {}).get("auto_wake"))
        if "auto_wake" in (cfg or {}) or live_wake is not False:
            for role, selected in role_events.items():
                wake = _wake_meta(hub_dir, db, session, role, metrics, selected, now, settings, *prepared[role])
                if wake:
                    wakes.append(wake)
    return {"id": log, "metrics": metrics, "events": events, "notices": notices, "wakes": wakes}


_PATHS = re.compile(
    r"(?P<quote>[\x60\"'])(?P<quoted_path>[^\x60\"'\r\n]*[/\\][^\x60\"'\r\n]+)(?P=quote)|"
    r"(?<![\w:/\\])(?:[A-Za-z]:[/\\]|[/\\]{1,2}|(?:\.{1,2}[/\\])+)?"
    r"(?:[\w@.~+-]+[/\\])+[\w@.~+-]+|"
    r"(?<![\w.])(?:\.[a-z][\w-]*|[\w@-]+(?:\.[a-z][\w-]*)+)(?![\w.])"
    r"|\b(?:Dockerfile|Makefile|README|LICENSE|Gemfile|Procfile)\b"
    r"|(?<=\x60)(?:[A-Z][A-Z_0-9]+|[A-Z][a-z]+)(?=\x60)", re.IGNORECASE
)
_MONTH = (r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
          r"Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?")
_DATES = re.compile(
    r"(?<!\d)(?:\d{4}[-/.年]\d{1,2}(?:[-/.月]\d{1,2}日?)?|\d{1,2}月\d{1,2}日|"
    r"\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{1,2}:\d{2}(?:\s*(?:UTC|JST|AM|PM))?)(?!\d)|"
    r"\b(?:by|before|due(?: on)?|deadline(?: is|:)?|no later than)\s+"
    r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|today|tomorrow|next\s+\w+)\b|"
    rf"\b(?:{_MONTH})\s+\d{{1,2}}(?:,?\s+\d{{4}})?\b|"
    rf"\b\d{{1,2}}\s+(?:{_MONTH})(?:\s+\d{{4}})?\b|"
    r"(?:周[一二三四五六日天]|星期[一二三四五六日天]|明天|后天|今晚|明晚)(?:前|截止|之前)?",
    re.IGNORECASE,
)
_NUMBERS = re.compile(
    r"(?<![A-Za-z0-9_.])(?:[$€£¥]\s*)?[+-]?\d+(?:[,.]\d+)*(?:\s*(?:%|‰|"
    r"(?:ns|ms|s|min|sec(?:ond)?s?|h|hr|hours?|days?|weeks?|KB|KiB|MB|MiB|GB|GiB|TB|"
    r"tokens?|times|turns?|retries|attempts?|USD|EUR|JPY|CNY|requests?|dollars?|bytes?|k|m)\b|"
    r"秒|分钟|小时|天|次|轮|回合|元|万元|字节))?", re.IGNORECASE,
)
_STRONG = re.compile(
    r"\b(?:must(?:\s+not)?|never|always|only|shall(?:\s+not)?|prohibited|forbidden|required|"
    r"do\s+not|cannot|can't|no\s+(?:more|less)\s+than|at\s+(?:least|most)|up\s+to|"
    r"may\s+not|shall|without|no|not|exactly)\b|必须|务必|不得|不许|严禁|禁止|只能|仅限|不可|"
    r"不要|不准|一律|至少|至多|不超过|不低于|上限|下限", re.IGNORECASE,
)


def _invariants(text):
    normalize = lambda value: " ".join(value.split()).casefold()
    dates = {normalize(match.group()) for match in _DATES.finditer(text)}
    paths = {(match["quoted_path"] or match.group()).rstrip("./\\") for match in _PATHS.finditer(text)
             if any(character.isalpha() for character in match.group())}
    remaining = _DATES.sub(" ", text)
    numbers = {normalize(match.group()) for match in _NUMBERS.finditer(remaining)}
    sentences = re.split(r"[\n;。；！？]+|[.!?](?=\s|$)", text)
    constraints = {normalize(sentence.strip(" \t-")) for sentence in sentences if _STRONG.search(sentence)}
    return {"paths": paths, "numbers": numbers, "dates": dates, "strong_constraints": constraints}


def _human_pinned(entry):
    return (entry.get("pinned_by") == HUMAN
            or entry["kind"] == "pin" and entry["state"] == "active"
            and (entry.get("from") == HUMAN or entry.get("accepted_by_human")))


def check_curator_invariants(entries, replacement):
    """Compare literal protected facts and clauses in the cited sources and proposed text."""
    expected = defaultdict(set)
    for entry in entries:
        for category, facts in _invariants(entry["text"]).items():
            expected[category].update(facts)
    observed = _invariants(replacement)
    violations = [key for key, actual in observed.items() if actual != expected[key]]
    if any(_human_pinned(entry) for entry in entries):
        violations.append("human_pinned")
    return violations


def _meta_report(hub_dir, session, role, text, data, db, *, ask=False, meta_seat=None):
    sid, lead = session["id"], session["lead_seat"]
    sender = meta_seat or _SYSTEM
    flags = {"role": role, "no_relay": True, "no_trigger_meta": True}
    question = None
    if ask:
        question = store.append_entry(hub_dir, sid, kind="ask", from_seat=sender, to=[HUMAN], text=text,
                                      data={**data, **flags}, conn=db)
    proposal = {"label": "Send reviewed finding to lead" if ask else "Send for review",
                "action": {"method": "POST", "path": "/entries",
                           "body": {"kind": "note", "to": [lead], "text": text,
                                    "re": question["seq"] if question else None}}}
    return store.append_entry(hub_dir, sid, kind="meta_report", from_seat=sender, to=[HUMAN if ask else lead],
                              re=question["seq"] if question else None, text=text,
                              data={**data, **flags, "propose": proposal}, conn=db)


def _curator_result(hub_dir, session_id, proposal, db, meta_seat=None):
    session = _session(db, session_id)
    if not isinstance(proposal, dict):
        raise BoardError("curator output must be an object")
    if proposal == {"status": "ok"}:
        return None, []
    seqs, text = proposal.get("supersedes"), proposal.get("text")
    if (not isinstance(seqs, list) or not seqs or any(type(seq) is not int or seq <= 0 for seq in seqs)
            or len(set(seqs)) != len(seqs) or not isinstance(text, str) or not text.strip()):
        raise BoardError("curator requires replacement text and distinct superseded entry sequences")
    seats = store._select_all(db, "SELECT * FROM seats WHERE session_id=?", session_id)
    turns = store._select_all(db, "SELECT * FROM turns WHERE session_id=?", session_id)
    ordinary = _ordinary_entries(store.get_log(hub_dir, session_id, conn=db), seats, turns)
    by_seq = {entry["seq"]: entry for entry in _consensus(ordinary)}
    if any(seq not in by_seq for seq in seqs):
        raise BoardError("superseded sequences must identify active consensus", 409)
    violations = check_curator_invariants([by_seq[seq] for seq in seqs], text)
    data = {"supersedes": seqs, "violations": violations}
    if violations:
        ask = _meta_report(hub_dir, session, "curator", f"Curator proposal requires human review.\n\n{text}",
                           {**data, "replacement": text}, db, ask=True, meta_seat=meta_seat)
        return ask, violations
    return _meta_report(hub_dir, session, "curator", text, data, db, meta_seat=meta_seat), []


def process_curator_proposal(hub_dir, session_id, proposal):
    """Publish a read-only proposal or persist an ask before returning a 409."""
    with store.write_transaction(hub_dir) as db:
        result, violations = _curator_result(hub_dir, session_id, proposal, db)
    if violations:
        raise BoardError("curator invariants require human review", 409, violations=violations, ask_seq=result["re"])
    return result


_HUMAN_TOPICS = {
    "legal": r"\b(?:legal|law(?:s|ful)?|licen[cs]e|copyright|compliance|regulatory|liability)\b|法律|法务|合规|授权",
    "budget": r"\b(?:budget|price|pricing|spend|costs?|billing|payment|purchase|currency|USD|EUR|JPY|CNY)\b|[$€£¥]|预算|花费|成本|付费",
    "taste": r"\b(?:taste|aesthetics?|preferences?|subjective|styling|visual style|color palette)\b|审美|品味|偏好|风格",
}


def _critic_result(hub_dir, session_id, report, db, meta_seat=None):
    session = _session(db, session_id)
    if isinstance(report, str):
        report = {"status": "ok"} if report.strip().casefold() == "ok" else {"text": report}
    if not isinstance(report, dict):
        raise BoardError("critic output must be an object")
    text, proposals = report.get("text", ""), report.get("proposals", [])
    if not isinstance(text, str) or not isinstance(proposals, list) or len(proposals) > 2:
        raise BoardError("critic report may have at most two proposals")
    if report.get("status") == "ok":
        if not text.strip() and not proposals:
            return None
        raise BoardError("silent critic status cannot include a report")
    rendered = [text.strip()] if text.strip() else []
    topics = set()
    for proposal in proposals:
        details = {"text": proposal} if isinstance(proposal, str) else proposal
        if not isinstance(details, dict) or not isinstance(details.get("text"), str) or not details["text"].strip():
            raise BoardError("critic proposal requires text")
        rendered.append("- " + details["text"].strip())
        category = details.get("category", "")
        if not isinstance(category, str):
            raise BoardError("critic proposal category must be text")
        if category.casefold() in _HUMAN_TOPICS:
            topics.add(category.casefold())
    body = "\n".join(rendered)
    if not body or len(body.splitlines()) > 10:
        raise BoardError("critic report must contain one to ten lines")
    topics.update(topic for topic, pattern in _HUMAN_TOPICS.items() if re.search(pattern, body, re.IGNORECASE))
    data = {"proposals": proposals, "topics_requiring_human": sorted(topics)}
    return _meta_report(hub_dir, session, "critic", body, data, db, ask=bool(topics), meta_seat=meta_seat)


def process_critic_report(hub_dir, session_id, report):
    with store.write_transaction(hub_dir) as db:
        return _critic_result(hub_dir, session_id, report, db)


def _meta_tool_submission(db, turn, role):
    tool = "submit_pin_diff" if role == "curator" else "submit_critique"
    sid, tid = turn["session_id"], turn["id"]
    effect = store._select_one(db, "SELECT result_json FROM settle_effects WHERE session_id=? AND turn_id=? "
                               "AND status='done' AND (step_name=? OR effect_key IN (?, ?)) "
                               "ORDER BY created_at DESC, rowid DESC LIMIT 1", sid, tid, tool, tool, f"mcp:{tool}")
    if effect:
        value = effect["result"]
        if isinstance(value, dict):
            value = value.get("entry", value)
        if not isinstance(value, dict):
            raise BoardError(f"invalid {tool} result")
        return value
    field = "pin_diff" if role == "curator" else "critique"
    return store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND from_seat=? "
                             "AND json_extract(data_json,'$.turn')=? AND json_extract(data_json,?) IS NOT NULL "
                             "ORDER BY seq DESC LIMIT 1", sid, turn["seat_id"], tid, f"$.{field}")


def _curator_tool_result(hub_dir, sid, submission, db, seat):
    payload = submission.get("data") or submission
    if not isinstance(payload, dict):
        raise BoardError("invalid submit_pin_diff result")
    diff = payload.get("pin_diff", payload)
    if not isinstance(diff, dict):
        raise BoardError("invalid submit_pin_diff result")
    added, removed = diff.get("add") or [], diff.get("remove") or []
    if (not isinstance(added, list) or any(not isinstance(text, str) or not text.strip() for text in added)
            or not isinstance(removed, list) or any(type(seq) is not int or seq <= 0 for seq in removed)
            or not (added or removed)):
        raise BoardError("invalid submit_pin_diff result")
    if added and removed:
        report, _ = _curator_result(hub_dir, sid, {"supersedes": removed, "text": "\n".join(added)}, db, seat)
        return report
    text = "\n".join(added) if added else "Review removal of pins " + ", ".join(f"#{seq}" for seq in removed)
    return _meta_report(hub_dir, _session(db, sid), "curator", text, {"pin_diff": diff}, db,
                        ask=bool(removed), meta_seat=seat)


def _meta_reply(turn, entry, output):
    if output is None:
        outcome = turn.get("frozen_outcome") or {}
        data = (entry or {}).get("data") or {}
        output = (outcome.get("meta_output") or data.get("meta_output") or outcome.get("reply")
                  or outcome.get("text") or (entry or {}).get("text"))
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except (ValueError, RecursionError):
            raise BoardError("meta output must be JSON") from None
    if not isinstance(output, dict):
        raise BoardError("meta output must be a JSON object")
    return output


def on_turn_finished(hub_dir, session_id, turn_id, *, output=None, now=None, conn=None):
    """Settle engine effects once a terminal turn is durable, then reevaluate subscriptions."""
    with store.write_transaction(hub_dir, conn=conn) as db:
        turn = store.get_turn(hub_dir, session_id, turn_id, conn=db)
        if turn["status"] in INFLIGHT:
            return {"fired": [], "meta_report": None}
        seat = _seat(db, session_id, turn["seat_id"])
        role = _meta_role(seat)
        meta = _is_meta(seat) or turn.get("no_trigger_meta")
        keys = (session_id, turn_id, "engine:finished")
        prior = store._select_one(db, "SELECT result_json FROM settle_effects "
                                    "WHERE session_id=? AND turn_id=? AND effect_key=?", *keys)
        effect = prior["result"] if prior else {}
        if prior is None:
            entry = store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", session_id, turn["reply_seq"])
            result = _turn_result(turn, entry)
            if role and result["exit_code"] == 0 and result["status"] in _SUCCESS:
                try:
                    submission = _meta_tool_submission(db, turn, role)
                    if submission is not None and role == "curator":
                        report = _curator_tool_result(hub_dir, session_id, submission, db, turn["seat_id"])
                    elif submission is not None:
                        report = _critic_result(hub_dir, session_id, {"text": submission.get("text")}, db, turn["seat_id"])
                    elif role == "curator":
                        reply = _meta_reply(turn, entry, output)
                        report, _ = _curator_result(hub_dir, session_id, reply, db, turn["seat_id"])
                    else:
                        reply = _meta_reply(turn, entry, output)
                        report = _critic_result(hub_dir, session_id, reply, db, turn["seat_id"])
                    effect["meta_report"] = report
                except BoardError as error:
                    effect["error"] = {"message": str(error), "status": error.status}
                    session = _session(db, session_id)
                    effect["error_entry"] = store.append_entry(
                        hub_dir, session_id, kind="note", from_seat=_SYSTEM, to=[HUMAN, session["lead_seat"]],
                        re=turn["reply_seq"], text=f"{role.title()} turn {turn_id}: {error}",
                        data={"turn": turn_id, **effect["error"], "no_trigger_meta": True}, conn=db)
            if turn["project_id"] and not meta:
                project = _project(db, turn["project_id"], session_id)
                previous = project["checkpoint"] or {}
                failures = previous.get("failed_attempts") or []
                failed = (result["exit_code"] != 0 or result["status"] not in _SUCCESS
                          or result["receipt_status"] in {"failed", "blocked", "invalid_receipt"})
                if failed:
                    failures = [*failures, result]
                last = previous.get("last_turn") or {}
                checkpoint = {"failed_attempts": failures}
                if result["turn_num"] >= last.get("turn_num", 0):
                    capsule = workspace.git_state_capsule(result["cwd"])
                    steps = turn["steps"] or {}
                    adapter = adapters.load_adapters(hub_dir).get(turn["harness"], {})
                    if (not failed and result["receipt_status"] in {"done", None}
                            and last.get("receipt_status") == "done" and last.get("exit_code") == 0
                            and last.get("status") in _SUCCESS
                            and result["attempt_id"] == last.get("attempt_id") and result["cwd"] == last.get("cwd")
                            and capsule == previous.get("git_capsule") and not steps
                            and seat and not adapters.needs_ws_lock(adapter, seat)):
                        # Keep the gate bound to the work turn and recheck its input fingerprint at closure.
                        effect["checkpoint_unchanged"] = True
                    else:
                        checkpoint.update(last_turn=result, workspace=result["cwd"], git_capsule=capsule)
                effect["checkpoint_version"] = record_checkpoint(
                    hub_dir, project["id"], checkpoint,
                    session_id=session_id, conn=db)["checkpoint_version"]
            db.execute("INSERT INTO settle_effects (session_id, turn_id, effect_key, step_name, status, result_json, created_at) "
                       "VALUES (?, ?, ?, 'engine', 'done', ?, ?)", (*keys, store.dumps(effect), now_iso()))
    fired = [] if meta else fire_due_continuations(hub_dir, session_id, now, conn=conn)
    return {"meta_report": None, **effect, "fired": fired, "dedup": bool(prior)}


def run_meta(hub_dir, session_id, role):
    """Admit a human-requested review through the same seat and quota guards."""
    if role not in _ROLES:
        raise BoardError("unknown meta role", 404)
    defaults = config.load_defaults(hub_dir)
    preset = defaults.get("seat_presets", {}).get(role, {})
    definitions = adapters.load_adapters(hub_dir)
    with store._read_snapshot(hub_dir) as db:
        session = _session(db, session_id)
        existing = _seat(db, session_id, session["lead_seat"])
    available = _available_harnesses(definitions)
    if existing and existing["harness"] not in available:
        available.append(existing["harness"])
    settings = heartbeat_settings(hub_dir, session)
    preferred = settings.get(role, {}).get("prefer_harnesses", preset.get("prefer_harnesses", []))
    candidates = list(dict.fromkeys([*(name for name in preferred if name in available), *available]))
    template = (config.KIT / f"prompt.{role}.md").read_text(encoding="utf-8").strip()
    now = _epoch()
    metrics = collect(hub_dir, session_id, now)
    with store.write_transaction(hub_dir) as db:
        session = _session(db, session_id)
        if session["status"] != "active":
            raise BoardError("session archived", 409)
        wake = _wake_meta(hub_dir, db, session, role, metrics, [], now, settings, template, definitions,
                          candidates, preset)
    if not wake:
        raise BoardError("meta seat unavailable, busy, or rate limited", 409)
    return wake
