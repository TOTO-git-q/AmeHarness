"""End-to-end tests of admission, detached work and settlement."""

from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import threading
import time

import pytest

import hub_server
from ameharness import config, mail, orders, runner, store, work, workspace
from ameharness.contracts import HUMAN


@contextmanager
def server(*, background=False):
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


def until(get, predicate=bool, timeout=18):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = get()
        if predicate(value):
            return value
        time.sleep(0.025)
    raise AssertionError(f"condition did not become true, last value: {value!r}")


def git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, encoding="utf-8",
                            creationflags=runner._NO_WINDOW)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def directive(**data):
    return "@@fake " + json.dumps(data, ensure_ascii=False)


def call(tool, **arguments):
    return {"tool": tool, "arguments": arguments}


def hand_back(**fields):
    return call("hand_back", status="done", summary="Work complete", **fields)


def edit(path, content, **fields):
    return {"write": {"path": path, "content": content}, "mcp": [hand_back()], **fields}


def command(script, *args):
    argv = [sys.executable, str(script), *map(str, args)]
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


class Board:
    def __init__(self, root, main, sid):
        self.root, self.main, self.sid = root, main, sid

    def rows(self, sql, *args):
        with store._read_snapshot(self.root) as db:
            return store._select_all(db, sql, *args)

    def order(self, name):
        rows = self.rows("SELECT * FROM orders WHERE session_id=? AND name=?", self.sid, name)
        return rows[0] if rows else None

    def state(self, name, state):
        return until(lambda: self.order(name), lambda row: row is not None and row["state"] == state)

    def turn(self, tid):
        return store.get_turn(self.root, self.sid, tid)

    def turns(self, name):
        return self.rows("SELECT * FROM turns WHERE session_id=? AND order_name=? ORDER BY turn_num", self.sid, name)

    def send(self, to, text, *, order=None, fresh=False):
        with store.write_transaction(self.root) as db:
            seq = mail.send(db, self.root, self.sid, sender=HUMAN, to=to, text=text, order=order, fresh=fresh)
        work.admit_and_launch(self.root, self.sid)
        return seq

    def lead_call(self, *calls):
        seq = self.send("lead", directive(mcp=calls), fresh=True)
        turn = until(lambda: self.rows("SELECT * FROM turns WHERE trigger_seq=? AND status='done'", seq))[0]
        path = self.root / "fake_store" / "calls" / turn["id"] / "mcp.jsonl"
        replies = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert len(replies) == len(calls)
        assert all("result" in row and not row["result"]["isError"] for row in replies), replies
        return turn

    def dispatch(self, name, *, body, checks=(), **recipient):
        self.lead_call(call("dispatch", name=name, goal=name, body=body, checks=list(checks), **recipient))

    def release(self, name):
        flag = self.root / "fake_store" / "release" / name
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()

    def check_script(self, source):
        path = self.root / "check.py"
        path.write_text(source, encoding="utf-8")
        return command(path)

    def job_out(self, job, filename):
        return Path(job["out_dir"]) / filename

    def jobs(self, name):
        return self.rows("SELECT * FROM jobs WHERE order_name=? ORDER BY id", name)


@pytest.fixture
def board(tmp_path, monkeypatch, request):
    root, main = tmp_path / "hub", tmp_path / "main"
    root.mkdir()
    main.mkdir()
    (main / "seed.txt").write_bytes(b"seed\n")
    if not getattr(request, "param", False):
        git(main, "init", "-b", "main")
        git(main, "config", "user.name", "Board Test")
        git(main, "config", "user.email", "board@example.com")
        git(main, "add", ".")
        git(main, "commit", "-m", "Base")
    monkeypatch.setenv("HARNESS_HUB_DIR", str(root))
    ad = {
        "exe": [[sys.executable, "-B", str(config.ROOT / "tests" / "fake_harness.py")]],
        "new": ["--dialect", "codex", "{access_args}"],
        "resume": ["--dialect", "codex", "resume", "{handle}", "{access_args}"],
        "parser": "codex-jsonl", "handle": "stream",
        "mcp": {"env": {"HB_MCP_URL": "{url}"}},
        "access": {"read": {"args": ["--access", "read"], "lock": "shared"}, "write": {"args": ["--access", "write"]}},
    }
    (root / "adapters.json").write_text(json.dumps({"fake": ad}), encoding="utf-8")
    sid = store.create_session(root, "Turn tests", main, session_id="session", lead_harness="fake")["id"]
    store.add_seat(root, sid, "worker", "fake", access="write")
    test_board = Board(root, main, sid)
    with server() as (_, port, _, _):
        (root / "server.json").write_text(json.dumps({"port": port}), encoding="utf-8")
        try:
            yield test_board
        finally:
            runner.stop_all(root, sid, clear_queues=True)


def test_a_person_asks_an_idle_worker_and_it_answers_in_a_read_only_conversation_turn(board):
    seq = board.send("worker", directive(reply="Answer"))
    turn = until(lambda: board.rows("SELECT * FROM turns WHERE trigger_seq=? AND status='done'", seq))[0]
    assert turn["order_name"] is None
    assert turn["drained"] == [seq]
    assert turn["candidate_before"] is turn["candidate_after"] is None
    rec = json.loads((board.root / "fake_store" / "calls" / turn["id"] / "fake_call.json").read_text())
    assert Path(rec["cwd"]) == board.main and rec["argv"][-2:] == ["--access", "read"]
    reply = next(row for row in store.get_log(board.root, board.sid) if row["seq"] == turn["reply_seq"])
    assert (reply["from"], reply["to"], reply["text"]) == ("worker", [HUMAN], "Answer")


def test_an_order_runs_in_its_own_checkout_and_its_candidate_is_checked_before_review(board):
    check = board.check_script(
        "import os, subprocess\nfrom pathlib import Path\n"
        "out = Path(os.environ['HB_JOB_OUT'])\n"
        "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True, "
        "creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))\n"
        "(out / 'state').write_text(str(Path.cwd()) + '\\n' + head)\n"
        "assert Path('made.txt').read_text() == 'candidate'\n"
        "Path('check-scratch').touch()\n")
    board.dispatch("make", to="worker", body=directive(**edit("made.txt", "candidate")), checks=[check])
    order = board.state("make", "review")
    checkout = Path(order["checkout"])
    assert checkout != board.main and not (board.main / "made.txt").exists()
    assert git(checkout, "show", f'{order["candidate"]}:made.txt') == "candidate"
    [turn] = board.turns("make")
    assert turn["candidate_after"] == order["candidate"]
    [job] = board.jobs("make")
    assert job["result"] == "passed" and job["pid"] != turn["runner_pid"]
    assert board.job_out(job, "state").read_text().splitlines() == [str(checkout), order["candidate"]]
    assert not (checkout / "check-scratch").exists()
    [event] = [row for row in store.get_log(board.root, board.sid) if row["data"].get("state") == "review"]
    assert event["to"] == ["lead"] and event["data"]["verdicts"] == {check: "passed"}
    until(lambda: board.rows("SELECT t.id FROM turns t, json_each(t.drained_json) m "
                             "WHERE t.session_id=? AND t.seat_id='lead' AND m.value=?", board.sid, event["seq"]))


def test_closing_fast_forwards_main_to_exactly_the_checked_tree_and_removes_the_checkout(board):
    check = board.check_script("from pathlib import Path\nassert Path('made.txt').read_text() == 'checked'\n")
    base = git(board.main, "rev-parse", "HEAD")
    board.dispatch("make", to="worker", body=directive(**edit("made.txt", "checked")), checks=[check])
    reviewed = board.state("make", "review")
    board.lead_call(call("close", name="make"))
    merged = board.state("make", "merged")
    until(lambda: not Path(reviewed["checkout"]).exists())
    assert git(board.main, "rev-parse", "HEAD") == merged["publish_commit"]
    assert git(board.main, "rev-parse", "HEAD^") == base
    assert git(board.main, "rev-parse", "HEAD^{tree}") == reviewed["candidate_tree"]
    assert [job["result"] for job in board.jobs("make")] == ["passed"]


def test_a_failing_check_returns_the_order_and_the_next_turn_fixes_it(board):
    check = board.check_script("from pathlib import Path\nassert Path('made.txt').read_text() == 'good'\n")
    board.dispatch("fix", to="worker", body=directive(**edit("made.txt", "bad", hold="first")), checks=[check])
    # Queue the repair while the first CLI is still running. This CLI has no live input.
    board.send("worker", directive(**edit("made.txt", "good")), order="fix")
    board.release("first")
    order = board.state("fix", "review")
    first, second = board.turns("fix")
    assert first["candidate_after"] == second["candidate_before"]
    assert git(order["checkout"], "show", f'{order["candidate"]}:made.txt') == "good"
    assert order["returns_left"] == config.dflt("orders", "max_returns", hub_dir=board.root) - 1
    assert [(job["result"], job["key"]) for job in board.jobs("fix")] == [
        ("failed", git(order["checkout"], "rev-parse", f'{first["candidate_after"]}^{{tree}}')),
        ("passed", order["candidate_tree"])]


def test_two_orders_of_one_kind_run_at_once_and_both_reach_main_one_after_the_other(board):
    check = board.check_script("from pathlib import Path\nassert Path('seed.txt').exists()\n")
    board.lead_call(
        call("dispatch", name="one", goal="one", like="worker",
             body=directive(**edit("one.txt", "one", hold="one")), checks=[check]),
        call("dispatch", name="two", goal="two", like="worker",
             body=directive(**edit("two.txt", "two", hold="two")), checks=[check]),
    )
    one, two = [until(lambda name=name: board.turns(name))[0] for name in ("one", "two")]
    for turn in (one, two):
        until(lambda: board.turn(turn["id"]), lambda row: row["status"] == "running")
    assert (one["seat_id"], two["seat_id"]) == ("worker", "worker-2")
    assert board.order("one")["checkout"] != board.order("two")["checkout"]
    board.release("one")
    board.release("two")
    board.state("one", "review")
    reviewed = board.state("two", "review")
    board.lead_call(call("close", name="one"))
    first = board.state("one", "merged")
    board.lead_call(call("close", name="two"))
    second = board.state("two", "merged")
    assert git(board.main, "rev-parse", "HEAD^") == first["publish_commit"]
    assert git(board.main, "rev-parse", "HEAD") == second["publish_commit"]
    assert (board.main / "one.txt").read_text() == "one" and (board.main / "two.txt").read_text() == "two"
    published_tree = git(board.main, "rev-parse", "HEAD^{tree}")
    assert published_tree != reviewed["candidate_tree"]
    assert [(job["key"], job["result"]) for job in board.jobs("two")] == [
        (reviewed["candidate_tree"], "passed"), (published_tree, "passed")]


def test_a_same_file_conflict_at_close_returns_the_order_with_the_conflict_words(board):
    board.dispatch("conflict", to="worker", body=directive(**edit("seed.txt", "worker\n")))
    reviewed = board.state("conflict", "review")
    (board.main / "seed.txt").write_bytes(b"person\n")
    git(board.main, "commit", "-am", "Person edited the same file")
    main = git(board.main, "rev-parse", "HEAD")
    repair = board.send("worker", directive(hold="returned"), order="conflict")
    board.lead_call(call("close", name="conflict"))
    turns = until(lambda: board.turns("conflict"), lambda rows: len(rows) == 2)
    second = turns[1]
    turn = until(lambda: board.turn(second["id"]), lambda row: row["status"] == "running")
    words = config.dflt("orders", "words", hub_dir=board.root)["conflict"].format(main="main", files="seed.txt")
    entries = {row["seq"]: row for row in store.get_log(board.root, board.sid)}
    assert repair in turn["drained"] and words in [entries[seq]["text"] for seq in turn["drained"]]
    assert turn["candidate_before"] == reviewed["candidate"]
    assert git(board.main, "rev-parse", "HEAD") == main
    board.release("returned")
    board.state("conflict", "review")


def test_a_runner_killed_mid_turn_is_reaped_and_its_order_retried_once_in_a_new_turn(board):
    board.dispatch("retry", to="worker", body=directive(**edit("first.txt", "kept", hold="retry")))
    original = board.turns("retry")[0]
    running = until(lambda: board.turn(original["id"]), lambda row: row["status"] == "running")
    until(lambda: (Path(running["cwd"]) / "first.txt").is_file())
    assert workspace.pid_alive(running["runner_pid"], running["runner_ctime"])
    os.kill(running["runner_pid"], signal.SIGTERM)
    until(lambda: not workspace.pid_alive(running["runner_pid"], running["runner_ctime"]))
    assert workspace.pid_alive(running["harness_pid"], running["harness_ctime"])
    work.sweep(board.root, board.sid)
    assert not workspace.pid_alive(running["harness_pid"], running["harness_ctime"])
    board.release("retry")
    order = board.state("retry", "review")
    first, second = board.turns("retry")
    assert (first["status"], second["status"]) == ("failed", "done")
    assert first["drained"] == second["drained"] and second["id"] != first["id"]
    assert order["returns_left"] == config.dflt("orders", "max_returns", hub_dir=board.root)


def test_a_job_process_killed_mid_check_is_requeued_by_the_sweep_and_counted_once(board):
    started, released = board.root / "check-started", board.root / "check-release"
    check = board.check_script(
        "import os, time\nfrom pathlib import Path\n"
        f"started = Path({str(started)!r})\n"
        "temporary = started.with_suffix('.tmp')\n"
        "temporary.write_text(str(os.getpid()))\n"
        "temporary.replace(started)\n"
        f"while not Path({str(released)!r}).exists(): time.sleep(0.025)\n"
        "assert Path('seed.txt').exists()\n")
    board.dispatch("retry-job", to="worker", body=directive(**edit("made.txt", "new")), checks=[check])
    until(started.is_file)
    [original] = board.jobs("retry-job")
    child = int(started.read_text())
    child_ctime = workspace.process_create_time(child)
    assert original["status"] == "running"
    assert workspace.pid_alive(original["pid"], original["pid_ctime"])
    os.kill(original["pid"], signal.SIGTERM)
    if os.name != "nt":
        # The POSIX gate command starts a separate process group.
        assert runner._kill_tree(child, child_ctime)
    until(lambda: not workspace.pid_alive(original["pid"], original["pid_ctime"]))
    work.sweep(board.root, board.sid)
    until(lambda: not workspace.pid_alive(child, child_ctime))
    released.touch()
    order = board.state("retry-job", "review")
    [job] = board.jobs("retry-job")
    assert job["id"] == original["id"] and job["pid"] != original["pid"] and job["result"] == "passed"
    [verdict] = board.rows("SELECT * FROM verdicts WHERE tree=?", order["candidate_tree"])
    assert verdict["job_id"] == job["id"] and verdict["passed"]


def test_a_close_interrupted_after_its_publish_commit_was_recorded_finishes_exactly_once(board):
    board.dispatch("publish", to="worker", body=directive(**edit("made.txt", "new")))
    reviewed = board.state("publish", "review")
    base = git(board.main, "rev-parse", "HEAD")
    marker = board.root / "published"
    script = (
        "import time\nfrom pathlib import Path\nfrom ameharness import work\n"
        "forward = work.checkouts.fast_forward\n"
        "def interrupt(*args):\n"
        "    result = forward(*args)\n"
        "    assert result['result'] == 'published'\n"
        f"    Path({str(marker)!r}).touch()\n"
        "    while True: time.sleep(0.025)\n"
        "work.checkouts.fast_forward = interrupt\n"
        f"work.advance_close({str(board.root)!r}, {board.sid!r}, 'publish')\n")
    # Stop after git publishes, at the durable interruption point before the close result.
    with store.write_transaction(board.root) as db:
        orders.close(db, board.root, board.sid, actor=HUMAN, name="publish")
    with subprocess.Popen([sys.executable, "-B", "-c", script], cwd=config.ROOT, stdin=subprocess.DEVNULL,
                          creationflags=runner._NO_WINDOW) as process:
        try:
            until(marker.is_file)
            closing = board.order("publish")
            assert closing["state"] == "closing" and closing["expected_main"] == base
            assert closing["publish_commit"] == git(board.main, "rev-parse", "HEAD")
        finally:
            process.kill()
    work.sweep(board.root, board.sid)
    merged = board.state("publish", "merged")
    until(lambda: not Path(reviewed["checkout"]).exists())
    work.sweep(board.root, board.sid)
    assert merged["publish_commit"] == closing["publish_commit"]
    assert git(board.main, "rev-list", "--count", f"{base}..HEAD") == "1"
    assert len([row for row in store.get_log(board.root, board.sid) if row["data"].get("state") == "merged"]) == 1


@pytest.mark.parametrize("board", [True], indirect=True)
def test_a_plain_folder_runs_one_order_turn_at_a_time_and_its_check_waits_for_it(board):
    check = board.check_script("from pathlib import Path\nassert Path('made.txt').read_text() == 'plain'\n")
    board.lead_call(
        call("dispatch", name="one", goal="one", like="worker",
             body=directive(**edit("made.txt", "plain", hold="one")), checks=[check]),
        call("dispatch", name="two", goal="two", like="worker", body=directive(hold="two", mcp=[hand_back()])),
    )
    [first] = board.turns("one")
    until(lambda: board.turn(first["id"]), lambda row: row["status"] == "running")
    assert board.order("two")["state"] == "queued" and not board.turns("two")
    board.release("one")
    [second] = until(lambda: board.turns("two"))
    until(lambda: board.turn(second["id"]), lambda row: row["status"] == "running")
    [job] = board.jobs("one")
    assert job["status"] == "queued" and job["pid"] is None
    assert board.order("one")["checkout"] == board.order("two")["checkout"] == str(board.main)
    board.release("two")
    board.state("two", "review")
    reviewed = board.state("one", "review")
    [job] = board.jobs("one")
    assert job["result"] == "passed" and job["started_at"] >= board.turn(second["id"])["ended_at"]
    assert job["key"] == reviewed["candidate_tree"]
