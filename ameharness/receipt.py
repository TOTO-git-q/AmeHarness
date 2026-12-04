"""Validate receipt channels and assemble the board's evidence-backed reply."""

from contextlib import closing
from datetime import datetime
import json
import math
import os
from pathlib import Path
import posixpath
import re

from . import config, store, workspace
from .contracts import BoardError, now_iso

RECEIPT_PIN = "receipt:submit"
_OPTIONAL_FIELDS = {"host_verified": {"type": "boolean"}, "target_env": {"type": "string"}}
_JSON_FENCE = re.compile(r"(\x60{3,}|~{3,})(?:json)?[ \t]*\r?\n(.*?)\r?\n(\1[\x60~]*)[ \t]*", re.S | re.I)


def receipt_policy(hub_dir=None):
    return config.dflt("receipt", fallback={}, hub_dir=hub_dir)


def receipt_mode(session, seat, allow_prose=False, *, hub_dir=None):
    want = seat.get("receipt_override", seat.get("receipt"))
    alias = seat.get("tool_json_only")
    if want is None and alias is not None:
        want = "json" if alias else None
    elif want is None and not seat.get("preset"):
        if (seat.get("harness") in receipt_policy(hub_dir).get("harnesses", [])
                and seat.get("id") != (session.get("lead_seat") or session.get("lead"))):
            want = "json"
    if want in ("prose", "advisory") or want == "json" and allow_prose:
        return "prose"
    return "json" if want == "json" else None


def load_schema(hub_dir=None):
    name = config.path_component(receipt_policy(hub_dir).get("schema") or "receipt.schema.json")
    fallback = False
    for path in (config.hub(hub_dir) / name, config.KIT / "receipt.schema.json"):
        try:
            schema = json.loads(config.native_path(path).read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            fallback = True
            continue
        if isinstance(schema, dict):
            return path, schema, fallback
        fallback = True
    raise BoardError("receipt schema unavailable", 500)


def receipt_schema_file(hub_dir=None):
    return load_schema(hub_dir)[0]


def _schema_error(value, schema, where="$"):
    def number(x):
        return type(x) is int or type(x) is float and math.isfinite(x)

    validators = {"string": lambda x: isinstance(x, str), "boolean": lambda x: type(x) is bool,
                  "integer": lambda x: type(x) is int, "number": number,
                  "object": lambda x: isinstance(x, dict), "array": lambda x: isinstance(x, list),
                  "null": lambda x: x is None}
    kinds = schema.get("type")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if not any(validators[kind](value) for kind in kinds if kind in validators):
            return f"{where}: expected {' or '.join(kinds)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{where}: unexpected value"
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                return f"{where}.{key}: missing"
        if schema.get("additionalProperties") is False and set(value) - props.keys():
            return f"{where}: unexpected fields"
        for key in props.keys() & value.keys():
            if error := _schema_error(value[key], props[key], f"{where}.{key}"):
                return error
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            if error := _schema_error(item, schema["items"], f"{where}[{index}]"):
                return error
    return None


def submission_schema(schema):
    return {**schema, "properties": {**_OPTIONAL_FIELDS, **schema.get("properties", {})}}


def parse_receipt(text, schema):
    """Accept one JSON object, optionally enclosed in a single Markdown fence."""
    if isinstance(text, dict):
        parsed = text
    else:
        text = str(text or "").strip()
        if not text:
            return None, "empty"
        fence = _JSON_FENCE.fullmatch(text)
        if fence and set(fence[3]) == {fence[1][0]}:
            text = fence[2]
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            return None, "not_json"
    if not isinstance(parsed, dict):
        return None, "not_an_object"
    error = _schema_error(parsed, submission_schema(schema))
    return (None, f"schema: {error}") if error else (parsed, None)


def pin_receipt(root, sid, tid, receipt, *, attempt_id=None, conn=None):
    """Accept one immutable submission for the running turn's current attempt."""
    checked, error = parse_receipt(receipt, load_schema(root)[1])
    if error:
        raise BoardError(f"invalid receipt ({error})")
    with store.write_transaction(root, conn=conn) as db:
        turn = store.get_turn(root, sid, tid, conn=db)
        if attempt_id is not None and attempt_id != turn["attempt_id"]:
            raise BoardError("receipt attempt does not own this turn", 403)
        if (turn["status"] != "running" or turn["stop_requested"] or turn.get("receipt_pin_closed")
                or turn["ended_at"] or turn.get("receipt_mode") != "json"):
            raise BoardError("turn cannot accept a receipt", 409)
        prior = pinned_receipt(db, sid, turn)
        if prior is not None:
            if prior != checked:
                raise BoardError("a different receipt is already pinned for this turn attempt", 409)
            return {"ok": True, "dedup": True}
        submission = {"attempt_id": turn["attempt_id"], "receipt": checked}
        db.execute(
            "INSERT INTO settle_effects VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(session_id,turn_id,effect_key) DO UPDATE SET "
            "result_json=excluded.result_json,created_at=excluded.created_at",
            (sid, tid, RECEIPT_PIN, "submit_receipt", "done", store.dumps(submission), now_iso()))
        return {"ok": True, "dedup": False}


def pinned_receipt(db, session_id, turn):
    row = db.execute("SELECT result_json FROM settle_effects WHERE session_id=? AND turn_id=? AND effect_key=?",
                     (session_id, turn["id"], RECEIPT_PIN)).fetchone()
    pin = json.loads(row[0]) if row else turn.get("receipt_pin")
    if isinstance(pin, dict) and pin.get("attempt_id") == turn.get("attempt_id"):
        return pin.get("receipt", pin)
    return None


def turn_files(hub_dir, session_id, turn_id, cwd):
    by_provenance = {"observed_candidate": {}, "unknown": {}}
    with closing(store.connect(hub_dir)) as db:
        rows = db.execute("""
            SELECT f.path, f.change, f.sha, f.size, s.provenance
              FROM step_files f JOIN steps s ON s.session_id=f.session_id AND s.n=f.step_n
             WHERE s.session_id=? AND (
                (s.turn_id=? AND s.provenance IN ('private_out','tool_verified')) OR
                (s.observed_turn=? AND s.provenance IN ('observed_candidate','unknown')))
             ORDER BY f.step_n, f.id
        """, (session_id, turn_id, turn_id)).fetchall()
    confirmed = {}
    for row in rows:
        file = dict(row)
        if cwd and workspace.under(file["path"], cwd):
            file["path"] = os.path.relpath(file["path"], cwd).replace(os.sep, "/")
        if file["provenance"] in ("private_out", "tool_verified"):
            confirmed[file["path"]] = file
        else:
            by_provenance[file["provenance"]][file["path"]] = file
    # a version first seen as a candidate and then confirmed by the tool that wrote it is listed once, as confirmed
    open_ = {name: [file for path, file in files.items() if (confirmed.get(path) or {}).get("sha") != file["sha"]]
             for name, files in by_provenance.items()}
    return list(confirmed.values()), open_["observed_candidate"], open_["unknown"]


def _clip(text, limit):
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"


_CAPS = {"items": 20, "item_chars": 160, "decision_chars": 400, "blocker_chars": 200, "cmd_chars": 200,
         "metric_chars": 40}
_FILE_LISTS = ("files_changed", "candidate_files", "files_unattributed")


def _caps(limits):
    return {key: max(1, min(cap, int((limits or {}).get(key, cap)))) for key, cap in _CAPS.items()}


def brief_files(files, cap):
    """A file list of at most cap rows: (the files still named one by one, the folders standing for the rest).
    The fullest folder is folded first, so a cache of hundreds goes before the two sources beside it; while there
    are still too many rows the deepest one moves into its parent. A folder row says how many files and bytes."""
    files = list(files or [])
    if len(files) <= cap:
        return files, []
    listed, folded = {}, {}
    for file in files:
        listed.setdefault(posixpath.dirname(str(file["path"]).replace("\\", "/")), []).append(file)

    def fold(folder, count, size):
        row = folded.setdefault(folder, [0, 0])
        row[0] += count
        row[1] += size

    while sum(map(len, listed.values())) + len(folded) > cap:
        full = max(listed, key=lambda folder: (len(listed[folder]), folder.count("/"), folder), default=None)
        deep = max([*listed, *folded], key=lambda folder: (folder.count("/"), folder))
        if full is not None and len(listed[full]) > 1 or deep in listed:
            folder = full if len(listed[full]) > 1 else deep
            rows = listed.pop(folder)
            fold(folder, len(rows), sum(int(row.get("size") or 0) for row in rows))
        else:
            fold(posixpath.dirname(deep), *folded.pop(deep))
    named = {id(file) for rows in listed.values() for file in rows}
    return ([file for file in files if id(file) in named],
            [{"folder": folder, "files": count, "bytes": size} for folder, (count, size) in sorted(folded.items())])


def brief_record(record, limits=None):
    """A receipt whose file lists a reader can take in: each one over the limit is cut by brief_files and what it
    folded is stated under "folded". Applied when a receipt is closed and again wherever one is shown to a seat,
    so a receipt closed before this limit existed reads the same as a new one."""
    cap = _caps(limits)["items"]
    out, folded = dict(record), dict(record.get("folded") or {})
    for key in _FILE_LISTS:
        rows = record.get(key)
        if isinstance(rows, list) and len(rows) > cap and all(isinstance(row, dict) and "path" in row for row in rows):
            out[key], rest = brief_files(rows, cap)
            folded[key] = [*folded.get(key, []), *rest]
    if folded:
        out["folded"] = folded
    return out


def reconcile_receipt(rec, changed, cwd, limits=None, *, candidates=(), unattributed=(), out_dir=None, roots=()):
    caps = _caps(limits)
    cut = set()

    def short(value, cap, field):
        clipped = _clip(str(value), caps[cap])
        if clipped != value:
            cut.add(field)
        return clipped

    def few(field):
        rows = rec.get(field) or []
        if len(rows) > caps["items"]:
            cut.add(field)
        return rows[:caps["items"]]

    out = {
        "status": rec["status"],
        "completed": [short(x, "item_chars", "completed") for x in few("completed")],
        # what the seat settled by itself: posted to the board as its own worklog, one entry per decision
        "decisions": [short(x, "decision_chars", "decisions") for x in few("decisions") if x.strip()],
        # artifact_paths: where the artifacts it reported really are, for the rail and the stage
        "reported_artifacts": [], "artifact_paths": [], "files_changed": changed, "candidate_files": list(candidates),
        "metrics": [{"name": short(m["name"], "metric_chars", "metrics"),
                     "value": short(m["value"], "metric_chars", "metrics")
                     if isinstance(m["value"], str) else m["value"]} for m in few("metrics")],
        "commands": [{"cmd": short(c["cmd"], "cmd_chars", "commands"), "exit_code": c["exit_code"]}
                     for c in few("commands")],
        "blocker": short(rec.get("blocker") or "", "blocker_chars", "blocker") if rec["status"] != "done" else "",
    }
    out.update({key: rec[key] for key in _OPTIONAL_FIELDS if key in rec})
    if unattributed:
        out["files_unattributed"] = list(unattributed)
    weak = {workspace.ws_key(os.path.join(cwd or "", f["path"])) for f in [*candidates, *unattributed]}
    for name in few("artifacts"):
        if not name or not name.strip():
            continue
        artifact = locate(name, cwd, out_dir, roots, Path.is_file)
        state = ("missing" if artifact is None else "artifacts_unverified"
                 if workspace.ws_key(artifact) in weak else "reported_artifacts")
        out.setdefault(state, []).append(short(name, "item_chars", "artifacts"))
        if artifact is not None:
            out["artifact_paths"].append(artifact.as_posix())
    if cut:
        out["truncated"] = sorted(cut)
    return out


def locate(name, cwd, out_dir, roots=(), exists=Path.exists):
    """Where a path a seat named really is: absolute, or relative to the seat's folder or its turn's out folder,
    and only inside the folders the session may read. None when there is no such thing."""
    try:
        bases = [base for base in (cwd, out_dir, *roots) if base]
        paths = [Path(name)] if os.path.isabs(name) else [Path(base) / name for base in (cwd, out_dir) if base]
        return next((Path(os.path.normpath(path)) for path in paths
                     if any(workspace.under(path, base) for base in bases) and exists(config.native_path(path))), None)
    except (OSError, ValueError):
        return None


def shown_ref(text, cwd, out_dir, roots=()):
    """A `[show]` line as a ref the stage can open: a web address, or a file or folder (see locate)."""
    name = text.strip().strip("\x60\"'<>").strip()
    if re.match(r"https?://", name, re.I):
        return {"url": name}
    found = locate(name, cwd, out_dir, roots) if name else None
    return {"path": found.as_posix()} if found else None


def fact_lines(text, policy):
    limits = policy.get("fact_lines", {})
    patterns = [re.compile(pattern) for pattern in limits.get("patterns", [])]
    found = []
    for line in text.splitlines():
        line = line.strip().strip("\x60").strip()
        if any(pattern.search(line) for pattern in patterns):
            line = _clip(line, min(200, int(limits.get("chars", 200))))
            if line not in found:
                found.append(line)
        if len(found) >= int(limits.get("max", 12)):
            break
    return found


def _stderr_details(path, reply, policy, failed):
    trace = []
    try:
        if failed:
            with config.native_path(path).open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    if line.strip() == "Traceback (most recent call last):":
                        trace = [line.rstrip("\r\n")]
                    elif trace:
                        trace.append(line.rstrip("\r\n"))
                        if len(trace) > 30:
                            del trace[1]
            limit = min(30, int(policy.get("traceback_lines", 30)))
            if trace and limit > 0:
                return {"traceback": [trace[0], *trace[max(1, len(trace) - limit + 1):]]}
        with config.native_path(path).open("rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - 4000))
            reply += "\n" + stream.read().decode("utf-8", "replace")
    except OSError:
        pass
    facts = fact_lines(reply, policy)
    return {"facts": facts} if facts else {}


def delivery_verdict(status, rc, claimed=None, *, no_reply=False):
    if status != "done" or rc not in (None, 0):
        return "failed"
    return claimed or ("no_reply" if no_reply else "done")


def turn_artifacts(root, sid, tid, *, verified, candidates, unknown=()):
    artifacts = {}
    if candidates:
        workspace.project_candidate_patch(root, sid, tid)
        artifacts["candidate_patch"] = f"turns/{tid}/candidate.patch"
    if verified or candidates or unknown:
        workspace.project_verified_diff(root, sid, tid)
        artifacts["diff_patch"] = f"turns/{tid}/diff.patch"
    return artifacts


def render_receipt(record):
    return "\x60\x60\x60json\n" + json.dumps(record, ensure_ascii=False, indent=1) + "\n\x60\x60\x60"


def receipt_close(hub_dir, session_id, turn, status, reply, *, rc=None, usage=None, ended=None, pin=None,
                  native=None, roots=()):
    """Choose the first valid channel, then replace worker claims with workspace evidence."""
    td = config.turn_dir(hub_dir, session_id, turn["id"])
    config.atomic_write(td / "raw_reply.txt", reply.encode("utf-8"))
    mode = turn.get("receipt_mode")
    changed, candidates, unknown = turn_files(hub_dir, session_id, turn["id"], turn.get("cwd"))
    artifacts = turn_artifacts(hub_dir, session_id, turn["id"], verified=changed, candidates=candidates, unknown=unknown)
    base = {"receipt_mode": mode, "harness": turn["harness"], "untrusted": True, "artifacts": artifacts,
            "claimed_receipt_status": None, "process_exit_code": rc,
            "effective_delivery_status": delivery_verdict(status, rc)}
    if mode == "prose":
        return reply, base
    policy = receipt_policy(hub_dir)
    started = turn.get("started_at")
    duration = (datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds() if started and ended else None
    details = {"files_changed": changed, "candidate_files": candidates, "artifacts": artifacts,
               "runtime": {"exit_code": rc, "duration_sec": duration, "input_tokens": (usage or {}).get("input"),
                           "output_tokens": (usage or {}).get("output"), "trigger_reason": turn.get("trigger_reason")}}
    details.update(artifacts)
    if unknown:
        details["files_unattributed"] = unknown
    _, schema, fallback = load_schema(hub_dir)
    if fallback:
        details["schema_fallback"] = True
    reason = "empty"
    for source, value in (("mcp", pin), ("native", native), ("text", reply)):
        if value is None:
            continue
        reported, reason = parse_receipt(value, schema)
        if reported is not None:
            checked = reconcile_receipt(reported, changed, turn.get("cwd"), policy.get("limits"),
                                        candidates=candidates, unattributed=unknown, out_dir=td / "out", roots=roots)
            claimed = reported["status"]
            effective = delivery_verdict(status, rc, claimed)
            base.update(claimed_receipt_status=claimed, effective_delivery_status=effective)
            checked.update(details, status=effective, claimed_receipt_status=claimed, process_exit_code=rc,
                           effective_delivery_status=effective)
            checked = brief_record(checked, policy.get("limits"))
            if checked.get("truncated"):
                # what was cut for the board is still whole in what the seat wrote: say where
                checked["untruncated"] = str(td / "raw_reply.txt")
            return render_receipt(checked), {
                **base, "receipt": checked, "receipt_source": source}
    failed = base["effective_delivery_status"] == "failed"
    details.update(_stderr_details(td / "stderr.log", reply if reason == "not_json" else "", policy, failed))
    if not failed:
        base["effective_delivery_status"] = "invalid_receipt"
    details.update(claimed_receipt_status=None, process_exit_code=rc,
                   effective_delivery_status=base["effective_delivery_status"])
    details = brief_record(details, policy.get("limits"))
    if failed:
        return "", {**base, "receipt": {"status": "no_receipt", **details}}
    message = (policy.get("words", {}).get("invalid") or "Invalid receipt ({reason}). Raw reply at {raw}")
    return message.format(reason=reason, raw=f"turns/{turn['id']}/raw_reply.txt"), {
        **base, "receipt": {"status": "invalid_receipt", "reason": reason, **details}}
