from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from harness import adapters, engine, store
from harness.contracts import BoardError, HUMAN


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


def test_gate_bytes_are_rechecked_without_probe_and_evidence_is_immutable(board):
    hub, cwd = board
    pid = project(hub, acceptance=[{"id": "tests", "command": "pytest"}])
    source = cwd / "logic.py"
    source.write_text("alpha", encoding="utf-8")
    snapshot = engine.capture_gate_inputs(hub, cwd)
    gate = engine.record_gate_evidence(hub, pid, "tests", "pytest", 0, cwd, evidence_id="g1", **snapshot)
    assert engine.is_gate_valid(hub, gate["id"])
    assert engine.can_close_project(hub, pid)
    assert engine.record_gate_evidence(hub, pid, "tests", "pytest", 0, cwd, evidence_id="g1", **snapshot) == gate
    original = source.stat()
    source.write_text("omega", encoding="utf-8")
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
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


def test_git_gate_binds_head_index_and_workspace(board):
    hub, cwd = board

    def git(*args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()

    def update_head(message):
        tree = git("write-tree")
        identity = "Engine <engine@example.invalid> 1796126400 +0000"
        raw = f"tree {tree}\nauthor {identity}\ncommitter {identity}\n\n{message}\n"
        object_id = subprocess.run(
            ["git", "-C", str(cwd), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=raw.encode("ascii"), check=True, capture_output=True).stdout.decode().strip()
        git("update-ref", "HEAD", object_id)

    git("init")
    source = cwd / "a.py"
    source.write_text("1", encoding="utf-8")
    git("add", "a.py")
    update_head("base")
    pid = project(hub)
    gate = engine.record_gate_evidence(hub, pid, "c", "test", 0, cwd)
    assert gate["git_commit"] == git("rev-parse", "HEAD")
    source.write_text("2", encoding="utf-8")
    git("add", "a.py")
    source.write_text("1", encoding="utf-8")
    assert not engine.is_gate_valid(hub, gate["id"])
    git("reset", "HEAD", "--", "a.py")
    assert engine.is_gate_valid(hub, gate["id"])
    update_head("new head")
    assert not engine.is_gate_valid(hub, gate["id"])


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
    for command, code, attempt, expected in [
        ("pytest", 0, "old", False), ("other test", 0, "new", False),
        ("pytest", 0, "new", True), ("pytest", 2, "new", False), ("pytest", 0, "new", True),
    ]:
        engine.record_gate_evidence(hub, pid, "qa", command, code, cwd, attempt_id=attempt)
        assert engine.can_close_project(hub, pid) is expected
    strict = cwd / "sub"
    strict.mkdir()
    engine.record_gate_evidence(hub, pid, "qa", "pytest", 0, strict, attempt_id="new")
    assert not engine.can_close_project(hub, pid)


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


def heartbeat_config(**updates):
    return {"consensus_duplicates": 1, "notice_cooldown_sec": 60,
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
    assert len(third["notices"]) == 1
    turn = store.get_turn(hub, "main", wake["turn"]["id"])
    assert turn["harness"] == "gemini-web" and turn["timeout_sec"] == 300
    assert turn["no_relay"] and turn["no_trigger_meta"] and not turn["relay"]
    seat = next(seat for seat in rows(hub, "seats") if seat["id"] == wake["seat_id"])
    assert seat["access"] == "read" and seat["capabilities"] == seat["mcp_tools"] == []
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
    cfg = heartbeat_config(auto_wake=True, utc_offset_min=0)
    night = NOW + 11 * 3600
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
    ask = store.get_log(hub, "main")[-1]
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
    assert proposed["data"]["propose"]["supersedes"] == [one["seq"], two["seq"]]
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
    assert [entry["kind"] for entry in store.get_log(hub, "main")] == ["meta_report", "ask"]
