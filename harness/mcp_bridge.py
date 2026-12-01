"""Turn-scoped Harness Board tools over MCP JSON-RPC 2.0."""

import argparse
from dataclasses import dataclass
from functools import partial
from inspect import signature
import json
import logging
import math
import os
import secrets
import sys
from uuid import uuid4
from urllib.parse import quote, unquote

from . import browser, config, engine, receipt as receipts, store
from .contracts import BoardError, HUMAN, INFLIGHT, PROPOSE_OPS, TRANSITIONS, now_iso


log = logging.getLogger(__name__)
_LIVE = tuple(status for status in INFLIGHT if status != "settling")
_LIVE_SQL = ", ".join(f"'{status}'" for status in _LIVE)
_RECEIPT_SCHEMA = receipts.submission_schema(config.read_json(config.KIT / "receipt.schema.json"))
_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")


class _TokenError(BoardError):
    pass


def _hub_id(root):
    return os.path.normcase(str(root))


def _live(row):
    return (row and row["session_status"] == "active" and row["status"] in _LIVE
            and not row["stop_requested"] and not row["ended_at"])


def _preset(defaults, name):
    preset = defaults.get("seat_presets", {}).get(name)
    return preset if isinstance(preset, dict) else {}


def _grants(explicit, preset):
    names = preset.get("mcp_tools", []) if explicit is None else explicit
    return [name for name in _TOOLS if name in names] if isinstance(names, list) else []


def issue_turn_token(hub_dir, session_id, seat_id, turn_id, attempt_id=None, *, conn=None):
    """Issue one credential per live turn binding, freezing configured grants on first issue.

    Omit attempt_id to use the attempt already recorded by admission.
    """
    root = config.hub(hub_dir)
    defaults = config.load_defaults(root)
    with store.write_transaction(root, conn=conn) as db:
        row = store._select_one(db, """
            SELECT t.attempt_id, t.status, t.stop_requested, t.ended_at,
                   s.status AS session_status, seat.preset, seat.mcp_tools_json
            FROM turns t JOIN sessions s ON s.id=t.session_id
            JOIN seats seat ON seat.session_id=t.session_id AND seat.id=t.seat_id
            WHERE t.session_id=? AND t.id=? AND t.seat_id=?
            """, session_id, turn_id, seat_id)
        if seat_id == HUMAN or not _live(row) or (attempt_id is not None and attempt_id != row["attempt_id"]):
            raise BoardError("cannot issue a token for this turn binding", 403)
        attempt_id = row["attempt_id"]
        prior = db.execute("""
            SELECT token, revoked FROM turn_tokens
            WHERE hub_id=? AND session_id=? AND seat_id=? AND turn_id=? AND attempt_id IS ?
            """, (_hub_id(root), session_id, seat_id, turn_id, attempt_id)).fetchone()
        if prior:
            if prior["revoked"]:
                raise BoardError("turn credential was revoked", 403)
            return prior["token"]

        # The runner and recovery can update turns directly through Wave A's DB.
        # Bind revocation to that same commit, including stop during settlement.
        db.execute(f"""
            CREATE TRIGGER IF NOT EXISTS mcp_revoke_ended_turn
            AFTER UPDATE OF status, stop_requested, ended_at, attempt_id, seat_id ON turns
            WHEN NEW.status IS NULL OR NEW.status NOT IN ({_LIVE_SQL}) OR NEW.stop_requested
              OR NEW.ended_at IS NOT NULL OR NEW.attempt_id IS NOT OLD.attempt_id
              OR NEW.seat_id IS NOT OLD.seat_id
            BEGIN
                UPDATE turn_tokens SET revoked=1, revoked_at=strftime('%Y-%m-%dT%H:%M:%f000+00:00','now')
                WHERE session_id=OLD.session_id AND turn_id=OLD.id AND revoked=0;
            END
            """)
        db.execute("""
            CREATE TRIGGER IF NOT EXISTS mcp_revoke_deleted_turn
            AFTER DELETE ON turns
            BEGIN
                UPDATE turn_tokens SET revoked=1, revoked_at=strftime('%Y-%m-%dT%H:%M:%f000+00:00','now')
                WHERE session_id=OLD.session_id AND turn_id=OLD.id AND revoked=0;
            END
            """)
        token = "hbt_" + secrets.token_hex(24)
        allowed = _grants(row["mcp_tools"], _preset(defaults, row["preset"]))
        store._insert(db, "turn_tokens", {
            "token": token, "hub_id": _hub_id(root), "session_id": session_id, "seat_id": seat_id,
            "turn_id": turn_id, "attempt_id": attempt_id, "allowed_tools_json": store.dumps(allowed),
            "created_at": now_iso(),
        })
        return token


def verify_turn_token(hub_dir, turn_token, *, tool=None, conn=None):
    """Return the verified binding and frozen tools or raise BoardError."""
    root = config.hub(hub_dir)
    if not isinstance(turn_token, str) or not turn_token:
        raise _TokenError("invalid or expired turn token", 401)
    with store._read_snapshot(root, conn) as db:
        row = store._select_one(db, """
            SELECT k.hub_id, k.session_id, k.seat_id, k.turn_id, k.attempt_id,
                   k.allowed_tools_json, t.status, t.stop_requested, t.ended_at,
                   t.project_id, t.receipt_mode, t.allow_prose, t.harness,
                   s.status AS session_status, s.lead_seat, seat.preset, seat.tool_json_only
            FROM turn_tokens k
            JOIN turns t ON t.session_id=k.session_id AND t.id=k.turn_id
                AND t.seat_id=k.seat_id AND t.attempt_id IS k.attempt_id
            JOIN sessions s ON s.id=k.session_id
            JOIN seats seat ON seat.session_id=k.session_id AND seat.id=k.seat_id
            WHERE k.token=? AND k.hub_id=? AND k.revoked=0 AND k.seat_id<>?
            """, turn_token, _hub_id(root), HUMAN)
        if not _live(row):
            raise _TokenError("invalid or expired turn token", 401)
        if tool is not None and tool not in row["allowed_tools"]:
            raise _TokenError("tool is outside this turn's grants", 403)
        return row


def revoke_turn_token(hub_dir, turn_token=None, *, session_id=None, turn_id=None, conn=None):
    """Revoke by exact token or by session and turn. Return the count changed."""
    if turn_token is not None and session_id is None and turn_id is None:
        where, args = "token=?", (turn_token,)
    elif turn_token is None and session_id is not None and turn_id is not None:
        where, args = "session_id=? AND turn_id=?", (session_id, turn_id)
    else:
        raise ValueError("provide a token or a session and turn")
    root = config.hub(hub_dir)
    with store.write_transaction(root, conn=conn) as db:
        return db.execute(f"UPDATE turn_tokens SET revoked=1, revoked_at=? WHERE hub_id=? AND revoked=0 AND {where}",
                          (now_iso(), _hub_id(root), *args)).rowcount


def _number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


_TYPE_CHECKS = {
    "object": lambda v: isinstance(v, dict), "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str), "boolean": lambda v: type(v) is bool,
    "number": _number, "integer": lambda v: type(v) is int, "null": lambda v: v is None,
}


def _validate(value, schema, path):
    types = schema["type"]
    types = [types] if isinstance(types, str) else types
    if not any(_TYPE_CHECKS[kind](value) for kind in types):
        raise BoardError(f"{path}: expected {' or '.join(types)}")
    if "enum" in schema and value not in schema["enum"]:
        raise BoardError(f"{path}: expected one of {', '.join(schema['enum'])}")
    if "minimum" in schema and value < schema["minimum"]:
        raise BoardError(f"{path}: minimum is {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        raise BoardError(f"{path}: maximum is {schema['maximum']}")
    if "minLength" in schema and len(value) < schema["minLength"]:
        raise BoardError(f"{path}: must be nonempty")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                raise BoardError(f"{path}.{key}: required")
        for key, item in value.items():
            if key in props:
                _validate(item, props[key], f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                raise BoardError(f"{path}.{key}: unexpected field")
    elif isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            _validate(item, schema["items"], f"{path}[{i}]")


_STRING = {"type": "string"}
_ID = {"type": "string", "minLength": 1}
_SEQ = {"type": "integer", "minimum": 1, "maximum": 2**63 - 1}
_OFFSET = {**_SEQ, "minimum": 0}
_LIMIT = {**_SEQ, "maximum": 1000}
_NUMBER = {"type": "number", "minimum": 0}
_BOOL = {"type": "boolean"}
_OBJECT = {"type": "object"}
_ARRAY = {"type": "array"}


def _array(items):
    return {"type": "array", "items": items}


def _choices(*values):
    return {"type": "string", "enum": list(values)}


@dataclass(frozen=True)
class _Tool:
    handler: object
    description: str
    schema: dict
    read_only: bool

    def descriptor(self, name):
        return {"name": name, "description": self.description, "inputSchema": self.schema}


_TOOLS = {}


def _tool(description, *, required=None, optional=None, read_only=False):
    required = required or {}
    schema = {"type": "object", "properties": {**required, **(optional or {})},
              "required": list(required), "additionalProperties": False}

    def register(handler):
        _TOOLS[handler.__name__] = _Tool(handler, description, schema, read_only)
        return handler

    return register


@dataclass(frozen=True)
class _Call:
    root: object
    db: object
    auth: dict
    defaults: dict
    after_commit: list

    @property
    def sid(self):
        return self.auth["session_id"]

    @property
    def seat(self):
        return self.auth["seat_id"]

    @property
    def tid(self):
        return self.auth["turn_id"]

    def append(self, **fields):
        return store.append_entry(self.root, self.sid, from_seat=self.seat, conn=self.db, **fields)

    def can_read(self, entry):
        return (not (entry.get("data") or {}).get("untrusted") or entry["from"] == self.seat
                or self.seat in (entry["to"] or []))

    def entry(self, seq):
        row = store._select_one(self.db, "SELECT * FROM entries WHERE session_id=? AND seq=?", self.sid, seq)
        if row is not None:
            entry = store._entry_view(row)
            if self.can_read(entry):
                return entry
        raise BoardError(f"entry #{seq} not found", 404)


@_tool("Read active pins visible to this seat.", read_only=True)
def read_pins(call):
    rows = store._select_all(call.db, "SELECT * FROM entries WHERE session_id=? AND kind='pin' "
                            "AND state='active' ORDER BY seq", call.sid)
    entries = map(store._entry_view, rows)
    return {"pins": [entry for entry in entries if call.can_read(entry)]}


@_tool("Read visible entries after a sequence number.", read_only=True,
       optional={"after": _OFFSET, "limit": _LIMIT, "kinds": _array(_ID)})
def read_entries(call, after=0, limit=100, kinds=None):
    entries = []
    while len(entries) < limit:
        batch = store.get_log(call.root, call.sid, after, 200, conn=call.db)
        for entry in batch:
            after = entry["seq"]
            if call.can_read(entry) and (kinds is None or entry["kind"] in kinds):
                entries.append(entry)
                if len(entries) == limit:
                    break
        if len(batch) < 200:
            break
    return {"entries": entries, "next_after": after}


@_tool("Read recorded seat metrics and the latest heartbeat metrics.", read_only=True,
       optional={"seat_id": _ID})
def read_metrics(call, seat_id=None):
    rows = store._select_all(call.db, "SELECT id, metrics_json FROM seats WHERE session_id=? "
                            "AND (? IS NULL OR id=?) ORDER BY id", call.sid, seat_id, seat_id)
    heartbeat = store._select_one(call.db, "SELECT ts, metrics_json FROM heartbeat_log "
                                  "WHERE session_id=? ORDER BY id DESC LIMIT 1", call.sid)
    return {"seats": {row["id"]: row["metrics"] for row in rows}, "heartbeat": heartbeat}


def _prose_mode(call):
    auth = call.auth
    mode = auth["receipt_mode"]
    if mode is None:
        preset = _preset(call.defaults, auth["preset"])
        if "receipt" in preset:
            mode = preset["receipt"]
        elif auth["tool_json_only"] is not None:
            mode = "json" if auth["tool_json_only"] else None
        elif auth["seat_id"] != auth["lead_seat"]:
            if auth["harness"] in call.defaults.get("receipt", {}).get("harnesses", []):
                mode = "json"
    if mode == "json" and not auth["allow_prose"]:
        raise BoardError("this turn accepts only a structured receipt", 403)
    return mode in ("json", "prose", "advisory") or bool(auth["allow_prose"])


@_tool("Post an entry and optionally cite the entries it supersedes.", required={"text": _STRING},
       optional={"kind": _choices("msg", "pin", "ask", "worklog", "note"), "to": _array(_ID),
                 "re_seq": _SEQ, "refs": _ARRAY, "supersedes": _array(_SEQ)})
def post_entry(call, text, kind="msg", to=None, re_seq=None, refs=None, supersedes=None):
    untrusted = _prose_mode(call)
    for seq in [*([re_seq] if re_seq is not None else []), *(supersedes or [])]:
        call.entry(seq)
    data = {"turn": call.tid}
    if supersedes is not None:
        data["supersedes"] = list(dict.fromkeys(supersedes))
    if untrusted:
        data["untrusted"] = True
    return call.append(kind=kind, text=text, to=to, re_seq=re_seq, refs=refs, data=data)


@_tool("Apply an allowed mark to an existing entry.", required={"seq": _SEQ, "op": _ID},
       optional={"text": _STRING})
def mark_entry(call, seq, op, text=None):
    entry = call.entry(seq)
    transition = TRANSITIONS.get(entry["kind"], {}).get(op)
    proposal_op = entry.get("propose_state") == "open" and op in PROPOSE_OPS
    if not proposal_op and (transition is None or entry["state"] not in transition[0]):
        raise BoardError(f"mark {op!r} is unavailable on entry #{seq} in its current state", 409)
    if text and _prose_mode(call):
        return call.append(kind="mark", re_seq=seq, text=text, to=[entry["from"]],
                           data={"op": op, "untrusted": True})
    return store.mark_entry(call.root, call.sid, seq, op, from_seat=call.seat, text=text, conn=call.db)


def _proposal(kind, label, method, path, body, payload):
    return {"kind": kind, "label": label, "action": {"method": method, "path": path, "body": body},
            "payload": payload}


@_tool("Record an action proposal for human review.",
       required={"action": {"type": ["string", "object"], "required": ["path"],
                             "properties": {"method": _ID, "path": _ID, "body": _OBJECT},
                             "additionalProperties": False}},
       optional={"label": _STRING, "payload": _OBJECT, "re_seq": _SEQ})
def propose_action(call, action, label=None, payload=None, re_seq=None):
    if re_seq is not None:
        call.entry(re_seq)
    payload = payload or {}
    if isinstance(action, dict):
        kind = "http"
        method, path, body = action.get("method", "POST").upper(), action["path"], action.get("body", payload)
    elif action in ("dispatch", "dispatch_turn", "run"):
        kind = action
        seat = config.path_component(payload.get("seat_id") or payload.get("seat"))
        method, path = "POST", f"/seats/{quote(seat, safe='')}/run"
        body = {key: value for key, value in payload.items() if key not in ("seat_id", "seat")}
    else:
        kind = action
        method, path, body = payload.get("method", "POST"), payload.get("path", action), payload.get("body", {})
    if (method not in ("POST", "PUT", "PATCH", "DELETE") or not isinstance(body, dict)
            or not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
            or "\\" in unquote(path) or any(part in (".", "..") for part in unquote(path).split("?")[0].split("/"))):
        raise BoardError("proposal needs a session-relative HTTP action")
    proposal = _proposal(kind, label or kind, method, path, body, payload)
    return call.append(kind="msg", text=proposal["label"], to=[HUMAN], re_seq=re_seq,
                       data={"turn": call.tid, "propose": proposal})


_SEAT_FIELDS = {"label": _STRING, "access": _ID, "model": _STRING, "effort": _STRING,
                "scope": _choices("all", "addressed"), "mcp_tools": _array(_ID),
                "receipt": {"type": ["string", "null"]}}


@_tool("Add, update, or remove a session seat.",
       required={"op": _choices("add", "update", "remove"), "seat_id": _ID},
       optional={"harness": _ID, "preset": _ID, **_SEAT_FIELDS})
def manage_seat(call, op, seat_id, harness=None, preset=None, **fields):
    config.path_component(seat_id)
    if seat_id == HUMAN:
        raise BoardError("the human identity is reserved", 403)
    seat = store._select_one(call.db, "SELECT * FROM seats WHERE session_id=? AND id=?", call.sid, seat_id)
    if op == "add" and seat:
        raise BoardError("seat already exists", 409)
    if op != "add" and not seat:
        raise BoardError("seat not found", 404)
    if op == "remove":
        if fields or harness is not None or preset is not None:
            raise BoardError("remove accepts only op and seat_id")
        if seat_id == call.auth["lead_seat"] or seat["running_turn"] or store.get_queue(
                call.root, call.sid, seat_id, conn=call.db):
            raise BoardError("cannot remove the lead or a seat with pending work", 409)
        call.db.execute("DELETE FROM seats WHERE session_id=? AND id=?", (call.sid, seat_id))
        store._defer_projection(call.db, call.root, call.sid)
        return {"removed": seat_id}

    if preset is not None:
        template = _preset(call.defaults, preset)
        if not template:
            raise BoardError("unknown seat preset")
        fields = {**{key: template[key] for key in _SEAT_FIELDS if key in template}, **fields, "preset": preset}
        for key in ("capabilities", "auto_policy", "prefer_harnesses"):
            if key in template:
                fields[key] = template[key]
    old_grants = _grants(seat["mcp_tools"], _preset(call.defaults, seat["preset"])) if seat else []
    new_grants = fields.get("mcp_tools", old_grants)
    if set(new_grants) - set(old_grants) - set(call.auth["allowed_tools"]):
        raise BoardError("cannot grant tools outside this turn's grants", 403)
    if "receipt" in fields:
        mode = fields.pop("receipt")
        if mode not in (None, "json", "prose", "advisory"):
            raise BoardError("receipt must be json, prose, advisory, or null")
        fields["receipt_override"] = mode
    if op == "add":
        if harness is None:
            raise BoardError("harness is required when adding a seat")
        result = store.add_seat(call.root, call.sid, seat_id, harness, conn=call.db, **fields)
    else:
        if harness is not None:
            if seat["running_turn"]:
                raise BoardError("cannot change harness while the seat has a running turn", 409)
            fields["harness"] = harness
        json_fields = {"mcp_tools", "capabilities", "auto_policy"}
        if "prefer_harnesses" in fields:
            extra = json.loads(call.db.execute("SELECT extra_json FROM seats WHERE session_id=? AND id=?",
                                              (call.sid, seat_id)).fetchone()[0] or "{}")
            extra["prefer_harnesses"] = fields.pop("prefer_harnesses")
            fields["extra_json"] = store.dumps(extra)
        columns = {key + "_json" if key in json_fields else key: store.dumps(value) if key in json_fields else value
                   for key, value in fields.items()}
        if columns:
            setters = ", ".join(f"{key}=?" for key in columns)
            call.db.execute(f"UPDATE seats SET {setters} WHERE session_id=? AND id=?",
                            (*columns.values(), call.sid, seat_id))
            store._defer_projection(call.db, call.root, call.sid)
        result = store._select_one(call.db, "SELECT * FROM seats WHERE session_id=? AND id=?", call.sid, seat_id)
    # Seat configurations may carry environment variables and local lease handles.
    return {"seat": {key: result[key] for key in ("id", "harness", "label", "access", "preset", "model", "effort")}}


@_tool("Dispatch a turn through session admission, including any human approval gate.", required={"seat_id": _ID},
       optional={"text": _STRING, "refs": _ARRAY, "re_seq": _SEQ, "model": _STRING, "effort": _STRING,
                 "fresh": _BOOL, "timeout_sec": _NUMBER, "eta_min": _NUMBER, "allow_prose": _BOOL,
                 "project_id": _ID, "attempt_id": _ID, "delivery_id": _ID, "separate": _BOOL})
def dispatch_turn(call, seat_id, **options):
    parent = store.get_turn(call.root, call.sid, call.tid, conn=call.db)
    options.setdefault("project_id", parent["project_id"])
    options.setdefault("attempt_id", parent["attempt_id"])
    if any(value is not None and not value.strip() for value in (options["project_id"], options["attempt_id"])):
        raise BoardError("project_id and attempt_id must be nonblank")
    if options["project_id"] is not None:
        project = engine.get_project(call.root, options["project_id"], session_id=call.sid, conn=call.db)
        if project["status"] not in ("active", "paused"):
            raise BoardError("project is not active", 409)
    if "re_seq" in options:
        call.entry(options["re_seq"])
    delivery_id = options.get("delivery_id")
    if delivery_id is not None:
        if call.db.execute("SELECT 1 FROM continuations WHERE session_id=? AND delivery_id=?",
                           (call.sid, delivery_id)).fetchone():
            raise BoardError("delivery ID is reserved for a continuation", 409)
        prior = store._select_one(call.db, "SELECT result_json FROM deliveries WHERE session_id=? AND delivery_id=?",
                                  call.sid, delivery_id)
        if prior:
            result = prior["result"]
            owner = ((result.get("turn") or {}).get("trigger_from")
                     or (result.get("queued_item") or {}).get("from_seat"))
            if owner is None:
                approval = store._select_one(call.db, "SELECT requester_seat FROM approvals WHERE session_id=? "
                                             "AND delivery_id=?", call.sid, delivery_id)
                owner = approval["requester_seat"] if approval else None
            if owner != call.seat:
                raise BoardError("delivery ID is already in use", 409)
    result = store.admit_turn(call.root, call.sid, seat_id, from_seat=call.seat, parent_turn=call.tid,
                              hop=parent["hop"] + 1, conn=call.db, **options)
    if result.get("turn") and not result.get("queued") and not result.get("approval_pending"):
        from . import runner

        call.after_commit.append(partial(runner.spawn_admitted, call.root, call.sid, result))
    return result


@_tool("Request a stop for this seat's in-flight turns.", required={"seat_id": _ID})
def stop_seat(call, seat_id):
    from . import runner

    seat = store._select_one(call.db, "SELECT running_turn FROM seats WHERE session_id=? AND id=?", call.sid, seat_id)
    if seat is None:
        raise BoardError("seat not found", 404)
    result = {"stop_requested": []}
    if tid := seat["running_turn"]:
        def stop_turn():
            stopped = runner.stop(call.root, call.sid, seat_id=seat_id, turn_id=tid)
            result["stop_requested"] = stopped["stopped"]
        call.after_commit.append(stop_turn)
    return result


@_tool("Validate and pin one structured receipt for this turn attempt.", required={"receipt": _RECEIPT_SCHEMA})
def submit_receipt(call, receipt):
    return receipts.pin_receipt(call.root, call.sid, call.tid, receipt, attempt_id=call.auth["attempt_id"], conn=call.db)


@_tool("Propose additions and removals to the active pins for review.",
       optional={"add": _array(_ID), "remove": _array(_SEQ), "reason": _STRING})
def submit_pin_diff(call, add=None, remove=None, reason=""):
    if not add and not remove:
        raise BoardError("supply at least one pin to add or remove")
    for seq in remove or []:
        entry = call.entry(seq)
        if entry["kind"] != "pin" or entry["state"] != "active":
            raise BoardError(f"entry #{seq} is not an active pin", 409)
    changes = {"add": add or [], "remove": remove or []}
    if len(changes["add"]) == 1 and not remove:
        label, path, body = "Add pin", "/entries", {"kind": "pin", "text": add[0], "to": ["*"]}
    elif len(changes["remove"]) == 1 and not add:
        label, path, body = "Remove pin", "/mark", {"re": remove[0], "op": "unpin"}
    else:
        label, path, body = "Record pin review", "/entries", {
            "kind": "note", "to": [HUMAN], "text": reason or "Pin changes reviewed", "data": {"pin_diff": changes}}
    return call.append(kind="note", text=reason, to=[HUMAN], data={
        "turn": call.tid, "pin_diff": changes, "untrusted": True,
        "propose": _proposal("pin_diff", label, "POST", path, body, changes),
    })


@_tool("Send a critique to the lead, optionally about a specific entry.", required={"text": _ID},
       optional={"re_seq": _SEQ})
def submit_critique(call, text, re_seq=None):
    if re_seq is not None:
        call.entry(re_seq)
    return call.append(kind="note", text=text, to=[call.auth["lead_seat"]], re_seq=re_seq,
                       data={"turn": call.tid, "critique": True, "untrusted": True})


def _own_project(call, project_id):
    linked = call.auth["project_id"]
    selected = project_id or linked
    if not selected:
        raise BoardError("project_id is required for a turn without a project")
    if linked is not None and selected != linked:
        raise BoardError("continuations are scoped to this turn's project", 403)
    project = store._select_one(call.db, "SELECT owner_seat, status FROM projects WHERE session_id=? AND id=?",
                                call.sid, selected)
    if project is None:
        raise BoardError("project not found", 404)
    if linked is None and project["owner_seat"] != call.seat:
        raise BoardError("continuations are scoped to this seat's projects", 403)
    return selected, project


@_tool("Register a continuation for a time, turn ending, or external event.",
       required={"kind": _choices("time", "after_turn", "turn_end", "turn_finished", "external_event"),
                 "condition": _OBJECT, "prompt_text": _ID},
       optional={"project_id": _ID, "continuation_id": _ID, "delivery_id": _ID, "retry_of": _ID})
def register_continuation(call, kind, condition, prompt_text, project_id=None, continuation_id=None,
                          delivery_id=None, retry_of=None):
    project_id, _ = _own_project(call, project_id)
    kind = {"turn_end": "after_turn", "turn_finished": "after_turn"}.get(kind, kind)
    if retry_of is not None:
        if condition.get("retry_of") not in (None, retry_of):
            raise BoardError("retry_of conflicts with the continuation condition")
        condition = {**condition, "retry_of": retry_of}
    condition = engine._condition(kind, condition)
    payload = {"project_id": project_id, "session_id": call.sid, "seat_id": call.seat,
               "attempt_id": call.auth["attempt_id"], "kind": kind, "prompt_text": prompt_text}
    prior = store._select_one(call.db, """
        SELECT * FROM continuations WHERE id=? OR (session_id=? AND delivery_id=?)
        ORDER BY id LIMIT 1
        """, continuation_id, call.sid, delivery_id)
    if prior:
        prior_condition = {key: value for key, value in prior["condition"].items()
                           if key not in ("received_event", "blocked_reason")}
        prior["kind"] = {"turn_end": "after_turn", "turn_finished": "after_turn"}.get(prior["kind"], prior["kind"])
        if (any(prior[k] != value for k, value in payload.items())
                or prior_condition != condition
                or continuation_id is not None and prior["id"] != continuation_id
                or delivery_id is not None and prior["delivery_id"] != delivery_id):
            raise BoardError("continuation or delivery ID is already in use", 409)
        return {"continuation": prior, "dedup": True}
    continuation_id = continuation_id or f"c-{uuid4().hex}"
    default_delivery = f"continuation:{continuation_id}"
    delivery_id = delivery_id or default_delivery
    if call.db.execute("SELECT 1 FROM continuations WHERE session_id=? AND delivery_id IN (?,?) "
                       "UNION ALL SELECT 1 FROM deliveries WHERE session_id=? AND delivery_id IN (?,?)",
                       (call.sid, delivery_id, default_delivery, call.sid, delivery_id, default_delivery)).fetchone():
        raise BoardError("continuation delivery ID is already in use", 409)
    row = engine.register_continuation(call.root, project_id, call.seat, kind, condition, prompt_text,
                                       continuation_id=continuation_id, attempt_id=call.auth["attempt_id"],
                                       session_id=call.sid, actor=call.seat, conn=call.db)
    if delivery_id != default_delivery:
        call.db.execute("UPDATE continuations SET delivery_id=? WHERE id=?", (delivery_id, continuation_id))
        row["delivery_id"] = delivery_id
    return {"continuation": row, "dedup": False}


@_tool("List this seat's continuations for its project.", read_only=True, optional={"project_id": _ID})
def list_continuations(call, project_id=None):
    project_id, _ = _own_project(call, project_id)
    rows = store._select_all(call.db, "SELECT * FROM continuations WHERE session_id=? AND project_id=? AND seat_id=? "
                            "ORDER BY created_at, id", call.sid, project_id, call.seat)
    return {"continuations": rows}


@_tool("Cancel a pending continuation registered by this seat.", required={"continuation_id": _ID},
       optional={"project_id": _ID})
def cancel_continuation(call, continuation_id, project_id=None):
    project_id, _ = _own_project(call, project_id)
    row = store._select_one(call.db, "SELECT * FROM continuations WHERE session_id=? AND project_id=? "
                            "AND seat_id=? AND id=?", call.sid, project_id, call.seat, continuation_id)
    if row is None:
        raise BoardError("continuation not found", 404)
    if row["status"] == "cancelled":
        return {"continuation": row, "dedup": True}
    delivered = call.db.execute("SELECT 1 FROM deliveries WHERE session_id=? AND delivery_id=?",
                                (call.sid, row["delivery_id"])).fetchone()
    if row["status"] != "pending" or delivered:
        raise BoardError("continuation has already been claimed or delivered", 409)
    call.db.execute("UPDATE continuations SET status='cancelled' WHERE id=?", (continuation_id,))
    return {"continuation": {**row, "status": "cancelled"}, "dedup": False}


_EVENT_FIELDS = {"producer_seq": _OFFSET, "action_id": _ID, "source": _ID, "target_summary": _STRING,
                 "artifact_ref": _STRING, "payload": _OBJECT}


@_tool("Record a subtask event for this parent turn. Reusing an event ID with different data records a conflict.",
       required={"task_id": _ID, "event_id": _ID},
       optional={**_EVENT_FIELDS, "parent_turn_id": _ID, "attempt_id": _SEQ, "status": _ID, "summary": _STRING,
                 "provenance": _choices("self_reported"), "attempt": _SEQ, "kind": _ID,
                 "parent_task_id": _ID, "native_task_id": _ID})
def report_subtask_event(call, task_id, event_id, parent_turn_id=None, attempt_id=None, status=None, summary="",
                         provenance="self_reported", payload=None, attempt=None, kind=None, **metadata):
    if parent_turn_id is None and kind is not None:
        parent_turn_id = call.tid  # Legacy events implicitly belonged to the calling turn.
    if parent_turn_id != call.tid:
        raise BoardError("subtask event must belong to the calling turn", 403)
    if attempt_id is not None and attempt not in (None, attempt_id):
        raise BoardError("subtask attempt fields disagree")
    attempt_id = attempt_id or attempt or 1
    if status is None:
        status = {"started": "running", "completed": "done"}.get(kind, kind)
    if not status:
        raise BoardError("subtask status is required")

    ingest = browser.ingest_subtask_event
    if "event" in signature(ingest).parameters and "parent_turn_id" not in signature(ingest).parameters:
        # The baseline browser journal requires a separate registration.
        task = store._select_one(call.db, "SELECT parent_turn_id FROM subtasks WHERE session_id=? "
                                 "AND task_id=? AND attempt=?", call.sid, task_id, attempt_id)
        if task is None:
            browser.register_subtask(call.root, call.sid, task_id, attempt_id, parent_turn_id=parent_turn_id,
                                     parent_task_id=metadata.get("parent_task_id"),
                                     native_task_id=metadata.get("native_task_id"),
                                     project_id=call.auth["project_id"], conn=call.db)
        elif task["parent_turn_id"] != parent_turn_id:
            raise BoardError("subtask belongs to a different parent turn", 403)
        legacy_kind = kind or {"running": "started", "done": "completed"}.get(status, status)
        event = {key: metadata[key] for key in _EVENT_FIELDS if key in metadata}
        event.update(event_id=event_id, kind=legacy_kind, source=provenance, payload=payload,
                     target_summary=summary or metadata.get("target_summary"))
        result = ingest(call.root, call.sid, task_id, attempt_id, event, conn=call.db)
    else:
        if metadata:
            payload = {**(payload or {}), **metadata}
        result = ingest(call.root, call.sid, parent_turn_id=parent_turn_id, attempt_id=attempt_id,
                        event_id=event_id, task_id=task_id, status=status, summary=summary,
                        provenance=provenance, payload=payload, conn=call.db)
    return {**result, "ok": False} if result.get("conflict") else result


def decide_approval(hub_dir, session_id, approval_id, decision, decided_by):
    """Resolve a pending dispatch as the authenticated human, atomically with admission."""
    if decided_by != HUMAN:
        raise BoardError("only the human can decide dispatch approvals", 403)
    if decision in ("approve", "approved"):
        status = "approved"
    elif decision in ("reject", "rejected"):
        status = "rejected"
    else:
        raise BoardError("decision must be approve or reject")
    with store.write_transaction(hub_dir) as db:
        approval = store._select_one(db, "SELECT * FROM approvals WHERE session_id=? AND id=?",
                                     session_id, approval_id)
        if approval is None or approval["action"] != "dispatch":
            raise BoardError("dispatch approval not found", 404)
        delivery_id = approval["delivery_id"]
        if approval["status"] == status:
            delivery = store._select_one(db, "SELECT result_json FROM deliveries WHERE session_id=? AND delivery_id=?",
                                         session_id, delivery_id)
            return {**(delivery or {}).get("result", {}), "approval": approval, "dedup": True}
        if approval["status"] != "pending":
            raise BoardError("approval has already been decided", 409)
        removed = db.execute("DELETE FROM deliveries WHERE session_id=? AND delivery_id=? AND status='approval_pending'",
                             (session_id, delivery_id)).rowcount
        if not removed:
            raise BoardError("approval has no pending delivery", 409)
        payload = approval["payload"]
        if status == "approved":
            result = store.admit_turn(hub_dir, session_id, conn=db, allow_approval_bypass=True, **payload)
        else:
            result = {"ok": True, "approval_pending": False, "rejected": True}
            store._record_delivery(db, session_id, delivery_id, approval["project_id"], payload["attempt_id"],
                                   status, result)
        db.execute("UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE session_id=? AND id=?",
                   (status, decided_by, now_iso(), session_id, approval_id))
        approval = store._select_one(db, "SELECT * FROM approvals WHERE session_id=? AND id=?",
                                     session_id, approval_id)
        return {**result, "approval": approval}


def _rpc_error(request_id, code, message, **data):
    error = {"code": code, "message": message}
    if data:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _tool_result(body, error=False):
    return {"content": [{"type": "text", "text": store.dumps(body)}], "isError": error}


def _rpc_method(root, token, method, params):
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise BoardError("tools/call requires a tool name")
        tool = _TOOLS.get(name)
        transaction = store.write_transaction if tool and not tool.read_only else store._read_snapshot
        defaults = config.load_defaults(root) if name in ("post_entry", "mark_entry", "manage_seat") else {}
        try:
            with transaction(root) as db:
                auth = verify_turn_token(root, token, tool=name, conn=db)
                if tool is None:
                    raise _TokenError("tool is outside this turn's grants", 403)
                arguments = params.get("arguments", {})
                schema = tool.schema
                if name == "submit_receipt":
                    schema = {**schema, "properties": {"receipt": receipts.submission_schema(
                        receipts.load_schema(root)[1])}}
                _validate(arguments, schema, "$")
                deferred = []
                body = tool.handler(_Call(root, db, auth, defaults, deferred), **arguments)
            for effect in deferred:
                effect()
        except _TokenError:
            raise
        except BoardError as exc:
            return _tool_result({"message": str(exc), "status": exc.status, **exc.extra}, error=True)
        return _tool_result(body, error=body.get("ok") is False)

    auth = verify_turn_token(root, token)
    if method == "initialize":
        version = params.get("protocolVersion", _PROTOCOLS[-1])
        if not isinstance(version, str):
            raise BoardError("protocolVersion must be a string")
        return {"protocolVersion": version if version in _PROTOCOLS else _PROTOCOLS[-1],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "harness-board", "version": "2"}}
    if method == "tools/list":
        tools = [_TOOLS[name].descriptor(name) for name in auth["allowed_tools"] if name in _TOOLS]
        for tool in tools:
            if tool["name"] == "submit_receipt":
                tool["inputSchema"] = {**tool["inputSchema"], "properties": {"receipt": receipts.submission_schema(
                    receipts.load_schema(root)[1])}}
        return {"tools": tools}
    if method in ("ping", "notifications/initialized", "notifications/cancelled"):
        return {}
    raise BoardError("method not found", 404)


def _request(root, token, request):
    if not isinstance(request, dict):
        return _rpc_error(None, -32600, "Invalid Request")
    request_id = request.get("id")
    method = request.get("method")
    if (request.get("jsonrpc") != "2.0" or not isinstance(method, str)
            or not (request_id is None or isinstance(request_id, str) or _number(request_id))):
        return _rpc_error(None, -32600, "Invalid Request")
    notification = "id" not in request
    # MCP tools are request/response operations. Dropping method notifications
    # prevents a caller from accidentally creating writes it cannot reconcile.
    if notification:
        return None
    params = request.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(request_id, -32602, "params must be an object")
    try:
        result = _rpc_method(root, token, method, params)
    except BoardError as exc:
        code = {401: -32001, 403: -32003, 404: -32601}.get(exc.status, -32602)
        return _rpc_error(request_id, code, str(exc), status=exc.status)
    except Exception:
        log.exception("MCP request failed")
        return _rpc_error(request_id, -32603, "Internal error")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _reject_constant(value):
    raise ValueError(f"non-JSON numeric literal: {value}")


def _parse_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("number exceeds supported range")
    return result


def handle_http_rpc(hub_dir, turn_token, body):
    """Handle the body of POST /api/mcp/<turn_token>.

    Accept decoded JSON or a UTF-8 body. Return a JSON-RPC response, or None
    for a notification (the HTTP caller sends an empty response in that case).
    """
    if isinstance(body, (str, bytes, bytearray)):
        try:
            if not isinstance(body, str):
                body = body.decode("utf-8")
            body = json.loads(body, parse_constant=_reject_constant, parse_float=_parse_float)
        except (ValueError, RecursionError):
            return _rpc_error(None, -32700, "Parse error")
    root = config.hub(hub_dir)
    if isinstance(body, list) and body:
        responses = [_request(root, turn_token, item) for item in body]
        return [response for response in responses if response is not None] or None
    return _request(root, turn_token, body)


def serve_stdio(hub_dir=None, turn_token=None, *, stdin=None, stdout=None):
    """Read and write one UTF-8 JSON-RPC message per line until EOF."""
    root = config.hub(hub_dir)
    token = turn_token if turn_token is not None else (os.environ.get("HARNESS_MCP_TOKEN") or
                                                       os.environ.get("HARNESS_MCP_TURN_TOKEN"))
    reader = stdin if stdin is not None else sys.stdin.buffer
    writer = stdout if stdout is not None else sys.stdout
    for line in reader:
        response = handle_http_rpc(root, token, line)
        if response is not None:
            writer.write(json.dumps(response, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n")
            writer.flush()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Serve Harness Board MCP over stdio")
    parser.add_argument("--hub-dir")
    serve_stdio(parser.parse_args().hub_dir)
