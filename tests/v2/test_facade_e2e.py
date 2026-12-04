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
from ameharness import browser, config, engine, facade, store, workspace, worktrees
from ameharness.contracts import BoardError, HUMAN, STEP_INVENTORY, now_iso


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
        """import json, os, pathlib, subprocess, sys, time
prompt = sys.stdin.read()
out = pathlib.Path(os.environ["HARNESS_BOARD_OUT"])
token = os.environ.get("HARNESS_MCP_TOKEN")
if token:
    config = json.loads(pathlib.Path(sys.argv[3]).read_text(encoding="utf-8"))
    server = config["mcpServers"]["harness_board"]
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    child = subprocess.run([server["command"], *server["args"]], input=request + "\\n",
                           text=True, capture_output=True, check=True)
    names = [tool["name"] for tool in json.loads(child.stdout)["result"]["tools"]]
    assert names == ["read_entries"]
    assert token not in json.dumps(config)
    assert os.environ["HARNESS_BOARD_TOKEN"]
    assert os.environ["HARNESS_MCP_URL"].endswith("/api/mcp/" + token)
    (out / "rpc.txt").write_text(names[0], encoding="utf-8")
if "hold until stopped" in prompt:
    time.sleep(30)
for marker, status, code in (("k2-false-success", "done", 17), ("k2-blocked-receipt", "blocked", 0)):
    if marker in prompt:
        print(json.dumps({"status": status, "completed": [], "decisions": [], "artifacts": [], "metrics": [],
                          "commands": [], "blocker": "fixture blocker" if status == "blocked" else ""}))
        sys.exit(code)
print("actor finished")
""", encoding="utf-8")
    definition = {"exe": [[sys.executable, str(actor)]], "new": ["test", "{mcp_args}"], "parser": "text",
                  "access": {"read": {"lock": "shared"}, "write": {}}, "default_access": "read",
                  "mcp": {"format": "json", "args": [["--test-mcp-config", "{mcp_config}"]]}}
    fixtures = {name: {"exe": [], "model_discovery": None} for name in ("agy", "claude", "codex", "gemini-web")}
    (root / "adapters.json").write_text(json.dumps({**fixtures, "test": definition}), encoding="utf-8")
    (root / "defaults.json").write_text(json.dumps({"heartbeat": {"enabled": False},
                                                   "wake": {"sweep_sec": 3600}}), encoding="utf-8")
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
    assert cli("recover", *session)["recovered"] == []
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
    assert cli("run", "--seat", "lead", "--wait", "--allow-prose", *session)["delivery_status"] == "done"
    assert cli("release", "--seat", "lead", *session)["seat"]["lease"] is None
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
    project = cli("project", "create", "--id", "cli-project", "--goal", "Finish it", *session)["project"]
    assert cli("project", "show", project["id"], *session)["project"]["goal"] == "Finish it"
    assert cli("project", "pause", project["id"], *session)["project"]["paused"]
    assert not cli("project", "resume", project["id"], *session)["project"]["paused"]
    assert cli("project", "checkpoint", project["id"], "--checkpoint", '{"progress": 1}',
               *session)["project"]["checkpoint"]["progress"] == 1
    assert cli("approval", "list", *session)["approvals"] == []
    assert cli("subtask", "register", "--task-id", "cli-task", *session)["subtask"]["task_id"] == "cli-task"
    cli("subtask", "event", "--task-id", "cli-task", "--event", '{"event_id":"e","kind":"start"}', *session)
    assert cli("subtask", "replay", *session)["events"][0]["event_id"] == "e"
    assert cli("subtask", "list", *session)["subtasks"][0]["task_id"] == "cli-task"
    assert cli("archive", *session)["session"]["status"] == "archived"
    assert cli("unarchive", *session)["session"]["status"] == "active"
    assert cli("delete", "--confirm", sid, *session)["deleted"] == sid


@pytest.mark.parametrize(("marker", "claimed", "rc", "effective"), [
    ("k2-false-success", "done", 17, "failed"),
    ("k2-blocked-receipt", "blocked", 0, "blocked"),
])
def test_wait_cli_requires_successful_process_and_delivery(board, marker, claimed, rc, effective):
    root, tree = board
    facade.create_session(cwd=tree, sid="verdict")
    args = ["-s", "verdict"]
    cli("seat", "worker", "--harness", "test", "--receipt", "json", *args)
    project = cli("project", "create", "--id", "work", "--goal", "Verify delivery", *args)["project"]
    result = cli("run", "--seat", "worker", "--wait", "--project-id", project["id"], "--attempt-id", "try-1",
                 "--text", marker, *args, exit_code=1)
    assert result["ok"] is False
    assert result["claimed_receipt_status"] == claimed
    assert result["process_exit_code"] == rc
    assert result["effective_delivery_status"] == effective
    assert result["turn"]["project_id"] == project["id"] and result["turn"]["attempt_id"] == "try-1"
    wake = cli("wake", "--seat", "worker", "--in", "1h", "--project-id", project["id"], "--attempt-id",
               "try-2", "--text", "continue", *args)["wake"]
    assert (wake["project_id"], wake["attempt_id"]) == (project["id"], "try-2")


@pytest.fixture
def attached_worktree(board):
    root, tree = board

    def git(*args, cwd=tree):
        return subprocess.check_output(["git", "-c", "core.longpaths=true", *args], cwd=cwd,
                                       stderr=subprocess.STDOUT, encoding="utf-8").strip()

    git("init", "-q")
    (tree / "input.txt").write_text("original", encoding="utf-8")
    git("add", "input.txt")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "baseline")
    facade.create_session(cwd=tree, sid="git")
    assert cli("seat", "worker", "--harness", "test", "--no-worktree", "-s", "git")["seat"]["worktree"] is False
    seat = cli("seat", "worker", "--worktree", "-s", "git")["seat"]
    path = Path(worktrees.prepare(root, "git", seat, tree))
    return root, tree, path, git


def test_what_a_new_worktree_came_with_is_an_inventory_not_the_work_of_the_turn_that_holds_it(attached_worktree):
    root, tree, path, git = attached_worktree
    assert workspace.acquire_workspace_lock(root, "git", "t-worker", "worker", path)["acquired"]
    try:
        seen = workspace.probe(root, "git", cause="manual")          # any other turn's probe happens to look first
        (path / "made.txt").write_text("by the worker", encoding="utf-8")
        later = workspace.probe(root, "git", cause="manual")
    finally:
        workspace.release_workspace_lock(root, "git", "t-worker")
    in_worktree = lambda found: {(step["cause"], step["provenance"], step["observed_turn"]) for step in found["steps"]
                                 if any(workspace.under(f["path"], path) for f in step["files"])}
    assert in_worktree(seen) == {(STEP_INVENTORY, "unknown", None)}
    # what the seat does there afterwards is still seen as its turn's
    assert in_worktree(later) == {("turn", "observed_candidate", "t-worker")}


def test_a_turn_that_holds_the_main_repository_merges_a_seats_worktree_under_its_own_hold(attached_worktree):
    root, tree, path, git = attached_worktree
    (path / "made.txt").write_text("by the worker", encoding="utf-8")
    seat = facade.get_seat("git", "worker")
    assert workspace.acquire_workspace_lock(root, "git", "t-lead", "lead", tree)["acquired"]
    try:
        # someone else cannot bring the work in while the lead's turn holds the repository
        with pytest.raises(BoardError, match="main repo is busy"):
            worktrees.merge(root, "git", seat, tree)
        merged = worktrees.merge(root, "git", seat, tree, holder="t-lead")
        assert merged["merged"] and merged["files_changed"] == 1
        assert (tree / "made.txt").read_text(encoding="utf-8") == "by the worker"
        assert "made.txt" in git("status", "--porcelain")  # brought in as a change, not committed
        # the lead's turn still holds the repository afterwards
        assert not workspace.acquire_workspace_lock(root, "git", "t-other", "other", tree)["acquired"]
    finally:
        workspace.release_workspace_lock(root, "git", "t-lead")
        workspace.release_workspace_lock(root, "git", "t-other")


def test_seal_golden_seat_persists_worktree_lease(attached_worktree):
    root, tree, path, git = attached_worktree
    with pytest.raises(BoardError, match="no valid lease handle"):
        facade.seal_golden_seat("git", "worker")

    lease = {"handle": "native-thread", "harness": "test", "cursor": 12, "prefix_hash": "a" * 64}
    with store.write_transaction(root) as db:
        db.execute("UPDATE seats SET lease_json=?, model='sealed-model' WHERE session_id='git' AND id='worker'",
                   (store.dumps(lease),))
    snapshot = facade.seal_golden_seat("git", "worker")
    assert snapshot == {**lease, "cwd": str(path), "git_head": git("rev-parse", "HEAD", cwd=path),
                        "model": "sealed-model", "sealed_at": snapshot["sealed_at"]}
    assert snapshot["sealed_at"]
    stored = facade.get_seat("git", "worker")
    assert stored["golden_lease"] == snapshot and stored["lease"] == lease
    assert Path(stored["worktree_repo"]) == tree
    assert facade.release("git", "worker")["golden_lease"] == snapshot

    turn = store.admit_turn(root, "git", "worker")["turn"]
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

    turn = store.admit_turn(root, "telemetry", "worker")["turn"]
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


def test_seat_delete_retains_dirty_worktree_and_failed_cleanup(attached_worktree, monkeypatch):
    root, tree, path, git = attached_worktree
    (path / "input.txt").write_text("dirty", encoding="utf-8")
    denied = cli("seat", "worker", "--delete", "-s", "git", exit_code=2)
    assert denied["dirty"] and Path(denied["worktree"]) == path
    assert path.is_dir() and facade.get_seat("git", "worker")["id"] == "worker"
    perform = worktrees._git

    def fail_branch(cwd, *args, **kwargs):
        if args[:2] == ("branch", "-D"):
            raise BoardError("branch deletion failed", 409)
        return perform(cwd, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(worktrees, "_git", fail_branch)
        with pytest.raises(BoardError, match="branch deletion failed"):
            facade.delete_seat("git", "worker", force=True)
    assert not path.exists()
    assert facade.get_seat("git", "worker")["worktree_branch"] == "hb/git/worker"
    assert git("branch", "--list", "hb/git/worker")
    assert cli("seat", "worker", "--delete", "--force", "-s", "git")["deleted"] == "worker"
    assert git("branch", "--list", "hb/git/worker") == ""
    assert cli("seat", "-s", "git")["seats"] == []


def test_hub_migration_rejects_ahead_worktree_before_copy(attached_worktree, monkeypatch):
    old, _, path, git = attached_worktree
    dst = old.parent / "moved"
    pointer = Path(os.environ["HARNESS_HUB_POINTER"])
    pointer.write_text(json.dumps({"hub_dir": str(old)}), encoding="utf-8")
    monkeypatch.delenv("HARNESS_HUB_DIR")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm",
        "ahead", cwd=path)
    result = cli("hub", "--set", dst, "--migrate", exit_code=2)
    assert result["worktrees"] == [str(path)]
    assert str(path) in result["error"] and path.is_dir()
    assert not dst.exists()
    assert Path(cli("hub")["hub"]) == old


def test_hub_migration_leaves_clean_seat_usable(attached_worktree, monkeypatch):
    old, tree, original, _ = attached_worktree
    dst = old.parent / "d"
    Path(os.environ["HARNESS_HUB_POINTER"]).write_text(json.dumps({"hub_dir": str(old)}), encoding="utf-8")
    monkeypatch.delenv("HARNESS_HUB_DIR")
    assert cli("hub", "--set", dst, "--migrate")["migrated"] == ["git"]
    seat = facade.get_seat("git", "worker")
    migrated = Path(worktrees.prepare(dst, "git", seat, tree))
    assert original.is_dir() and migrated.is_relative_to(dst)
    assert (migrated / "input.txt").read_text(encoding="utf-8") == "original"
    assert cli("seat", "worker", "--delete", "-s", "git")["deleted"] == "worker"
    assert original.is_dir()


def test_cli_project_gate_close_session_and_hooks(board):
    root, tree = board
    (tree / "gate.txt").write_text("evidence", encoding="utf-8")
    facade.create_session(cwd=tree, sid="controls")
    args = ["-s", "controls"]
    cli("seat", "lead", "--harness", "test", *args)
    session = cli("session", "--lead-seat", "lead", "--confirm-dispatch", *args)
    assert (session["lead_seat"], session["confirm_dispatch"]) == ("lead", True)
    assert cli("session", "--no-confirm-dispatch", *args)["confirm_dispatch"] is False
    project = cli("project", "create", "--id", "check", "--goal", "Verify", "--acceptance",
                  '[{"id":"readiness","text":"gate passes"}]', *args)["project"]["id"]
    cid = engine.register_continuation(root, project, "lead", "external_event", {"event": "ready"}, "continue",
                                       session_id="controls")["id"]
    assert cli("project", "continuations", project, *args)["continuations"][0]["id"] == cid
    assert cli("project", "cancel-continuation", project, cid, *args)["continuation"]["status"] == "cancelled"
    assert cli("project", "event", project, "--event", "ready", "--event-id", "stable", *args)["dedup"] is False
    assert cli("project", "event", project, "--event", "ready", "--event-id", "stable", *args)["dedup"] is True
    denied = cli("project", "close", project, *args, exit_code=1)
    assert denied["closed"] is False and "missing_gate" in denied["blocking_reasons"]
    result = cli("project", "gate-run", project, "--criterion-id", "readiness", "--command",
                 "echo phase-k2-gate", "--inputs", "gate.txt", *args)["evidence"]
    assert result["passed"] and result["verified_execution"]
    assert cli("project", "close", project, *args)["project"]["status"] == "completed"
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
        assert (seat["model"], seat["effort"], seat["access"], seat["receipt_override"]) == (model, effort, access, "json")


@contextmanager
def server(*, background=True):
    listener = hub_server.make_server(0)
    worker = threading.Thread(target=listener.serve_forever, daemon=True)
    worker.start()
    maintenance = threading.Thread(target=hub_server._background, args=(listener,), daemon=True)
    if background:
        maintenance.start()
    port = listener.server_address[1]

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
        # Embedded hosts normally publish this record during serve().
        (root / "server.json").write_text(json.dumps({"port": port}), encoding="utf-8")
        assert api("GET", "/api/health")["port"] == port
        assert api("GET", "/api/hub")["locked_by_env"]
        assert "defaults.json" in api("GET", "/api/kit")["files"]
        assert api("GET", "/api/adapters")["adapters"]["test"]["available"]
        assert "lenses" in api("GET", "/api/lenses")
        assert "quotas" in api("GET", "/api/quota?refresh=1")
        session = api("POST", "/api/sessions", {"id": "http", "title": "HTTP", "cwd": str(tree)})["session"]
        assert session["id"] == "http"
        prefix = "/api/sessions/http"
        api("POST", prefix + "/seats", {"id": "lead", "harness": "test", "mcp_tools": ["read_entries"]})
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

            def credential():
                with store._read_snapshot(root) as db:
                    return db.execute("SELECT token FROM turn_tokens WHERE session_id=? AND turn_id=?", ("http", tid)).fetchone()

            token = until(credential)[0]
            rpc = {"jsonrpc": "2.0", "method": "tools/list", "id": 1}
            tools = api("POST", f"/api/mcp/{token}", rpc)["result"]["tools"]
            assert [tool["name"] for tool in tools] == ["read_entries"]
            assert req("POST", f"/api/mcp/{token}", {"jsonrpc": "2.0", "method": "notifications/initialized"})[:2] == (204, b"")
            cli_reply = cli("_mcp", "--token", token, stdin=json.dumps(rpc) + "\n")
            assert cli_reply["result"]["tools"] == tools
            until(lambda: (root / "sessions" / "http" / "turns" / tid / "out" / "rpc.txt").exists())
            marker = api("POST", prefix + "/say", {"text": "SSE entry", "run": False})["entry"]
            assert api("POST", prefix + "/seats/lead/stop", {"turn": tid})["stopped"] == [tid]
            stop_error = api("POST", f"/api/mcp/{token}", rpc)["error"]
            assert stop_error["message"]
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


def test_v2_http_routes_and_continuation_after_settle(board):
    root, tree = board
    with server(background=False) as (_, _, req, api):
        api("POST", "/api/sessions", {"id": "v2", "cwd": str(tree)})
        prefix = "/api/sessions/v2"
        api("POST", prefix + "/seats", {"id": "lead", "harness": "test"})
        api("POST", prefix + "/seats", {"id": "worker", "harness": "test"})
        api("PATCH", prefix + "/session", {"lead": "lead", "auto": {"confirm_dispatch": True}})
        project = api("POST", prefix + "/projects", {"id": "launch", "goal": "Ship",
                       "acceptance": [{"id": "proof", "text": "proof"}]})["project"]
        p = prefix + "/projects/" + project["id"]
        assert api("GET", prefix + "/projects")["projects"][0]["id"] == "launch"
        assert api("GET", p)["project"]["goal"] == "Ship"
        assert api("POST", p + "/pause")["project"]["paused"]
        assert not api("POST", p + "/resume")["project"]["paused"]
        assert api("POST", p + "/checkpoint", {"checkpoint": {"progress": "started"}})["project"]["checkpoint_version"] == 1
        evidence = api("POST", p + "/gate", {"criterion_id": "proof", "command": "test",
                       "exit_code": 0, "cwd": str(tree)})["evidence"]
        assert evidence["passed"]
        turn = store.admit_turn(root, "v2", "lead", text="start", project_id="launch")["turn"]
        continued = api("POST", p + "/continuations", {"seat_id": "worker", "kind": "after_turn",
                        "condition": {"turn_id": turn["id"]}, "prompt_text": "follow up"})["continuation"]
        child = subprocess.run([*BOARD, "_exec", "v2", turn["id"]], cwd=ROOT, capture_output=True, timeout=20)
        assert child.returncode == 0, child.stderr
        assert api("GET", p + "/continuations")["continuations"][0]["status"] == "fired"
        assert continued["id"]
        turns = api("GET", prefix + "/turns")["turns"]
        followup = turns[-1]["id"]
        assert followup != turn["id"]
        finished = until(lambda: api("GET", f"{prefix}/turns/{followup}")["turn"],
                         lambda turn: turn["status"] in ("done", "failed"))
        assert finished["status"] == "done", finished["error_text"]
        assert not api("GET", prefix + "/heartbeat")["heartbeat"]
        assert api("POST", prefix + "/heartbeat/once")["id"] == api("GET", prefix + "/heartbeat")["heartbeat"]["id"]
        approval = store.admit_turn(root, "v2", "worker", from_seat="lead", text="confirm")["approval"]
        assert api("GET", prefix + "/approvals?status=pending")["approvals"][0]["id"] == approval["id"]
        result = api("POST", f"{prefix}/approvals/{approval['id']}/decide", {"decision": "reject"})
        assert result["approval"]["status"] == "rejected"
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


def test_phase_k2_http_routes_and_revision_events(board, monkeypatch):
    root, tree = board
    with server(background=False) as (_, port, req, api):
        facade.create_session(cwd=tree, sid="revision")
        prefix = "/api/sessions/revision"
        for seat in ("lead", "worker"):
            api("POST", prefix + "/seats", {"id": seat, "harness": "test"})
        project = "verified"
        p = prefix + "/projects/" + project
        api("POST", prefix + "/projects", {"id": project, "goal": "Ship",
                                          "acceptance": [{"id": "gate", "text": "exit zero"}]})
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

            api("PATCH", prefix + "/session", {"title": "Revised", "lead_seat": "lead", "relay": False,
                                               "auto": {"confirm_dispatch": True}})
            update = matching("session", lambda data: data["session"]["title"] == "Revised")
            session = update["session"]
            assert session["lead_seat"] == "lead" and not session["relay"] and session["auto"]["confirm_dispatch"]
            approval = store.admit_turn(root, "revision", "worker", from_seat="lead", text="confirm")["approval"]
            assert matching("approval", lambda data: data["id"] == approval["id"])["status"] == "pending"
            api("POST", f"{prefix}/approvals/{approval['id']}/decide", {"decision": "reject"})
            assert matching("approval", lambda data: data["status"] == "rejected")["id"] == approval["id"]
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

        continuation = api("POST", p + "/continuations", {"seat_id": "worker", "kind": "external_event",
                           "condition": {"event": "ready"}, "prompt_text": "continue"})["continuation"]
        assert api("GET", p + "/continuations")["continuations"][0]["id"] == continuation["id"]
        response = api("POST", f"{prefix}/continuations/{continuation['id']}/cancel")
        assert response["continuation"]["status"] == "cancelled"
        body = {"event": "ready", "event_id": "ready-1", "project_id": project}
        assert api("POST", prefix + "/events/external", body)["dedup"] is False
        assert api("POST", prefix + "/events/external", body)["dedup"] is True
        assert api("POST", p + "/gate/run", {"criterion_id": "gate", "cwd": str(tree),
                   "command": [sys.executable, "-B", "-c", "print('verified')"]})["evidence"]["verified_execution"]
        assert api("POST", p + "/close")["closed"]
        quotas = api("GET", "/api/quota?refresh=1")["quotas"]
        assert {row["vendor"] for row in quotas} == {"anthropic", "openai", "google"}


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
    for item in ("## CLI", "## HTTP", "## ENV", "## KIT", "_mcp", "/api/quota", "HARNESS_MCP_TOKEN"):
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


def test_start_turn_propagates_hop_and_clears_held_edge(board, monkeypatch):
    root, tree = board
    facade.create_session(cwd=tree, sid="hop-test")
    for seat_id in ("lead", "worker", "reviewer"):
        facade.add_seat("hop-test", {"id": seat_id, "harness": "test"})
    lead_turn = store.admit_turn(root, "hop-test", "lead", text="go")["turn"]
    monkeypatch.setenv("HARNESS_BOARD_SESSION", "hop-test")
    monkeypatch.setenv("HARNESS_BOARD_SEAT", "lead")
    monkeypatch.setenv("HARNESS_BOARD_TURN", lead_turn["id"])
    child = facade.start_turn("hop-test", "worker", text="sub-task", detach=True)
    assert child["parent_turn"] == lead_turn["id"] and child["hop"] == 1
    monkeypatch.setenv("HARNESS_BOARD_SEAT", "worker")
    monkeypatch.setenv("HARNESS_BOARD_TURN", child["id"])
    grandchild = facade.start_turn("hop-test", "reviewer", text="nested", detach=True)
    assert grandchild["parent_turn"] == child["id"] and grandchild["hop"] == 2
    reply = store.append_entry(root, "hop-test", kind="msg", from_seat="worker", to=["reviewer"], text="done")
    with store.write_transaction(root) as db:
        db.execute("UPDATE turns SET reply_seq=?,reply_to_json=?,signals_json=? WHERE session_id=? AND id=?",
                   (reply["seq"], json.dumps(["reviewer"]), json.dumps(["relay_paused:max_hops"]), "hop-test", child["id"]))
    held_edges = [e for e in store.topology(root, "hop-test")["edges"]
                  if e["kind"] == "reply" and e["from"] == "worker" and e["to"] == "reviewer"]
    assert held_edges and held_edges[0]["held"] is True
    facade.stop("hop-test", seat="reviewer", tid=grandchild["id"])
    with store.write_transaction(root) as db:
        db.execute("UPDATE seats SET running_turn=NULL WHERE session_id=? AND id='reviewer'", ("hop-test",))
    store.admit_turn(root, "hop-test", "reviewer", re_seq=reply["seq"], from_seat="worker")
    cleared_edges = [e for e in store.topology(root, "hop-test")["edges"]
                     if e["kind"] == "reply" and e["from"] == "worker" and e["to"] == "reviewer"]
    assert cleared_edges and cleared_edges[0]["held"] is False
    facade.stop_all("hop-test", clear_queues=True)


def test_http_create_session_with_empty_cwd_uses_isolated_workspace(board):
    root, _ = board
    with server(background=False) as (_, _, _, api):
        created = api("POST", "/api/sessions", {"id": "blankcwd", "title": "Blank", "cwd": ""})["session"]
        expected = (config.session_dir(root, "blankcwd") / "workspace").resolve()
        assert Path(created["cwd"]).resolve() == expected
        assert expected.is_dir() and list(expected.iterdir()) == []
        assert Path(created["cwd"]).resolve() != facade.ROOT.resolve()
