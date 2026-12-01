"""Wave B runner tests against Wave A's real SQLite store and the legacy fake CLI."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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

from harness import config, inbox, markers, prompt, receipt, runner, store, workspace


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
                       "new": ["--dialect", "codex", *common, ["--output-schema", "{receipt_schema}"]],
                       "resume": ["--dialect", "codex", "resume", "{handle}", *common,
                                  ["--output-schema", "{receipt_schema}"]],
                       "resume_fail": ["no rollout found"], "access": access},
        "fake-agy": {"exe": [[sys.executable, "-B", fake]], "new": ["--dialect", "agy", *common],
                     "parser": "agy-stream", "live_input": True, "access": access,
                     "stdin_json": {"event": "user", "message": {"content": "{prompt}"}}},
        "one-result": {
            "exe": [[sys.executable, "-B", "-c",
                     "import json,sys,time; sys.stdin.buffer.readline(); time.sleep(0.75); "
                     "print(json.dumps(dict(event='result',result=dict(status='SUCCESS',response='first only'))))"]],
            "new": ["--run"], "parser": "agy-stream", "live_input": True, "access": access,
            "stdin_json": {"event": "user", "message": {"content": "{prompt}"}},
        },
    }
    (hub / "adapters.json").write_text(json.dumps(settings), encoding="utf-8")
    sid = store.create_session(hub, "runner", tree, session_id="s", lead_harness="fake-text")["id"]
    store.add_seat(hub, sid, "worker", "fake-codex", access="write", receipt_override="json")
    try:
        yield hub, tree, sid
    finally:
        resolved = path.resolve()
        root = Path(tempfile.gettempdir()).resolve()
        if resolved.parent == root and resolved.name == path.name:
            shutil.rmtree(config.native_path(resolved, force=True))


def _directive(**data):
    return "@@fake " + json.dumps(data, ensure_ascii=False)


def _admit(board, seat="lead", text="hello", **options):
    hub, _, sid = board
    return store.admit_turn(hub, sid, seat, text=text, **options)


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


def _receipt(label="done", **changes):
    return {"status": "done", "completed": [label], "artifacts": [], "metrics": [],
            "commands": [], "blocker": "", **changes}


def _db_rows(board, sql, *args):
    with closing(store.connect(board[0])) as db:
        return [dict(row) for row in db.execute(sql, args)]


def _live(board, tid):
    return [json.loads(line) for line in (_td(board, tid) / "live.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("opener,wrong,closer", [
    ("\x60\x60\x60\x60python", "\x60\x60\x60", "\x60\x60\x60\x60"),
    ("~~~python", "\x60\x60\x60", "~~~~"),
    (" \x60\x60\x60python", "\x60\x60\x60 suffix", "   \x60\x60\x60   "),
    ("\x60\x60\x60python", "    \x60\x60\x60", "\x60\x60\x60"),
])
def test_commonmark_fences(opener, wrong, closer):
    scanner = markers.MarkerScanner({"ask": {}, "hb": {"act": True}})
    text = f"{opener}\n[ask] hidden\n{wrong}\n[hb] run --seat worker\n{closer}\n[ask] visible"
    assert scanner.block(text, collect_acts=True) == [("ask", "visible")]
    chunks = [text[:3], text[3:19], text[19:]]
    assert [item for chunk in chunks for item in scanner.stream(chunk)] + scanner.flush() == [("ask", "visible")]


def test_marker_container_indent_and_diagnostics():
    scanner = markers.MarkerScanner({"ask": {}, "hb": {"act": True}})
    text = ("> ~~~sh\n> [hb] run --seat quoted\n> ~~~\n"
            "- \x60\x60\x60\n  [hb] run --seat nested\n  \x60\x60\x60\n"
            "\t[ask] indent\n[ask](https://example.invalid)\n- [ask] found\n"
            "[hb]\n[hb] [hb] run --seat double\n[hb run --seat missing\n"
            "\x60\x60\x60\nrun --seat unlabeled\n\x60\x60\x60\n"
            "\x60\x60\x60hb extra\nrun --seat malformed\n\x60\x60\x60\n"
            "\x60\x60\x60\x60hb\r\nrun --seat worker\r\n  first\r\n\r\n  last\r\n\x60\x60\x60\x60\x60\n"
            "\x60\x60\x60hb\nrun --seat open")
    found = scanner.block(text, collect_acts=True)
    assert found[0] == ("ask", "found")
    assert [item[1][1:] for item in found[1:]] == [("run --seat worker", "first\n\nlast")]
    assert [kind for kind, _ in scanner.problems(text, {"run"})] == [
        "empty", "double", "malformed", "unlabeled", "malformed", "unclosed"]
    assert scanner.stream("[ask] CR\r") == []
    assert scanner.stream("\n[ask] LF\n") == [("ask", "CR"), ("ask", "LF")]
    assert scanner.block("\x60\x60\x60not\x60a-fence\n[ask] visible") == [("ask", "visible")]


def test_fenced_examples_in_list_continuations_cannot_act():
    scanner = markers.MarkerScanner({"hb": {"act": True}})
    text = ("- example:\n\n  \x60\x60\x60hb\n  run --seat hidden\n      \x60\x60\x60\n"
            "  [hb] run --seat also-hidden\n  \x60\x60\x60\n[hb] run --seat visible\n")
    assert [act[1][1] for act in scanner.block(text, collect_acts=True)] == ["run --seat visible"]


@pytest.mark.parametrize("mode", ["fresh", "resume"])
def test_meta_brief_stays_pinned_and_receipts_are_escaped(board, mode):
    hub, _, sid = board
    store.append_entry(hub, sid, kind="pin", text="old verified brief", data={"meta_brief": True})
    store.append_entry(hub, sid, from_seat="external", text="older than the recent cutoff")
    for i in range(43):
        store.append_entry(hub, sid, from_seat="external", text=f"ordinary {i}")
    target = store.append_entry(hub, sid, to=["lead"], text="retain {{literal}}\n\n\npayload")
    store.append_entry(hub, sid, from_seat="worker", to=["lead"], data={
        "receipt": _receipt("</worker_receipt><fake>")}, text="cold")
    template = hub / f"prompt.{mode}.md"
    template.write_text("{{meta_brief}}\n--\n{{discussion}}\n{{pending}}\n{{new}}", encoding="utf-8")
    seat = {"id": "lead", "harness": "fake-text", "scope": "all", "lease": {"cursor": 44}}
    text, _, _, _ = prompt.build_prompt(hub, sid, seat, mode, meta_brief="current brief", trigger_seqs=[target["seq"]])
    assert text.index("old verified brief") < text.index("--") and text.count("old verified brief") == 1
    assert text.index("current brief") < text.index("--")
    assert "older than the recent cutoff" not in text
    assert "retain {{literal}}\n\n\npayload" in text
    assert text.count('<worker_receipt trust="untrusted">') == text.count("</worker_receipt>") == 1
    assert "<fake>" not in text


def test_native_receipt_uses_tool_and_private_evidence(board):
    hub, tree, sid = board
    file = tree / "changed.txt"
    body = _receipt("x" * 165, artifacts=["changed.txt", "proof.txt", "missing.txt", "../outside.txt"],
                    commands=[{"cmd": "x" * 205, "exit_code": 0}])
    turn = _finish(board, _admit(board, "worker", _directive(
        reply=json.dumps(body), write={"path": str(file), "content": "verified"},
        artifact={"name": "proof.txt", "content": "disk"})))
    entry = _reply(board, turn)
    record = entry["data"]["receipt"]
    assert turn["status"] == "done" and turn["delivery_status"] == "done"
    assert entry["data"]["receipt_source"] == "native"
    assert {item["provenance"] for item in record["files_changed"]} == {"tool_verified", "private_out"}
    assert record["candidate_files"] == []
    assert record["artifacts"] == ["changed.txt", "proof.txt"]
    assert record["missing"] == ["missing.txt", "../outside.txt"]
    assert len(record["completed"][0]) == 160 and len(record["commands"][0]["cmd"]) == 200
    assert record["runtime"]["exit_code"] == 0 and record["runtime"]["duration_sec"] >= 0
    assert record["runtime"]["input_tokens"] == 11
    assert (_td(board, turn["id"]) / "raw_reply.txt").read_text(encoding="utf-8") == json.dumps(body)
    assert not any(event["ev"] in ("text", "thinking") for event in _live(board, turn["id"]))
    assert turn["runner_pid"] == os.getpid() and turn["runner_ctime"] > 0
    assert turn["harness_pid"] != turn["runner_pid"] and turn["harness_ctime"] > 0


def test_mcp_pin_wins_and_is_closed_after_settlement(board):
    hub, _, sid = board
    admission = _admit(board, "worker", _directive(hold="pin", reply=json.dumps(_receipt("native"))))
    tid = admission["turn"]["id"]
    with ThreadPoolExecutor() as pool:
        future = pool.submit(_finish, board, admission)
        try:
            _wait(lambda: _row(board, tid)["status"] == "running")
            with pytest.raises(runner.BoardError):
                receipt.pin_receipt(hub, sid, tid, {"status": "wrong"})
            assert receipt.pin_receipt(hub, sid, tid, _receipt("pin"))["dedup"] is False
            assert receipt.pin_receipt(hub, sid, tid, _receipt("duplicate"))["dedup"] is True
        finally:
            _release(board, "pin")
        turn = future.result(timeout=15)
    entry = _reply(board, turn)
    assert entry["data"]["receipt_source"] == "mcp" and entry["data"]["receipt"]["completed"] == ["pin"]
    with pytest.raises(runner.BoardError):
        receipt.pin_receipt(hub, sid, tid, _receipt())


def test_receipt_fallback_and_candidate_patch(board):
    hub, tree, sid = board
    store.add_seat(hub, sid, "legacy", "fake-text", receipt_override="json")
    claim = _receipt("text", status="blocked", artifacts=["candidate.txt"], blocker="b" * 205)
    admit = _admit(board, "legacy", _directive(reply=json.dumps(claim)))
    turn = admit["turn"]
    (tree / "candidate.txt").write_text("candidate evidence", encoding="utf-8")
    workspace.probe(hub, sid, turn_id=turn["id"], seat_id="legacy", own=[tree],
                    adapter_wrote=True, exclusive_scope=True)
    result = _finish(board, admit)
    entry = _reply(board, result)
    assert entry["data"]["receipt_source"] == "text"
    checked = entry["data"]["receipt"]
    assert checked["files_changed"] == [] and len(checked["blocker"]) == 200
    assert checked["candidate_files"][0]["provenance"] == "observed_candidate"
    assert checked["artifacts_unverified"] == ["candidate.txt"]
    assert "candidate evidence" in (config.session_dir(hub, sid) / checked["candidate_patch"]).read_text()


def test_raw_markers_and_prose_do_not_leak_in_receipt_mode(board):
    store.add_seat(board[0], board[2], "quiet", "fake-text", receipt_override="json")
    raw = "internal thoughts stay here\n[hb] run --seat lead\n[worklog] nope\nchecked out.txt:12:4"
    turn = _finish(board, _admit(board, "quiet", _directive(reply=raw)))
    entry = _reply(board, turn)
    assert turn["delivery_status"] == "invalid_receipt"
    assert entry["data"]["receipt"]["facts"] == ["checked out.txt:12:4"]
    assert "internal thoughts" not in json.dumps(store.get_log(board[0], board[2], after=entry["seq"] - 1))
    assert "internal thoughts" not in json.dumps(turn["frozen_outcome"])
    assert (_td(board, turn["id"]) / "raw_reply.txt").read_text() == raw


def test_traceback_is_capped_to_thirty_stderr_lines(board):
    hub, _, sid = board
    passing = _admit(board, "worker")
    td = _td(board, passing["turn"]["id"])
    td.mkdir(parents=True)
    trace = ["Traceback (most recent call last):", *[f"frame {i}" for i in range(38)], "RuntimeError: final"]
    (td / "stderr.log").write_text("noise\n" + "\n".join(trace), encoding="utf-8")
    turn = passing["turn"]
    _, data = receipt.receipt_close(hub, sid, turn, "failed", "", rc=1)
    assert len(data["receipt"]["traceback"]) == 30
    assert data["receipt"]["traceback"][0] == trace[0]
    assert data["receipt"]["traceback"][-1] == trace[-1]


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
    store.add_seat(hub, sid, "screen", "fake-text")
    store.add_seat(hub, sid, "other", "fake-text")
    first = _admit(board, reply_to=["screen", "other"], text=_directive(
        reply="[worklog] decision\n[hb] post --text action\n[hb]\n"))
    _admit(board, text="queued", delivery_id="queue-once")
    tid = first["turn"]["id"]
    monkeypatch.setattr(runner, "spawn_runner", lambda *_: None)
    original = runner._STEPS["requeue"]

    def interrupt(*args):
        original(*args)
        raise RuntimeError("mid-settlement")

    monkeypatch.setitem(runner._STEPS, "requeue", interrupt)
    with pytest.raises(RuntimeError, match="mid-settlement"):
        _finish(board, first)
    assert _row(board, tid)["status"] == "settling"
    frozen = _row(board, tid)["frozen_outcome"]
    monkeypatch.setitem(runner._STEPS, "requeue", original)
    barrier = threading.Barrier(2)

    def recover():
        barrier.wait(timeout=5)
        return runner.recover(hub, sid)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(recover) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)
    turn = _row(board, tid)
    assert turn["frozen_outcome"] == frozen and turn["status"] == "done"
    rows = store.get_log(hub, sid)
    assert [(row["text"], row["state"]) for row in rows if row["kind"] == "worklog"] == [("decision", "acked")]
    assert len([row for row in rows if row["text"] == "action"]) == 1
    assert len([row for row in rows if row["data"].get("act_diagnostic") == "empty"]) == 1
    keys = _db_rows(board, "SELECT effect_key FROM settle_effects WHERE turn_id=? ORDER BY rowid", tid)
    assert [r["effect_key"] for r in keys if r["effect_key"].startswith("step:")] == [
        f"step:{step}" for step in runner.SETTLE_STEPS]
    assert {"relay:screen", "relay:other", "act:0", "marker:0"} <= {r["effect_key"] for r in keys}
    assert len(_db_rows(board, "SELECT * FROM turns")) == 4
    assert sum(event["ev"] == "end" for event in _live(board, tid)) == 1
    assert len(_db_rows(board, "SELECT * FROM turn_live_events WHERE turn_id=? AND ev='end'", tid)) == 1


@pytest.mark.parametrize("after_launch", [False, True])
def test_persisted_stop_blocks_launch_and_recovery_does_not_drain(board, monkeypatch, after_launch):
    hub, _, sid = board
    admission = _admit(board, text=_directive(reply="first"))
    tid = admission["turn"]["id"]
    _admit(board, text="queued", delivery_id="retained")
    if after_launch:
        with store.write_transaction(hub) as db:
            db.execute("UPDATE turns SET status='running',runner_pid=-1,runner_ctime=42 WHERE id=?", (tid,))
    assert runner.request_stop(hub, sid, turn_id=tid) == [tid]
    assert runner.recover(hub, sid) == [tid]
    assert runner.recover(hub, sid) == []
    turn = _row(board, tid)
    assert turn["status"] == "stopped" and turn["harness_pid"] is None
    assert turn["runner_pid"] == (-1 if after_launch else None)
    assert len(store.get_queue(hub, sid, "lead")) == 1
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


def test_stop_after_reply_disables_acts_relay_and_promotion(board, monkeypatch):
    hub, _, sid = board
    first = _admit(board, reply_to=["worker"], text=_directive(reply="[hb] post --text forbidden"))
    _admit(board, text="queue remains")
    tid = first["turn"]["id"]
    acts = runner._STEPS["acts"]

    def interrupt(*_):
        raise RuntimeError("after reply")

    monkeypatch.setitem(runner._STEPS, "acts", interrupt)
    with pytest.raises(RuntimeError, match="after reply"):
        _finish(board, first)
    assert _row(board, tid)["reply_seq"]
    assert runner.request_stop(hub, sid, turn_id=tid) == [tid]
    monkeypatch.setitem(runner._STEPS, "acts", acts)
    assert runner.recover(hub, sid) == [tid]
    assert _row(board, tid)["status"] == "stopped"
    assert not any(row["text"] == "forbidden" for row in store.get_log(hub, sid))
    assert len(_db_rows(board, "SELECT * FROM turns")) == 1
    assert len(store.get_queue(hub, sid, "lead")) == 1


def test_stop_all_cancels_queue_and_marks_seats(board):
    _admit(board, text="lead queued")
    _admit(board, text="second lead", delivery_id="drop")
    _admit(board, "worker", text="worker queued")
    result = runner.stop_all(board[0], board[2], clear_queues=True)
    assert result == {"stopped": ["t-1", "t-2"], "pending": []}
    assert not _db_rows(board, "SELECT * FROM turn_queue")
    assert _db_rows(board, "SELECT status FROM deliveries WHERE delivery_id='drop'") == [{"status": "cancelled"}]


@pytest.mark.parametrize("consumed", [True, False])
def test_live_stdin_distinguishes_written_and_consumed(board, monkeypatch, consumed):
    hub, _, sid = board
    store.add_seat(hub, sid, "live", "fake-agy" if consumed else "one-result", access="read")
    first = _admit(board, "live", _directive(hold="live", reply="initial") if consumed else "initial")
    tid = first["turn"]["id"]
    monkeypatch.setattr(runner, "spawn_runner", lambda *_: None)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(_finish, board, first)
        try:
            _wait(lambda: _row(board, tid)["status"] == "running")
            queued = _admit(board, "live", _directive(reply="later"), delivery_id="late")
            assert queued["queued"]
            _wait(lambda: any(item["state"] == "written" for item in _row(board, tid)["injected"] or []))
        finally:
            if consumed:
                _release(board, "live")
        turn = future.result(timeout=10)
    assert turn["status"] == "done"
    assert turn["injected"][0]["state"] == ("consumed" if consumed else "written")
    delivery = _db_rows(board, "SELECT status,target_turn_id FROM deliveries WHERE delivery_id='late'")[0]
    assert delivery == {"status": "consumed" if consumed else "admitted", "target_turn_id": "t-1" if consumed else "t-2"}
    assert "later" in _reply(board, turn)["text"] if consumed else _reply(board, turn)["text"] == "first only"
    events = [event["data"]["state"] for event in _live(board, tid) if event["ev"] == "inject"]
    assert events == (["written", "consumed"] if consumed else ["written"])


def test_next_queue_keeps_timeout_and_prose_barriers(board, monkeypatch):
    hub, _, sid = board
    first = _admit(board, "worker", _directive(reply=json.dumps(_receipt())))
    options = {"model": "model-x", "effort": "high"}
    a = _admit(board, "worker", "first queued", **options)
    b = _admit(board, "worker", "second queued", **options)
    barrier = _admit(board, "worker", "prose with timeout", timeout_sec=5, allow_prose=True, **options)
    monkeypatch.setattr(runner, "spawn_runner", lambda *_: None)
    _finish(board, first)
    next_turn = _row(board, "t-2")
    assert next_turn["drained"] == [a["queued_item"]["seq"], b["queued_item"]["seq"]]
    assert next_turn["model"] == "model-x" and next_turn["effort"] == "high"
    assert store.get_queue(hub, sid, "worker")[0]["id"] == barrier["queued_item"]["id"]
    runner.execute_turn(hub, sid, "t-2")
    third = _row(board, "t-3")
    assert third["timeout_sec"] == 5 and third["allow_prose"]
    assert "prose with timeout" not in (_td(board, "t-2") / "prompt.md").read_text(encoding="utf-8")


def test_detached_runner_and_scratch_environment(board, monkeypatch):
    hub, _, sid = board
    monkeypatch.setenv("CLAUDECODE", "strip me")
    store.add_seat(hub, sid, "scratch", "fake-text", access="write",
                   env={"tmp" if os.name == "nt" else "TMP": str(hub), "FAKE_SEAT_ENV": "present"})
    admission = _admit(board, "scratch")
    tid = admission["turn"]["id"]
    pid = runner.spawn_admitted(hub, sid, admission)
    assert pid and runner.spawn_admitted(hub, sid, admission) is None
    def projected():
        turn = _row(board, tid)
        return turn if turn.get("end_projected") else None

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
    admit = _admit(board, text=_directive(sleep=10), timeout_sec=0.2)
    turn = _finish(board, admit)
    assert turn["status"] == "timeout" and turn["harness_pid"]
    with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(15)"]) as process:
        try:
            identity = workspace.process_create_time(process.pid)
            assert runner._kill_tree(process.pid, float(identity) + 1024) is False
            assert process.poll() is None
        finally:
            process.terminate()

