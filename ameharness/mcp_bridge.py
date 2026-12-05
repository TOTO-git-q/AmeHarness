"""Turn-scoped Harness Board tools over MCP JSON-RPC 2.0."""

from dataclasses import dataclass
from inspect import signature
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets

from . import adapters, admission, browser, config, jobs, mail, orders, rail, store
from .contracts import BoardError, HUMAN, INFLIGHT, PROPOSE_OPS, TRANSITIONS, now_iso


log = logging.getLogger(__name__)
_LIVE = tuple(status for status in INFLIGHT if status != "settling")
_LIVE_SQL = ", ".join(f"'{status}'" for status in _LIVE)
_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")


class _TokenError(BoardError):
    pass


def _hub_id(root):
    return os.path.normcase(str(root))


def _live(row):
    return (row and row["session_status"] == "active" and row["status"] in _LIVE
            and not row["stop_requested"] and not row["ended_at"])


def issue_turn_token(hub_dir, session_id, seat_id, turn_id, attempt_id=None, *, conn=None):
    """Issue one credential per live turn binding, freezing configured grants on first issue.

    Omit attempt_id to use the attempt already recorded by admission.
    """
    root = config.hub(hub_dir)
    roles = config.dflt("mcp", "roles", hub_dir=root)
    with store.write_transaction(root, conn=conn) as db:
        row = store._select_one(db, """
            SELECT t.attempt_id, t.status, t.stop_requested, t.ended_at,
                   s.status AS session_status, s.lead_seat, seat.id, seat.preset, seat.role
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
        role = row["preset"] if row["preset"] in roles else admission.role(row, row)
        allowed = list(dict.fromkeys(name for name in roles.get(role, ()) if name in _TOOLS))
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
                   t.project_id, t.order_name, t.cwd, s.status AS session_status, s.lead_seat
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
            raise BoardError("tool is outside this turn's grants", 403)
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


def turn_config(root, sid, turn, seat, adapter, td, base_url):
    """The argv pieces and environment that connect this turn's CLI to the board, from the adapter's `mcp` entry,
    and `values` the runner fills into the seat's access profile once: `mcp_allowed` is the granted tools as
    ",<tool>,<tool>…" (empty without MCP), for a CLI whose own allow-list names tools one by one."""
    settings = adapter.get("mcp")
    if not settings:
        return {"args": [], "env": {}, "values": {"mcp_allowed": ""}}

    root = config.hub(root)
    kit = config.dflt("mcp", hub_dir=root)
    token = issue_turn_token(root, sid, seat["id"], turn["id"])
    url_base = base_url.rstrip("/") + "/api/mcp"
    values = {"url": f"{url_base}/{token}", "url_base": url_base, "token": token,
              "server": kit["server"], "token_env": kit["token_env"],
              "home": str(config.session_dir(root, sid) / "seats" / config.path_component(seat["id"]) / "home")}

    def render(value):
        if isinstance(value, str):
            return re.sub(r"\{(\w+)\}", lambda match: values.get(match[1], match[0]), value)
        if isinstance(value, dict):
            return {render(key): render(item) for key, item in value.items()}
        if isinstance(value, list):
            return [render(item) for item in value]
        return value

    if home_template := settings.get("home"):
        values["home"] = render(home_template)
        config.native_path(values["home"]).mkdir(parents=True, exist_ok=True)
    values["mcp_allowed"] = ""
    # What the seat's access level forbids, for a CLI whose read-only level is a deny list in the same settings as
    # its tool grants (agy's plan mode cannot call tools at all).
    values["cwd"] = str(turn.get("cwd") or "")
    profile = (adapter.get("access") or {}).get(adapters.seat_access(adapter, seat.get("access"), legacy=True)) or {}
    values["access_deny"] = store.dumps(render(profile.get("deny") or []))
    if permission := settings.get("permission"):
        grants = verify_turn_token(root, token)["allowed_tools"]
        allowed = adapters.expand_args([permission], {**values, "tool": grants})
        values.update(mcp_allow=store.dumps(allowed), mcp_allowed="".join("," + tool for tool in allowed))

    if file := settings.get("file"):
        path = Path(td) / render(file["path"])
        values["file"] = str(path)
        config.atomic_write(path, store.dumps(render(file["content"])).encode("utf-8"))

    return {"args": adapters.expand_args(settings.get("args", []), values), "env": render(settings.get("env", {})),
            "values": {"mcp_allowed": values["mcp_allowed"]}}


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
_BOOL = {"type": "boolean"}
_OBJECT = {"type": "object"}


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

    def entry(self, seq, *, visible=True):
        row = store._select_one(self.db, "SELECT * FROM entries WHERE session_id=? AND seq=?", self.sid, seq)
        if row is not None:
            entry = store._entry_view(row)
            if not visible or self.can_read(entry):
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


@_tool("Read board pins, the current order, addressed messages, or the lead's order list.",
       required={"what": _choices("pins", "order", "messages", "orders")}, optional={"since": _OFFSET},
       read_only=True)
def read_board(call, what, since=0):
    if what == "pins":
        return {"pins": [entry for entry in read_pins(call)["pins"] if entry["seq"] > since]}
    if what == "order":
        name = call.auth["order_name"]
        return {"order": orders.view(call.db, call.root, call.sid, name) if name else None}
    if what == "orders":
        if call.seat != call.auth["lead_seat"]:
            raise BoardError("only the lead can list orders", 403)
        return {"orders": orders.list_orders(call.db, call.root, call.sid)}
    rows = store._select_all(call.db, """
        SELECT e.* FROM entries e
        WHERE e.session_id=? AND e.seq>? AND e.kind IN ('msg', 'ask', 'event')
          AND EXISTS (SELECT 1 FROM json_each(e.to_json) WHERE value=?)
        ORDER BY e.seq
        """, call.sid, since, call.seat)
    return {"messages": [store._entry_view(row) for row in rows]}


def _check_recipient(call, recipient, **extra):
    if recipient != HUMAN and not call.db.execute(
        "SELECT 1 FROM seats WHERE session_id=? AND id=?", (call.sid, recipient)
    ).fetchone():
        raise BoardError(f"there is no seat named {recipient!r}", 404, **extra)


def _send(call, to, text, kind):
    return {"seq": mail.send(call.db, call.root, call.sid, sender=call.seat, to=to, text=text,
                             kind=kind, data={"turn": call.tid})}


@_tool("Send a message to a seat or the person.",
       required={"to": {"type": ["string", "array"], "items": _ID, "minLength": 1}, "text": _STRING})
def say(call, to, text):
    recipients = store._recipients(to)
    if not recipients:
        raise BoardError("say needs a recipient")
    for recipient in recipients:
        _check_recipient(call, recipient)
    return _send(call, recipients, text, "msg")


@_tool("Ask the person a question.", required={"text": _STRING})
def ask(call, text):
    return _send(call, [HUMAN], text, "ask")


@_tool("Record a decision or a pin.", required={"kind": _choices("decision", "pin"), "text": _STRING})
def note(call, kind, text):
    return _send(call, [], text, "worklog" if kind == "decision" else "pin")


@_tool("Apply an allowed mark to an existing entry.", required={"seq": _SEQ, "op": _ID},
       optional={"text": _STRING})
def mark(call, seq, op, text=None):
    lead = call.seat == call.auth["lead_seat"]
    entry = call.entry(seq, visible=not lead)
    if not lead and entry["from"] != call.seat:
        raise BoardError("only the lead can mark another seat's entry", 403, state=entry["state"])
    transition = TRANSITIONS.get(entry["kind"], {}).get(op)
    proposal_op = entry.get("propose_state") == "open" and op in PROPOSE_OPS
    if not proposal_op and (transition is None or entry["state"] not in transition[0]):
        raise BoardError(f"mark {op!r} is unavailable on entry #{seq} in its current state", 409, state=entry["state"])
    return store.mark_entry(call.root, call.sid, seq, op, from_seat=call.seat, text=text, conn=call.db)


@_tool("Show files or folders to the person.", required={"paths": _array(_ID)})
def show(call, paths):
    session = store._select_one(call.db, "SELECT cwd, roots_json FROM sessions WHERE id=?", call.sid)
    directory = config.session_dir(call.root, call.sid)
    out = config.turn_dir(call.root, call.sid, call.tid) / "out"
    cwd = call.auth["cwd"] or session["cwd"]
    roots = [*(session["roots"] or []), directory]
    refs = []
    for path in paths:
        ref = rail.shown_ref(path, cwd, out, roots)
        if ref is None:
            raise BoardError(f"path not found: {path!r}", 404)
        refs.append(ref)
    raw, = call.db.execute("SELECT extra_json FROM turns WHERE session_id=? AND id=?", (call.sid, call.tid)).fetchone()
    extra = json.loads(raw or "{}")
    shown = extra.setdefault("shown", [])
    for ref in refs:
        if ref not in shown:
            shown.append(ref)
    call.db.execute("UPDATE turns SET extra_json=? WHERE session_id=? AND id=?",
                    (store.dumps(extra), call.sid, call.tid))
    return {"shown": shown}


@_tool("Set an alarm for this seat.", required={"text": _ID},
       optional={"at": _ID, "in": _ID, "when_command": _ID})
def wake(call, text, at=None, when_command=None, **fields):
    from . import facade

    with facade.hub_pinned(call.root):
        return facade.schedule_wake(call.sid, {"text": text, "at": at, "in": fields.get("in"), "when": when_command},
                                    conn=call.db, caller=call.seat)


@_tool("Queue a board job in the main workspace.", required={"command": _ID, "text": _STRING})
def job(call, command, text):
    session = store._select_one(call.db, "SELECT cwd FROM sessions WHERE id=?", call.sid)
    return {"job_id": jobs.enqueue_job(call.db, call.sid, seat_id=call.seat, command=command,
                                       cwd=session["cwd"], text=text)}


@_tool("Add, update, or remove a session seat.",
       required={"op": _choices("add", "update", "remove"), "id": _ID},
       optional={"harness": _ID, "model": _STRING, "effort": _STRING, "access": _ID,
                 "role": _choices("lead", "worker", "advisor"), "label": _STRING})
def seat(call, op, id, harness=None, **fields):
    config.path_component(id)
    if id == HUMAN:
        raise BoardError("the human identity is reserved", 403)
    current = store._select_one(call.db, "SELECT * FROM seats WHERE session_id=? AND id=?", call.sid, id)
    if op == "add" and current:
        raise BoardError("seat already exists", 409)
    if op != "add" and not current:
        raise BoardError("seat not found", 404)
    lead = id == call.auth["lead_seat"]
    if op == "remove":
        if fields or harness is not None:
            raise BoardError("remove accepts only op and id")
        pending_order = call.db.execute(
            "SELECT 1 FROM orders WHERE session_id=? AND (assignee=? OR like_seat=?) AND state NOT IN (?, ?)",
            (call.sid, id, id, *orders.FINAL)).fetchone()
        if lead or current["running_turn"] or pending_order or mail.waiting(call.db, call.sid, seat_id=id):
            raise BoardError("cannot remove the lead or a seat with pending work", 409)
        call.db.execute("DELETE FROM seats WHERE session_id=? AND id=?", (call.sid, id))
        store._defer_projection(call.db, call.root, call.sid)
        return {"removed": id}

    if "role" in fields and (fields["role"] == "lead") != lead:
        raise BoardError("the session has one lead", 409)
    if op == "add":
        if harness is None:
            raise BoardError("harness is required when adding a seat")
        result = store.add_seat(call.root, call.sid, id, harness, conn=call.db, **fields)
    else:
        if harness is not None:
            if current["running_turn"]:
                raise BoardError("cannot change harness while the seat has a running turn", 409)
            fields["harness"] = harness
        if fields:
            setters = ", ".join(f"{key}=?" for key in fields)
            call.db.execute(f"UPDATE seats SET {setters} WHERE session_id=? AND id=?",
                            (*fields.values(), call.sid, id))
            store._defer_projection(call.db, call.root, call.sid)
        result = store._select_one(call.db, "SELECT * FROM seats WHERE session_id=? AND id=?", call.sid, id)
    return {"seat": {key: result[key] for key in ("id", "harness", "label", "access", "preset", "model", "effort", "role")}}


@_tool("Dispatch a work order or add to an existing one.", required={"name": _ID, "goal": _STRING},
       optional={"body": _STRING, "checks": _array(_ID), "to": _ID, "like": _ID, "fresh": _BOOL})
def dispatch(call, name, goal, to=None, like=None, **fields):
    for recipient in (to, like):
        if recipient is not None:
            order = store._select_one(call.db, "SELECT state FROM orders WHERE session_id=? AND name=?", call.sid, name)
            _check_recipient(call, recipient, state=order["state"] if order else None)
    return orders.dispatch(call.db, call.root, call.sid, owner=call.seat, name=name, goal=goal,
                           to=to, like=like, **fields)


@_tool("Close a work order.", required={"name": _ID})
def close(call, name):
    return orders.close(call.db, call.root, call.sid, actor=call.seat, name=name)


@_tool("Send a work order back to its seat.", required={"name": _ID, "text": _STRING})
def send_back(call, name, text):
    return orders.send_back(call.db, call.root, call.sid, actor=call.seat, name=name, text=text)


@_tool("Drop a work order.", required={"name": _ID, "reason": _STRING})
def drop(call, name, reason):
    return orders.drop(call.db, call.root, call.sid, actor=call.seat, name=name, reason=reason)


@_tool("Report the work of this order turn.", required={"status": _choices("done", "blocked", "failed"), "summary": _STRING},
       optional={"decisions": _array(_STRING), "artifacts": _array(_STRING),
                 "unverified": _array(_STRING), "question": _STRING})
def hand_back(call, **payload):
    return orders.record_hand_back(call.db, call.root, call.sid, turn_id=call.tid, payload=payload)


def _proposal(kind, label, method, path, body, payload):
    return {"kind": kind, "label": label, "action": {"method": method, "path": path, "body": body},
            "payload": payload}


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
        try:
            with transaction(root) as db:
                auth = verify_turn_token(root, token, tool=name, conn=db)
                if tool is None:
                    raise BoardError("tool is outside this turn's grants", 403)
                arguments = params.get("arguments", {})
                _validate(arguments, tool.schema, "$")
                body = tool.handler(_Call(root, db, auth), **arguments)
        except _TokenError:
            raise
        except BoardError as exc:
            return _tool_result({"message": str(exc), "status": exc.status, **exc.extra}, error=True)
        if not tool.read_only:
            from . import work

            sid = auth["session_id"]
            work.admit_and_launch(root, sid)
            if name == "close":
                work.spawn_close(root, sid, arguments["name"])
        return _tool_result(body, error=body.get("ok") is False)

    auth = verify_turn_token(root, token)
    if method == "initialize":
        version = params.get("protocolVersion", _PROTOCOLS[-1])
        if not isinstance(version, str):
            raise BoardError("protocolVersion must be a string")
        return {"protocolVersion": version if version in _PROTOCOLS else _PROTOCOLS[-1],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ameharness", "version": "2"}}
    if method == "tools/list":
        return {"tools": [_TOOLS[name].descriptor(name) for name in auth["allowed_tools"] if name in _TOOLS]}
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
