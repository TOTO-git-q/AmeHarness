"""Runner tests against the SQLite board and fake CLI."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

import pytest

import board as board_cli
from ameharness import admission, browser, config, facade, inbox, mail, mcp_bridge, orders, prompt, runner, store, work, workspace


@pytest.fixture
def board():
    # Inherit the test root's ACL for both the restricted process and its children.
    path = Path(tempfile.gettempdir()) / ("b-" + uuid4().hex[:8])
    path.mkdir()
    hub, tree = path / "hub", path / "tree"
    hub.mkdir()
    tree.mkdir()
    fake = str(config.ROOT / "tests" / "fake_harness.py")
    access = {"read": {"lock": "shared"}, "write": {"args": ["--rw"]}}
    common = [["--model", "{model}"], ["--effort", "{effort}"], ["--add-dir", "{add_dir}"]]
    settings = {
        "fake-text": {"exe": [[sys.executable, "-B", fake]], "new": ["--dialect", "text", *common],
                      "parser": "text", "access": access, "clear_env": ["CLAUDECODE"]},
        "fake-codex": {"exe": [[sys.executable, "-B", fake]], "parser": "codex-jsonl", "handle": "stream",
                       "new": ["--dialect", "codex", *common],
                       "resume": ["--dialect", "codex", "resume", "{handle}", *common],
                       "resume_fail": ["no rollout found"], "access": access},
        "fake-agy": {"exe": [[sys.executable, "-B", fake]], "new": ["--dialect", "agy", *common],
                     "parser": "agy-stream", "live_input": True, "access": access,
                     "stdin_json": {"event": "user", "message": {"content": "{prompt}"}}},
        "one-result": {
            "exe": [[sys.executable, "-B", "-c",
                     "import json,os,sys,time; from pathlib import Path\n"
                     "sys.stdin.buffer.readline()\n"
                     "flag = Path(os.environ['HARNESS_BOARD_HUB']).joinpath('fake_store', 'release', 'live')\n"
                     "while not flag.exists(): time.sleep(0.025)\n"
                     "print(json.dumps(dict(event='result',result=dict(status='SUCCESS',response='first only'))))"]],
            "new": ["--run"], "parser": "agy-stream", "live_input": True, "access": access,
            "stdin_json": {"event": "user", "message": {"content": "{prompt}"}},
        },
    }
    (hub / "adapters.json").write_text(json.dumps(settings), encoding="utf-8")
    sid = store.create_session(hub, "runner", tree, session_id="s", lead_harness="fake-text")["id"]
    store.add_seat(hub, sid, "worker", "fake-codex", access="write")
    try:
        yield hub, tree, sid
    finally:
        resolved = path.resolve()
        root = Path(tempfile.gettempdir()).resolve()
        if resolved.parent == root and resolved.name == path.name:
            shutil.rmtree(config.native_path(resolved, force=True))


def _directive(**data):
    return "@@fake " + json.dumps(data, ensure_ascii=False)


def _admit(board, seat="lead", text="hello", *, from_seat=store.HUMAN, timeout_sec=None, **options):
    hub, _, sid = board
    work.workspace(hub, sid)
    with store.write_transaction(hub) as db:
        seq = mail.send(db, hub, sid, sender=from_seat, to=seat, text=text, **options)
        started = admission.admit(db, hub, sid)
        if not started:
            return {"turn": None, "queued": True, "seq": seq}
        tid = started[0]["turn_id"]
        if timeout_sec is not None:
            db.execute("UPDATE turns SET timeout_sec=? WHERE session_id=? AND id=?", (timeout_sec, sid, tid))
        return {"turn": store.get_turn(hub, sid, tid, conn=db), "queued": False, "seq": seq}


def _finish(board, admission):
    hub, _, sid = board
    return runner.execute_turn(hub, sid, admission["turn"]["id"])


def _row(board, tid):
    hub, _, sid = board
    return store.get_turn(hub, sid, tid)


def _reply(board, turn):
    hub, _, sid = board
    return next(row for row in store.get_log(hub, sid) if row["seq"] == turn["reply_seq"])


def _td(board, tid):
    return config.turn_dir(board[0], board[2], tid)


def _wait(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.025)
    raise AssertionError("condition did not become true")


def _release(board, name):
    flag = board[0] / "fake_store" / "release" / name
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.touch()


def _db_rows(board, sql, *args):
    with closing(store.connect(board[0])) as db:
        return [dict(row) for row in db.execute(sql, args)]


def _live(board, tid):
    return [json.loads(line) for line in (_td(board, tid) / "live.jsonl").read_text(encoding="utf-8").splitlines()]


def test_standing_tells_the_person_who_works_what_was_said_and_what_waits(board):
    hub, _, sid = board
    store.append_entry(hub, sid, from_seat="lead", to=[store.HUMAN], text="said before the mark")
    mark = store.append_entry(hub, sid, from_seat="lead", to=[store.HUMAN], text="the answer")["seq"] - 1
    store.append_entry(hub, sid, kind="ask", from_seat="lead", to=[store.HUMAN], text="may I go on?")
    store.append_entry(hub, sid, kind="pin", from_seat="worker", text="a rule a seat proposes")
    working = _admit(board, "lead", text="work on it")["turn"]["id"]
    assert _admit(board, "lead", text="one more thing")["queued"]
    with facade.hub_pinned(hub):
        view = facade.standing(sid, mark)
    assert [(row["seat"], row["turn"], row["takes_input"]) for row in view["working"]] == [("lead", working, False)]
    assert [row["text"] for row in view["to_you"]] == ["the answer", "may I go on?"]
    assert [row["text"] for row in view["asks"]] == ["may I go on?"]
    assert [row["text"] for row in view["to_decide"]] == ["a rule a seat proposes"]
    assert [(row["seat"], row["heard"]) for row in view["yours_waiting"]] == [("lead", "after its turn")]
    assert view["quiet"] is False


def test_a_conversation_asked_to_start_fresh_carries_only_the_exchange_it_was_given(board):
    hub, _, sid = board
    store.append_entry(hub, sid, kind="pin", text="a rule that always holds")
    with store.write_transaction(hub) as db:
        db.execute("UPDATE seats SET held=1 WHERE session_id=? AND id='worker'", (sid,))
    pending = _admit(board, "worker", text="Please answer this", from_seat="lead")
    fresh = _admit(board, "worker", text="Start again", fresh=True)
    assert pending["queued"] and fresh["turn"]["fresh"]
    turn = _finish(board, fresh)
    rendered = (_td(board, turn["id"]) / "prompt.md").read_text(encoding="utf-8")
    assert turn["mode"] == "new" and turn["drained"] == [fresh["seq"], pending["seq"]]
    assert rendered.index("Start again") < rendered.index("Please answer this")
    assert "a rule that always holds" in rendered


def test_inbox_bom_partial_requests_and_idempotency(board):
    hub, _, sid = board
    drop = config.session_dir(hub, sid) / "inbox"
    drop.mkdir()
    path = drop / "same.json"
    path.write_bytes(b'{"action":')
    assert inbox.ingest_inbox(hub, sid, min_age=0) == [] and path.exists()
    raw = '\ufeff{"action": "entry", "text": "received"}'.encode()
    path.write_bytes(raw)
    assert inbox.ingest_inbox(hub, sid, min_age=0) == ["same.json"]
    result = json.loads((drop / "done" / "same.result.json").read_text())
    path.write_bytes(raw)
    assert inbox.ingest_inbox(hub, sid, min_age=0) == ["same.json"]
    assert json.loads((drop / "done" / "same.result.json").read_text()) == result
    assert [e["text"] for e in store.get_log(hub, sid)] == ["received"]
    assert len(_db_rows(board, "SELECT * FROM inbox_requests")) == 1


def test_inbox_uncertain_after_external_effect(board, monkeypatch):
    hub, tree, sid = board
    drop = config.session_dir(hub, sid) / "inbox"
    drop.mkdir()
    (tree / "new.txt").write_text("data", encoding="utf-8")
    path = drop / "step.json"
    path.write_text('{"action":"step","label":"interrupted"}')
    original = inbox.do_action

    def interrupted(*args, **kwargs):
        assert original(*args, **kwargs)["steps"]
        raise RuntimeError("lost after probe commit")

    monkeypatch.setattr(inbox, "do_action", interrupted)
    with pytest.raises(RuntimeError, match="lost after probe"):
        inbox.ingest_inbox(hub, sid, min_age=0)
    assert _db_rows(board, "SELECT status FROM inbox_requests") == [{"status": "applying"}]
    assert inbox.ingest_inbox(hub, sid, min_age=0) == ["step.json"]
    result = json.loads((drop / "done" / "step.result.json").read_text())
    assert result["uncertain"] and len(_db_rows(board, "SELECT * FROM steps")) == 1
    assert not inbox.inbox_has_work(config.session_dir(hub, sid))


def test_settlement_replays_with_two_recoverers(board, monkeypatch):
    hub, _, sid = board
    first = _admit(board, text=_directive(reply="one reply"))
    tid = first["turn"]["id"]
    original = runner._turn_end_step

    def interrupt(*args):
        original(*args)
        raise RuntimeError("mid-settlement")

    monkeypatch.setattr(runner, "_turn_end_step", interrupt)
    with pytest.raises(RuntimeError, match="mid-settlement"):
        _finish(board, first)
    frozen = _row(board, tid)["frozen_outcome"]
    assert _row(board, tid)["status"] == "settling"
    monkeypatch.setattr(runner, "_turn_end_step", original)
    barrier = threading.Barrier(2)

    def recover():
        barrier.wait(timeout=5)
        return runner.settle(hub, sid, tid)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(recover) for _ in range(2)]
        for future in futures:
            assert future.result(timeout=15)["status"] == "done"
    turn = _row(board, tid)
    assert turn["frozen_outcome"] == frozen
    assert [row["text"] for row in store.get_log(hub, sid)].count("one reply") == 1
    keys = _db_rows(board, "SELECT effect_key FROM settle_effects WHERE turn_id=? ORDER BY rowid", tid)
    assert [row["effect_key"] for row in keys if row["effect_key"].startswith("step:")] == [
        f"step:{step}" for step in runner.SETTLE_STEPS]
    assert sum(event["ev"] == "end" for event in _live(board, tid)) == 1
    assert len(_db_rows(board, "SELECT * FROM turn_live_events WHERE turn_id=? AND ev='end'", tid)) == 1


@pytest.mark.parametrize("after_launch", [False, True])
def test_persisted_stop_blocks_launch_and_recovery_does_not_drain(board, after_launch):
    hub, _, sid = board
    first = _admit(board, text=_directive(reply="first"))
    tid = first["turn"]["id"]
    retained = _admit(board, from_seat="worker", text="queued", delivery_id="retained")
    if after_launch:
        with store.write_transaction(hub) as db:
            db.execute("UPDATE turns SET status='running',runner_pid=-1,runner_ctime=42 WHERE id=?", (tid,))
    assert runner.request_stop(hub, sid, turn_id=tid) == [tid]
    assert runner.reap(hub, sid) == [tid]
    assert runner.reap(hub, sid) == []
    turn = _row(board, tid)
    assert turn["status"] == ("failed" if after_launch else "stopped") and turn["harness_pid"] is None
    waiting = _db_rows(board, "SELECT seq, put_back FROM turn_queue WHERE taken_by IS NULL")
    assert {"seq": retained["seq"], "put_back": 0} in waiting
    assert len(waiting) == (2 if after_launch else 1)
    assert not (hub / "fake_store").exists()


def test_stop_during_preflight_prevents_popen(board, monkeypatch):
    admission = _admit(board)
    tid = admission["turn"]["id"]
    entered, release = threading.Event(), threading.Event()
    prepare = runner._prepare_argv

    def pause(*args):
        entered.set()
        assert release.wait(5)
        return prepare(*args)

    monkeypatch.setattr(runner, "_prepare_argv", pause)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(_finish, board, admission)
        try:
            assert entered.wait(5)
            assert runner.stop(board[0], board[2], turn_id=tid)["stopped"] == [tid]
        finally:
            release.set()
        turn = future.result(timeout=10)
    assert turn["status"] == "stopped" and turn["harness_pid"] is None
    assert not (board[0] / "fake_store").exists()


def test_the_persons_message_goes_first_and_is_what_a_stopped_seat_turns_to(board):
    hub, _, sid = board
    tid = _admit(board, text="working")["turn"]["id"]
    report = _admit(board, from_seat="worker", text="worker's report")
    assert runner.request_stop(hub, sid, turn_id=tid) == [tid]
    assert runner.reap(hub, sid) == [tid]
    assert _row(board, tid)["status"] == "stopped"
    person = _admit(board, text="not that, do this")
    turn = person["turn"]
    assert turn["trigger_seq"] == person["seq"] and turn["drained"] == [person["seq"], report["seq"]]


def test_what_the_person_sent_does_not_wait_on_an_idle_seat(board, monkeypatch):
    hub, _, sid = board
    started = []
    monkeypatch.setattr(runner, "spawn_runner", lambda root, session, turn: started.append(turn) or turn)
    with store.write_transaction(hub) as db:
        report = mail.send(db, hub, sid, sender="worker", to="lead", text="worker's report")
        person = mail.send(db, hub, sid, sender=store.HUMAN, to="lead", text="and then this")
    swept = work.sweep(hub, sid)
    assert len(started) == 1 and swept["started"][0]["turn_id"] == started[0]
    turn = _row(board, started[0])
    assert turn["trigger_from"] == store.HUMAN and turn["drained"] == [person, report]
    work.sweep(hub, sid)
    assert len(_db_rows(board, "SELECT id FROM turns")) == 1


def test_stop_all_cancels_queue_and_marks_seats(board):
    _admit(board, text="lead queued")
    _admit(board, text="second lead", delivery_id="drop")
    _admit(board, "worker", text="worker queued")
    result = runner.stop_all(board[0], board[2], clear_queues=True)
    assert result == {"stopped": ["t-1", "t-2"], "pending": []}
    assert not _db_rows(board, "SELECT * FROM turn_queue")
    assert {row["held"] for row in _db_rows(board, "SELECT held FROM seats")} == {1}


def test_what_is_said_in_passing_reaches_a_running_turn_of_any_work_order_and_another_orders_message_waits(board):
    hub, _, sid = board
    work.workspace(hub, sid)
    with store.write_transaction(hub) as db:
        orders.dispatch(db, hub, sid, owner="lead", name="order", goal="work", to="worker")
        [started] = admission.admit(db, hub, sid)
        tid = started["turn_id"]
        db.execute("UPDATE turns SET status='running' WHERE session_id=? AND id=?", (sid, tid))
        passing = mail.send(db, hub, sid, sender=store.HUMAN, to="worker", text="by the way")
        orders.dispatch(db, hub, sid, owner="lead", name="other", goal="other work", to="worker")
    state = store.get_state(hub, sid)
    live = runner._LiveInput(hub, sid, _row(board, tid), state["session"], {})
    assert [entry["seq"] for entry in live._take()] == [passing]
    assert [item["order_name"] for item in _db_rows(board, "SELECT order_name FROM turn_queue WHERE taken_by IS NULL")] == ["other"]


@pytest.mark.parametrize("consumed", [True, False])
def test_live_stdin_distinguishes_written_and_consumed(board, monkeypatch, consumed):
    hub, _, sid = board
    store.add_seat(hub, sid, "live", "fake-agy" if consumed else "one-result", access="read")
    first = _admit(board, "live", _directive(hold="live", reply="initial") if consumed else "initial")
    tid = first["turn"]["id"]
    monkeypatch.setattr(runner, "spawn_runner", lambda *_: None)

    def written():
        return _db_rows(board, "SELECT 1 FROM turn_live_events WHERE turn_id=? AND ev='inject_written'", tid)

    with ThreadPoolExecutor() as pool:
        future = pool.submit(_finish, board, first)
        try:
            _wait(lambda: _row(board, tid)["status"] == "running")
            queued = _admit(board, "live", _directive(reply="later"), delivery_id="late")
            assert queued["queued"]
            _wait(written)
        finally:
            _release(board, "live")
        turn = future.result(timeout=10)
    assert turn["status"] == "done", {key: value for key, value in turn.items() if "err" in key}
    assert turn["injected"] is None
    delivery = _db_rows(board, "SELECT taken_by, taken_how FROM turn_queue WHERE delivery_id='late'")
    assert delivery == ([] if consumed else [{"taken_by": "t-2", "taken_how": "prompt"}])
    assert "later" in _reply(board, turn)["text"] if consumed else _reply(board, turn)["text"] == "first only"
    events = [event["data"]["state"] for event in _live(board, tid) if event["ev"] == "inject"]
    assert events == (["written", "consumed"] if consumed else ["written"])
    events = [event["ev"] for event in _live(board, tid) if event["ev"].startswith("inject_")]
    assert events == ["inject_written", "inject_acked" if consumed else "inject_requeued"]


def test_detached_runner_and_scratch_environment(board, monkeypatch):
    hub, _, sid = board
    monkeypatch.setenv("CLAUDECODE", "strip me")
    store.add_seat(hub, sid, "scratch", "fake-text", access="write",
                   env={"tmp" if os.name == "nt" else "TMP": str(hub), "FAKE_SEAT_ENV": "present"})
    admission = _admit(board, "scratch")
    tid = admission["turn"]["id"]
    pid = runner.spawn_runner(hub, sid, tid)
    assert pid and runner.spawn_runner(hub, sid, tid) is None
    def projected():
        turn = _row(board, tid)
        return turn if turn["status"] == "done" else None

    turn = _wait(projected)
    _wait(lambda: not workspace.pid_alive(pid, turn["runner_ctime"]))
    assert turn["runner_pid"] == pid and turn["runner_ctime"] > 0
    call = json.loads((hub / "fake_store" / "calls" / tid / "fake_call.json").read_text())
    assert call["env"]["CLAUDECODE"] is None and call["env"]["FAKE_SEAT_ENV"] == "present"
    scratch = _td(board, tid) / "scratch" / "tmp"
    env = runner._extra_environment(hub, sid, tid, {"id": "scratch", "env": {
        "tmp" if os.name == "nt" else "TMP": str(hub)}}, {"clear_env": ["CLAUDECODE"]}, _td(board, tid))
    assert env["TMP"] == str(hub) and env["TEMP"] == env["TMPDIR"] == str(scratch) and scratch.is_dir()


def test_timeout_and_stop_target_exact_process(board):
    admit = _admit(board, text=_directive(sleep=10), timeout_sec=0.6)
    turn = _finish(board, admit)
    assert turn["status"] == "timeout" and turn["harness_pid"]
    with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(15)"]) as process:
        try:
            identity = workspace.process_create_time(process.pid)
            assert runner._kill_tree(process.pid, float(identity) + 1024) is False
            assert process.poll() is None
        finally:
            process.terminate()


def test_board_environment_with_no_mcp_tools(board, monkeypatch):
    hub, _, sid = board
    monkeypatch.setenv("HARNESS_MCP_URL", "old-mcp-url")
    monkeypatch.setenv("HARNESS_BOARD_TOKEN", "old-board-token")
    (hub / "server.json").write_text('{"port":47992}', encoding="utf-8")
    seat = {"id": "lead"}
    turn = _admit(board)["turn"]
    td = _td(board, turn["id"])
    env = runner._extra_environment(hub, sid, turn["id"], seat, {}, td)
    assert env["HARNESS_SESSION"] == env["HARNESS_BOARD_SESSION"] == sid
    assert env["HARNESS_BOARD_SEAT"] == "lead" and env["HARNESS_BOARD_TURN"] == turn["id"]
    assert env["HARNESS_BOARD_URL"] == "http://127.0.0.1:47992"
    assert "HARNESS_MCP_URL" not in env and "HARNESS_BOARD_TOKEN" not in env
    assert mcp_bridge.turn_config(hub, sid, turn, seat, {}, td, env["HARNESS_BOARD_URL"]) == {
        "args": [], "env": {}, "values": {"mcp_allowed": ""}}


def test_marking_an_entry_as_what_it_already_is_changes_nothing_and_is_no_error(board):
    hub, _, sid = board
    ask = store.append_entry(hub, sid, kind="ask", from_seat="lead", to=[store.HUMAN], text="which one?")
    marks = lambda: _db_rows(board, "SELECT COUNT(*) AS n FROM entries WHERE kind='mark'")[0]["n"]
    with facade.hub_pinned(hub):
        facade.mark(sid, {"re": ask["seq"], "op": "resolve"})
        once = marks()
        assert facade.mark(sid, {"re": ask["seq"], "op": "resolve"}).get("unchanged") == "resolved"
        assert marks() == once
        with pytest.raises(runner.BoardError, match="invalid mark"):
            facade.mark(sid, {"re": ask["seq"], "op": "pin"})


@pytest.mark.parametrize(("started", "compact"), [
    ({"seq": 7, "seat": "worker", "queued": False, "turn": {"id": "t-1", "status": "starting"}},
     {"turn": "t-1", "seq": 7, "queued": False, "status": "starting"}),
    ({"seq": 8, "seat": "worker", "queued": True, "turn": None},
     {"turn": None, "seq": 8, "queued": True, "status": "queued"}),
])
def test_a_run_prints_a_compact_status_unless_full_output_is_requested(monkeypatch, capsys, started, compact):
    monkeypatch.setattr(board_cli, "session_ref", lambda sid: sid)
    monkeypatch.setattr(board_cli, "start_turn", lambda *args, **kwargs: started)
    args = ["run", "-s", "s", "--seat", "worker"]
    assert board_cli.main(args) == 0
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1
    assert json.loads(output) == {"ok": True, "seat": "worker", **compact}
    assert board_cli.main([*args, "--full"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, **started}


def test_stall_warning_uses_silence_and_repeated_tool_errors(board, monkeypatch):
    hub, _, sid = board
    turn = _admit(board)["turn"]
    clock = [0.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    watch = runner._TurnActivity(lambda ev, value, data: runner._live(hub, sid, turn, ev, value, data))
    first = watch.observe("tool", "slow action", {"tool": "test_tool"})
    clock[0] = 90.0
    watch.check_silence()
    assert not _db_rows(board, "SELECT * FROM turn_live_events WHERE turn_id=?", turn["id"])
    watch.observe_output("stderr")  # The pipe can deliver bytes before the next newline.
    clock[0] = 91.0
    watch.check_silence()
    assert not _db_rows(board, "SELECT * FROM turn_live_events WHERE turn_id=?", turn["id"])
    clock[0] = 181.0
    watch.check_silence()
    watch.check_silence()
    for i in range(4):
        watch.observe("tool_end", "command failed", {"tool": "test_tool", "id": i, "exit_code": 1})
    warnings = _live(board, turn["id"])
    assert [e["data"]["reason"] for e in warnings] == ["silence", "repeated_tool_error"]
    assert warnings[0]["data"]["last_event_at"] >= first["last_event_at"]
    assert warnings[0]["data"]["current_action"] == "test_tool"
    assert warnings[1]["data"]["count"] == 3


def test_lease_policy_and_golden_fork(board):
    turn = {"fresh": False, "model": "model-x"}
    adapter = {"new": ["exec"], "resume": ["resume"], "fork": ["fork"], "ctx_window": 100}
    lease = {"handle": "active", "ctx_tokens": 59, "ctx_window": 100, "compacted": False}
    extra = {"golden_lease": {"handle": "golden", "harness": "fake-codex"}}
    seat = {"harness": "fake-codex", "lease": lease, "extra": extra}
    assert runner._lease_mode(turn, seat, adapter) == ("resume", "active")
    lease["ctx_tokens"] = 60
    assert runner._lease_plan(turn, seat, adapter, hub_dir=board[0]) == ("new", None, "ctx_limit")
    extra["use_golden_fork"] = True
    assert runner._lease_mode(turn, seat, adapter) == ("fork", "golden")
    lease["compacted"] = True
    assert runner._lease_plan(turn, seat, adapter, hub_dir=board[0]) == ("fork", "golden", "ctx_limit")
    assert runner._lease_mode(turn, seat, {**adapter, "fork": []}) == ("new", None)
    assert runner._lease_mode({"fresh": True}, seat, adapter) == ("new", None)
    explicit = {"fresh": True, "extra": {"fork_from_golden": True}}
    assert runner._lease_mode(explicit, seat, adapter) == ("fork", "golden")
    seat["lease_policy"] = {"max_ctx_ratio": 0}
    assert runner._lease_mode(turn, seat, adapter) == ("resume", "active")


def test_a_compacted_conversation_resumes_until_it_reaches_the_size_limit(board):
    adapter = {"resume": ["resume"], "ctx_window": 100}
    lease = {"handle": "active", "ctx_tokens": 59, "compacted": True}
    seat = {"harness": "fake-codex", "lease": lease, "lease_policy": {"rotate_on_compact": True}}
    assert runner._lease_plan({}, seat, adapter, hub_dir=board[0]) == ("resume", "active", None)
    lease["ctx_tokens"] = 61
    assert runner._lease_plan({}, seat, adapter, hub_dir=board[0]) == ("new", None, "ctx_limit")


def test_session_log_context_rotates_and_archives_lease(board):
    hub, _, sid = board
    path = hub / "adapters.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["fake-codex"]["session_log"] = {
        "glob": [str(hub / "{handle}.jsonl")], "ctx": ["usage", "ctx"], "window": ["usage", "window"],
    }
    path.write_text(json.dumps(settings), encoding="utf-8")
    body = _directive(reply="Done")
    first = _finish(board, _admit(board, "worker", body))
    handle = first["lease_after"]["handle"]
    (hub / f"{handle}.jsonl").write_text('{"usage": {"ctx": 600, "window": 1000}}\n', encoding="utf-8")
    second = _finish(board, _admit(board, "worker", body))
    assert second["mode"] == "resume"
    for details in (second, second["lease_after"], second["usage"]):
        assert (details["ctx_tokens"], details["ctx_window"], details["compacted"]) == (600, 1000, False)
    third = _finish(board, _admit(board, "worker", body))
    assert (third["mode"], third["rotation_reason"]) == ("new", "ctx_limit")
    seat = next(seat for seat in store.get_state(hub, sid)["seats"] if seat["id"] == "worker")
    assert seat["past_leases"] == [{**second["lease_after"], "reason": "ctx_limit", "ended": third["ended"]}]


@pytest.mark.parametrize("mode", ["new", "resume"])
def test_prefix_ignores_taken_messages(board, mode):
    hub, tree, sid = board
    mount = tree / "instructions.md"
    mount.write_text("Stable mount", encoding="utf-8")
    (hub / "convention.md").write_text("Stable convention", encoding="utf-8")
    seat = {"id": "lead", "harness": "fake-text", "mounts": [str(mount)], "lease": {"cursor": 1}}
    store.append_entry(hub, sid, kind="pin", text="Baseline pin")
    first_metadata, second_metadata = {}, {}
    empty, *_ = prompt.build_prompt(hub, sid, seat, mode, metadata=first_metadata)
    admitted = _admit(board, text="New pending message")
    second, *_ = prompt.build_prompt(hub, sid, seat, mode, turn=admitted["turn"], metadata=second_metadata)
    assert first_metadata == second_metadata
    prefix = second.split("在场席位", 1)[0]
    assert first_metadata == {"prefix_hash": sha256(prefix.encode()).hexdigest()}
    assert empty.startswith(prefix) and "New pending message" not in empty
    assert prefix.index("Stable convention") < prefix.index("Stable mount")
    if mode == "new":
        assert prefix.index("Stable mount") < prefix.index("Baseline pin")
    assert "New pending message" in second


def test_live_telemetry_is_persisted_while_adapter_is_running(board, monkeypatch):
    hub, _, sid = board
    events = [
        {"type": "system", "subtype": "init", "session_id": "telemetry-session"},
        {"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "auto"}},
        {"event": "plan_update", "data": {"plan": [{"step": "Check output", "status": "in_progress"}]}},
        {"event": "subagent", "data": {"task_id": "task-1", "event_id": "event-1", "status": "running",
                                       "summary": "Checking output", "provenance": "parent_summary"}},
        {"event": "rate_limit_backoff", "data": {"retry_after_sec": 4}},
        {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 12}}},
        {"type": "assistant", "message": {"id": "m2", "usage": {"input_tokens": 14}}},
    ]
    release = hub / "fake_store" / "release" / "telemetry"
    script = ("import json,sys,time; from pathlib import Path\n"
              "sys.stdin.buffer.read()\n"
              f"for event in {events!r}: print(json.dumps(event), flush=True)\n"
              "print('first tool line\\nlatest tool line\\n', file=sys.stderr, flush=True)\n"
              f"while not Path({str(release)!r}).exists(): time.sleep(0.02)\n"
              "print(json.dumps(dict(type='result',subtype='success',result='done')))\n")
    script_path = hub / "telemetry.py"
    script_path.write_text(script, encoding="utf-8")
    path = hub / "adapters.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["telemetry"] = {"exe": [[sys.executable, "-B", str(script_path)]], "new": ["--run"],
                             "parser": "claude-stream", "handle": "stream", "access": {"read": {"lock": "shared"}}}
    path.write_text(json.dumps(settings), encoding="utf-8")
    store.add_seat(hub, sid, "live", "telemetry", access="read")
    calls = []
    monkeypatch.setattr(store, "record_api_call", lambda *args: calls.append(args), raising=False)
    admission = _admit(board, "live", timeout_sec=15)
    tid = admission["turn"]["id"]
    required = {"compact", "plan_update", "subagent", "rate_limit_backoff", "usage", "cmd_tail"}

    def observed():
        try:
            rows = _live(board, tid)
        except (FileNotFoundError, json.JSONDecodeError):
            return None
        usage = [row["data"]["input"] for row in rows if row["ev"] == "usage"]
        if required <= {row["ev"] for row in rows} and usage == [12, 14]:
            return {row["ev"]: row for row in rows}

    with ThreadPoolExecutor() as pool:
        future = pool.submit(_finish, board, admission)
        try:
            live = _wait(observed)
            assert _row(board, tid)["status"] == "running"
            assert live["plan_update"]["data"]["plan"] == events[2]["data"]["plan"]
            assert live["rate_limit_backoff"]["data"]["retry_after_sec"] == 4
            assert live["usage"]["data"]["scope"] == "call"
            assert live["cmd_tail"]["data"]["stream"] == "stderr" and live["cmd_tail"]["text"] == "latest tool line"
            journal = browser.replay_subtask_events(hub, sid, task_id="task-1")
            assert [(event["event_id"], event["source"]) for event in journal] == [("event-1", "self_reported")]
        finally:
            _release(board, "telemetry")
        turn = future.result(timeout=10)
    assert turn["status"] == "done" and turn["lease_after"]["compacted"]
    assert [args[-1]["input_tokens"] for args in calls] == [12, 14]


@pytest.mark.parametrize(("stream_exit", "status", "prices", "cli_cost", "cost"), [
    ((1, False, False), "failed", True, None, 0.000114),
    ((-1, True, False), "timeout", True, None, 0.000114),
    ((-1, False, True), "stopped", True, None, 0.000114),
    ((1, False, False), "failed", False, None, None),
    ((1, False, False), "failed", True, 0.125, 0.125),
])
def test_a_claude_turn_records_each_main_call_as_it_streams_and_prices_missing_costs(
        board, monkeypatch, stream_exit, status, prices, cli_cost, cost):
    hub, _, sid = board
    path = hub / "adapters.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    ad = settings["metered"] = {**settings["fake-text"], "parser": "claude-stream"}
    fields = ("input_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens", "output_tokens")
    if prices:
        ad["prices_usd_per_million"] = {"actual-model": dict(zip(fields, (1, 2, 3, 4, 5)))}
    path.write_text(json.dumps(settings), encoding="utf-8")
    store.add_seat(hub, sid, "metered", "metered", model="requested-model", access="read")
    admission = _admit(board, "metered")
    tid = admission["turn"]["id"]

    def assistant(id_, tokens, parent=None):
        inp, read, write_5m, write_1h, out = tokens
        return {"type": "assistant", "parent_tool_use_id": parent, "message": {
            "id": id_, "model": "actual-model", "usage": {
                "input_tokens": inp, "cache_read_input_tokens": read, "output_tokens": out,
                "cache_creation_input_tokens": write_5m + write_1h,
                "cache_creation": {"ephemeral_5m_input_tokens": write_5m, "ephemeral_1h_input_tokens": write_1h},
            },
        }}

    def stream(argv, cwd, env, stdin, td, timeout, on_line, *args, **kwargs):
        on_line(json.dumps(assistant("m1", (1, 2, 3, 4, 1))))
        [first] = store.list_api_calls(hub, sid, turn_id=tid)
        assert first["response_id"] == "m1" and first["output_tokens"] == 1
        on_line(json.dumps(assistant("sub", (100, 200, 300, 400, 500), parent="agent-1")))
        on_line(json.dumps(assistant("m2", (6, 7, 8, 0, 2))))
        on_line(json.dumps(assistant("m1", (1, 2, 3, 4, 6))))
        if cli_cost is not None:
            on_line(json.dumps({"type": "result", "subtype": "error", "total_cost_usd": cli_cost}))
        return stream_exit

    monkeypatch.setattr(runner, "_stream", stream)
    launched = []
    monkeypatch.setattr(work, "launch", lambda root, session, started: launched.extend(started))
    turn = _finish(board, admission)
    assert turn["status"] == status
    # a CLI that failed counts as a died turn: its message goes back once and the seat is given it again (spec 6.5);
    # a turn that ran out of time or that the person stopped is not run again
    assert [item["seat_id"] for item in launched] == (["metered"] if status == "failed" else [])
    observed_cost = (turn["usage"] or {}).get("cost_usd")
    assert observed_cost == (pytest.approx(cost) if cost is not None else None)
    calls = store.list_api_calls(hub, sid, turn_id=tid)
    assert [(row["response_id"], row["model"], row["call_index"], row["is_first_call"]) for row in calls] == [
        ("m1", "actual-model", 1, True), ("m2", "actual-model", 2, False)]
    assert [tuple(row[key] for key in fields) for row in calls] == [(1, 2, 3, 4, 6), (6, 7, 8, 0, 2)]
    assert all(row["ts"] for row in calls) and calls[0]["ts"] <= calls[1]["ts"]
    assert calls[0]["idle_since_prev_sec"] is None and calls[1]["idle_since_prev_sec"] >= 0


def test_golden_lease_head_drift_invalidates_to_fresh(board):
    hub, tree, sid = board
    try:
        subprocess.run(["git", "-C", str(tree), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(tree), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(tree), "config", "user.name", "T"], check=True, capture_output=True)
        (tree / "app.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tree), "add", "app.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(tree), "commit", "-m", "v1"], check=True, capture_output=True)
        head_v1 = workspace.git_state_capsule(tree)["head_commit"]

        ad = {"fork": ["--fork", "{handle}"], "resume": ["--resume", "{handle}"], "ctx_window": 100}
        seat = {"id": "coder", "harness": "fake", "cwd": str(tree),
                "lease": {"handle": "l-1", "ctx_tokens": 70, "harness": "fake"},
                "extra": {"use_golden_fork": True, "golden_lease": {"handle": "g-1", "harness": "fake", "cwd": str(tree), "git_head": head_v1}}}
        assert runner._lease_plan({"fresh": False}, seat, ad, hub_dir=hub) == ("fork", "g-1", "ctx_limit")
        assert runner._lease_plan({"fresh": False, "extra": {"fork_from_golden": True}}, seat, ad, hub_dir=hub) == ("fork", "g-1", None)

        (tree / "app.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(tree), "add", "app.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(tree), "commit", "-m", "v2"], check=True, capture_output=True)
        assert runner._lease_plan({"fresh": False}, seat, ad, hub_dir=hub) == ("new", None, "golden_head_drift")
        assert runner._lease_plan({"fresh": False, "extra": {"fork_from_golden": True}}, seat, ad, hub_dir=hub) == (
            "new", None, "golden_head_drift")
    finally:
        git_dir = tree / ".git"
        if git_dir.exists():
            shutil.rmtree(git_dir, onexc=lambda fn, p, _: (os.chmod(p, 0o700), fn(p)))


