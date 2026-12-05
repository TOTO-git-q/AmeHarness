"""Exercise the public Windows CLI and loopback HTTP against the SQLite board."""
from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote
from uuid import uuid4

import pytest

import hub_server
from ameharness import admission, browser, config, engine, facade, mail, store
from ameharness.contracts import BoardError, HUMAN, INFLIGHT, now_iso


ROOT = Path(__file__).resolve().parents[2]
BOARD = [sys.executable, "-B", str(ROOT / "board.py")]


@pytest.fixture
def board(monkeypatch):
    base = Path(tempfile.gettempdir()).resolve()
    directory = base / f"k{uuid4().hex[:8]}"
    directory.mkdir()
    root, tree = directory / "h", directory / "w"
    root.mkdir()
    tree.mkdir()
    monkeypatch.setenv("HARNESS_HUB_DIR", str(root))
    monkeypatch.setenv("HARNESS_HUB_POINTER", str(directory / "pointer.json"))
    for variable in ("HARNESS_BOARD_SESSION", "HARNESS_BOARD_SEAT", "HARNESS_BOARD_TURN"):
        monkeypatch.delenv(variable, raising=False)
    actor = directory / "actor.py"
    actor.write_text(
        """import pathlib, sys, time
prompt = sys.stdin.read()
if "hold until stopped" in prompt:
    time.sleep(30)
if "write order evidence" in prompt:
    pathlib.Path("order-evidence.txt").write_text("verified", encoding="utf-8")
if "fixture process failure" in prompt:
    sys.exit(17)
print("actor finished")
""", encoding="utf-8")
    definition = {"exe": [[sys.executable, str(actor)]], "new": ["test", "{mcp_args}"], "parser": "text",
                  "access": {"read": {"lock": "shared"}, "write": {}}, "default_access": "read",
                  "mcp": {"env": {"HB_TOKEN": "{token}"}}}
    fixtures = {name: {"exe": [], "model_discovery": None} for name in ("agy", "claude", "codex", "gemini-web")}
    (root / "adapters.json").write_text(json.dumps({**fixtures, "test": definition}), encoding="utf-8")
    (root / "defaults.json").write_text(json.dumps({"heartbeat": {"enabled": False},
                                                   "wake": {"sweep_sec": 3600},
                                                   "mcp": {"roles": {"lead": ["read_entries", "dispatch"]}}}), encoding="utf-8")
    try:
        yield root, tree
    finally:
        if directory.resolve() == directory and directory.parent == base:
            def remove_readonly(func, path, error):
                if os.name != "nt" or not isinstance(error, PermissionError) or not os.path.isfile(path):
                    raise error
                os.chmod(path, stat.S_IWRITE)
                func(path)

            shutil.rmtree(config.native_path(directory, force=True), onexc=remove_readonly)


def cli(*args, launcher=None, env=None, stdin=None, exit_code=0):
    child = subprocess.run([*(launcher or BOARD), *map(str, args)], cwd=ROOT, input=stdin,
                           env=env, capture_output=True, text=True, encoding="utf-8", timeout=25)
    assert child.returncode == exit_code, (args, child.stdout, child.stderr)
    return json.loads(child.stdout)


def until(get, predicate=bool, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = get()
        if predicate(result):
            return result
        time.sleep(0.075)
    pytest.fail(f"timed out waiting for result: {result!r}")


def admit_message(root, sid, seat):
    with store.write_transaction(root) as db:
        mail.send(db, root, sid, sender=HUMAN, to=seat, text="fixture message")
        started, = admission.admit(db, root, sid)
        return store.get_turn(root, sid, started["turn_id"], conn=db)


def test_legacy_and_v2_cli(board):
    root, tree = board
    path = tree / "source.txt"
    path.write_text("before", encoding="utf-8")
    sid = cli("init", "--title", "CLI session", "--cwd", tree)["session"]["id"]
    session = ["-s", sid]
    until(lambda: cli("state", *session)["session"].get("baseline"),
          lambda value: value and value["state"] == "ready")
    assert cli("sessions")["sessions"][0]["id"] == sid
    assert cli("hub")["locked_by_env"]
    assert cli("recover", *session)["ok"]
    assert cli("seat", "lead", "--harness", "test", *session)["seat"]["id"] == "lead"
    assert cli("fork", "--seat", "lead", "--id", "helper", *session)["seat"]["forked_from"]["seat"] == "lead"
    textfile = tree / "payload.txt"
    textfile.write_bytes(b"\xef\xbb\xbffirst\r\nsecond")
    datafile = tree / "data.json"
    datafile.write_text('{"example": 3}', encoding="utf-8-sig")
    posted = cli("post", "--text-file", textfile, "--data", f"@{datafile}", "--kind", "ask", *session)["entry"]
    assert posted["text"] == "first\r\nsecond" and posted["data"]["example"] == 3
    assert cli("mark", "--re", posted["seq"], "--op", "resolve", *session)["entry"]["kind"] == "mark"
    assert "check preview" in cli("preview", "--seat", "lead", "--text", "check preview", "--show", *session)["prompt"]
    # a seat reaches the board through the board's own server: a turn starts only while one runs
    with server(background=False):
        completed = cli("run", "--seat", "lead", "--wait", "--text", "reply to me", *session)
    assert completed["turn"]["drained"] == [completed["seq"]]
    assert completed["turn"]["status"] == "done" and completed["reply"].strip() == "actor finished"
    assert not cli("carry-on", "--seat", "lead", *session)["seat"]["held"]
    uploaded = cli("upload", path, *session)
    assert uploaded["size"] == 6
    path.write_text("after", encoding="utf-8")
    assert cli("step", "--label", "edit", *session)["step"]["n"] > 0
    assert cli("restore", "0", "--paths", path, *session)["restored"] == [path.as_posix()]
    assert path.read_text(encoding="utf-8") == "before"
    wake = cli("wake", "--seat", "lead", "--in", "2h", "--text", "continue", *session)["wake"]
    assert cli("wake", *session)["wakes"][0]["id"] == wake["id"]
    assert cli("wake", "--cancel", wake["id"], *session)["cancelled"]["id"] == wake["id"]
    assert cli("topology", *session)["seats"]
    assert "quotas" in cli("quota")
    assert cli("heartbeat", "--once", *session)["id"] >= 1
    assert cli("order", "list", *session)["orders"] == []
    assert cli("subtask", "register", "--task-id", "cli-task", *session)["subtask"]["task_id"] == "cli-task"
    cli("subtask", "event", "--task-id", "cli-task", "--event", '{"event_id":"e","kind":"start"}', *session)
    assert cli("subtask", "replay", *session)["events"][0]["event_id"] == "e"
    assert cli("subtask", "list", *session)["subtasks"][0]["task_id"] == "cli-task"
    assert cli("archive", *session)["session"]["status"] == "archived"
    assert cli("unarchive", *session)["session"]["status"] == "active"
    assert cli("delete", "--confirm", sid, *session)["deleted"] == sid


def test_wait_cli_reports_a_failed_process(board):
    _, tree = board
    facade.create_session(cwd=tree, sid="verdict")
    args = ["-s", "verdict"]
    cli("seat", "worker", "--harness", "test", *args)
    with server(background=False):
        result = cli("run", "--seat", "worker", "--wait", "--text", "fixture process failure", *args, exit_code=1)
        # a CLI that failed counts as a died turn: the seat is given the message once more (spec 6.5), and that turn
        # fails the same way; the test waits for it so that nothing it started still runs when its folder goes
        turns = until(lambda: store.get_state(facade.hub(), "verdict")["turns"],
                      lambda rows: len(rows) == 2 and all(row["status"] not in INFLIGHT for row in rows))
    assert result["ok"] is False
    assert result["turn"]["exit_code"] == 17
    assert result["turn"]["status"] == "failed" and result["seq"] in result["turn"]["drained"]
    assert [turn["status"] for turn in turns] == ["failed", "failed"]


def test_seal_golden_seat_persists_lease(board):
    root, tree = board

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tree), *args], text=True).strip()

    git("init", "-q")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm",
        "baseline")
    facade.create_session(cwd=tree, sid="git")
    facade.add_seat("git", {"id": "worker", "harness": "test"})
    with pytest.raises(BoardError, match="no valid lease handle"):
        facade.seal_golden_seat("git", "worker")

    lease = {"handle": "native-thread", "harness": "test", "cursor": 12, "prefix_hash": "a" * 64}
    with store.write_transaction(root) as db:
        db.execute("UPDATE seats SET lease_json=?, model='sealed-model' WHERE session_id='git' AND id='worker'",
                   (store.dumps(lease),))
    snapshot = facade.seal_golden_seat("git", "worker")
    assert snapshot == {**lease, "cwd": str(tree), "git_head": git("rev-parse", "HEAD"),
                        "model": "sealed-model", "sealed_at": snapshot["sealed_at"]}
    assert snapshot["sealed_at"]
    stored = facade.get_seat("git", "worker")
    assert stored["golden_lease"] == snapshot and stored["lease"] == lease
    assert facade.carry_on("git", "worker")["golden_lease"] == snapshot

    turn = admit_message(root, "git", "worker")
    with pytest.raises(BoardError, match="seat is busy"):
        facade.seal_golden_seat("git", "worker")
    with store.write_transaction(root) as db:
        db.execute("UPDATE turns SET status='done' WHERE session_id='git' AND id=?", (turn["id"],))
        db.execute("UPDATE seats SET running_turn=NULL WHERE session_id='git' AND id='worker'")
    facade.archive_session("git")
    with pytest.raises(BoardError, match="session archived"):
        facade.seal_golden_seat("git", "worker")


def test_facade_exposes_unknown_cache_and_observed_first_call(board):
    root, tree = board
    definitions = json.loads((root / "adapters.json").read_text(encoding="utf-8"))
    definitions["test"].update(cache_ttl_sec=None, ctx_window=4096)
    (root / "adapters.json").write_text(json.dumps(definitions), encoding="utf-8")
    facade.create_session(cwd=tree, sid="telemetry")
    store.add_seat(root, "telemetry", "worker", "test", lease={"handle": "cache-handle", "born": now_iso()})

    def seat_view():
        return next(row for row in facade.get_state("telemetry")["seats"] if row["id"] == "worker")

    view = seat_view()
    assert view["cache"] == "unknown" and view["touched_estimated"] is True
    assert view["idle_sec"] >= 0 and view["ctx_window"] == 4096
    assert "first_call_cache" not in view

    turn = admit_message(root, "telemetry", "worker")
    assert "first_call_cache" not in facade.get_turn("telemetry", turn["id"])
    store.record_api_call(root, "telemetry", turn["id"], "worker",
                          {"response_id": "call-2", "call_index": 2, "is_first_call": False, "cache_read_tokens": 1000})
    first = store.record_api_call(root, "telemetry", turn["id"], "worker", {
        "response_id": "call-1", "call_index": 1, "is_first_call": True, "idle_since_prev_sec": 12.5,
        "input_tokens": 120, "cache_read_tokens": 80, "cache_write_5m_tokens": 10, "ctx_window": 8192})
    state = facade.get_state("telemetry")
    summary = facade.get_turn("telemetry", turn["id"])["first_call_cache"]
    assert {field: summary[field] for field in ("turn_id", "response_id", "input_tokens", "cache_read_tokens",
                                               "cache_write_5m_tokens", "idle_since_prev_sec")} == {
               field: first[field] for field in ("turn_id", "response_id", "input_tokens", "cache_read_tokens",
                                                  "cache_write_5m_tokens", "idle_since_prev_sec")}
    assert state["turns"][0]["first_call_cache"] == seat_view()["first_call_cache"] == summary
    assert seat_view()["ctx_window"] == 8192

    with store.write_transaction(root) as db:
        db.execute("UPDATE seats SET lease_json=? WHERE session_id='telemetry' AND id='worker'",
                   (store.dumps({"handle": "cache-handle", "touched": now_iso(), "ctx_window": 16384}),))
    view = seat_view()
    assert view["cache"] == "unknown" and view["touched_estimated"] is False and view["ctx_window"] == 16384


def test_cli_session_and_hooks(board):
    _, tree = board
    facade.create_session(cwd=tree, sid="controls")
    args = ["-s", "controls"]
    cli("seat", "lead", "--harness", "test", *args)
    assert cli("session", "--lead-seat", "lead", *args)["lead_seat"] == "lead"
    hook = {"id": "probe", "argv": [sys.executable, "-B", "-c", "pass"], "enabled": False}
    assert cli("health-hooks", "--json", json.dumps([hook]), *args)["hooks"][0]["id"] == "probe"
    assert cli("health-hooks", *args)["hooks"][0]["enabled"] is False
    assert cli("subtask", "conflicts", *args)["conflicts"] == []


def test_cli_quota_refresh_returns_three_vendor_states(board):
    root, tree = board
    with store.write_transaction(root) as db:
        store._insert(db, "quotas", {"pool_key": "fixture", "vendor": "Anthropic", "harness": "claude",
                                    "source": "fixture", "used_ratio": 0, "updated_at": "2026-01-01T00:00:00+00:00"})
    script = tree / "quota.py"
    script.write_text("import sys\nassert sys.argv[1:] == ['-p', '/quota']\nprint('Pro: 20% used')\n",
                      encoding="utf-8")
    path = root / "adapters.json"
    definitions = json.loads(path.read_text(encoding="utf-8"))
    definitions["agy"]["exe"] = [[sys.executable, str(script)]]
    path.write_text(json.dumps(definitions), encoding="utf-8")
    snapshot = cli("quota", "--refresh")["quotas"]
    assert {row["vendor"]: row["status_state"] for row in snapshot} == {
        "anthropic": "zero", "openai": "unknown", "google": "nonzero"}


def test_cli_empirical_seat_presets(board):
    _, tree = board
    facade.create_session(cwd=tree, sid="presets")
    cases = [
        ("worker", None, "gpt-6.2-sol", "high", "write"),
        ("ui-worker", None, "opus", "high", "write"),
        ("auditor", None, "gpt-6.2-astra", "high", "read"),
        ("auditor", "agy", "gemini-4-neon-high", None, "read"),
        ("measure", None, "gpt-6.1-terra", "medium", "read"),
    ]
    for index, (preset, harness, model, effort, access) in enumerate(cases):
        override = ["--harness", harness] if harness else []
        seat = cli("seat", f"seat-{index}", "--preset", preset, "-s", "presets", *override)["seat"]
        assert (seat["model"], seat["effort"], seat["access"]) == (model, effort, access)


@contextmanager
def server(*, background=True):
    listener = hub_server.make_server(0)
    worker = threading.Thread(target=listener.serve_forever, daemon=True)
    worker.start()
    maintenance = threading.Thread(target=hub_server._background, args=(listener,), daemon=True)
    port = listener.server_address[1]
    (facade.hub() / "server.json").write_text(json.dumps({"port": port}), encoding="utf-8")
    if background:
        maintenance.start()

    def req(method, path, body=None, headers=None):
        with_connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            if isinstance(body, dict):
                body = json.dumps(body).encode("utf-8")
            with_connection.request(method, path, body, headers or {})
            response = with_connection.getresponse()
            data = response.read()
            if data and "application/json" in response.getheader("Content-Type", ""):
                data = json.loads(data)
            return response.status, data, dict(response.getheaders())
        finally:
            with_connection.close()

    def api(method, path, body=None):
        status, response, _ = req(method, path, body)
        assert status == 200, (method, path, status, response)
        return response

    try:
        yield listener, port, req, api
    finally:
        listener.stopping = True
        listener.shutdown()
        listener.server_close()
        worker.join(timeout=5)
        if background:
            maintenance.join(timeout=8)


def read_event(stream):
    fields = {}
    while True:
        line = stream.readline()
        assert line, "SSE closed"
        if line.strip():
            key, _, data = line.decode("utf-8").partition(":")
            fields[key] = data.strip()
        elif "event" in fields:
            return fields["event"], int(fields["id"]), json.loads(fields["data"])
        else:
            fields.clear()


def test_http_hub_can_skip_drives_and_adapters_are_available(board):
    root, _ = board
    with server(background=False) as (_, _, _, api):
        info = api("GET", "/api/hub?drives=0")
        assert info["drives"] == []
        assert Path(info["hub"]) == root
        assert info["locked_by_env"] is True
        assert api("GET", "/api/adapters")["adapters"]["test"]["available"] is True


def test_http_sse_mcp_and_super_ame(board):
    root, tree = board
    file = tree / "spaces 中文.txt"
    file.write_bytes(b"0123456789")
    with server() as (listener, port, req, api):
        assert api("GET", "/api/health")["port"] == port
        assert api("GET", "/api/hub")["locked_by_env"]
        assert "defaults.json" in api("GET", "/api/kit")["files"]
        assert api("GET", "/api/adapters")["adapters"]["test"]["available"]
        assert "lenses" in api("GET", "/api/lenses")
        assert "quotas" in api("GET", "/api/quota?refresh=1")
        session = api("POST", "/api/sessions", {"id": "http", "title": "HTTP", "cwd": str(tree)})["session"]
        assert session["id"] == "http"
        prefix = "/api/sessions/http"
        api("POST", prefix + "/seats", {"id": "lead", "harness": "test"})
        api("PATCH", prefix + "/session", {"lead": "lead"})
        until(lambda: api("GET", prefix + "/state")["session"]["baseline"],
              lambda baseline: baseline and baseline["state"] == "ready")
        path = quote(file.as_posix(), safe="/:")
        for url in (f"/fs/http/live/{path}", f"{prefix}/fs/live/{path}"):
            status, data, headers = req("GET", url, headers={"Range": "bytes=2-5"})
            assert (status, data, headers["Content-Range"]) == (206, b"2345", "bytes 2-5/10")
            status, data, headers = req("HEAD", url, headers={"Range": "bytes=-3"})
            assert (status, data, headers["Content-Length"]) == (206, b"", "3")
            status, _, headers = req("GET", url, headers={"Range": "bytes=10-"})
            assert (status, headers["Content-Range"]) == (416, "bytes */10")
        assert req("GET", f"/fs/http/0/{path}")[1] == b"0123456789"
        assert api("GET", f"{prefix}/resolve?path={path}")["exists"]
        upload = api("POST", prefix + "/uploads?name=attached.txt", b"attachment")
        assert req("GET", upload["url"])[1] == b"attachment"

        stream = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            stream.request("GET", prefix + "/events", headers={"Last-Event-ID": "0"})
            response = stream.getresponse()
            assert response.status == 200 and "text/event-stream" in response.getheader("Content-Type")
            file.write_bytes(b"new")
            step = api("POST", prefix + "/steps", {"label": "changed"})["step"]
            turn = api("POST", prefix + "/seats/lead/run", {"text": "hold until stopped"})["turn"]
            tid = turn["id"]

            token = turn_token(root, "http", tid)
            rpc = {"jsonrpc": "2.0", "method": "tools/list", "id": 1}
            tools = api("POST", f"/api/mcp/{token}", rpc)["result"]["tools"]
            assert [tool["name"] for tool in tools] == ["read_entries", "dispatch"]
            assert req("POST", f"/api/mcp/{token}", {"jsonrpc": "2.0", "method": "notifications/initialized"})[:2] == (202, b"")
            marker = api("POST", prefix + "/entries", {"text": "SSE entry"})["entry"]
            assert api("POST", prefix + "/seats/lead/stop", {"turn": tid})["stopped"] == [tid]
            assert req("POST", f"/api/mcp/{token}", rpc)[0] == 401
            found, live = set(), []
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and found != {"entry", "step", "end"}:
                event, cursor, data = read_event(response)
                if event == "entry" and data["seq"] == marker["seq"]:
                    assert cursor == data["seq"]
                    found.add("entry")
                if event == "step" and data["n"] == step["n"]:
                    found.add("step")
                if event == "turn" and data["turn"] == tid:
                    live.append(data["i"])
                    if data["ev"] == "end":
                        found.add("end")
            assert found == {"entry", "step", "end"}
            assert live == sorted(set(live))
            events = api("GET", f"{prefix}/turns/{tid}/live")["events"]
            assert [event["ev"] for event in events].count("end") == 1
        finally:
            stream.close()

        inbox_path = root / "sessions" / "http" / "inbox"
        request = {"action": "entry", "request_id": "ame-x", "kind": "note", "text": "from SUPER AME"}
        (inbox_path / "ame-x.json").write_text(json.dumps(request), encoding="utf-8-sig")
        result = until(lambda: list((inbox_path / "done").glob("*.result.json")))[0]
        assert json.loads(result.read_text(encoding="utf-8"))["ok"]
        directory = inbox_path.parent
        notes = json.loads((directory / "state.json").read_text(encoding="utf-8"))["notes"]
        log = [json.loads(line) for line in (directory / "log.jsonl").read_text(encoding="utf-8").splitlines()]
        assert any(entry["text"] == request["text"] for entry in notes)
        assert sum(entry["text"] == request["text"] for entry in log) == 1


def test_v2_http_session_and_subtask_routes(board):
    _, tree = board
    with server(background=False) as (_, _, req, api):
        prefix = create_http_session(api, tree, "v2")
        turn = api("POST", prefix + "/run", {"seat": "lead", "text": "start"})["turn"]
        await_turn(api, prefix, turn["id"], "done")
        assert not api("GET", prefix + "/heartbeat")["heartbeat"]
        assert api("POST", prefix + "/heartbeat/once")["id"] == api("GET", prefix + "/heartbeat")["heartbeat"]["id"]
        task = api("POST", prefix + "/subtasks", {"task_id": "dot", "parent_turn_id": turn["id"]})["subtask"]
        assert task["task_id"] == "dot"
        api("POST", prefix + "/subtasks/events", {"task_id": "dot", "event_id": "started", "kind": "start"})
        assert api("GET", prefix + "/subtasks")["subtasks"][0]["task_id"] == "dot"
        assert api("GET", prefix + "/subtasks/events")["events"][0]["event_id"] == "started"
        imported = api("POST", prefix + "/subtasks/import", {"parent_turn_id": turn["id"],
                       "summaries": [{"task_id": "dot"}]})["imported"]
        assert imported
        assert api("GET", "/api/browser/status")["instances"] == []
        assert req("GET", "/api/browser/frame")[0] == 400
        assert not api("POST", "/api/browser/stop", {"instance_id": "absent"})["stopped"]
        for path in ("takeover/begin", "takeover/end"):
            assert req("POST", "/api/browser/" + path, {"binding_id": "absent"})[0] == 404
        assert req("POST", "/api/browser/input", {"binding_id": "absent", "kind": "text"})[0] == 404
        api("POST", prefix + "/stop_all", {"clear_queues": True})
        assert api("POST", prefix + "/archive")["session"]["status"] == "archived"
        assert api("POST", prefix + "/unarchive")["session"]["status"] == "active"


def test_http_session_subtask_and_browser_revision_events(board, monkeypatch):
    root, tree = board
    with server(background=False) as (_, port, req, api):
        facade.create_session(cwd=tree, sid="revision")
        prefix = "/api/sessions/revision"
        for seat in ("lead", "worker"):
            api("POST", prefix + "/seats", {"id": seat, "harness": "test"})
        url = "https://gemini.google.com/app"
        manager = browser.BrowserManager(root)
        instance = manager.register_external(9222, instance_id="fixture")["id"]
        monkeypatch.setattr(browser.BrowserManager, "_target", lambda self, actual, target: {"url": url})
        binding = api("POST", "/api/browser/bind", {"instance_id": instance, "target_id": "tab",
                      "session_id": "revision", "seat_id": "worker", "url": url})["binding"]
        with store.write_transaction(root) as db:
            db.execute("UPDATE browser_bindings SET takeover_active=1 WHERE id=?", (binding["id"],))
        abandoned = api("POST", "/api/browser/takeover/abandon", {"instance_id": instance, "reason": "fixture over"})
        assert abandoned["abandoned"] == 1
        assert abandoned["bindings"][0]["submission_state"] == "needs_reconciliation"
        assert req("POST", "/api/browser/bind", {
            "instance_id": instance, "target_id": "tab", "session_id": "revision", "seat_id": "worker",
            "url": url + "/wrong"})[0] == 409
        assert cli("browser", "abandon-takeover", "--instance-id", instance)["abandoned"] == 0
        assert not api("GET", prefix + "/health-hooks")["hooks"]
        hook = {"id": "smoke", "argv": [sys.executable, "-B", "-c", "pass"], "enabled": False}
        api("POST", prefix + "/health-hooks", {"hooks": [hook]})
        assert api("GET", prefix + "/health-hooks")["hooks"][0]["id"] == "smoke"

        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=8)) as stream:
            stream.request("GET", prefix + "/events")
            response = stream.getresponse()
            assert response.status == 200

            def matching(name, predicate):
                while True:
                    event, _, data = read_event(response)
                    if event == name and predicate(data):
                        return data

            api("PATCH", prefix + "/session", {"title": "Revised", "lead_seat": "lead"})
            update = matching("session", lambda data: data["session"]["title"] == "Revised")
            session = update["session"]
            assert session["lead_seat"] == "lead"
            api("POST", prefix + "/subtasks", {"task_id": "child"})
            api("POST", prefix + "/subtasks/events", {"task_id": "child", "event_id": "start", "kind": "start"})
            event = matching("subtask", lambda data: data.get("event_id") == "start")
            assert event["subtask"]["task_id"] == "child"
            api("POST", prefix + "/subtasks/events", {"task_id": "child", "event_id": "start", "kind": "failed"})
            assert api("GET", prefix + "/subtasks/conflicts")["conflicts"][0]["event_id"] == "start"
            api("POST", prefix + "/archive")
            archived = matching("session", lambda data: data["session"]["archived"])
            assert archived["rev"] > update["rev"]
            api("POST", prefix + "/unarchive")



def test_demo_seed_verifies_hub_before_writing_configuration(board):
    root, tree = board
    original = {name: (root / name).read_bytes() for name in ("adapters.json", "defaults.json")}
    other = root.parent / "other"
    with server(background=False) as (_, port, _, _):
        args = [sys.executable, "-B", str(ROOT / "demo" / "seed.py"), "--url", f"http://127.0.0.1:{port}",
                "--scene", "selftest"]
        result = subprocess.run([*args, "--force"], cwd=ROOT, env={**os.environ, "HARNESS_HUB_DIR": str(other)},
                                capture_output=True, text=True, encoding="utf-8", timeout=10)
        assert result.returncode == 1 and "hub mismatch" in result.stderr
        assert not other.exists()
        facade.create_session(cwd=tree, sid="real")
        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=10)
        assert result.returncode == 1 and "next to real sessions" in result.stderr
        assert {name: (root / name).read_bytes() for name in original} == original


def test_demo_workspace_is_reserved_before_populating(board, monkeypatch):
    from demo import seed

    root, tree = board
    sample = tree / "sample.txt"
    sample.write_text("baseline", encoding="utf-8")
    monkeypatch.setattr(seed, "S", tree)
    copy = shutil.copyfile

    def copy_after_reservation(source, destination, *args, **kwargs):
        if source == sample:
            assert Path(facade.load_session("demo-seed")["cwd"]) == destination.parent
        return copy(source, destination, *args, **kwargs)

    monkeypatch.setattr(seed.shutil, "copyfile", copy_after_reservation)
    sid, work = seed.make_session("demo-seed", "fixture", [("sample.txt", "out.txt")])
    assert work.parent == root.parent and (work / "out.txt").read_text(encoding="utf-8") == "baseline"
    assert facade.load_session(sid)["baseline"]["state"] == "ready"


def test_contract_dump_and_windows_launcher(board):
    child = subprocess.run([sys.executable, "-B", "tools/contract_dump.py"], cwd=ROOT,
                           capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert child.returncode == 0, child.stderr
    for item in ("## CLI", "## HTTP", "## ENV", "## KIT", "carry-on", "/api/quota", "HARNESS_BOARD_OUT"):
        assert item in child.stdout
    for heading, entries in (("ENTRY KINDS", ("pin", "wake", "meta_report")),
                             ("SESSION FILES", ("state.json", "log.jsonl"))):
        body = child.stdout.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
        assert all(f"- {entry}\n" in body for entry in entries), body
    if os.name == "nt":
        assert cli("sessions", launcher=[str(ROOT / "hb.exe")],
                   env={**os.environ, "HARNESS_BOARD_PY": sys.executable, "PYTHONDONTWRITEBYTECODE": "1"})["ok"]


def test_serve_handshake_and_heartbeat_background(board):
    root, tree = board
    (root / "defaults.json").write_text(json.dumps({"heartbeat": {"enabled": True, "interval_sec": 60}}),
                                       encoding="utf-8")
    store.create_session(root, "Existing", tree, session_id="existing")
    store.create_session(root, "Other", tree, session_id="other")
    log = root / "hook-count.txt"
    engine.set_health_hooks(root, [{"id": "once", "argv": [sys.executable, "-B", "-c",
                            "import sys; from pathlib import Path; p=Path(sys.argv[1]); "
                            "p.write_text((p.read_text() if p.exists() else '') + 'x')", str(log)]}], actor=HUMAN)
    child = subprocess.Popen([*BOARD, "serve", "--port", "0"], cwd=ROOT, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        result = {}

        def read_handshake():
            result["line"] = child.stdout.readline()

        reader = threading.Thread(target=read_handshake, daemon=True)
        reader.start()
        reader.join(timeout=8)
        assert result.get("line"), "serve did not publish a startup handshake"
        info = json.loads(result["line"])
        assert info["ok"] and info["port"] > 0

        def heartbeat(sid):
            connection = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=5)
            try:
                connection.request("GET", f"/api/sessions/{sid}/heartbeat")
                response = connection.getresponse()
                assert response.status == 200
                return json.loads(response.read())["heartbeat"]
            except ConnectionRefusedError:
                return None
            finally:
                connection.close()

        first, second = [until(lambda: heartbeat(sid)) for sid in ("existing", "other")]
        assert [first["session_id"], second["session_id"]] == ["existing", "other"]
        assert first["ts"] == second["ts"] and first["metrics"]["health_hooks"] == second["metrics"]["health_hooks"]
        assert first["metrics"]["health_hooks"][0]["ok"]
        assert log.read_text() == "x"
    finally:
        child.terminate()
        child.communicate(timeout=10)


def test_http_hub_switch_copies_sqlite_and_relocates_uploads(board, monkeypatch):
    old, tree = board
    dst = old.parent / "moved"
    location = old.parent / "location.json"
    location.write_text(json.dumps({"hub_dir": str(old)}), encoding="utf-8")
    monkeypatch.setenv("HARNESS_HUB_LOCATION", str(location))
    monkeypatch.delenv("HARNESS_HUB_POINTER")
    monkeypatch.setenv("APPDATA", str(old.parent / "appdata"))
    monkeypatch.delenv("HARNESS_HUB_DIR")
    with server(background=False) as (_, _, req, api):
        api("POST", "/api/sessions", {"id": "move", "cwd": str(tree)})
        prefix = "/api/sessions/move"
        until(lambda: api("GET", prefix + "/state")["session"]["baseline"]["state"],
              lambda value: value == "ready")
        uploaded = api("POST", prefix + "/uploads?name=move.txt", b"portable")
        api("POST", prefix + "/entries", {"text": "asset", "refs": [{"path": uploaded["path"]}]})
        result = api("POST", "/api/hub", {"hub_dir": str(dst), "migrate": True})
        assert result["migrated"] == ["move"] and Path(result["hub"]) == dst
        assert (old / store.DB_NAME).exists() and (dst / store.DB_NAME).exists()
        entry = api("GET", prefix + "/log")["entries"][0]
        path = Path(entry["refs"][0]["path"])
        assert path.is_relative_to(dst)
        assert req("GET", "/fs/move/live/" + quote(path.as_posix(), safe="/:"))[1] == b"portable"


def test_browser_http_dispatch(board, monkeypatch):
    with server(background=False) as (listener, _, _, api):
        manager = listener.browser_manager()
        monkeypatch.setattr(manager, "start", lambda: {"id": "owned"})
        monkeypatch.setattr(manager, "stop", lambda instance: instance == "owned")
        monkeypatch.setattr(manager, "capture_frame", lambda binding: {"data": binding})
        monkeypatch.setattr(manager, "begin_takeover", lambda binding: {"id": binding, "takeover_active": True})
        monkeypatch.setattr(manager, "end_takeover", lambda binding: {"id": binding, "takeover_active": False})

        def send_input(binding_id, kind, *, human, text):
            return {"binding_id": binding_id, "kind": kind, "human": human, "text": text}

        monkeypatch.setattr(manager, "send_input", send_input)
        prefix = "/api/browser"
        assert api("POST", prefix + "/start")["instance"]["id"] == "owned"
        assert api("GET", prefix + "/frame?binding_id=tab")["frame"]["data"] == "tab"
        assert api("POST", prefix + "/takeover/begin", {"binding_id": "tab"})["binding"]["takeover_active"]
        sent = api("POST", prefix + "/input", {"binding_id": "tab", "kind": "text", "params": {"text": "test"}})
        assert sent["result"] == {"binding_id": "tab", "kind": "text", "human": True, "text": "test"}
        assert not api("POST", prefix + "/takeover/end", {"binding_id": "tab"})["binding"]["takeover_active"]
        assert api("POST", prefix + "/stop", {"instance_id": "owned"})["stopped"]


def create_http_session(api, tree, sid, *, seats=("lead", "worker")):
    assert api("POST", "/api/sessions", {"id": sid, "cwd": str(tree)})["session"]["workspace_kind"] == "plain"
    prefix = f"/api/sessions/{sid}"
    for seat in seats:
        api("POST", prefix + "/seats", {"id": seat, "harness": "test"})
    api("PATCH", prefix + "/session", {"lead": seats[0]})
    return prefix


def await_turn(api, prefix, tid, status):
    if status == "running":
        predicate = lambda turn: turn["status"] == "running" and turn["harness_pid"]
    else:
        predicate = lambda turn: turn["status"] not in INFLIGHT
    turn = until(lambda: api("GET", f"{prefix}/turns/{tid}")["turn"], predicate)
    assert turn["status"] == status, turn
    return turn


def turn_token(root, sid, tid):
    def credential():
        with store._read_snapshot(root) as db:
            return db.execute("SELECT token FROM turn_tokens WHERE session_id=? AND turn_id=?", (sid, tid)).fetchone()
    return until(credential)[0]


def dispatch_order(api, token, name, *, body="", to="worker"):
    result = api("POST", f"/api/mcp/{token}", {"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                  "params": {"name": "dispatch", "arguments": {
                      "name": name, "goal": f"Finish {name}", "to": to, "body": body}}})["result"]
    assert not result["isError"], result
    return json.loads(result["content"][0]["text"])


@contextmanager
def order_session(root, tree, sid, *, background=False):
    with server(background=background) as (_, _, _, api):
        prefix = create_http_session(api, tree, sid, seats=("lead", "worker", "watcher"))
        lead = api("POST", prefix + "/seats/lead/run", {"text": "hold until stopped"})["turn"]
        await_turn(api, prefix, lead["id"], "running")
        token = turn_token(root, sid, lead["id"])
        try:
            yield api, prefix, token
        finally:
            api("POST", prefix + "/stop_all", {"clear_queues": True})


def test_the_persons_message_to_an_idle_seat_starts_a_turn_that_takes_it_first(board):
    root, tree = board
    with server(background=False) as (_, _, _, api):
        prefix = create_http_session(api, tree, "person")
        with store.write_transaction(root) as db:
            prior = mail.send(db, root, "person", sender=mail.BOARD, to="lead", text="Earlier board mail")
        refs = [{"path": "input.txt"}]
        sent = api("POST", prefix + "/say", {"to": ["lead"], "text": "Read my message first", "refs": refs})
        entry = sent["entry"]
        turn, = sent["turns"]
        assert entry["from"] == HUMAN and entry["refs"] == refs
        finished = await_turn(api, prefix, turn["id"], "done")
        assert finished["trigger_seq"] == entry["seq"]
        assert finished["drained"] == [entry["seq"], prior]
        reply, = api("GET", f"{prefix}/log?after={finished['reply_seq'] - 1}&limit=1")["entries"]
        assert reply["to"] == [HUMAN] and reply["text"].strip() == "actor finished"


def test_the_persons_stop_holds_the_seat_until_carry_on_or_their_next_message(board):
    _, tree = board
    with server(background=False) as (_, _, _, api):
        prefix = create_http_session(api, tree, "hold")
        seat = prefix + "/seats/lead"

        def hold_and_wait(text):
            first = api("POST", seat + "/run", {"text": "hold until stopped"})["turn"]
            await_turn(api, prefix, first["id"], "running")
            queued = api("POST", seat + "/run", {"text": text})
            assert queued["queued"] and queued["turn"] is None
            assert api("POST", seat + "/stop", {"turn": first["id"]})["stopped"] == [first["id"]]
            await_turn(api, prefix, first["id"], "stopped")
            state = api("GET", seat)["seat"]
            assert state["held"] and state["running_turn"] is None
            assert [item["seq"] for item in state["queue"]] == [queued["seq"]]
            return queued["seq"]

        seq = hold_and_wait("Carry-on message")
        released = api("POST", seat + "/carry-on")["seat"]
        assert not released["held"]
        first = until(lambda: api("GET", prefix + "/turns")["turns"][-1],
                      lambda turn: seq in (turn["drained"] or []))
        assert await_turn(api, prefix, first["id"], "done")["drained"] == [seq]

        seq = hold_and_wait("Earlier message")
        sent = api("POST", seat + "/run", {"text": "Release by speaking"})
        assert not sent["queued"] and not api("GET", seat)["seat"]["held"]
        assert await_turn(api, prefix, sent["turn"]["id"], "done")["drained"] == [seq, sent["seq"]]


def test_the_person_closes_and_drops_orders_through_the_routes(board):
    root, tree = board
    with order_session(root, tree, "orders") as (api, prefix, token):
        path = prefix + "/orders"
        cursor = api("GET", prefix + "/standing")["seq"]
        dispatch_order(api, token, "accepted", body="write order evidence")
        review = until(lambda: api("GET", path + "/accepted")["order"], lambda row: row["state"] == "review")
        assert review["changes"] == [["A", "order-evidence.txt"]]
        assert review["goal"] == "Finish accepted" and review["verdicts"] == {}
        assert api("POST", path + "/accepted/close")["order"]["state"] == "closing"
        assert until(lambda: api("GET", path + "/accepted")["order"], lambda row: row["state"] == "merged")
        dispatch_order(api, token, "withdrawn")
        until(lambda: api("GET", path + "/withdrawn")["order"], lambda row: row["state"] == "review")
        assert api("POST", path + "/withdrawn/drop", {"text": "No longer needed"})["order"]["state"] == "dropped"
        assert {row["name"]: row["state"] for row in api("GET", path)["orders"]} == {
            "accepted": "merged", "withdrawn": "dropped"}
        assert api("GET", prefix + "/standing")["work"] == []
        assert {row["state"] for row in api("GET", f"{prefix}/standing?after={cursor}")["work"]} == {"merged", "dropped"}


def test_standing_lists_open_orders_with_their_causes(board):
    root, tree = board
    with order_session(root, tree, "standing") as (api, prefix, token):
        dispatch_order(api, token, "in-flight", body="hold until stopped")
        path = prefix + "/orders/in-flight"
        row = until(lambda: api("GET", path)["order"], lambda order: order["state"] == "working")
        await_turn(api, prefix, row["turn_id"], "running")
        dispatch_order(api, token, "queued")
        work = {row["name"]: row for row in api("GET", prefix + "/standing")["work"]}
        assert work["in-flight"]["state"] == "working"
        assert work["queued"]["cause"] == "seat_busy"
        api("POST", prefix + "/seats/worker/stop")
        await_turn(api, prefix, row["turn_id"], "stopped")
        work = {row["name"]: row for row in api("GET", prefix + "/standing")["work"]}
        assert work["in-flight"]["state"] == "review"
        assert work["queued"]["state"] == "queued" and work["queued"]["cause"] == "held"
        assert work["queued"]["goal"] == "Finish queued" and work["queued"]["assignee"] == "worker"


def test_an_on_order_alarm_fires_when_the_order_reaches_review(board):
    root, tree = board
    path = root / "defaults.json"
    defaults = json.loads(path.read_text(encoding="utf-8"))
    defaults["wake"]["sweep_sec"] = 0.2
    path.write_text(json.dumps(defaults), encoding="utf-8")
    with order_session(root, tree, "alarm", background=True) as (api, prefix, token):
        dispatch_order(api, token, "watch", body="hold until stopped")
        order_path = prefix + "/orders/watch"
        order = until(lambda: api("GET", order_path)["order"], lambda row: row["state"] == "working")
        await_turn(api, prefix, order["turn_id"], "running")
        wakes = prefix + "/wakes"
        alarm = api("POST", wakes, {"seat": "watcher", "text": "Order is ready",
                                    "on_order": {"name": "watch", "state": "review"}})["wake"]
        assert [row["id"] for row in api("GET", wakes)["wakes"]] == [alarm["id"]]
        assert all(row["seat"] != "watcher" for row in api("GET", prefix + "/turns")["turns"])
        api("POST", prefix + "/seats/worker/stop")
        until(lambda: api("GET", order_path)["order"], lambda row: row["state"] == "review")
        turn = until(lambda: next((row for row in api("GET", prefix + "/turns")["turns"]
                                  if row["seat"] == "watcher"), None))
        finished = await_turn(api, prefix, turn["id"], "done")
        alarm_entry, = [entry for entry in api("GET", prefix + "/log")["entries"]
                        if entry["kind"] == "wake" and entry["from"] == mail.BOARD]
        assert alarm_entry["text"] == "Order is ready" and finished["drained"] == [alarm_entry["seq"]]
        assert api("GET", wakes)["wakes"] == []


def test_http_create_session_with_empty_cwd_uses_isolated_workspace(board):
    root, _ = board
    with server(background=False) as (_, _, _, api):
        created = api("POST", "/api/sessions", {"id": "blankcwd", "title": "Blank", "cwd": ""})["session"]
        expected = (config.session_dir(root, "blankcwd") / "workspace").resolve()
        assert Path(created["cwd"]).resolve() == expected
        assert expected.is_dir() and list(expected.iterdir()) == []
        assert Path(created["cwd"]).resolve() != facade.ROOT.resolve()
