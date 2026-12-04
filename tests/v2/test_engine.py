from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from ameharness import adapters, engine, facade, runner, store, workspace
from ameharness.contracts import BoardError, HUMAN


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def board(tmp_path_factory):
    scratch = os.environ.get("ENGINE_TEST_TMP")
    if scratch:
        # Windows restricted tokens can lose access to pytest's mode-0700 directories.
        root = Path(scratch) / f"e{uuid4().hex[:10]}"
        root.mkdir(parents=True)
    else:
        root = tmp_path_factory.mktemp("engine")
    hub, cwd = root / "hub", root / "workspace"
    cwd.mkdir()
    store.create_session(hub, "Engineering", cwd, session_id="main", lead_harness="codex")
    store.add_seat(hub, "main", "worker", "claude")
    return hub, cwd


def rows(hub, table):
    with store._read_snapshot(hub) as db:
        return [store.row_dict(row) for row in db.execute(f"SELECT * FROM {table}")]


def project(hub, **kwargs):
    return engine.create_project(hub, "main", "Deliver evidence", owner_seat="worker", **kwargs)["id"]


def finish(hub, turn_id, *, status="done", receipt="done", exit_code=0, ended=NOW, usage=None):
    with store.write_transaction(hub) as db:
        turn = store.get_turn(hub, "main", turn_id, conn=db)
        db.execute("UPDATE turns SET status=?, ended_at=?, exit_code=?, frozen_outcome_json=?, usage_json=? "
                   "WHERE session_id='main' AND id=?",
                   (status, engine._stamp(ended), exit_code, store.dumps({"receipt_status": receipt}),
                    store.dumps(usage or {}), turn_id))
        db.execute("UPDATE seats SET running_turn=NULL WHERE session_id='main' AND id=? AND running_turn=?",
                   (turn["seat_id"], turn_id))


def make_cont(hub, pid, kind="time", condition=None, *, cid="c1", seat="worker", attempt_id=None):
    return engine.register_continuation(
        hub, pid, seat, kind, condition if condition is not None else {"fire_at": NOW},
        "Continue from the saved checkpoint", continuation_id=cid, attempt_id=attempt_id, actor=seat)


def test_checkpoint_version_validation_and_owner_handoff(board):
    hub, cwd = board
    pid = project(hub, project_id="ship", acceptance=[{"criterion_id": "tests"}], stage="implement")
    assert engine.get_project(hub, pid)["checkpoint_version"] == 0
    evidence = engine.record_gate_evidence(hub, pid, "tests", "pytest", 1, cwd, output_tail="assertion failed")
    first = engine.record_checkpoint(hub, pid, {"remaining_work": ["fix test"], "workspace": str(cwd),
                                                "verified_steps": ["inspect failure"]}, expected_version=0)
    second = engine.record_checkpoint(hub, pid, {"pending_changes": ["test.py"]}, expected_version=1,
                                      owner_seat="lead", stage="handoff")
    assert first["checkpoint"]["goal"] == "Deliver evidence"
    assert second["checkpoint_version"] == 2
    assert second["checkpoint"]["remaining_work"] == ["fix test"]
    assert second["checkpoint"]["gate_evidence"][0]["id"] == evidence["id"]
    assert (second["owner_seat"], second["stage"]) == ("lead", "handoff")
    with pytest.raises(BoardError) as error:
        engine.record_checkpoint(hub, pid, {"remaining_work": []}, expected_version=1)
    assert error.value.status == 409
    with pytest.raises(BoardError) as error:
        engine.get_project(hub, pid, session_id="wrong")
    assert error.value.status == 404


def test_gate_evidence_is_immutable_and_its_workspace_step_is_rechecked(board):
    hub, cwd = board
    pid = project(hub, acceptance=[{"id": "tests", "command": "pytest"}])
    source = cwd / "logic.py"
    source.write_text("alpha", encoding="utf-8")
    gate = engine.record_gate_evidence(hub, pid, "tests", "pytest", 0, cwd, evidence_id="g1")
    snapshot = {key: gate[key] for key in ("input_manifest", "content_sha256")}
    step, = rows(hub, "steps")
    assert gate["input_manifest"] == {"cwd": str(cwd.resolve()), "step": step["n"]}
    assert gate["verified_execution"] is False
    assert engine.is_gate_valid(hub, gate["id"])
    assert engine.close_project(hub, "main", pid)["blocking_reasons"] == ["unverified_gate"]
    assert engine.record_gate_evidence(hub, pid, "tests", "pytest", 0, cwd, evidence_id="g1", **snapshot) == gate
    source.write_text("omega changed", encoding="utf-8")
    assert not engine.is_gate_valid(hub, gate["id"])
    assert not engine.can_close_project(hub, pid)
    with pytest.raises(BoardError) as error:
        engine.record_gate_evidence(hub, pid, "tests", "pytest", 0, cwd, **snapshot)
    assert error.value.status == 409
    with pytest.raises(BoardError, match="immutable"):
        engine.record_gate_evidence(hub, pid, "tests", "pytest", 0, cwd, evidence_id="g1")
    assert rows(hub, "gate_evidence") == [gate]
    newer = engine.record_gate_evidence(hub, pid, "tests", "pytest", 0, cwd)
    assert engine.is_gate_valid(hub, newer["id"])
    (cwd / "new.py").touch()
    assert not engine.is_gate_valid(hub, newer["id"])


def git(cwd, *args, data=None):
    return subprocess.run(["git", "-C", str(cwd), *args], input=data, check=True,
                          capture_output=True).stdout.decode("utf-8").strip()


def update_head(cwd, message):
    tree = git(cwd, "write-tree")
    identity = "Engine <engine@example.invalid> 1796126400 +0000"
    raw = f"tree {tree}\nauthor {identity}\ncommitter {identity}\n\n{message}\n"
    object_id = git(cwd, "hash-object", "-t", "commit", "-w", "--stdin", data=raw.encode("ascii"))
    git(cwd, "update-ref", "HEAD", object_id)
    return object_id


def test_a_commit_with_unchanged_file_contents_leaves_the_gate_current_and_can_close(board):
    hub, cwd = board
    git(cwd, "init")
    source = cwd / "a.py"
    source.write_text("1", encoding="utf-8")
    git(cwd, "add", "a.py")
    head = update_head(cwd, "base")
    source.write_text("2", encoding="utf-8")
    pid = project(hub, acceptance=["tests"])
    gate = engine.run_project_gate(hub, "main", pid, criterion_id="tests", cwd=cwd, command="exit 0")
    steps = rows(hub, "steps")
    git(cwd, "add", "a.py")
    assert update_head(cwd, "new head") != head
    assert engine.is_gate_valid(hub, gate["id"])
    assert not engine.get_project(hub, pid)["gate_evidence"][0]["stale"]
    assert engine.close_project(hub, "main", pid)["closed"]
    assert rows(hub, "steps") == steps


def test_git_state_capsule_tracks_index_and_worktree(board):
    _, cwd = board
    assert workspace.git_state_capsule(cwd) == {"is_git": False}
    git(cwd, "init", "-b", "capsule")
    source = cwd / "file with spaces.txt"
    source.write_text("baseline\n", encoding="utf-8")
    git(cwd, "add", source.name)
    unborn = workspace.git_state_capsule(cwd)
    assert unborn["head_commit"] is None and unborn["branch"] == "capsule"
    assert unborn["staged_files"] == [source.name]
    head = update_head(cwd, "baseline")
    assert not workspace.git_state_capsule(cwd)["dirty"]

    source.write_text("staged\n", encoding="utf-8")
    git(cwd, "add", source.name)
    source.write_text("unstaged\n", encoding="utf-8")
    (cwd / "new.txt").touch()
    index = cwd / ".git" / "index"
    before = index.read_bytes(), index.stat().st_mtime_ns
    capsule = workspace.git_state_capsule(cwd)
    assert capsule == {"is_git": True, "head_commit": head, "branch": "capsule", "dirty": True,
                       "staged_files": [source.name], "unstaged_files": [source.name], "untracked_files": ["new.txt"],
                       "diff_stat": capsule["diff_stat"]}
    assert capsule["diff_stat"].count(source.name) == 2 and len(capsule["diff_stat"]) <= 4000
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before
    git(cwd, "checkout", "--detach", head)
    assert workspace.git_state_capsule(cwd)["branch"] is None


def test_a_later_turn_leaves_a_check_valid_until_a_file_under_it_changes(board):
    hub, cwd = board
    git(cwd, "init", "-b", "work")
    (cwd / "code.txt").write_text("work\n", encoding="utf-8")
    git(cwd, "add", "code.txt")
    head = update_head(cwd, "work")
    store.add_seat(hub, "main", "reader", "claude", access="read")
    pid = project(hub, acceptance=["tests"])

    def settle(seat):
        turn = store.admit_turn(hub, "main", seat, project_id=pid, attempt_id="work")["turn"]
        finish(hub, turn["id"])
        return turn["id"], engine.on_turn_finished(hub, "main", turn["id"])

    work_id, work = settle("worker")
    gate = engine.run_project_gate(hub, "main", pid, criterion_id="tests", cwd=cwd,
                                   command=[sys.executable, "-c", "assert open('code.txt').read() == 'work\\n'"])
    assert gate["passed"] and gate["turn_id"] == work_id
    read_id, _ = settle("reader")
    assert engine.on_turn_finished(hub, "main", read_id)["dedup"]
    engine.record_checkpoint(hub, pid, {"next": "review"})
    saved = engine.get_project(hub, pid)
    assert saved["checkpoint"]["last_turn"]["turn_id"] == read_id
    assert saved["checkpoint"]["git_capsule"] == workspace.git_state_capsule(cwd)
    assert saved["checkpoint"]["git_capsule"]["head_commit"] == head
    assert saved["checkpoint"]["gate_summary"] == [
        {"criterion_id": "tests", "passed": True, "verified_execution": True}]
    assert not saved["gate_evidence"][0]["stale"] and engine.can_close_project(hub, pid)

    (cwd / "changed.txt").touch()
    changed_id, _ = settle("reader")
    saved = engine.get_project(hub, pid)
    assert saved["checkpoint"]["last_turn"]["turn_id"] == changed_id
    assert saved["checkpoint"]["git_capsule"]["untracked_files"] == ["changed.txt"]
    assert saved["gate_evidence"][0]["stale"] and not engine.can_close_project(hub, pid)


def test_turn_api_calls_migrate_and_deduplicate(board):
    hub, cwd = board
    legacy = hub.with_name("legacy")
    legacy.mkdir()
    with closing(sqlite3.connect(legacy / store.DB_NAME)) as db:
        db.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT)")
        for version, migration in store._MIGRATIONS[:2]:
            db.executescript(migration)
            db.execute("INSERT INTO schema_migrations VALUES (?, 'before')", (version,))
        db.execute("INSERT INTO sessions (id, title, cwd) VALUES ('old', 'Existing session', ?)", (str(cwd),))
        db.commit()

    assert not store.list_api_calls(legacy, "old")
    assert store.get_state(legacy, "old")["session"]["title"] == "Existing session"
    assert [row["version"] for row in rows(legacy, "schema_migrations")] == [v for v, _ in store._MIGRATIONS]
    first = store.record_api_call(legacy, "old", "t-1", "lead", {"response_id": "r1", "call_index": 0,
                                                                "is_first_call": True, "input_tokens": 17})
    with store.write_transaction(legacy) as db:
        updated = store.record_api_call(legacy, "old", "t-1", "lead", {"response_id": "r1", "output_tokens": 5},
                                        conn=db)
        assert updated == {**first, "output_tokens": 5}
        assert store.list_api_calls(legacy, "old", turn_id="t-1", conn=db) == [updated]
    assert first["compacted"] == 0 and first["ts"]

    def record_idless(tokens):
        return store.record_api_call(legacy, "old", "t-1", "lead", {"call_index": 1, "input_tokens": tokens})

    with ThreadPoolExecutor(max_workers=2) as threads:
        idless = list(threads.map(record_idless, [11, 12]))
    assert idless[0]["id"] == idless[1]["id"]
    store.record_api_call(legacy, "old", "t-1", "lead", {"call_index": 2})
    store.record_api_call(legacy, "old", "t-2", "lead", {"response_id": "r1"})
    assert [call["call_index"] for call in store.list_api_calls(legacy, "old", turn_id="t-1")] == [0, 1, 2]
    assert len(store.list_api_calls(legacy, "old")) == 4
    assert not store.list_api_calls(legacy, "different-session")


@pytest.mark.parametrize("receipt", ["blocked", "invalid_receipt", "in_progress", None])
def test_exit_zero_cannot_override_receipt(board, receipt):
    hub, cwd = board
    pid = project(hub, acceptance=["test"])
    turn = store.admit_turn(hub, "main", "worker", project_id=pid, attempt_id="a")["turn"]
    finish(hub, turn["id"], receipt=receipt)
    settled = engine.on_turn_finished(hub, "main", turn["id"])
    assert settled["checkpoint_version"] == 1
    assert engine.on_turn_finished(hub, "main", turn["id"])["dedup"]
    engine.record_gate_evidence(hub, pid, "test", "pytest", 0, cwd, attempt_id="a")
    assert not engine.can_close_project(hub, pid)


def test_closure_uses_latest_attempt_criterion_command_and_result(board):
    hub, cwd = board
    pid = project(hub, acceptance=[{"id": "qa", "command": "pytest"}])
    turn = store.admit_turn(hub, "main", "worker", project_id=pid, attempt_id="new")["turn"]
    finish(hub, turn["id"])
    for command, code, attempt, reason in [
        ("pytest", 0, "old", "missing_gate"), ("other test", 0, "new", "gate_mismatch"),
        ("pytest", 0, "new", "unverified_gate"), ("pytest", 2, "new", "unverified_gate"),
    ]:
        engine.record_gate_evidence(hub, pid, "qa", command, code, cwd, attempt_id=attempt)
        assert engine.close_project(hub, "main", pid)["blocking_reasons"] == [reason]
    strict = cwd / "sub"
    strict.mkdir()
    engine.record_gate_evidence(hub, pid, "qa", "pytest", 0, strict, attempt_id="new")
    assert engine.close_project(hub, "main", pid)["blocking_reasons"] == ["gate_mismatch"]


def test_time_wait_restart_and_atomic_single_admission(board):
    hub, _ = board
    pid = project(hub)
    registered = make_cont(hub, pid, condition={"fire_at": NOW + 10})
    assert make_cont(hub, pid, condition={"fire_at": NOW + 10}) == registered
    with pytest.raises(BoardError) as error:
        make_cont(hub, pid, condition={"fire_at": NOW + 12})
    assert error.value.status == 409
    assert engine.fire_due_continuations(hub, "main", NOW) == []
    assert rows(hub, "turns") == []
    with ThreadPoolExecutor(max_workers=2) as threads:
        results = list(threads.map(lambda _: engine.fire_due_continuations(hub, "main", NOW + 10), range(2)))
    assert sum(map(len, results)) == 1
    assert len(rows(hub, "turns")) == len(rows(hub, "deliveries")) == 1
    assert engine.list_continuations(hub, pid, status="fired")[0]["id"] == registered["id"]
    assert engine.get_project(hub, pid)["auto_turns_used"] == 1
    assert engine.fire_due_continuations(hub, "main", NOW + 40) == []


@pytest.mark.parametrize("busy", [False, True])
def test_recovers_existing_delivery_receipt_even_while_paused(board, busy):
    hub, _ = board
    pid = project(hub)
    row = make_cont(hub, pid)
    if busy:
        store.admit_turn(hub, "main", "worker")
    store.admit_turn(hub, "main", "worker", text=row["prompt_text"], project_id=pid,
                     from_seat=engine._SYSTEM, delivery_id=row["delivery_id"], separate=True)
    engine.pause_project(hub, pid)
    fired, = engine.fire_due_continuations(hub, "main", NOW)
    assert fired["dedup"] and fired["queued"] is busy
    assert len(rows(hub, "turn_queue")) == int(busy)
    assert len(rows(hub, "turns")) == 1
    assert engine.cancel_continuation(hub, pid, row["id"])["status"] == "fired"
    assert engine.fire_due_continuations(hub, "main", NOW) == []


def test_after_turn_self_registration_cancellation_and_checkpoint(board):
    hub, _ = board
    pid = project(hub)
    turn = store.admit_turn(hub, "main", "lead", project_id=pid)["turn"]
    keep = make_cont(hub, pid, "after_turn", {"turn_id": turn["id"]})
    cancelled = make_cont(hub, pid, "after_turn", {"turn_id": turn["id"]}, cid="c2")
    assert engine.cancel_continuation(hub, pid, cancelled["id"], actor="worker")["status"] == "cancelled"
    assert engine.on_turn_finished(hub, "main", turn["id"], now=NOW)["fired"] == []
    finish(hub, turn["id"], status="failed", receipt="failed", exit_code=1)
    settled = engine.on_turn_finished(hub, "main", turn["id"], now=NOW)
    assert [item["continuation_id"] for item in settled["fired"]] == [keep["id"]]
    assert engine.get_project(hub, pid)["checkpoint"]["failed_attempts"][0]["turn_id"] == turn["id"]
    assert engine.on_turn_finished(hub, "main", turn["id"], now=NOW)["fired"] == []


def test_external_event_persists_while_paused_and_replay_never_duplicates(board):
    hub, _ = board
    pid = project(hub)
    make_cont(hub, pid, "external_event", {"event": "training_completed", "event_id": "job-7"})
    make_cont(hub, pid, cid="alarm")
    engine.pause_project(hub, pid)
    assert engine.emit_external_event(hub, "main", "training_completed", "job-8", now=NOW)["fired"] == []
    for dedup in (False, True):
        result = engine.emit_external_event(hub, "main", "training_completed", "job-7", now=NOW)
        assert result == {"dedup": dedup, "fired": []}
    assert not rows(hub, "turns")
    engine.resume_project(hub, pid)
    results = engine.fire_due_continuations(hub, "main", NOW)
    assert {result["continuation_id"] for result in results} == {"c1", "alarm"}
    assert len(rows(hub, "turns")) == len(rows(hub, "turn_queue")) == 1
    assert engine.emit_external_event(hub, "main", "training_completed", "job-7", now=NOW)["fired"] == []
    with pytest.raises(BoardError) as error:
        engine.emit_external_event(hub, "main", "wrong", "job-7", now=NOW)
    assert error.value.status == 409


def test_explicit_event_id_reconciles_earlier_event_but_wildcard_waits(board):
    hub, _ = board
    pid = project(hub)
    assert engine.emit_external_event(hub, "main", "build", "completed", project_id=pid, now=NOW)["fired"] == []
    make_cont(hub, pid, "external_event", {"event": "build", "event_id": "completed"})
    make_cont(hub, pid, "external_event", {"event": "build"}, cid="future")
    fired, = engine.fire_due_continuations(hub, "main", NOW)
    assert fired["continuation_id"] == "c1"
    assert engine.list_continuations(hub, pid, status="pending")[0]["id"] == "future"


def test_continuation_budgets_reserve_queue_and_explain_block_once(board):
    hub, _ = board
    pid = project(hub, max_auto_turns=1, max_retries=0)
    busy = store.admit_turn(hub, "main", "worker", project_id=pid)["turn"]
    make_cont(hub, pid, condition={"fire_at": NOW, "retry_of": busy["id"]}, cid="retry")
    assert engine.fire_due_continuations(hub, "main", NOW) == []
    assert "retry budget" in engine.list_continuations(hub, pid)[0]["condition"]["blocked_reason"]
    make_cont(hub, pid)
    make_cont(hub, pid, cid="c2")
    fired, = engine.fire_due_continuations(hub, "main", NOW)
    assert fired["queued"]
    notes = [row for row in store.get_log(hub, "main") if row["kind"] == "note"]
    assert any("automatic turn budget" in row["text"] for row in notes)
    assert engine.fire_due_continuations(hub, "main", NOW + 2) == []
    assert len(rows(hub, "turn_queue")) == 1
    assert notes == [row for row in store.get_log(hub, "main") if row["kind"] == "note"]


def test_configured_project_quota_and_reset(board):
    hub, cwd = board
    store.create_session(hub, "Limited", cwd, session_id="limited", lead_harness="codex",
                         auto_cfg={"max_quota_ratio": 0.90})
    pid = engine.create_project(hub, "limited", "Finish")["id"]
    make_cont(hub, pid, seat="lead")
    adapters.record_quota(hub, "codex", "codex", {"primary": {"used_percent": 91, "resets_at": NOW + 10}})
    assert engine.fire_due_continuations(hub, "limited", NOW) == []
    assert "quota" in engine.list_continuations(hub, pid)[0]["condition"]["blocked_reason"]
    assert len(engine.fire_due_continuations(hub, "limited", NOW + 10)) == 1


def hook(argv, **kwargs):
    return {"id": "probe", "argv": [sys.executable, "-c", argv], **kwargs}


def test_hooks_human_only_environment_cap_and_reset(board, monkeypatch):
    hub, _ = board
    monkeypatch.setenv("HARNESS_EXAMPLE", "hidden")
    definitions = [hook("import os, sys; assert 'HARNESS_EXAMPLE' not in os.environ; "
                        "sys.stdout.buffer.write(b'x' * 90000)")]
    with pytest.raises(BoardError) as error:
        engine.set_health_hooks(hub, definitions, actor="lead")
    assert error.value.status == 403
    assert not (hub / "health_hooks.json").exists()
    assert engine.set_health_hooks(hub, definitions, actor=HUMAN)[0]["timeout_sec"] == 15
    result, = engine.run_health_hooks(hub)
    assert result["ok"] and result["truncated"] and len(result["output"].encode("utf-8")) == 65536
    assert result["consecutive_failures"] == 0
    assert engine.set_health_hooks(hub, [hook("print(1)", timeout_sec=90)], actor=HUMAN)[0]["timeout_sec"] == 30


def test_hook_failures_persist_disable_at_three_and_human_can_rearm(board):
    hub, _ = board
    engine.set_health_hooks(hub, [hook("raise SystemExit(3)")], actor=HUMAN)
    for count in range(1, 4):
        result, = engine.run_health_hooks(hub)
        assert result["exit_code"] == 3
        assert result["consecutive_failures"] == count
        assert result["enabled"] is (count < 3)
    result, = engine.run_health_hooks(hub)
    assert result == {"id": "probe", "enabled": False, "consecutive_failures": 3}
    engine.set_health_hooks(hub, [hook("print('fixed')")], actor=HUMAN)
    result, = engine.run_health_hooks(hub)
    assert result["ok"] and result["consecutive_failures"] == 0


def test_hook_timeout_reaps_child_and_leaves_unrelated_process_alone(board):
    hub, cwd = board
    child_pid = cwd / "child.pid"
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        code = ("import pathlib, subprocess, sys, time; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
                f"pathlib.Path({str(child_pid)!r}).write_text(str(child.pid)); time.sleep(30)")
        engine.set_health_hooks(hub, [hook(code, timeout_sec=1.5)], actor=HUMAN)
        start = time.monotonic()
        result, = engine.run_health_hooks(hub)
        assert result["timed_out"] and not result["ok"] and time.monotonic() - start < 8
        assert child_pid.exists()
        pid = int(child_pid.read_text())
        if os.name == "nt":
            assert not engine.workspace.pid_alive(pid)
        else:
            stat = Path(f"/proc/{pid}/stat")
            assert not engine.workspace.pid_alive(pid) or stat.exists() and ") Z " in stat.read_text()
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait()


def add_meta(hub, role="critic", harness="gemini-web"):
    return store.add_seat(hub, "main", role, harness, preset=role, access="read",
                          auto_policy={"meta": True, "no_relay": True, "no_trigger_meta": True})


def test_heartbeat_collect_ignores_meta_entries_and_turns_in_every_metric(board):
    hub, _ = board
    add_meta(hub)
    for text in ("Decision A", "Decision A", "Decision B"):
        store.append_entry(hub, "main", kind="pin", text=text)
    store.append_entry(hub, "main", kind="pin", from_seat="critic", state="active", text="Hidden pin")
    store.append_entry(hub, "main", kind="pin", to=["critic"], state="active", text="Hidden meta context")
    store.append_entry(hub, "main", kind="pin", state="active", text="Hidden flags", data={"no_trigger_meta": True})
    old = store.admit_turn(hub, "main", "worker")["turn"]
    finish(hub, old["id"], ended=NOW - 3601, usage={"input": 400})
    recent = store.admit_turn(hub, "main", "worker")["turn"]
    finish(hub, recent["id"], status="failed", exit_code=1, ended=NOW - 20, usage={"input": 30, "output": 5})
    meta = store.admit_turn(hub, "main", "critic")["turn"]
    finish(hub, meta["id"], ended=NOW - 5, usage={"total_tokens": 90000})
    store.admit_turn(hub, "main", "critic")
    active = store.admit_turn(hub, "main", "lead", eta_min=1)["turn"]
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET status='running', started_at=? WHERE session_id='main' AND id=?",
                   (engine._stamp(NOW - 80), active["id"]))
        db.execute("INSERT INTO turn_live_events (session_id, turn_id, ts) VALUES ('main', ?, ?)",
                   (active["id"], engine._stamp(NOW - 30)))
    adapters.record_quota(hub, "codex", "codex", {"primary": {"used_percent": 50}})
    metrics = engine.collect(hub, "main", NOW)
    assert metrics["consensus_entropy"] == pytest.approx(0.9182958)
    assert metrics["consensus_count"] == 3 and metrics["consensus_duplicates"] == 1
    assert metrics["consecutive_failures"] == 1 and metrics["tokens_1h"] == 35
    assert metrics["turns"] == [{"id": active["id"], "seat_id": "lead", "status": "running",
                                  "elapsed_sec": 80, "silence_sec": 30, "eta_sec": 60, "eta_remaining_sec": -20}]
    assert set(metrics["quotas"]) == {"OpenAI", "Anthropic", "Google"}
    assert metrics["quotas"]["OpenAI"]["used_ratio"] == .5
    assert metrics["quotas"]["Google"]["status_state"] == "unknown"


def test_quota_notices_scope_to_active_quota_harnesses_and_gemini_pool(board):
    hub, tree = board
    adapters.record_quota(hub, "agy", "agy",
                          "Gemini Models\tWeekly Limit Remaining\t49%\t2026-12-08T06:03:56Z\n"
                          "Claude and GPT models\tWeekly Limit Remaining\t0%\t2026-12-08T06:03:56Z\n")
    store.create_session(hub, "WebOnly", tree, session_id="webonly")
    store.add_seat(hub, "webonly", "lead", "gemini-web")
    adapters.record_quota(hub, "agy", "agy",
                          "Gemini Models\tWeekly Limit Remaining\t2%\t2026-12-08T06:03:56Z\n"
                          "Claude and GPT models\tWeekly Limit Remaining\t0%\t2026-12-08T06:03:56Z\n")
    web_metrics = engine.collect(hub, "webonly", NOW)
    assert web_metrics["session_quota_vendors"] == []
    assert [e["rule"] for e in engine.rules(web_metrics) if e["rule"] == "quota"] == []

    store.create_session(hub, "AgyOnly", tree, session_id="agyonly")
    store.add_seat(hub, "agyonly", "lead", "agy")
    adapters.record_quota(hub, "agy", "agy",
                          "Gemini Models\tWeekly Limit Remaining\t49%\t2026-12-08T06:03:56Z\n"
                          "Claude and GPT models\tWeekly Limit Remaining\t0%\t2026-12-08T06:03:56Z\n",
                          replace=True)
    mixed = engine.collect(hub, "agyonly", NOW)
    assert mixed["quotas"]["Google"]["used_ratio"] == pytest.approx(0.51)
    assert [e["rule"] for e in engine.rules(mixed) if e["rule"] == "quota"] == []

    adapters.record_quota(hub, "agy", "agy",
                          "Gemini Models\tWeekly Limit Remaining\t2%\t2026-12-08T06:03:56Z\n",
                          replace=True)
    low = engine.collect(hub, "agyonly", NOW)
    assert [e["scope"] for e in engine.rules(low) if e["rule"] == "quota"] == ["Google"]


def heartbeat_config(**updates):
    return {"rules": {"consensus": {"duplicates": 1}}, "notice_cooldown_sec": 60,
            "curator": {"prefer_harnesses": ["codex", "gemini-web"]},
            "critic": {"prefer_harnesses": ["gemini-web"]}, **updates}


def duplicate_consensus(hub):
    for _ in range(2):
        store.append_entry(hub, "main", kind="pin", text="Same decision")


def test_heartbeat_log_notices_cooldowns_and_meta_wake_are_independent(board):
    hub, _ = board
    duplicate_consensus(hub)
    cfg = heartbeat_config()
    first = engine.run_heartbeat_once(hub, "main", NOW, cfg=cfg)
    second = engine.run_heartbeat_once(hub, "main", NOW + 1, cfg=cfg)
    assert len(first["notices"]) == 1 and not second["notices"]
    assert first["wakes"] == second["wakes"] == []
    assert len(rows(hub, "seats")) == 2 and not rows(hub, "turns")
    third = engine.run_heartbeat_once(hub, "main", NOW + 60, cfg={**cfg, "auto_wake": True})
    wake, = third["wakes"]
    assert not third["notices"]  # the condition never went away, so it is not announced a second time
    turn = store.get_turn(hub, "main", wake["turn"]["id"])
    assert turn["harness"] == "gemini-web" and turn["timeout_sec"] == 300
    assert turn["no_relay"] and turn["no_trigger_meta"] and not turn["relay"]
    seat = next(seat for seat in rows(hub, "seats") if seat["id"] == wake["seat_id"])
    assert seat["access"] == "read" and seat["capabilities"] == []
    assert "submit_pin_diff" in seat["mcp_tools"]
    rendered, cursor, _, _ = engine.build_meta_turn_prompt(hub, "main", turn)
    request = next(row for row in store.get_log(hub, "main") if row["seq"] == cursor)
    assert rendered.strip() == request["text"] and rendered.startswith("# Consensus curator")
    assert len(rows(hub, "heartbeat_log")) == 3
    assert engine.collect(hub, "main", NOW + 61)["turns"] == []


def test_heartbeat_guard_cooldown_busy_daily_cap_quota_and_rollover(board):
    hub, _ = board
    duplicate_consensus(hub)
    cfg = heartbeat_config(auto_wake=True)
    wake, = engine.run_heartbeat_once(hub, "main", NOW, cfg=cfg)["wakes"]
    assert engine.run_heartbeat_once(hub, "main", NOW + 7200, cfg=cfg)["wakes"] == []
    finish(hub, wake["turn"]["id"])
    assert engine.run_heartbeat_once(hub, "main", NOW + 7199, cfg=cfg)["wakes"] == []
    adapters.record_quota(hub, "gemini-web", "agy", {"used_ratio": .951, "resets_at": NOW + 7300})
    assert engine.run_heartbeat_once(hub, "main", NOW + 7200, cfg=cfg)["wakes"] == []
    for hour in (3, 5, 7):
        wake, = engine.run_heartbeat_once(hub, "main", NOW + hour * 3600, cfg=cfg)["wakes"]
        finish(hub, wake["turn"]["id"], ended=NOW + hour * 3600)
    assert engine.run_heartbeat_once(hub, "main", NOW + 9 * 3600, cfg=cfg)["wakes"] == []
    assert len(engine.run_heartbeat_once(hub, "main", NOW + 12 * 3600, cfg=cfg)["wakes"]) == 1


def test_concurrent_heartbeat_ticks_share_role_guard(board):
    hub, _ = board
    duplicate_consensus(hub)
    cfg = heartbeat_config(auto_wake=True)
    with ThreadPoolExecutor(max_workers=2) as threads:
        ticks = list(threads.map(lambda _: engine.run_heartbeat_once(hub, "main", NOW, cfg=cfg), range(2)))
    assert sum(len(tick["wakes"]) for tick in ticks) == 1
    assert sum(len(tick["notices"]) for tick in ticks) == 1
    assert len(rows(hub, "turns")) == 1 and len(rows(hub, "heartbeat_log")) == 2
    guard = next(row for row in rows(hub, "meta_guards") if row["seat_role"] == "curator")
    assert guard["day_count"] == 1


def test_critical_nighttime_health_notifies_and_critic_has_four_hour_cooldown(board, monkeypatch):
    hub, _ = board
    monkeypatch.setattr(engine, "run_health_hooks", lambda _: [{"id": "probe", "ok": False, "enabled": False}])
    engine.set_health_hooks(hub, [hook("print('health')")], actor=HUMAN)
    cfg = heartbeat_config(auto_wake=True, utc_offset_min=0)
    night = NOW + 11 * 3600
    engine.run_hub_health_hooks(hub, now=night)
    tick = engine.run_heartbeat_once(hub, "main", night, cfg=cfg)
    assert tick["notices"][0]["data"]["severity"] == "critical"
    assert tick["wakes"] == []
    wake, = engine.run_heartbeat_once(hub, "main", night + 8 * 3600, cfg=cfg)["wakes"]
    assert wake["role"] == "critic"
    finish(hub, wake["turn"]["id"])
    assert engine.run_heartbeat_once(hub, "main", night + 12 * 3600 - 1, cfg=cfg)["wakes"] == []
    assert len(engine.run_heartbeat_once(hub, "main", night + 12 * 3600, cfg=cfg)["wakes"]) == 1


@pytest.mark.parametrize(("source", "replacement", "category"), [
    ("Use src/core.py", "Use src/base.py", "paths"),
    ("Send to Report.PDF", "Send to Summary.PDF", "paths"),
    ("Budget $800 per month", "Budget $900 per month", "numbers"),
    ("预算800元", "预算900元", "numbers"),
    ("Allow 20 seconds", "Allow 20 minutes", "numbers"),
    ("Due 2026-12-08", "Due 2026-12-09", "dates"),
    ("Deliver by Monday", "Deliver by Tuesday", "dates"),
    ("Due 27 December 2026", "Due 28 December 2026", "dates"),
    ("You must retain logs", "You may retain logs", "strong_constraints"),
    ("数据不得外传", "数据可以外传", "strong_constraints"),
])
def test_curator_checks_literal_categories_and_persists_ask(board, source, replacement, category):
    hub, _ = board
    original = store.append_entry(hub, "main", kind="pin", from_seat="lead", state="active", text=source)
    with pytest.raises(BoardError) as error:
        engine.process_curator_proposal(hub, "main", {"supersedes": [original["seq"]], "text": replacement})
    assert error.value.status == 409 and category in error.value.extra["violations"]
    ask = next(entry for entry in store.get_log(hub, "main") if entry["seq"] == error.value.extra["ask_seq"])
    assert ask["kind"] == "ask" and ask["to"] == [HUMAN] and ask["seq"] == error.value.extra["ask_seq"]
    assert store.get_log(hub, "main")[0]["state"] == "active"


def test_curator_human_pin_and_valid_read_only_proposal(board):
    hub, _ = board
    human = store.append_entry(hub, "main", kind="pin", text="Important rule")
    with pytest.raises(BoardError) as error:
        engine.process_curator_proposal(hub, "main", {"supersedes": [human["seq"]], "text": human["text"]})
    assert error.value.extra["violations"] == ["human_pinned"]
    accepted = store.append_entry(hub, "main", kind="pin", from_seat="worker", text="Approved decision")
    store.mark_entry(hub, "main", accepted["seq"], "accept", from_seat=HUMAN)
    with pytest.raises(BoardError) as error:
        engine.process_curator_proposal(hub, "main", {"supersedes": [accepted["seq"]], "text": accepted["text"]})
    assert error.value.extra["violations"] == ["human_pinned"]
    one = store.append_entry(hub, "main", kind="pin", from_seat="lead", state="active", text="Use src/a.py")
    two = store.append_entry(hub, "main", kind="pin", from_seat="lead", state="active", text="Budget 10 days")
    proposed = engine.process_curator_proposal(hub, "main", {"supersedes": [one["seq"], two["seq"]],
                                                           "text": "Use src/a.py. Budget 10 days."})
    assert proposed["kind"] == "meta_report" and proposed["to"] == ["lead"]
    assert proposed["data"]["supersedes"] == [one["seq"], two["seq"]]
    assert all(entry["state"] == "active" for entry in store.get_state(hub, "main")["pins"])


def test_critic_silent_limits_escalation_and_idempotent_settlement(board):
    hub, _ = board
    assert engine.process_critic_report(hub, "main", {"status": "ok"}) is None
    assert not store.get_log(hub, "main")
    for bad in ({"text": "\n".join(["line"] * 11)}, {"proposals": ["a", "b", "c"]}):
        with pytest.raises(BoardError):
            engine.process_critic_report(hub, "main", bad)
    add_meta(hub)
    turn = store.admit_turn(hub, "main", "critic")["turn"]
    finish(hub, turn["id"])
    output = {"text": "Check copyright and billing.",
              "proposals": [{"text": "Pick a palette.", "category": "taste"}]}
    result = engine.on_turn_finished(hub, "main", turn["id"], output=json.dumps(output))
    assert result["meta_report"]["kind"] == "meta_report"
    assert result["meta_report"]["data"]["topics_requiring_human"] == ["budget", "legal", "taste"]
    assert result["fired"] == []
    assert engine.on_turn_finished(hub, "main", turn["id"], output=output)["dedup"]
    ask, report = store.get_log(hub, "main")
    assert ask["kind"] == "ask" and report["kind"] == "meta_report"
    assert report["to"] == [HUMAN] and report["re"] == ask["seq"]
    assert report["data"]["propose"]["action"] == {
        "method": "POST", "path": "/entries", "body": {"kind": "note", "to": ["lead"], "text": report["text"],
                                                       "re": ask["seq"]}}


def test_verified_gate_records_exit_and_the_latest_run_decides_closure(board):
    hub, cwd = board
    pid = project(hub, acceptance=["tests"])
    turn = store.admit_turn(hub, "main", "worker", project_id=pid, attempt_id="a1")["turn"]
    finish(hub, turn["id"])
    engine.on_turn_finished(hub, "main", turn["id"])

    def run(code, **kwargs):
        return engine.run_project_gate(hub, "main", pid, criterion_id="tests", cwd=cwd,
                                       command=[sys.executable, "-c", code], **kwargs)

    failed = run("print('failed'); raise SystemExit(7)")
    assert failed["exit_code"] == 7 and "failed" in failed["output_tail"]
    assert engine.close_project(hub, "main", pid)["blocking_reasons"] == ["failed_gate"]
    timeout = run("import time; time.sleep(5)", timeout_sec=.2)
    assert timeout["timed_out"] and not timeout["passed"]
    verified = run("print('x' * 70000); print('tail')")
    assert verified["passed"] and verified["attempt_id"] == "a1" and verified["turn_id"] == turn["id"]
    assert verified["output_tail"].rstrip().endswith("tail") and len(verified["output_tail"]) <= 65536
    assert engine.can_close_project(hub, pid)
    assert engine.close_project(hub, "main", pid)["status"] == "completed"
    assert engine.close_project(hub, "main", pid)["closed"]


def test_a_gate_that_writes_to_the_workspace_can_pass_and_uses_the_step_after_it_runs(board):
    hub, cwd = board
    pid = project(hub, acceptance=["tests"])
    gate = engine.run_project_gate(hub, "main", pid, criterion_id="tests", cwd=cwd, command=[
        sys.executable, "-c", "from pathlib import Path; Path('logic.txt').write_text('after'); print('wrote file')"])
    changed, = rows(hub, "step_files")
    assert changed["path"] == str((cwd / "logic.txt").resolve())
    assert gate["input_manifest"] == {"cwd": str(cwd.resolve()), "step": changed["step_n"]}
    assert gate["exit_code"] == 0 and "wrote file" in gate["output_tail"]
    assert gate["verified_execution"] and gate["passed"] and not gate["stale"]
    assert engine.is_gate_valid(hub, gate["id"])
    assert engine.close_project(hub, "main", pid)["closed"]


def test_close_probes_for_hand_edits_and_only_changes_under_the_gate_cwd_make_it_stale(board):
    hub, cwd = board
    scope, sibling = cwd / "parts", cwd / "parts-extra"
    scope.mkdir()
    sibling.mkdir()
    source = scope / "logic.txt"
    source.write_text("before", encoding="utf-8")
    pid = project(hub, acceptance=[{"id": "tests", "cwd": scope.name}])
    engine.record_checkpoint(hub, pid, {"next": "Review the checked files"})
    gate = engine.run_project_gate(hub, "main", pid, criterion_id="tests", cwd=scope, command="exit 0")
    (sibling / "logic.txt").write_text("elsewhere", encoding="utf-8")
    workspace.probe(hub, "main")
    assert engine.is_gate_valid(hub, gate["id"])
    count = len(rows(hub, "steps"))
    source.write_text("changed after the check", encoding="utf-8")
    assert len(rows(hub, "steps")) == count
    assert engine.close_project(hub, "main", pid)["blocking_reasons"] == ["stale_inputs"]
    assert len(rows(hub, "steps")) > count
    saved = engine.get_project(hub, pid)
    assert saved["gate_evidence"][0]["stale"] and saved["checkpoint"]["stale"]
    assert not engine.is_gate_valid(hub, gate["id"])


def test_failed_turn_blocks_closure_and_force_is_explicit(board):
    hub, cwd = board
    pid = project(hub, acceptance=["test"])
    turn = store.admit_turn(hub, "main", "worker", project_id=pid, attempt_id="a")["turn"]
    finish(hub, turn["id"], status="failed", receipt="failed", exit_code=7)
    engine.record_gate_evidence(hub, pid, "test", "echo done", 0, cwd, attempt_id="a")
    refused = engine.close_project(hub, "main", pid)
    assert not refused["closed"] and refused["blocking_reasons"] == ["failed_turn", "unverified_gate"]
    forced = engine.close_project(hub, "main", pid, force=True)
    assert forced["forced"] and forced["status"] == "completed"
    assert engine.close_project(hub, "main", pid) == forced


def test_command_text_gate_can_close_a_gate_only_project(board):
    hub, cwd = board
    pid = project(hub, acceptance=[{"id": "smoke", "command": "exit 0"}])
    gate = engine.run_project_gate(hub, "main", pid, criterion_id="smoke", command="exit 0", cwd=cwd)
    assert gate["exit_code"] == 0 and gate["passed"] and gate["verified_execution"]
    assert engine.close_project(hub, "main", pid)["closed"]


def test_pause_resume_reclaims_continuation_delivery_once(board, monkeypatch):
    hub, _ = board
    launched = []
    monkeypatch.setattr(runner, "spawn_admitted", lambda _root, sid, result: launched.append((sid, result)))
    pid = project(hub)
    busy = store.admit_turn(hub, "main", "worker")["turn"]
    continuation = make_cont(hub, pid)
    queued, = engine.fire_due_continuations(hub, "main", NOW)
    assert queued["queued_item"]["delivery_id"] == continuation["delivery_id"]
    engine.pause_project(hub, pid)
    finish(hub, busy["id"])
    assert engine.reconcile_paused_queues(hub, "main") == []
    assert store.get_queue(hub, "main", "worker")[0]["blocked_reason"] == "project_paused"
    promoted, = engine.resume_project(hub, pid)["promoted"]
    assert launched == [("main", promoted)] and not store.get_queue(hub, "main", "worker")
    assert promoted["turn"]["delivery_id"] == continuation["delivery_id"]
    retried = store.admit_turn(hub, "main", "worker", delivery_id=continuation["delivery_id"])
    assert retried["dedup"] and retried["turn"]["id"] == promoted["turn"]["id"]
    assert engine.fire_due_continuations(hub, "main", NOW + 10) == []


def test_quota_guard_covers_dispatch_retry_wake_and_queue_promotion(board, monkeypatch):
    hub, _ = board
    monkeypatch.setenv("HARNESS_HUB_DIR", str(hub))
    monkeypatch.setattr(runner, "spawn_admitted", lambda *_: None)
    pid = project(hub, max_quota_ratio=.9)
    busy = store.admit_turn(hub, "main", "worker")["turn"]
    store.admit_turn(hub, "main", "worker", text="queued", from_seat="lead", project_id=pid,
                     delivery_id="queued-1")
    adapters.record_quota(hub, "claude", "claude", {"utilization": .9})
    with pytest.raises(BoardError) as error:
        store.admit_turn(hub, "main", "worker", from_seat="lead", project_id=pid)
    assert error.value.extra["blocked_reason"] == "quota_exceeded"
    assert engine.get_project(hub, pid)["blocked_reason"] == "quota_exceeded"
    assert store.admit_turn(hub, "main", "worker", retry_of=busy["id"], project_id=pid)["blocked_reason"] == "quota_exceeded"
    with store.write_transaction(hub) as db:
        db.execute("INSERT INTO wakes (session_id,seat_id,project_id,fire_at,text,status,delivery_id) "
                   "VALUES ('main','worker',?,?,'wake','pending','wake:guard')", (pid, time.time() - 30))
    assert facade.fire_due_wakes("main") == []
    assert rows(hub, "wakes")[0]["status"] == "pending"
    assert rows(hub, "wakes")[0]["blocked_reason"] == "quota_exceeded"
    finish(hub, busy["id"])
    assert engine.reconcile_paused_queues(hub, "main") == []
    assert store.get_queue(hub, "main", "worker")[0]["blocked_reason"] == "quota_exceeded"
    adapters.record_quota(hub, "claude", "claude", {"utilization": .1})
    promoted, = engine.fire_due_continuations(hub, "main", NOW)
    assert promoted["turn"]["delivery_id"] == "queued-1"
    assert len(facade.fire_due_wakes("main")) == 1
    assert rows(hub, "wakes")[0]["status"] == "fired" and rows(hub, "wakes")[0]["blocked_reason"] is None


def test_hub_health_hooks_claim_interval_once_across_sessions(board):
    hub, cwd = board
    store.create_session(hub, "Other", cwd, session_id="other")
    engine.set_health_hooks(hub, [hook("raise SystemExit(4)")], actor=HUMAN)
    assert engine.run_heartbeat_once(hub, "main", NOW)["metrics"]["health_hooks"] == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: engine.run_hub_health_hooks(hub, now=NOW), range(2)))
    assert sum(map(len, results)) == 1
    for sid in ("main", "other"):
        tick = engine.run_heartbeat_once(hub, sid, NOW + 1)
        assert tick["metrics"]["health_hooks"][0]["consecutive_failures"] == 1
        assert any(event["rule"] == "health_hook" for event in tick["events"])
    assert engine.run_hub_health_hooks(hub, now=NOW + 59) == []
    assert engine.run_hub_health_hooks(hub, now=NOW + 60)[0]["consecutive_failures"] == 2


def test_meta_tool_evidence_and_invalid_stdout_share_settlement(board):
    hub, _ = board
    add_meta(hub, role="curator")
    add_meta(hub)
    pin = store.append_entry(hub, "main", kind="pin", from_seat="lead", text="Review status", state="active")
    curator = store.admit_turn(hub, "main", "curator")["turn"]
    with store.write_transaction(hub) as db:
        db.execute("INSERT INTO settle_effects VALUES (?,?,?,?,?,?,?)",
                   ("main", curator["id"], "mcp:submit_pin_diff", "submit_pin_diff", "done",
                    store.dumps({"add": ["Review status next"], "remove": [pin["seq"]]}), engine._stamp(NOW)))
    finish(hub, curator["id"])
    report = engine.on_turn_finished(hub, "main", curator["id"], output="not JSON")["meta_report"]
    assert report["data"]["supersedes"] == [pin["seq"]]
    critic = store.admit_turn(hub, "main", "critic")["turn"]
    store.append_entry(hub, "main", kind="note", from_seat="critic", text="Review the budget.",
                       data={"turn": critic["id"], "critique": True})
    finish(hub, critic["id"])
    assert engine.on_turn_finished(hub, "main", critic["id"])["meta_report"]["to"] == [HUMAN]
    invalid = store.admit_turn(hub, "main", "critic")["turn"]
    finish(hub, invalid["id"])
    result = engine.on_turn_finished(hub, "main", invalid["id"], output="resovle")
    assert result["error"]["message"] == "meta output must be JSON" and HUMAN in result["error_entry"]["to"]
    assert engine.on_turn_finished(hub, "main", invalid["id"])["error_entry"] == result["error_entry"]


@pytest.mark.parametrize(("seat", "model", "text", "threshold"), [
    ("worker", "sonnet", "verify output", 2), ("lead", None, "F4 deliverable", 1),
    ("lead", None, "aesthetic review", 1), ("lead", "gpt-6-luna", None, 1),
    ("worker", "hydrogen", None, 1),
])
def test_heartbeat_stop_loss_thresholds(board, seat, model, text, threshold):
    hub, _ = board
    for attempt in range(1, threshold + 1):
        turn = store.admit_turn(hub, "main", seat, model=model, text=text)["turn"]
        finish(hub, turn["id"], receipt="blocked", ended=NOW + attempt)
        metrics = engine.collect(hub, "main", NOW + attempt)
        assert metrics["fail_streak"]["threshold"] == threshold
        assert any(event["rule"] == "fail_streak" for event in engine.rules(metrics)) is (attempt == threshold)
    other = store.admit_turn(hub, "main", "worker" if seat == "lead" else "lead")["turn"]
    finish(hub, other["id"], status="failed", exit_code=1, ended=NOW + 10)
    assert engine.collect(hub, "main", NOW + 10)["fail_streak"]["count"] == 1


def test_heartbeat_reports_only_silence_past_ninety_seconds(board):
    hub, _ = board
    turn = store.admit_turn(hub, "main", "lead")["turn"]
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET status='running', started_at=? WHERE id=?", (engine._stamp(NOW - 120), turn["id"]))
        db.execute("INSERT INTO turn_live_events (session_id,turn_id,ts) VALUES ('main',?,?)",
                   (turn["id"], engine._stamp(NOW - 90)))
    assert not engine.rules(engine.collect(hub, "main", NOW))
    event, = engine.rules(engine.collect(hub, "main", NOW + 1))
    assert (event["rule"], event["scope"], event["role"]) == ("turn_silence", turn["id"], None)


def test_effect_admission_concurrency_cap_and_notice_tiers(board):
    hub, _ = board
    store.add_seat(hub, "main", "w2", "claude")
    store.add_seat(hub, "main", "w3", "codex")
    with store.write_transaction(hub) as db:
        db.execute("UPDATE sessions SET auto_cfg_json=? WHERE id='main'",
                   (store.dumps({"max_concurrent_workers": 2}),))

    ordinary = store.admit_turn(hub, "main", "worker", from_seat="lead", text="safe task")
    assert ordinary["turn"]["seat_id"] == "worker" and not ordinary.get("approval_pending")
    risky = store.admit_turn(hub, "main", "worker", from_seat="lead", text="publish release",
                             effect_tier="external_side_effect")
    assert risky["approval_pending"] and risky["approval"]["payload"]["effect_tier"] == "external_side_effect"

    second = store.admit_turn(hub, "main", "w2", from_seat="lead", text="second task")
    assert second["turn"]["seat_id"] == "w2"
    third = store.admit_turn(hub, "main", "w3", from_seat="lead", text="third task")
    assert third["queued"] and third["queued_item"]["blocked_reason"] == "concurrency_limit"

    quiet_tick = engine.run_heartbeat_once(
        hub, "main", datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc).timestamp(),
        cfg={"quiet_hours": [22, 7], "utc_offset_min": 0, "notice_cooldown_sec": 0,
             "rules": {"turn_silence": {"tier": "os_tray_alert"}}})
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET status='running', started_at=? WHERE id=?",
                   (engine._stamp(datetime(2026, 12, 1, 22, 50, tzinfo=timezone.utc).timestamp()), ordinary["turn"]["id"]))
    quiet_tick = engine.run_heartbeat_once(
        hub, "main", datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc).timestamp(),
        cfg={"quiet_hours": [22, 7], "utc_offset_min": 0, "notice_cooldown_sec": 0,
             "rules": {"turn_silence": {"tier": "os_tray_alert"}}})
    assert any(n["data"]["tier"] == "os_tray_alert" and n["data"]["quiet_suppressed"] for n in quiet_tick["notices"])

