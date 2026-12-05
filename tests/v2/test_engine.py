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

from ameharness import adapters, admission, engine, mail, store, work, workspace
from ameharness.contracts import BoardError, HUMAN


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def board(tmp_path_factory, monkeypatch):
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
    # The heartbeat tests observe admission and set the outcome themselves.
    monkeypatch.setattr(work, "launch", lambda root, sid, started: None)
    monkeypatch.setattr(work, "start_jobs", lambda root: None)
    return hub, cwd


def rows(hub, table):
    with store._read_snapshot(hub) as db:
        return [store.row_dict(row) for row in db.execute(f"SELECT * FROM {table}")]


def admitted_turn(hub, seat, *, model=None, text=None):
    with store.write_transaction(hub) as db:
        if model is not None:
            db.execute("UPDATE seats SET model=? WHERE session_id='main' AND id=?", (model, seat))
        sender = engine._SYSTEM if seat in ("curator", "critic") else HUMAN
        seq = mail.send(db, hub, "main", sender=sender, to=seat, text=text)
        started = admission.admit(db, hub, "main")
        item, = started
        assert item["seqs"] == [seq]
        return store.get_turn(hub, "main", item["turn_id"], conn=db)


def finish(hub, turn_id, *, status="done", exit_code=0, ended=NOW, usage=None):
    with store.write_transaction(hub) as db:
        mail.finish(db, hub, "main", turn_id=turn_id, died=False)
        turn = store.get_turn(hub, "main", turn_id, conn=db)
        db.execute("UPDATE turns SET status=?, ended_at=?, exit_code=?, usage_json=? "
                   "WHERE session_id='main' AND id=?",
                   (status, engine._stamp(ended), exit_code,
                    store.dumps(usage or {}), turn_id))
        db.execute("UPDATE seats SET running_turn=NULL WHERE session_id='main' AND id=? AND running_turn=?",
                   (turn["seat_id"], turn_id))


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
            assert not workspace.pid_alive(pid)
        else:
            stat = Path(f"/proc/{pid}/stat")
            assert not workspace.pid_alive(pid) or stat.exists() and ") Z " in stat.read_text()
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
    old = admitted_turn(hub, "worker")
    finish(hub, old["id"], ended=NOW - 3601, usage={"input": 400})
    recent = admitted_turn(hub, "worker")
    finish(hub, recent["id"], status="failed", exit_code=1, ended=NOW - 20, usage={"input": 30, "output": 5})
    meta = admitted_turn(hub, "critic")
    finish(hub, meta["id"], ended=NOW - 5, usage={"total_tokens": 90000})
    admitted_turn(hub, "critic")
    active = admitted_turn(hub, "lead")
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET status='running', started_at=?, eta_min=1 WHERE session_id='main' AND id=?",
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


def test_heartbeat_log_notices_cooldowns_and_meta_wake_are_independent(board, monkeypatch):
    hub, _ = board
    launched = []
    monkeypatch.setattr(work, "launch", lambda root, sid, started: launched.extend(started))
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
    assert turn["harness"] == "gemini-web" and turn["fresh"] and turn["order_name"] is None
    assert turn["trigger_from"] == engine._SYSTEM and turn["drained"] == [turn["trigger_seq"]]
    assert turn["no_relay"] and turn["no_trigger_meta"] and not turn["relay"]
    seat = next(seat for seat in rows(hub, "seats") if seat["id"] == wake["seat_id"])
    assert seat["access"] == "read" and seat["capabilities"] == []
    from ameharness import mcp_bridge

    token = mcp_bridge.issue_turn_token(hub, "main", seat["id"], turn["id"])
    assert "submit_pin_diff" in mcp_bridge.verify_turn_token(hub, token)["allowed_tools"]
    rendered, cursor, _, _ = engine.build_meta_turn_prompt(hub, "main", turn)
    request = next(row for row in store.get_log(hub, "main") if row["seq"] == cursor)
    assert rendered.strip() == request["text"] and rendered.startswith("# Consensus curator")
    assert [item["turn_id"] for item in launched] == [turn["id"]]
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
    turn = admitted_turn(hub, "critic")
    finish(hub, turn["id"])
    output = {"text": "Check copyright and billing.",
              "proposals": [{"text": "Pick a palette.", "category": "taste"}]}
    result = engine.on_turn_finished(hub, "main", turn["id"], output=json.dumps(output))
    assert result["meta_report"]["kind"] == "meta_report"
    assert result["meta_report"]["data"]["topics_requiring_human"] == ["budget", "legal", "taste"]
    assert engine.on_turn_finished(hub, "main", turn["id"], output=output)["dedup"]
    ask, report = [entry for entry in store.get_log(hub, "main") if entry["seq"] != turn["trigger"]]
    assert ask["kind"] == "ask" and report["kind"] == "meta_report"
    assert report["to"] == [HUMAN] and report["re"] == ask["seq"]
    assert report["data"]["propose"]["action"] == {
        "method": "POST", "path": "/entries", "body": {"kind": "note", "to": ["lead"], "text": report["text"],
                                                       "re": ask["seq"]}}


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
    curator = admitted_turn(hub, "curator")
    with store.write_transaction(hub) as db:
        db.execute("INSERT INTO settle_effects VALUES (?,?,?,?,?,?,?)",
                   ("main", curator["id"], "mcp:submit_pin_diff", "submit_pin_diff", "done",
                    store.dumps({"add": ["Review status next"], "remove": [pin["seq"]]}), engine._stamp(NOW)))
    finish(hub, curator["id"])
    report = engine.on_turn_finished(hub, "main", curator["id"], output="not JSON")["meta_report"]
    assert report["data"]["supersedes"] == [pin["seq"]]
    critic = admitted_turn(hub, "critic")
    store.append_entry(hub, "main", kind="note", from_seat="critic", text="Review the budget.",
                       data={"turn": critic["id"], "critique": True})
    finish(hub, critic["id"])
    assert engine.on_turn_finished(hub, "main", critic["id"])["meta_report"]["to"] == [HUMAN]
    invalid = admitted_turn(hub, "critic")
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
        turn = admitted_turn(hub, seat, model=model, text=text)
        finish(hub, turn["id"], status="failed", exit_code=1, ended=NOW + attempt)
        metrics = engine.collect(hub, "main", NOW + attempt)
        assert metrics["fail_streak"]["threshold"] == threshold
        assert any(event["rule"] == "fail_streak" for event in engine.rules(metrics)) is (attempt == threshold)
    other = admitted_turn(hub, "worker" if seat == "lead" else "lead")
    finish(hub, other["id"], status="failed", exit_code=1, ended=NOW + 10)
    assert engine.collect(hub, "main", NOW + 10)["fail_streak"]["count"] == 1


def test_heartbeat_reports_only_silence_past_ninety_seconds(board):
    hub, _ = board
    turn = admitted_turn(hub, "lead")
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET status='running', started_at=? WHERE id=?", (engine._stamp(NOW - 120), turn["id"]))
        db.execute("INSERT INTO turn_live_events (session_id,turn_id,ts) VALUES ('main',?,?)",
                   (turn["id"], engine._stamp(NOW - 90)))
    assert not engine.rules(engine.collect(hub, "main", NOW))
    event, = engine.rules(engine.collect(hub, "main", NOW + 1))
    assert (event["rule"], event["scope"], event["role"]) == ("turn_silence", turn["id"], None)


def test_heartbeat_quiet_hours_preserve_notice_tier(board):
    hub, _ = board
    turn = admitted_turn(hub, "worker")
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET status='running', started_at=? WHERE id=?",
                   (engine._stamp(datetime(2026, 12, 1, 22, 50, tzinfo=timezone.utc).timestamp()), turn["id"]))
    quiet_tick = engine.run_heartbeat_once(
        hub, "main", datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc).timestamp(),
        cfg={"quiet_hours": [22, 7], "utc_offset_min": 0, "notice_cooldown_sec": 0,
             "rules": {"turn_silence": {"tier": "os_tray_alert"}}})
    assert any(n["data"]["tier"] == "os_tray_alert" and n["data"]["quiet_suppressed"] for n in quiet_tick["notices"])
