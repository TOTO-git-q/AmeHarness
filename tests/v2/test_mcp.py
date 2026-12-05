"""Exercise the HTTP MCP bridge against a temporary board database."""

from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ameharness import admission, adapters, browser, config, facade, mail, mcp_bridge as mcp, orders, store
from ameharness.contracts import BoardError, HUMAN
from hub_server import Handler


SID = "session"
SHARED = ("read_board", "say", "ask", "note", "mark", "show", "wake")
TOOLS = {
    "lead": (*SHARED, "job", "seat", "dispatch", "close", "send_back", "drop"),
    "worker": (*SHARED, "hand_back"),
    "advisor": SHARED,
    "curator": ("read_pins", "read_entries", "read_metrics", "submit_pin_diff"),
    "critic": ("read_pins", "read_entries", "read_metrics", "submit_critique"),
}


@pytest.fixture
def hub(monkeypatch):
    # Inherit the temp root's ACL on Windows.
    root = Path(tempfile.gettempdir()).resolve()
    path = root / f"mcp-{uuid4().hex[:10]}"
    path.mkdir()
    monkeypatch.setenv("HARNESS_HUB_DIR", str(path))
    try:
        store.create_session(path, "Board", path, session_id=SID, trust=[HUMAN, "lead"])
        yield path
    finally:
        resolved = path.resolve()
        if resolved == path and resolved.parent == root:
            shutil.rmtree(config.native_path(resolved, force=True))


def add_turn(hub, seat, *, sid=SID, attempt_id="attempt-a", harness="agy", **fields):
    with store.write_transaction(hub) as db:
        store.add_seat(hub, sid, seat, harness, conn=db, **fields)
        mail.send(db, hub, sid, sender=HUMAN, to=seat, text="Start the turn", kind="wake")
        started, = admission.admit(db, hub, sid)
        turn_id = started["turn_id"]
        db.execute("UPDATE turns SET attempt_id=? WHERE session_id=? AND id=?", (attempt_id, sid, turn_id))
        turn = store.get_turn(hub, sid, turn_id, conn=db)
    return turn, mcp.issue_turn_token(hub, sid, seat, turn_id, attempt_id)


def write(hub, sql, *params):
    with store.write_transaction(hub) as db:
        db.execute(sql, params)


def rows(hub, sql, *params):
    with closing(store.connect(hub)) as db:
        return [store.row_dict(row) for row in db.execute(sql, params)]


def request(method, params=None, *, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


def http(method, path, body=None, *, bearer=None):
    # Feed the real handler a request without opening a listener.
    data = json.dumps(body).encode() if body is not None else b""
    headers = [f"{method} {path} HTTP/1.1", "Host: localhost", f"Content-Length: {len(data)}", "Connection: close"]
    if bearer is not None:
        headers.append(f"Authorization: Bearer {bearer}")
    handler = Handler.__new__(Handler)
    handler.rfile = BytesIO(("\r\n".join(headers) + "\r\n\r\n").encode() + data)
    handler.wfile = BytesIO()
    handler.connection = SimpleNamespace(settimeout=lambda _: None)
    handler.server = SimpleNamespace(server_address=("127.0.0.1", 80))
    handler.handle_one_request()
    head, payload = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    status, *fields = head.decode().split("\r\n")
    return int(status.split()[1]), dict(field.split(": ", 1) for field in fields), payload


def rpc(hub, token, method, params=None):
    return mcp.handle_http_rpc(hub, token, request(method, params))


def call(hub, token, tool, /, **arguments):
    # positional-only: a tool may itself take an argument called name or tool
    return rpc(hub, token, "tools/call", {"name": tool, "arguments": arguments})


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
    return add_turn(hub, "lead", harness="codex")


def test_seat_attempt_session_and_hub_binding(hub, lead):
    turn, token = lead
    verified = mcp.verify_turn_token(hub, token)
    assert tuple(verified[key] for key in ("session_id", "seat_id", "turn_id", "attempt_id")) == (
        SID, "lead", turn["id"], "attempt-a")
    for seat, attempt in [("worker", "attempt-a"), ("lead", "wrong")]:
        with pytest.raises(BoardError, match="binding"):
            mcp.issue_turn_token(hub, SID, seat, turn["id"], attempt)
    store.create_session(hub, "Other", hub, session_id="other")
    other, their_token = add_turn(hub, "lead", sid="other")
    assert other["id"] == turn["id"] and their_token != token
    store.append_entry(hub, "other", kind="pin", text="other session")
    assert result(call(hub, token, "read_board", what="pins"))["pins"] == []
    assert result(call(hub, their_token, "read_board", what="pins"))["pins"][0]["text"] == "other session"
    clone = hub / "clone"
    store.backup_hub_db(hub, clone)
    assert rpc(clone, token, "ping")["error"]["code"] == -32001
    assert rpc(hub, "invalid", "tools/list")["error"]["code"] == -32001
    _, _ = add_turn(hub, "anon", attempt_id=None)
    # Mail never admits a human turn. Simulate an old row to test token issuance against that binding.
    with store.write_transaction(hub) as db:
        store.add_seat(hub, SID, HUMAN, "agy", conn=db)
        store._insert(db, "turns", {"session_id": SID, "id": "t-human", "seat_id": HUMAN,
                                    "status": "starting", "turn_num": 3})
    with pytest.raises(BoardError, match="binding"):
        mcp.issue_turn_token(hub, SID, HUMAN, "t-human")


@pytest.mark.parametrize(("clause", "value"), [
    ("status", "settling"), ("status", "done"), ("stop_requested", 1), ("attempt_id", "replacement"),
    ("ended_at", "ended"),
])
def test_revocation_follows_turn_update_atomically(hub, lead, clause, value):
    turn, token = lead
    before = store.get_log(hub, SID)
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
    assert call(hub, token, "say", to=HUMAN, text="too late")["error"]["code"] == -32001
    assert store.get_log(hub, SID) == before


def test_manual_revocation(hub, lead):
    assert mcp.revoke_turn_token(hub, session_id=SID, turn_id=lead[0]["id"]) == 1
    assert mcp.revoke_turn_token(hub, lead[1]) == 0
    assert rpc(hub, lead[1], "ping")["error"]["code"] == -32001
    with pytest.raises(BoardError, match="revoked"):
        mcp.issue_turn_token(hub, SID, "lead", lead[0]["id"])


def test_deleted_turn_and_archived_session_cannot_use_tokens(hub, lead):
    turn, token = add_turn(hub, "worker")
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


@pytest.mark.parametrize("role", TOOLS)
def test_a_turns_token_lists_exactly_its_roles_tools_by_path_and_by_bearer(hub, role):
    fields = {"mcp_tools": ["report_subtask_event"]}
    if role in ("curator", "critic"):
        fields.update(preset=role, role="advisor")
    elif role == "advisor":
        fields["role"] = role
    turn, token = add_turn(hub, role, **fields)
    for path, bearer in [(f"/api/mcp/{token}", None), ("/api/mcp", token)]:
        status, headers, body = http("POST", path, request("tools/list"), bearer=bearer)
        assert status == 200
        assert headers["Mcp-Session-Id"] == turn["id"]
        assert headers["Content-Type"] == "application/json"
        catalog = json.loads(body)["result"]["tools"]
        assert tuple(tool["name"] for tool in catalog) == TOOLS[role]
        assert all(tool["description"] and tool["inputSchema"]["type"] == "object" for tool in catalog)

    (hub / "defaults.json").write_text(json.dumps({"mcp": {"roles": {role: []}}}), encoding="utf-8")
    write(hub, "UPDATE seats SET mcp_tools_json='[]' WHERE session_id=? AND id=?", SID, role)
    assert mcp.issue_turn_token(hub, SID, role, turn["id"]) == token
    assert tuple(names(hub, token)) == TOOLS[role]


def test_get_is_405_delete_is_200_and_notifications_get_202(hub, lead):
    turn, token = lead
    before = store.get_log(hub, SID)
    initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    say = {"jsonrpc": "2.0", "method": "tools/call",
           "params": {"name": "say", "arguments": {"to": HUMAN, "text": "no write"}}}
    for path, bearer in [(f"/api/mcp/{token}", None), ("/api/mcp", token)]:
        for method, status, body in [("GET", 405, None), ("DELETE", 200, None),
                                     ("POST", 202, initialized), ("POST", 202, [initialized, say])]:
            code, headers, payload = http(method, path, body, bearer=bearer)
            assert (code, headers["Content-Length"], payload) == (status, "0", b"")
        batch = [initialized, request("initialize", {"protocolVersion": "2025-03-26"}), request("ping", request_id=2)]
        code, headers, payload = http("POST", path, batch, bearer=bearer)
        assert (code, headers["Mcp-Session-Id"]) == (200, turn["id"])
        init, ping = json.loads(payload)
        assert init["result"]["protocolVersion"] == "2025-03-26"
        assert ping["id"] == 2 and ping["result"] == {}
    assert store.get_log(hub, SID) == before


def test_a_token_stops_working_when_its_turn_ends(hub, lead):
    turn, token = lead
    with store.write_transaction(hub) as db:
        orders.turn_ended(db, hub, SID, turn_id=turn["id"], how="normal")
    assert http("POST", f"/api/mcp/{token}", request("tools/list"))[0] == 401
    assert http("POST", "/api/mcp", request("tools/list"), bearer=token)[0] == 401


def test_say_from_a_worker_reaches_the_leads_inbox(hub, lead):
    _, token = add_turn(hub, "worker")
    before = store.get_log(hub, SID)
    assert result(call(hub, token, "say", to=["lead", "missing"], text="ignored"), error=True)["status"] == 404
    assert store.get_log(hub, SID) == before
    sent = result(call(hub, token, "say", to="lead", text="ready"))
    with closing(store.connect(hub)) as db:
        message, = mail.waiting(db, SID, seat_id="lead")
        assert (message["from"], message["text"], message["seq"]) == ("worker", "ready", sent["seq"])
    messages = result(call(hub, lead[1], "read_board", what="messages"))["messages"]
    assert [entry["seq"] for entry in messages] == [sent["seq"]]
    assert result(call(hub, lead[1], "read_board", what="messages", since=sent["seq"]))["messages"] == []
    assert result(call(hub, token, "read_board", what="messages"))["messages"] == []


def test_the_lead_dispatches_an_order_and_a_worker_cannot(hub, lead):
    _, worker = add_turn(hub, "worker")
    before = store.get_log(hub, SID)
    args = {"name": "build", "goal": "Build it", "body": "Work", "to": "worker"}
    assert result(call(hub, worker, "dispatch", **args), error=True)["status"] == 403
    assert result(call(hub, lead[1], "dispatch", **{**args, "to": "missing"}), error=True)["status"] == 404
    assert store.get_log(hub, SID) == before
    order = result(call(hub, lead[1], "dispatch", **args))
    assert (order["owner_seat"], order["assignee"], order["state"]) == ("lead", "worker", "queued")
    invalid = result(call(hub, lead[1], "dispatch", **{**args, "to": "missing"}), error=True)
    assert (invalid["status"], invalid["state"]) == (404, "queued")
    error = result(call(hub, lead[1], "close", name="build"), error=True)
    assert (error["status"], error["state"]) == (409, "queued")
    assert result(call(hub, lead[1], "read_board", what="orders"))["orders"] == [order]
    assert result(call(hub, worker, "read_board", what="orders"), error=True)["status"] == 403


def test_hand_back_is_recorded_in_an_order_turn_and_refused_in_a_conversation_turn(hub, lead):
    conversation, worker = add_turn(hub, "worker")
    payload = {"status": "done", "summary": "Built it", "artifacts": ["out.txt"]}
    refused = result(call(hub, worker, "hand_back", **payload), error=True)
    assert (refused["status"], refused["state"]) == (409, None)
    assert store.get_turn(hub, SID, conversation["id"])["hand_back"] is None

    result(call(hub, lead[1], "dispatch", name="build", goal="Build it", to="worker"))
    with store.write_transaction(hub) as db:
        orders.turn_ended(db, hub, SID, turn_id=conversation["id"], how="normal")
        started, = admission.admit(db, hub, SID)
        tid = started["turn_id"]
        db.execute("UPDATE turns SET status='running' WHERE session_id=? AND id=?", (SID, tid))
    token = mcp.issue_turn_token(hub, SID, "worker", tid)
    assert result(call(hub, token, "read_board", what="order"))["order"]["name"] == "build"
    assert result(call(hub, token, "hand_back", **payload)) == payload
    assert store.get_turn(hub, SID, tid)["hand_back"] == payload


def test_a_worker_marks_only_its_own_entries_and_the_lead_closes_an_ask(hub, lead):
    _, worker = add_turn(hub, "worker")
    decision = result(call(hub, worker, "note", kind="decision", text="Use SQLite"))
    assert result(call(hub, worker, "mark", seq=decision["seq"], op="ack"))["re"] == decision["seq"]
    active = result(call(hub, lead[1], "note", kind="pin", text="Keep output"))
    proposed = result(call(hub, worker, "note", kind="pin", text="Keep logs"))
    assert result(call(hub, worker, "mark", seq=active["seq"], op="unpin"), error=True)["status"] == 403
    assert [entry["seq"] for entry in result(call(hub, worker, "read_board", what="pins"))["pins"]] == [active["seq"]]
    question = result(call(hub, worker, "ask", text="Ready to ship?"))
    result(call(hub, lead[1], "mark", seq=question["seq"], op="resolve", text="Checked"))
    log = {entry["seq"]: entry for entry in store.get_log(hub, SID)}
    assert log[decision["seq"]]["state"] == "acked"
    assert log[proposed["seq"]]["state"] == "proposed"
    assert (log[question["seq"]]["to"], log[question["seq"]]["state"]) == ([HUMAN], "resolved")


def test_show_puts_refs_on_the_turn(hub, lead):
    turn, token = lead
    out = config.turn_dir(hub, SID, turn["id"]) / "out"
    out.mkdir(parents=True)
    (out / "report.txt").write_text("Report", encoding="utf-8")
    refs = [{"path": (out / "report.txt").as_posix()}, {"path": out.as_posix()}]
    assert result(call(hub, token, "show", paths=["report.txt", str(out)]))["shown"] == refs
    assert result(call(hub, token, "show", paths=["report.txt"]))["shown"] == refs
    assert store.get_turn(hub, SID, turn["id"])["shown"] == refs


def test_wake_from_a_seat_sets_its_own_alarm_inside_the_tools_transaction(hub, lead, monkeypatch):
    _, worker = add_turn(hub, "worker")
    schedule = facade.schedule_wake
    seen = []

    def in_transaction(sid, body, *, conn, caller):
        assert conn.in_transaction
        seen.append(caller)
        return schedule(sid, body, conn=conn, caller=caller)

    monkeypatch.setattr(facade, "schedule_wake", in_transaction)
    alarm = result(call(hub, worker, "wake", **{"in": "30m", "text": "Check progress"}))["wake"]
    assert seen == ["worker"]
    assert (alarm["seat"], alarm["by"], alarm["text"]) == ("worker", "worker", "Check progress")
    assert facade.list_wakes(SID)[0]["id"] == alarm["id"]


@pytest.mark.parametrize("harness", ["claude", "codex", "agy"])
def test_turn_config_builds_the_measured_connection_for_each_harness(hub, harness):
    turn, _ = add_turn(hub, "worker", harness=harness, access="read")
    adapter = adapters.load_adapters(hub)[harness]
    td = config.turn_dir(hub, SID, turn["id"])
    seat = {"id": "worker", "access": "read"}
    base = "http://127.0.0.1:47931"
    connection = mcp.turn_config(hub, SID, turn, seat, adapter, td, base)
    args, env = connection["args"], connection["env"]
    if harness == "claude":
        assert args == ["--mcp-config", str(td / "mcp.json")]
        server = json.loads((td / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["board"]
        assert server["type"] == "http" and server["url"].startswith(base + "/api/mcp/")
        token = server["url"].rsplit("/", 1)[1]
        # The runner fills the granted tools into the seat's own allow-list once.
        allow_list = next(arg for arg in adapter["access"]["read"]["args"] if "{mcp_allowed}" in arg)
        allowed = allow_list.replace("{mcp_allowed}", connection["values"]["mcp_allowed"]).split(",")
        assert allowed == ["Read", "Glob", "Grep", "WebSearch", "WebFetch",
                           *(f"mcp__board__{tool}" for tool in TOOLS["worker"])]
        assert env == {}
    elif harness == "codex":
        assert args == ["-c", f'mcp_servers.board.url="{base}/api/mcp"',
                        "-c", 'mcp_servers.board.bearer_token_env_var="HB_MCP_TOKEN"',
                        "-c", 'mcp_servers.board.default_tools_approval_mode="approve"']
        assert set(env) == {"HB_MCP_TOKEN"}
        token = env["HB_MCP_TOKEN"]
    else:
        home = config.session_dir(hub, SID) / "seats" / "worker" / "home"
        assert env == {"USERPROFILE": str(home), "HOME": str(home)}
        path = home / ".gemini/config/mcp_config.json"
        server = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["board"]
        assert set(server) == {"serverUrl"} and server["serverUrl"].startswith(base + "/api/mcp/")
        token = server["serverUrl"].rsplit("/", 1)[1]
        assert args[0] == "--settings" and len(args) == 2
        # a read-only agy seat is a deny list beside the tool grants (plan mode cannot call tools)
        assert json.loads(args[1]) == {"permissions": {
            "allow": [f"mcp(board/{tool})" for tool in TOOLS["worker"]],
            "deny": [f"write_file({turn['cwd']})", "command(*)"]}}
    assert tuple(names(hub, token)) == TOOLS["worker"]
    assert mcp.verify_turn_token(hub, token)["turn_id"] == turn["id"]


def test_every_harness_that_connects_to_the_board_gets_its_connection_on_every_command(hub):
    # the lab, 2026-12-05: agy had a connection entry but its commands had no place for it, so its hand-back was refused
    def flat(template):
        for part in template:
            yield from flat(part) if isinstance(part, list) else (part,)

    for name, adapter in adapters.load_adapters(hub).items():
        if adapter.get("mcp"):
            for mode in ("new", "resume", "fork"):
                if adapter.get(mode):
                    assert "{mcp_args}" in flat(adapter[mode]), (name, mode)


def test_no_claude_access_level_has_safe_mode_and_every_one_ignores_personal_settings(hub):
    adapter = adapters.load_adapters(hub)["claude"]
    for profile in adapter["access"].values():
        args = profile["args"]
        assert "--safe-mode" not in args
        assert args[args.index("--setting-sources") + 1] == ""
        assert "--strict-mcp-config" in args


@pytest.fixture
def subtask_grant(hub):
    (hub / "defaults.json").write_text(json.dumps({"mcp": {"roles": {
        "worker": [*TOOLS["worker"], "report_subtask_event"]
    }}}), encoding="utf-8")


def test_subtask_event_identity_order_and_conflicts(hub, subtask_grant):
    turn, token = add_turn(hub, "worker")
    _, other = add_turn(hub, "other")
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


def test_subtask_contract_delegates_in_authorized_transaction(hub, monkeypatch, subtask_grant):
    turn, token = add_turn(hub, "worker")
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
