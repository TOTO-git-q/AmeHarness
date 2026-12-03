"""Exercise the MCP bridge through its public transports and a real Wave A hub."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import pytest

from ameharness import browser, config, engine, mcp_bridge as mcp, receipt as receipts, runner, store, workspace
from ameharness.contracts import BoardError, HUMAN, now_iso


TOOLS = (
    "read_pins", "read_entries", "read_metrics", "post_entry", "mark_entry", "propose_action",
    "manage_seat", "dispatch_turn", "stop_seat", "submit_receipt", "submit_pin_diff", "submit_critique",
    "register_continuation", "list_continuations", "cancel_continuation", "report_subtask_event",
)
SID = "session"


@pytest.fixture
def hub(monkeypatch):
    # Keep pytest's Windows temp ACL handling out of the database and child process fixtures.
    root = Path(tempfile.gettempdir()).resolve()
    path = root / f"mcp-{uuid4().hex[:10]}"
    path.mkdir()
    monkeypatch.setenv("HARNESS_HUB_DIR", str(path))
    try:
        store.create_session(path, "Board", path, session_id=SID, auto_cfg={"confirm_dispatch": True})
        yield path
    finally:
        resolved = path.resolve()
        if resolved == path and resolved.parent == root:
            shutil.rmtree(config.native_path(resolved, force=True))


def add_turn(hub, seat, tools=None, *, sid=SID, project_id=None, attempt_id="attempt-a", allow_prose=False,
             harness="agy", **fields):
    store.add_seat(hub, sid, seat, harness, mcp_tools=tools, **fields)
    turn = store.admit_turn(hub, sid, seat, project_id=project_id, attempt_id=attempt_id,
                            allow_prose=allow_prose)["turn"]
    token = mcp.issue_turn_token(hub, sid, seat, turn["id"], attempt_id)
    return turn, token


def write(hub, sql, *params):
    with store.write_transaction(hub) as db:
        db.execute(sql, params)


def rows(hub, sql, *params):
    with closing(store.connect(hub)) as db:
        return [store.row_dict(row) for row in db.execute(sql, params)]


def request(method, params=None, *, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


def rpc(hub, token, method, params=None):
    return mcp.handle_http_rpc(hub, token, request(method, params))


def call(hub, token, name, **arguments):
    return rpc(hub, token, "tools/call", {"name": name, "arguments": arguments})


def result(reply, *, error=False):
    assert "error" not in reply, reply
    payload = reply["result"]
    assert payload["isError"] is error, reply
    assert payload["content"][0]["type"] == "text"
    return json.loads(payload["content"][0]["text"])


def names(hub, token):
    return [item["name"] for item in rpc(hub, token, "tools/list")["result"]["tools"]]


@pytest.fixture
def lead(hub):
    return add_turn(hub, "lead", list(TOOLS), harness="codex")


@pytest.fixture
def receipt():
    return {"status": "in_progress", "completed": ["整理済み"], "decisions": [], "artifacts": ["a.txt"],
            "metrics": [{"name": "count", "value": 1.5}],
            "commands": [{"cmd": "python -V", "exit_code": 0}, {"cmd": "pending", "exit_code": None}],
            "blocker": ""}


def test_catalog_and_frozen_preset_grants(hub, lead):
    (hub / "defaults.json").write_text(json.dumps({"seat_presets": {"analyst": {
        "mcp_tools": ["read_entries", "read_pins", "read_pins", "unrecognized"]
    }}}), encoding="utf-8")
    turn, token = add_turn(hub, "analysis", preset="analyst")
    assert set(names(hub, lead[1])) == set(TOOLS)
    catalog = rpc(hub, lead[1], "tools/list")["result"]["tools"]
    assert len(catalog) == 16
    for tool in catalog:
        assert tool["description"] and tool["inputSchema"]["type"] == "object"
    assert next(tool for tool in catalog if tool["name"] == "submit_receipt")["inputSchema"]["properties"][
        "receipt"] == receipts.submission_schema(config.read_json(config.KIT / "receipt.schema.json"))
    assert names(hub, token) == ["read_pins", "read_entries"]
    assert call(hub, token, "submit_receipt")["error"]["code"] == -32003
    write(hub, "UPDATE seats SET mcp_tools_json=? WHERE session_id=? AND id=?",
          '["dispatch_turn"]', SID, "analysis")
    assert mcp.issue_turn_token(hub, SID, "analysis", turn["id"]) == token
    assert names(hub, token) == ["read_pins", "read_entries"]
    assert call(hub, token, "dispatch_turn", seat_id="lead")["error"]["code"] == -32003
    assert result(call(hub, token, "read_entries"))["entries"] == []
    _, explicit = add_turn(hub, "explicit", [], preset="analyst")
    _, default = add_turn(hub, "factory", preset="worker")
    assert names(hub, explicit) == names(hub, default) == []


def test_seat_attempt_session_and_hub_binding(hub, lead):
    turn, token = lead
    verified = mcp.verify_turn_token(hub, token)
    assert tuple(verified[key] for key in ("session_id", "seat_id", "turn_id", "attempt_id")) == (
        SID, "lead", turn["id"], "attempt-a")
    for seat, attempt in [("worker", "attempt-a"), ("lead", "wrong")]:
        with pytest.raises(BoardError, match="binding"):
            mcp.issue_turn_token(hub, SID, seat, turn["id"], attempt)
    store.create_session(hub, "Other", hub, session_id="other")
    other, their_token = add_turn(hub, "lead", ["read_entries"], sid="other")
    assert other["id"] == turn["id"] and their_token != token
    store.append_entry(hub, "other", text="other session")
    assert result(call(hub, token, "read_entries"))["entries"] == []
    assert result(call(hub, their_token, "read_entries"))["entries"][0]["text"] == "other session"
    clone = hub / "clone"
    store.backup_hub_db(hub, clone)
    assert rpc(clone, token, "ping")["error"]["code"] == -32001
    assert rpc(hub, "invalid", "tools/list")["error"]["code"] == -32001
    _, _ = add_turn(hub, "anon", ["read_entries"], attempt_id=None)
    store.add_seat(hub, SID, HUMAN, "agy", mcp_tools=["read_entries"])
    human_turn = store.admit_turn(hub, SID, HUMAN)["turn"]
    with pytest.raises(BoardError, match="binding"):
        mcp.issue_turn_token(hub, SID, HUMAN, human_turn["id"])


@pytest.mark.parametrize(("clause", "value"), [
    ("status", "settling"), ("status", "done"), ("stop_requested", 1), ("attempt_id", "replacement"),
    ("ended_at", "ended"),
])
def test_revocation_follows_turn_update_atomically(hub, lead, clause, value):
    turn, token = lead
    with pytest.raises(RuntimeError, match="rollback"):
        with store.write_transaction(hub) as db:
            db.execute(f"UPDATE turns SET {clause}=? WHERE session_id=? AND id=?", (value, SID, turn["id"]))
            assert db.execute("SELECT revoked FROM turn_tokens WHERE token=?", (token,)).fetchone()[0] == 1
            raise RuntimeError("rollback")
    assert mcp.verify_turn_token(hub, token)["turn_id"] == turn["id"]
    write(hub, f"UPDATE turns SET {clause}=? WHERE session_id=? AND id=?", value, SID, turn["id"])
    persisted = rows(hub, "SELECT revoked, revoked_at FROM turn_tokens WHERE token=?", token)[0]
    assert persisted["revoked"] == 1 and persisted["revoked_at"]
    assert rpc(hub, token, "tools/list")["error"]["code"] == -32001
    assert call(hub, token, "post_entry", text="too late")["error"]["code"] == -32001
    assert store.get_log(hub, SID) == []


def test_manual_revocation_and_stop_seat(hub, lead):
    # what happens to a stopped seat's queue is the runner's rule and is tested there (test_runner: the person's
    # own messages carry on, other seats' are held)
    turn, token = add_turn(hub, "worker", ["read_entries"])
    assert result(call(hub, lead[1], "stop_seat", seat_id="worker")) == {"stop_requested": [turn["id"]]}
    stopped = store.get_turn(hub, SID, turn["id"])
    assert stopped["stop_requested"] == 1 and stopped["status"] == "stopped"
    assert rpc(hub, token, "ping")["error"]["code"] == -32001
    assert result(call(hub, lead[1], "stop_seat", seat_id="worker")) == {"stop_requested": []}
    assert mcp.revoke_turn_token(hub, session_id=SID, turn_id=lead[0]["id"]) == 1
    assert mcp.revoke_turn_token(hub, lead[1]) == 0
    with pytest.raises(BoardError, match="revoked"):
        mcp.issue_turn_token(hub, SID, "lead", lead[0]["id"])


def test_deleted_turn_and_archived_session_cannot_use_tokens(hub, lead):
    turn, token = add_turn(hub, "worker", ["read_entries"])
    write(hub, "DELETE FROM turns WHERE session_id=? AND id=?", SID, turn["id"])
    assert rows(hub, "SELECT revoked FROM turn_tokens WHERE token=?", token) == [{"revoked": 1}]
    write(hub, "UPDATE sessions SET status='archived' WHERE id=?", SID)
    assert rpc(hub, lead[1], "ping")["error"]["code"] == -32001


@pytest.mark.parametrize(("body", "code"), [
    (b"{broken", -32700), (b'"\xff"', -32700), (b'{"value":NaN}', -32700), (b'{"value":1e999}', -32700),
    ([], -32600), (None, -32600), ({"jsonrpc": "1.0", "id": 1, "method": "ping"}, -32600),
    ({"jsonrpc": "2.0", "id": True, "method": "ping"}, -32600),
    ({"jsonrpc": "2.0", "id": "a", "method": "ping", "params": []}, -32602),
    ({"jsonrpc": "2.0", "id": "a", "method": "bogus"}, -32601),
])
def test_json_rpc_errors(hub, lead, body, code):
    reply = mcp.handle_http_rpc(hub, lead[1], body)
    assert reply["jsonrpc"] == "2.0" and reply["error"]["code"] == code


def test_stdio_actual_entrypoint_keeps_stdout_protocol_only(hub, lead):
    token = lead[1]
    init = request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                  "clientInfo": {"name": "pytest", "version": "1"}}, request_id="init")
    initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    post = request("tools/call", {"name": "post_entry", "arguments": {"text": "黒板"}}, request_id=3)
    no_reply_post = {key: value for key, value in post.items() if key != "id"}
    batch = [initialized, request("ping", request_id=2)]
    messages = [init, initialized, no_reply_post, batch, post]
    raw = b"\n".join(json.dumps(msg, ensure_ascii=False).encode() for msg in messages) + b"\n{\n"
    child = subprocess.run([sys.executable, "-B", "-m", "ameharness.mcp_bridge"], input=raw, capture_output=True,
                           env={**os.environ, "HARNESS_MCP_TURN_TOKEN": token}, timeout=15, check=True)
    assert child.stderr == b""
    assert token.encode() not in child.stdout
    output = [json.loads(line) for line in child.stdout.splitlines()]
    assert len(output) == 4
    assert output[0]["id"] == "init" and output[0]["result"]["protocolVersion"] == "2024-11-05"
    assert [reply["id"] for reply in output[1]] == [2]
    assert result(output[2])["text"] == "黒板"
    assert output[3]["error"]["code"] == -32700
    assert len(store.get_log(hub, SID)) == 1
    assert mcp.handle_http_rpc(hub, token, initialized) is None
    stdout = StringIO()
    mcp.serve_stdio(hub, token, stdin=BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'), stdout=stdout)
    assert json.loads(stdout.getvalue())["result"] == {}


def test_read_write_entries_pins_metrics_and_marks(hub, lead):
    token = lead[1]
    private = store.append_entry(hub, SID, from_seat="someone", to=["other", "*"], text="secret",
                                 data={"untrusted": True})
    first = store.append_entry(hub, SID, kind="pin", text="a pinned fact")
    task = store.append_entry(hub, SID, kind="ask", text="please check")
    mine = store.append_entry(hub, SID, from_seat="worker", to=["lead"], text="for the lead",
                              data={"untrusted": True})
    _, worker_token = add_turn(hub, "worker", ["read_entries"], metrics={"tokens": 0})
    posted = result(call(hub, token, "post_entry", text="updated", kind="note", supersedes=[first["seq"], task["seq"]]))
    assert posted["from"] == "lead" and posted["data"]["supersedes"] == [first["seq"], task["seq"]]
    failure = result(call(hub, token, "post_entry", text="x", supersedes=[private["seq"]]), error=True)
    assert failure["status"] == 404 and "secret" not in json.dumps(failure)
    assert result(call(hub, token, "read_pins"))["pins"] == [first]
    seen = result(call(hub, token, "read_entries", limit=2))
    assert seen == {"entries": [first, task], "next_after": task["seq"]}
    seen = result(call(hub, token, "read_entries", after=task["seq"]))
    assert seen["entries"] == [mine, posted]
    assert mine in result(call(hub, worker_token, "read_entries"))["entries"]
    assert private not in result(call(hub, worker_token, "read_entries"))["entries"]
    assert result(call(hub, token, "read_metrics", seat_id="worker"))["seats"] == {"worker": {"tokens": 0}}
    write(hub, "INSERT INTO heartbeat_log(session_id, ts, metrics_json) VALUES(?,?,?)", SID, now_iso(), '{"n":2}')
    assert result(call(hub, token, "read_metrics"))["heartbeat"]["metrics"] == {"n": 2}
    marked = result(call(hub, token, "mark_entry", seq=task["seq"], op="resolve", text="checked"))
    assert marked["kind"] == "mark" and marked["data"]["op"] == "resolve"
    target = store.get_log(hub, SID, after=first["seq"], limit=1)[0]
    assert target["state"] == "resolved" and target["text"] == task["text"]
    assert result(call(hub, token, "mark_entry", seq=task["seq"], op="resolve"), error=True)["status"] == 409
    assert result(call(hub, token, "post_entry", text="x", **{"from": HUMAN}), error=True)["status"] == 400


def test_untrusted_prose_stays_with_author_and_recipients(hub, lead):
    _, restricted = add_turn(hub, "restricted", ["post_entry"], preset="worker")
    assert result(call(hub, restricted, "post_entry", text="raw"), error=True)["status"] == 403
    _, allowed = add_turn(hub, "allowed", ["post_entry", "read_entries"], allow_prose=True, preset="worker")
    _, outsider = add_turn(hub, "outsider", ["read_entries", "read_pins"], scope="all")
    entry = result(call(hub, allowed, "post_entry", text="explicit recipients only", to=["lead", "*"]))
    assert entry["data"]["untrusted"] is True
    assert result(call(hub, lead[1], "read_entries"))["entries"] == [entry]
    assert result(call(hub, allowed, "read_entries"))["entries"] == [entry]
    assert result(call(hub, outsider, "read_entries"))["entries"] == []
    store.append_entry(hub, SID, kind="pin", state="active", from_seat="allowed", to=["lead"],
                       text="private pin", data={"untrusted": True})
    assert result(call(hub, outsider, "read_pins"))["pins"] == []


def test_manage_seat_and_meta_review_tools(hub, lead):
    token = lead[1]
    created = result(call(hub, token, "manage_seat", op="add", seat_id="review", harness="agy", preset="critic",
                          mcp_tools=["submit_pin_diff", "submit_critique", "propose_action"]))["seat"]
    assert created["access"] == "read" and created["preset"] == "critic"
    assert result(call(hub, token, "manage_seat", op="update", seat_id="review", label="Reviewer"))[
        "seat"]["label"] == "Reviewer"
    row = rows(hub, "SELECT receipt_override, auto_policy_json FROM seats WHERE id='review'")[0]
    assert row["receipt_override"] == "json" and row["auto_policy"]["meta"] is True
    turn = store.admit_turn(hub, SID, "review")["turn"]
    reviewer = mcp.issue_turn_token(hub, SID, "review", turn["id"])
    pin = store.append_entry(hub, SID, kind="pin", text="before")
    diff = result(call(hub, reviewer, "submit_pin_diff", add=["new"], remove=[pin["seq"]], reason="outdated"))
    assert diff["data"]["pin_diff"] == {"add": ["new"], "remove": [pin["seq"]]}
    assert diff["to"] == [HUMAN] and diff["data"]["propose"]["kind"] == "pin_diff"
    assert diff["data"]["propose"]["action"]["path"] == "/entries"
    removal = result(call(hub, reviewer, "submit_pin_diff", remove=[pin["seq"]]))
    assert removal["data"]["propose"]["action"] == {
        "method": "POST", "path": "/mark", "body": {"re": pin["seq"], "op": "unpin"}}
    assert diff["propose_state"] == "open" and result(call(hub, token, "read_pins"))["pins"] == [pin]
    critique = result(call(hub, reviewer, "submit_critique", text="missing evidence", re_seq=pin["seq"]))
    assert critique["to"] == ["lead"] and critique["data"]["critique"] is True
    proposal = result(call(hub, reviewer, "propose_action", action="dispatch", payload={"seat_id": "lead"}))
    assert proposal["data"]["propose"]["payload"] == {"seat_id": "lead"}
    assert proposal["to"] == [HUMAN]
    assert proposal["data"]["propose"]["action"] == {"method": "POST", "path": "/seats/lead/run", "body": {}}
    structured = {"method": "PATCH", "path": "/session", "body": {"title": "New title"}}
    assert result(call(hub, reviewer, "propose_action", action=structured))["data"]["propose"]["action"] == structured
    assert len(rows(hub, "SELECT id FROM turns")) == 2
    assert result(call(hub, token, "manage_seat", op="remove", seat_id="review"), error=True)["status"] == 409
    assert result(call(hub, token, "manage_seat", op="add", seat_id=HUMAN, harness="agy"), error=True)["status"] == 403
    _, limited = add_turn(hub, "limited", ["manage_seat"])
    assert result(call(hub, limited, "manage_seat", op="update", seat_id="limited", mcp_tools=["dispatch_turn"]),
                  error=True)["status"] == 403
    result(call(hub, token, "manage_seat", op="add", seat_id="idle", harness="agy"))
    assert result(call(hub, token, "manage_seat", op="remove", seat_id="idle")) == {"removed": "idle"}


@pytest.mark.parametrize(("field", "value", "path"), [
    ("status", "inflight", "$.receipt.status"), ("metrics", [{"name": "a", "value": True}], "$.receipt.metrics[0].value"),
    ("commands", [{"cmd": "x", "exit_code": 1.5}], "$.receipt.commands[0].exit_code"),
    ("artifacts", [123], "$.receipt.artifacts[0]"), ("extra", [], "$.receipt.extra"),
])
def test_invalid_receipt_gives_field_error_and_can_be_corrected(hub, receipt, field, value, path):
    turn, token = add_turn(hub, "worker", ["submit_receipt", "read_pins"], preset="worker", receipt_override="json")
    reply = result(call(hub, token, "submit_receipt", receipt={**receipt, field: value}), error=True)
    assert path in reply["message"]
    missing = dict(receipt)
    del missing["blocker"]
    assert "$.receipt.blocker: required" in result(call(hub, token, "submit_receipt", receipt=missing),
                                                     error=True)["message"]
    assert store.get_log(hub, SID) == []
    assert result(call(hub, token, "submit_receipt", receipt=receipt), error=True)["status"] == 409
    write(hub, "UPDATE turns SET status='running' WHERE id=?", turn["id"])
    receipt |= {"host_verified": False, "target_env": "windows"}
    assert result(call(hub, token, "submit_receipt", receipt=receipt)) == {"ok": True, "dedup": False}
    assert rows(hub, "SELECT turn_id, effect_key, result_json FROM settle_effects") == [
        {"turn_id": turn["id"], "effect_key": "receipt:submit",
         "result": {"attempt_id": "attempt-a", "receipt": receipt}}]
    assert result(call(hub, token, "submit_receipt", receipt=receipt))["dedup"] is True
    assert result(call(hub, token, "submit_receipt", receipt={**receipt, "status": "failed"}), error=True)["status"] == 409
    assert result(call(hub, token, "read_pins")) == {"pins": []}
    assert store.get_log(hub, SID) == []
    write(hub, "UPDATE turns SET extra_json=? WHERE id=?", '{"receipt_pin_closed":true}', turn["id"])
    assert result(call(hub, token, "submit_receipt", receipt=receipt), error=True)["status"] == 409


def test_concurrent_receipts_pin_once_and_new_attempt_can_submit(hub, receipt):
    turn, token = add_turn(hub, "worker", ["submit_receipt"], receipt_override="json")
    write(hub, "UPDATE turns SET status='running' WHERE id=?", turn["id"])

    def submit(_):
        return result(call(hub, token, "submit_receipt", receipt=receipt))

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(submit, range(6)))
    assert sum(not response["dedup"] for response in responses) == 1
    assert len(rows(hub, "SELECT * FROM settle_effects")) == 1
    with pytest.raises(BoardError, match="does not own"):
        receipts.pin_receipt(hub, SID, turn["id"], receipt, attempt_id="retry")
    write(hub, "UPDATE turns SET attempt_id='retry' WHERE id=?", turn["id"])
    assert call(hub, token, "submit_receipt", receipt=receipt)["error"]["code"] == -32001
    retry_token = mcp.issue_turn_token(hub, SID, "worker", turn["id"], "retry")
    assert result(call(hub, retry_token, "submit_receipt", receipt={**receipt, "status": "done"}))["dedup"] is False
    assert rows(hub, "SELECT result_json FROM settle_effects")[0]["result"]["attempt_id"] == "retry"
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET status='done' WHERE session_id=? AND id=?", (SID, turn["id"]))
        db.execute("UPDATE seats SET running_turn=NULL WHERE session_id=? AND id='worker'", (SID,))
    retry = store.admit_turn(hub, SID, "worker", attempt_id="retry")["turn"]
    write(hub, "UPDATE turns SET status='running' WHERE id=?", retry["id"])
    new_token = mcp.issue_turn_token(hub, SID, "worker", retry["id"], "retry")
    assert result(call(hub, new_token, "submit_receipt", receipt=receipt))["dedup"] is False
    assert len(rows(hub, "SELECT * FROM settle_effects")) == 2


def test_dispatch_and_human_approval_share_atomic_admission(hub, lead, monkeypatch):
    monkeypatch.setattr(runner, "spawn_admitted", lambda *_: None)
    token = lead[1]
    store.add_seat(hub, SID, "worker", "agy")
    project = store.create_project(hub, SID, "Goal", max_auto_turns=2)
    options = {"seat_id": "worker", "text": "Build", "project_id": project["id"], "attempt_id": "build-a",
               "delivery_id": "build", "eta_min": 1.5, "allow_prose": True, "separate": True, "timeout_sec": 23,
               "fresh": True, "model": "one", "effort": "medium"}
    pending = result(call(hub, token, "dispatch_turn", **options))
    approval_id = pending["approval"]["id"]
    assert pending["approval_pending"] and pending["approval"]["requester_seat"] == "lead"
    assert all(pending["approval"]["payload"][key] == value for key, value in options.items())
    assert result(call(hub, token, "dispatch_turn", **options))["dedup"] is True
    assert result(call(hub, token, "dispatch_turn", **options, allow_approval_bypass=True), error=True)["status"] == 400
    assert result(call(hub, token, "dispatch_turn", **options, from_seat=HUMAN), error=True)["status"] == 400
    assert call(hub, token, "decide_approval", approval_id=approval_id)["error"]["code"] == -32003
    with pytest.raises(BoardError, match="only the human"):
        mcp.decide_approval(hub, SID, approval_id, "approve", "lead")
    assert rows(hub, "SELECT id FROM turns WHERE seat_id='worker'") == []
    assert store.get_log(hub, SID) == []
    with pytest.raises(BoardError, match="not found"):
        mcp.decide_approval(hub, "other", approval_id, "approve", HUMAN)
    write(hub, "UPDATE projects SET paused=1 WHERE id=?", project["id"])
    with pytest.raises(BoardError, match="project paused"):
        mcp.decide_approval(hub, SID, approval_id, "approve", HUMAN)
    assert rows(hub, "SELECT status FROM deliveries WHERE delivery_id='build'") == [{"status": "approval_pending"}]
    assert rows(hub, "SELECT status FROM approvals WHERE id=?", approval_id) == [{"status": "pending"}]
    write(hub, "UPDATE projects SET paused=0 WHERE id=?", project["id"])
    approval = mcp.decide_approval(hub, SID, approval_id, "approve", HUMAN)
    assert approval["approval"]["decided_by"] == HUMAN
    turn = approval["turn"]
    assert turn["trigger_from"] == "lead" and turn["parent_turn"] == lead[0]["id"]
    for key in ("project_id", "attempt_id", "eta_min", "allow_prose", "timeout_sec", "fresh", "model", "effort"):
        assert turn[key] == options[key]
    assert mcp.decide_approval(hub, SID, approval_id, "approved", HUMAN)["dedup"] is True
    with pytest.raises(BoardError, match="already been decided"):
        mcp.decide_approval(hub, SID, approval_id, "reject", HUMAN)
    assert result(call(hub, token, "dispatch_turn", **options))["turn"]["id"] == turn["id"]

    queued = result(call(hub, token, "dispatch_turn", **{**options, "delivery_id": "queued"}))["approval"]
    queued = mcp.decide_approval(hub, SID, queued["id"], "approve", HUMAN)
    assert queued["queued"] and queued["queued_item"]["separate"] == 1
    assert store.get_queue(hub, SID, "worker")[0]["eta_min"] == 1.5
    assert store.get_queue(hub, SID, "worker")[0]["project_id"] == project["id"]

    reject = result(call(hub, token, "dispatch_turn", **{**options, "delivery_id": "rejected"}))["approval"]
    decided = mcp.decide_approval(hub, SID, reject["id"], "reject", HUMAN)
    assert decided["rejected"] and decided["approval"]["status"] == "rejected"
    assert mcp.decide_approval(hub, SID, reject["id"], "reject", HUMAN)["dedup"] is True
    assert result(call(hub, token, "dispatch_turn", **{**options, "delivery_id": "rejected"}))["rejected"] is True
    _, other = add_turn(hub, "other", ["dispatch_turn"])
    assert result(call(hub, other, "dispatch_turn", **options), error=True)["status"] == 409
    assert len(store.get_queue(hub, SID, "worker")) == 1
    assert [(entry["from"], entry["text"]) for entry in store.get_log(hub, SID)] == [("lead", "Build")] * 2


def test_dispatch_without_gate_obeys_project_budget(hub, lead, monkeypatch):
    monkeypatch.setattr(runner, "spawn_admitted", lambda *_: None)
    write(hub, "UPDATE sessions SET auto_cfg_json='{}' WHERE id=?", SID)
    project = store.create_project(hub, SID, "Goal", max_auto_turns=1)
    for seat in ("worker", "reviewer"):
        store.add_seat(hub, SID, seat, "agy")
    token = lead[1]
    dispatched = result(call(hub, token, "dispatch_turn", seat_id="worker", project_id=project["id"], text="first"))
    assert dispatched["turn"]["status"] == "queued"
    blocked = result(call(hub, token, "dispatch_turn", seat_id="reviewer", project_id=project["id"], text="second"),
                     error=True)
    assert blocked["status"] == 409 and "budget exhausted" in blocked["message"]
    assert [entry["text"] for entry in store.get_log(hub, SID)] == ["first"]


def test_continuations_persist_with_retry_and_ownership_checks(hub):
    project = store.create_project(hub, SID, "Goal", owner_seat="worker")["id"]
    other_project = store.create_project(hub, SID, "Other")["id"]
    grants = ["register_continuation", "list_continuations", "cancel_continuation"]
    turn, token = add_turn(hub, "worker", grants, project_id=project)
    _, other = add_turn(hub, "other", grants, project_id=project)
    opts = {"kind": "time", "condition": {"fire_at": 2000000000.5}, "prompt_text": "resume", "delivery_id": "stable"}
    saved = result(call(hub, token, "register_continuation", **opts))
    cont = saved["continuation"]
    assert (cont["status"], cont["attempt_id"], cont["seat_id"], cont["project_id"]) == (
        "pending", "attempt-a", "worker", project)
    again = result(call(hub, token, "register_continuation", **opts))
    assert again == {"continuation": cont, "dedup": True}
    assert result(call(hub, token, "register_continuation", **{**opts, "prompt_text": "changed"}),
                  error=True)["status"] == 409
    registered = result(call(hub, token, "register_continuation", kind="turn_end", condition={"turn_id": turn["id"]},
                             prompt_text="after this turn", retry_of=turn["id"]))["continuation"]
    assert registered["delivery_id"] and registered["id"] != cont["id"]
    assert registered["kind"] == "after_turn" and registered["condition"]["retry_of"] == turn["id"]
    assert result(call(hub, token, "register_continuation", kind="time", condition={"turn_id": turn["id"]},
                       prompt_text="mistake"), error=True)["status"] == 400
    assert result(call(hub, other, "list_continuations"))["continuations"] == []
    assert result(call(hub, token, "list_continuations", project_id=other_project), error=True)["status"] == 403
    assert result(call(hub, other, "cancel_continuation", continuation_id=cont["id"]), error=True)["status"] == 404
    cancelled = result(call(hub, token, "cancel_continuation", continuation_id=cont["id"]))
    assert cancelled["continuation"]["status"] == "cancelled"
    assert result(call(hub, token, "cancel_continuation", continuation_id=cont["id"]))["dedup"] is True
    assert len(result(call(hub, token, "list_continuations"))["continuations"]) == 2
    write(hub, "UPDATE turns SET status='settling' WHERE session_id=? AND id=?", SID, turn["id"])
    assert call(hub, token, "list_continuations")["error"]["code"] == -32001
    assert rows(hub, "SELECT status FROM continuations WHERE id=?", registered["id"]) == [{"status": "pending"}]


def test_subtask_event_identity_order_and_conflicts(hub):
    turn, token = add_turn(hub, "worker", ["report_subtask_event"])
    _, other = add_turn(hub, "other", ["report_subtask_event"])
    event = {"task_id": "child", "attempt": 1, "event_id": "e0", "kind": "started", "producer_seq": 1,
             "action_id": "spawn", "target_summary": "build", "payload": {"a": 1, "b": 2}}
    first = result(call(hub, token, "report_subtask_event", **event))
    replay = result(call(hub, token, "report_subtask_event", **{**event, "payload": {"b": 2, "a": 1}}))
    assert replay["hub_seq"] == first["hub_seq"] and replay["dedup"] is True
    conflict = result(call(hub, token, "report_subtask_event", **{**event, "kind": "failed"}), error=True)
    assert conflict["conflict"] and conflict["hub_seq"] == first["hub_seq"]
    assert result(call(hub, other, "report_subtask_event", **event), error=True)["status"] == 403
    done = result(call(hub, token, "report_subtask_event", **{**event, "kind": "completed", "producer_seq": 3,
                                                             "event_id": "e2", "artifact_ref": "out/test.log"}))
    late = result(call(hub, token, "report_subtask_event", **{**event, "producer_seq": 2, "event_id": "e1"}))
    assert first["hub_seq"] < done["hub_seq"] < late["hub_seq"]
    assert rows(hub, "SELECT parent_turn_id, provenance FROM subtasks") == [
        {"parent_turn_id": turn["id"], "provenance": "self_reported"}]
    conflicts = rows(hub, "SELECT existing_payload_json, incoming_payload_json FROM subtask_conflicts")
    assert len(conflicts) == 1
    assert conflicts[0]["existing_payload"] != conflicts[0]["incoming_payload"]
    accepted = result(call(hub, token, "report_subtask_event", task_id="next", parent_task_id="child", attempt=1,
                           event_id="e0", kind="started"))
    assert accepted["hub_seq"] > late["hub_seq"]


@pytest.mark.parametrize("transport", ["http", "stdio"])
def test_dispatch_launches_committed_turn_without_sweep(hub, transport, monkeypatch):
    write(hub, "UPDATE sessions SET auto_cfg_json='{}' WHERE id=?", SID)
    project = store.create_project(hub, SID, "Goal")["id"]
    parent, token = add_turn(hub, "lead", ["dispatch_turn"], project_id=project)
    (hub / "adapters.json").write_text(json.dumps({"local": {
        "exe": [[sys.executable]], "new": ["-c", "import sys; sys.stdin.read(); print('child complete')"],
        "parser": "text", "access": {"read": {"lock": "shared"}},
    }}), encoding="utf-8")
    store.add_seat(hub, SID, "worker", "local", access="read")
    real_spawn = runner.spawn_admitted
    launches = []

    def spawn(root, sid, admission):
        tid = admission["turn"]["id"]
        assert store.get_turn(root, sid, tid)["parent_turn"] == parent["id"]
        launches.append(tid)
        return real_spawn(root, sid, admission)

    monkeypatch.setattr(runner, "spawn_admitted", spawn)
    params = {"name": "dispatch_turn", "arguments": {"seat_id": "worker", "text": "build"}}
    rpc_request = request("tools/call", params)
    if transport == "http":
        response = mcp.handle_http_rpc(hub, token, rpc_request)
    else:
        stdout = StringIO()
        mcp.serve_stdio(hub, token, stdin=BytesIO(json.dumps(rpc_request).encode() + b"\n"), stdout=stdout)
        response = json.loads(stdout.getvalue())
    turn = result(response)["turn"]
    tid = turn["id"]
    assert (turn["project_id"], turn["attempt_id"], launches) == (project, "attempt-a", [tid])
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        finished = store.get_turn(hub, SID, tid)
        if finished.get("engine_notified") and not workspace.pid_alive(finished["runner_pid"], finished["runner_ctime"]):
            break
        time.sleep(0.05)
    assert finished["status"] == "done" and finished.get("engine_notified")
    assert store.get_log(hub, SID)[-1]["text"] == "child complete"


def test_queued_dispatch_and_explicit_context(hub, lead, monkeypatch):
    write(hub, "UPDATE sessions SET auto_cfg_json='{}' WHERE id=?", SID)
    add_turn(hub, "worker")
    project = store.create_project(hub, SID, "Goal")["id"]
    monkeypatch.setattr(runner, "spawn_admitted", lambda *_: pytest.fail("queued dispatch launched"))
    token = lead[1]
    queued = result(call(hub, token, "dispatch_turn", seat_id="worker", project_id=project, attempt_id="explicit"))
    assert queued["queued"] and queued["queued_item"]["attempt_id"] == "explicit"
    assert queued["queued_item"]["project_id"] == project
    assert result(call(hub, token, "dispatch_turn", seat_id="worker", project_id="missing"),
                  error=True)["status"] == 404
    assert result(call(hub, token, "dispatch_turn", seat_id="worker", attempt_id=" "),
                  error=True)["status"] == 400
    assert len(store.get_queue(hub, SID, "worker")) == 1


def test_stop_tool_kills_running_harness(hub, lead):
    turn, token = add_turn(hub, "worker", ["read_entries"])
    command = ("import subprocess,sys,time; "
               "child=subprocess.Popen([sys.executable,'-B','-c','import time; time.sleep(30)']); "
               "print(child.pid, flush=True); time.sleep(30)")
    with subprocess.Popen([sys.executable, "-B", "-c", command], stdout=subprocess.PIPE,
                          start_new_session=os.name != "nt") as process:
        child_pid = int(process.stdout.readline())
        child_identity = workspace.process_create_time(child_pid)
        try:
            identity = workspace.process_create_time(process.pid)
            write(hub, "UPDATE turns SET status='running', harness_pid=?, harness_ctime=? WHERE id=?",
                  process.pid, identity, turn["id"])
            assert result(call(hub, lead[1], "stop_seat", seat_id="worker"))["stop_requested"] == [turn["id"]]
            process.wait(timeout=5)
            assert process.returncode != 0
            assert not workspace.pid_alive(process.pid, identity)
            deadline = time.monotonic() + 3
            while workspace.pid_alive(child_pid, child_identity) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not workspace.pid_alive(child_pid, child_identity)
            assert rpc(hub, token, "ping")["error"]["code"] == -32001
        finally:
            if workspace.pid_alive(child_pid, child_identity):
                runner._kill_tree(child_pid, child_identity)
            if process.poll() is None:
                process.kill()


@pytest.mark.parametrize("kind", ["after_turn", "turn_finished", "external_event"])
def test_continuation_conditions_are_scheduler_compatible(hub, kind):
    project = store.create_project(hub, SID, "Goal", owner_seat="worker")["id"]
    parent, token = add_turn(hub, "worker", ["register_continuation"], project_id=project)
    condition = {"turn_id": parent["id"]}
    if kind == "external_event":
        condition = {"event": "build", "event_id": "published"}
        engine.emit_external_event(hub, SID, "build", "published", project_id=project)
    opts = {"kind": kind, "condition": condition, "prompt_text": "resume", "delivery_id": "test-delivery"}
    row = result(call(hub, token, "register_continuation", **opts))["continuation"]
    assert row["kind"] == ("external_event" if kind == "external_event" else "after_turn")
    if kind == "external_event":
        assert row["condition"]["received_event"] == "published"
    assert result(call(hub, token, "register_continuation", **opts))["dedup"]


def test_subtask_contract_delegates_in_authorized_transaction(hub, monkeypatch):
    turn, token = add_turn(hub, "worker", ["report_subtask_event"])
    reported = []

    def ingest(root, sid, *, parent_turn_id, attempt_id, event_id, task_id, status, summary, provenance, payload, conn):
        assert (root, sid, parent_turn_id, attempt_id, event_id, task_id) == (
            hub, SID, turn["id"], 1, "event-1", "child")
        assert conn.in_transaction
        reported.append((status, summary, provenance, payload))
        return {"hub_seq": 1}

    monkeypatch.setattr(browser, "ingest_subtask_event", ingest)
    event = {"task_id": "child", "event_id": "event-1", "status": "done", "summary": "built", "payload": {"a": 1}}
    assert result(call(hub, token, "report_subtask_event", **event, parent_turn_id="other"), error=True)["status"] == 403
    assert reported == []
    assert result(call(hub, token, "report_subtask_event", **event, parent_turn_id=turn["id"]))["hub_seq"] == 1
    assert reported == [("done", "built", "self_reported", {"a": 1})]
