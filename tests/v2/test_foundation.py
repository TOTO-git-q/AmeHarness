"""Wave A contract tests with isolated hubs and deterministic CLI fixtures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

import pytest

from ameharness import adapters, config, contracts, evidence, facade, files, inbox, markers, store, workspace


@pytest.fixture
def tmp_path():
    # Inherit the designated Windows temp root's ACL so a restricted test process
    # and its children can both access the directory.
    root = Path(tempfile.gettempdir()).resolve()
    directory = root / f"wave-a-{uuid4().hex[:10]}"
    directory.mkdir()
    try:
        yield directory
    finally:
        resolved = directory.resolve()
        if resolved == directory and resolved.parent == root:
            shutil.rmtree(config.native_path(resolved, force=True))


@pytest.fixture
def foundation(tmp_path):
    hub = tmp_path / "hub"
    tree = tmp_path / "project"
    tree.mkdir()
    store.create_session(hub, "Foundation", tree, session_id="session", lead_harness="codex")
    store.add_seat(hub, "session", "worker", "agy", model="default", effort="low")
    return hub, tree, "session"


def rows(hub, sql, args=()):
    with closing(store.connect(hub)) as conn:
        return [dict(row) for row in conn.execute(sql, args)]


@pytest.mark.parametrize(("version", "mode"), [
    ((3, 44, 5), "WAL"), ((3, 44, 6), "WAL"), ((3, 45, 0), "DELETE"), ((3, 49, 1), "DELETE"),
    ((3, 50, 6), "DELETE"), ((3, 50, 7), "WAL"), ((3, 50, 20), "WAL"), ((3, 51, 0), "DELETE"),
    ((3, 51, 2), "DELETE"), ((3, 51, 3), "WAL"), ((3, 52, 0), "WAL"),
])
def test_journal_policy(version, mode):
    assert store.journal_mode_for_runtime(version) == mode


def test_schema_and_runtime_pragmas(tmp_path):
    expected = set("""
        schema_migrations sessions seats entries turns settle_effects turn_queue deliveries wakes inbox_requests
        workspace_locks workspace_waiters steps step_files file_manifest projects continuations gate_evidence quotas
        cli_caps heartbeat_log meta_guards turn_tokens approvals browser_instances browser_bindings subtasks
        subtask_events subtask_conflicts turn_live_events turn_api_calls
    """.split())
    with closing(store.connect(tmp_path)) as conn:
        assert conn.isolation_level is None
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == config.dflt("server", "hub_wait_sec") * 1000
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].upper() == store.journal_mode_for_runtime()
        assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                           "AND name NOT LIKE 'sqlite_%'")} == expected
        assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' "
                                           "AND name LIKE 'idx_%'")} == {
            "idx_turns_inflight", "idx_queue_delivery", "idx_wakes_due", "idx_subtask_event_dedup", "idx_live_seq",
            "idx_step_files_path", "idx_step_files_step"}
        assert {r[1] for r in conn.execute("PRAGMA table_info(file_manifest)")} == {
            "session_id", "path", "size", "mtime_ns", "sha", "hash_digest", "generation"}
        assert [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == [
            version for version, _ in store._MIGRATIONS]
    assert store.db_runtime_info() == {
        "sqlite_version": sqlite3.sqlite_version, "journal_mode": store.journal_mode_for_runtime(),
        "synchronous": "FULL", "wal_bug_mitigated": store.journal_mode_for_runtime() == "DELETE"}


def test_an_atomic_write_retries_two_permission_errors_before_publishing(tmp_path, monkeypatch):
    path = tmp_path / "output.txt"
    replace = os.replace
    attempted = []

    def briefly_locked(source, destination):
        attempted.append(destination)
        if len(attempted) <= 2:
            raise PermissionError("destination is open")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", briefly_locked)
    config.atomic_write(path, b"published")
    assert attempted == [path, path, path]
    assert path.read_bytes() == b"published"
    assert list(tmp_path.iterdir()) == [path]


def test_simultaneous_process_bootstrap(tmp_path):
    code = ("from contextlib import closing\nfrom ameharness import store\nimport sys\n"
            "with closing(store.connect(sys.argv[1])) as c:\n"
            " print(c.execute('SELECT COUNT(*) FROM schema_migrations').fetchone()[0])\n")
    procs = [subprocess.Popen([sys.executable, "-B", "-c", code, str(tmp_path)],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for _ in range(5)]
    try:
        for proc in procs:
            output, _ = proc.communicate(timeout=30)
            assert (proc.returncode, output.strip()) == (0, str(len(store._MIGRATIONS)))
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    assert len(rows(tmp_path, "SELECT * FROM schema_migrations")) == len(store._MIGRATIONS)


def test_v1_migration_preserves_existing_gate_without_verifying_it(tmp_path):
    path = tmp_path / store.DB_NAME
    with closing(sqlite3.connect(path)) as db:
        db.executescript(store._SCHEMA_V1)
        db.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT)")
        db.execute("INSERT INTO schema_migrations VALUES (1, ?)", (contracts.now_iso(),))
        db.execute("INSERT INTO gate_evidence (id,command,exit_code,passed) VALUES ('legacy','pytest',0,1)")
        db.commit()
    assert rows(tmp_path, "SELECT id,command,verified_execution,checkpoint_version FROM gate_evidence") == [
        {"id": "legacy", "command": "pytest", "verified_execution": 0, "checkpoint_version": None}]


def test_wal_and_online_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "journal_mode_for_runtime", lambda: "WAL")
    src, dst = tmp_path / "src", tmp_path / "dst"
    with closing(store.connect(src)) as live:
        assert live.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        with store.write_transaction(src, conn=None) as conn:
            store.create_session(src, "Live WAL", tmp_path, session_id="wal", conn=conn)
        assert (src / "harness.db-wal").exists()
        assert store.backup_hub_db(src, dst) == dst / "harness.db"
        assert store.get_state(dst, "wal")["session"]["title"] == "Live WAL"
        assert live.execute("PRAGMA wal_checkpoint").fetchone()[0] == 0
    with pytest.raises(ValueError):
        store.backup_hub_db(src, src)


def test_defaults_and_adapter_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_HUB_DIR", str(tmp_path))
    (tmp_path / "defaults.json").write_text('{"auto":{"max_hops":3},"probe":{"ignore":null}}', encoding="utf-8-sig")
    (tmp_path / "adapters.json").write_text('{"agy":{"label":"local","timeout_sec":null}}', encoding="utf-8")
    assert config.hub() == tmp_path
    assert config.load_defaults()["auto"] == {"relay": True, "max_hops": 3}
    assert "ignore" not in config.load_defaults()["probe"]
    load = adapters.load_adapters()
    assert load["agy"]["label"] == "local"
    assert "timeout_sec" not in load["agy"]
    assert load["agy"]["parser"] == "agy-stream"
    assert adapters.needs_ws_lock(load["claude"], {"access": "coord"})
    assert not adapters.needs_ws_lock(load["codex"], {"access": "read"})


def test_post_commit_projection_rollback_and_repair(foundation):
    hub, _, sid = foundation
    directory = config.session_dir(hub, sid)
    log = directory / "log.jsonl"
    with closing(store.connect(hub)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        item = store.append_entry(hub, sid, kind="worklog", text="immutable", data={"a": 1}, conn=conn)
        assert log.read_bytes() == b""
        assert json.loads((directory / "state.json").read_text(encoding="utf-8"))["seq"] == 0
        conn.cursor().execute("COMMIT")
        assert json.loads(log.read_bytes())["text"] == "immutable"
        conn.execute("BEGIN IMMEDIATE")
        store.mark_entry(hub, sid, item["seq"], "veto", conn=conn)
        conn.rollback()
        assert len(log.read_bytes().splitlines()) == 1
        assert store.get_state(hub, sid)["worklog"][0]["state"] == "open"
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            store.mark_entry(hub, sid, item["seq"], "pin", conn=conn)
    state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
    assert state["worklog"][0]["state"] == "pinned"
    assert state["worklog"][0]["data"] == {"a": 1}
    log.write_bytes(log.read_bytes().splitlines(keepends=True)[0] + b'{"partial":')
    for _ in range(2):
        store.project_state_snapshot(hub, sid)
    entries = [json.loads(line) for line in log.read_bytes().splitlines()]
    assert [(e["seq"], e["kind"]) for e in entries] == [(1, "worklog"), (2, "mark")]
    assert entries[0]["text"] == "immutable" and entries[1]["data"] == {"op": "pin"}


def test_concurrent_log_projection_and_admission(foundation):
    hub, _, sid = foundation
    barrier = threading.Barrier(8)

    def admit(index):
        barrier.wait(timeout=10)
        return store.admit_turn(hub, sid, "worker", text=f"request {index}", delivery_id=f"d-{index // 2}")

    with ThreadPoolExecutor(max_workers=8) as tasks:
        results = list(tasks.map(admit, range(8)))
    assert sum(result.get("dedup", False) for result in results) == 4
    assert len(rows(hub, "SELECT * FROM turns")) == 1
    assert len(store.get_queue(hub, sid, "worker")) == 3
    log = config.session_dir(hub, sid) / "log.jsonl"
    assert [json.loads(line)["seq"] for line in log.read_bytes().splitlines()] == [1, 2, 3, 4]
    state = store.get_state(hub, sid)
    assert state["inflight_turns"] == ["t-1"]
    assert store.topology(hub, sid)["edges"][0]["count"] == 4


def test_project_pause_budget_approval_and_atomic_rollback(foundation):
    hub, _, sid = foundation
    store.create_project(hub, sid, "Ship", project_id="ship", max_auto_turns=1, max_retries=1)
    with store.write_transaction(hub) as db:
        db.execute("UPDATE sessions SET auto_cfg_json=? WHERE id=?", ('{"confirm_dispatch":true}', sid))
        db.execute("UPDATE projects SET paused=1 WHERE id='ship'")
    with pytest.raises(contracts.BoardError, match="project paused") as error:
        store.admit_turn(hub, sid, "worker", from_seat="lead", project_id="ship", text="ignored")
    assert error.value.status == 409
    with store.write_transaction(hub) as db:
        db.execute("UPDATE projects SET paused=0")
    request = dict(project_id="ship", attempt_id="v1", delivery_id="request", from_seat="lead", text="中文")
    pending = store.admit_turn(hub, sid, "worker", **request)
    assert pending["approval_pending"]
    assert pending["approval"]["payload"]["attempt_id"] == "v1"
    assert store.admit_turn(hub, sid, "worker", **request)["dedup"]
    assert not store.get_log(hub, sid)
    assert not rows(hub, "SELECT * FROM turns")
    start = {**request, "delivery_id": "approved", "allow_approval_bypass": True}
    with pytest.raises(RuntimeError), store.write_transaction(hub) as db:
        store.admit_turn(hub, sid, "worker", **start, conn=db)
        raise RuntimeError("rollback all admission facts")
    assert not store.get_log(hub, sid)
    assert rows(hub, "SELECT auto_turns_used FROM projects") == [{"auto_turns_used": 0}]
    assert store.admit_turn(hub, sid, "worker", **start)["turn"]["project_id"] == "ship"
    with pytest.raises(contracts.BoardError, match="project budget exhausted"):
        store.admit_turn(hub, sid, "worker", **{**start, "delivery_id": "second"})
    assert store.admit_turn(hub, sid, "worker", project_id="ship", retry_of="t-1")["queued"]
    assert rows(hub, "SELECT auto_turns_used,retries_used FROM projects") == [
        {"auto_turns_used": 1, "retries_used": 0}]
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET status='done'")
        db.execute("UPDATE seats SET running_turn=NULL")
    assert store.admit_turn(hub, sid, "worker", project_id="ship", retry_of="t-1")["turn"]["retry_of"] == "t-1"
    with pytest.raises(contracts.BoardError, match="project budget exhausted"):
        store.admit_turn(hub, sid, "worker", project_id="ship", retry_of="t-1")
    with store.write_transaction(hub) as db:
        db.execute("UPDATE sessions SET status='archived'")
    assert store.admit_turn(hub, sid, "worker", **start)["dedup"]
    with pytest.raises(contracts.BoardError, match="session archived"):
        store.admit_turn(hub, sid, "worker")


def test_settling_turn_and_queue_metadata(foundation):
    hub, _, sid = foundation
    project = store.create_project(hub, sid, "Test queue")
    first = store.admit_turn(hub, sid, "worker", refs=[{"path": "attachment"}])
    assert first["turn"]["model"] == "default"
    with store.write_transaction(hub) as db:
        db.execute("UPDATE seats SET running_turn=NULL")
        db.execute("UPDATE turns SET status='settling'")
    queued = store.admit_turn(hub, sid, "worker", text="next", project_id=project["id"], attempt_id="a1",
                              delivery_id="next", separate=True, timeout_sec=17, fresh=True, allow_prose=True,
                              model="chosen", effort="high", retry_of="t-1", eta_min=0.5, reply_to=["lead"])
    assert queued["queued"]
    item, = store.get_queue(hub, sid, "worker")
    for key, expected in dict(project_id=project["id"], attempt_id="a1", delivery_id="next", separate=1,
                              timeout_sec=17, fresh=1, allow_prose=1, model="chosen", effort="high",
                              retry_of="t-1", eta_min=0.5, reply_to=["lead"]).items():
        assert item[key] == expected
    assert store.get_log(hub, sid)[0]["refs"] == [{"path": "attachment"}]


@pytest.mark.parametrize("change", [
    {"project_id": "other"}, {"attempt_id": "changed"}, {"separate": 1}, {"timeout_sec": 0},
    {"allow_prose": 1}, {"fresh": 1}, {"model": "other"}, {"effort": "high"}, {"retry_of": "t-0"},
])
def test_queue_coalescing_stops_at_first_barrier(change):
    item = {"project_id": "p", "attempt_id": "a", "seat_id": "worker", "model": "m", "effort": "low"}
    barrier = {**item, **change}
    assert contracts.can_coalesce(item, item)
    assert not contracts.can_coalesce(item, barrier)
    assert not contracts.can_coalesce(barrier, item)
    assert contracts.coalescible_prefix([item, item, barrier, item]) == [item, item]


def test_workspace_locks_are_atomic_across_sessions(foundation, tmp_path):
    hub, tree, sid = foundation
    child = tree / "child"
    child.mkdir()
    separate = tmp_path / "separate"
    separate.mkdir()
    sibling = tmp_path / "project-copy"
    sibling.mkdir()
    locks = threading.Barrier(2)

    def claim(owner, path, dirs):
        locks.wait(timeout=10)
        return workspace.acquire_workspace_lock(hub, owner, "t-1", "worker", path, dirs)

    with ThreadPoolExecutor(max_workers=2) as tasks:
        parent = tasks.submit(claim, sid, tree, [])
        nested = tasks.submit(claim, "other", separate, [child])
        first, second = parent.result(), nested.result()
    assert first["acquired"] != second["acquired"]
    assert {r["session_id"] for r in rows(hub, "SELECT * FROM workspace_locks")} == {
        sid if first["acquired"] else "other"}
    holder = (second if first["acquired"] else first)["waiting_on"]
    assert holder["session_id"] == (sid if first["acquired"] else "other")
    assert workspace.acquire_workspace_lock(hub, "independent", "t-1", "w", sibling)["acquired"]
    assert workspace.release_workspace_lock(hub, holder["session_id"], "t-1") > 0
    assert workspace.acquire_workspace_lock(hub, "next", "t-1", "w", child)["acquired"]


def test_a_lock_outlives_its_runner_while_the_cli_it_started_still_runs(foundation):
    hub, tree, sid = foundation
    turn = store.admit_turn(hub, sid, "worker", text="work")["turn"]
    # the runner is gone (no process started at that instant); the CLI it started is this very process
    assert workspace.acquire_workspace_lock(hub, sid, turn["id"], "worker", tree, pid=os.getpid(), pid_ctime=1)["ok"]
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET harness_pid=?, harness_ctime=? WHERE id=?",
                   (os.getpid(), workspace.process_create_time(os.getpid()), turn["id"]))
    assert workspace.acquire_workspace_lock(hub, sid, "other", "w", tree)["waiting_on"]["turn_id"] == turn["id"]
    with store.write_transaction(hub) as db:
        db.execute("UPDATE turns SET harness_pid=NULL WHERE id=?", (turn["id"],))
    assert workspace.acquire_workspace_lock(hub, sid, "other", "w", tree)["acquired"]


def test_a_change_seen_while_another_turn_holds_the_folder_is_that_turns_work(foundation):
    hub, tree, sid = foundation
    worker = store.admit_turn(hub, sid, "worker", text="work")["turn"]["id"]
    workspace.probe(hub, sid)
    assert workspace.acquire_workspace_lock(hub, sid, worker, "worker", tree)["ok"]
    (tree / "made.txt").write_text("by the worker", encoding="utf-8")
    # another seat's turn starts meanwhile and looks at the folder before it runs
    seen = workspace.probe(hub, sid, cause=contracts.STEP_OUTSIDE)
    assert [(f["provenance"], f["observed_turn"]) for f in seen["candidate_files"]] == [("observed_candidate", worker)]
    assert not seen["unknown_files"]
    from ameharness import receipt
    assert [f["path"] for f in receipt.turn_files(hub, sid, worker, tree)[1]] == ["made.txt"]


def test_reused_pid_and_windows_canonical_path(foundation):
    hub, tree, sid = foundation
    assert workspace.acquire_workspace_lock(hub, sid, "old", "w", tree, pid=os.getpid(), pid_ctime=1)["ok"]
    assert workspace.acquire_workspace_lock(hub, sid, "new", "w", tree / ".", [tree])["ok"]
    assert len(rows(hub, "SELECT * FROM workspace_locks")) == 1
    if os.name == "nt":
        assert workspace.ws_key(tree) == workspace.ws_key(str(tree).upper())
    assert workspace.under(tree / "child", tree)
    assert not workspace.under(str(tree) + "-other", tree)


def test_layered_probe_and_same_size_mtime_overwrite(foundation, tmp_path):
    hub, tree, sid = foundation
    tid = store.admit_turn(hub, sid, "worker")["turn"]["id"]
    shared = tmp_path / "other"
    shared.mkdir()
    verified, candidate, external = [tree / p for p in ("verified.txt", "candidate.txt", "external.txt")]
    for p in (verified, candidate, external):
        p.write_bytes(b"alpha\n")
    workspace.probe(hub, sid, watch=[shared])
    mtime = verified.stat().st_mtime_ns
    verified.write_bytes(b"bravo\n")
    os.utime(verified, ns=(verified.stat().st_atime_ns, mtime))
    candidate.write_text("candidate\n", encoding="utf-8")
    outside = shared / "shared.txt"
    outside.write_text("external\n", encoding="utf-8")
    private = config.turn_dir(hub, sid, tid) / "out" / "deliverable.txt"
    private.parent.mkdir(parents=True)
    private.write_text("result\n", encoding="utf-8")
    evidence = dict([workspace.turn_file_evidence(verified.name, tree, [tree])])
    result = workspace.probe(hub, sid, turn_id=tid, seat_id="worker", own=[tree], watch=[shared],
                             evidence=evidence, exclusive_scope=True, adapter_wrote=True)
    assert {Path(file["path"]).name: file["provenance"] for file in result["files_changed"]} == {
        "verified.txt": "tool_verified", "deliverable.txt": "private_out"}
    candidate_file, = result["candidate_files"]
    assert (Path(candidate_file["path"]), candidate_file["turn_id"], candidate_file["seat_id"],
            candidate_file["observed_turn"]) == (candidate, None, None, tid)
    patch = Path(result["candidate_patch"]).read_text(encoding="utf-8")
    assert "--- a/candidate.txt" in patch and "-alpha" in patch and "+candidate" in patch
    assert "verified.txt" not in patch and "shared.txt" not in patch
    assert result["unknown_files"][0]["path"] == str(outside)
    external.write_text("other writer\n", encoding="utf-8")
    idle = workspace.probe(hub, sid, turn_id=tid, seat_id="worker", own=[tree], exclusive_scope=True)
    assert idle["files_changed"] == idle["candidate_files"] == []
    anonymous, = idle["unknown_files"]
    assert anonymous["observed_turn"] == tid and anonymous["turn_id"] is None and anonymous["seat_id"] is None
    linked = {Path(f["path"]).name: f for f in store.topology(hub, sid)["artifacts"]}
    assert linked["external.txt"]["live_turn"] is None
    assert linked["deliverable.txt"]["turn"] == tid


def test_first_inventory_stays_off_the_rail_but_later_outside_changes_show(tmp_path, monkeypatch):
    # 2026-12-03: a session opened on a 13,789-file project listed every one of them on the rail as an outside change
    hub, tree = tmp_path / "hub", tmp_path / "project"
    tree.mkdir()
    (tree / "old.txt").write_text("already here\n", encoding="utf-8")
    (tree / "edited.txt").write_text("before\n", encoding="utf-8")
    monkeypatch.setenv("HARNESS_HUB_DIR", str(hub))
    sid = facade.create_session("Inventory", tree, sid="inventory")["id"]
    assert rows(hub, "SELECT COUNT(*) AS n FROM step_files WHERE session_id=?", (sid,)) == [{"n": 2}]
    topo = store.topology(hub, sid)
    assert topo["artifacts"] == topo["tasks"] == []
    # a second folder is added while someone has edited a file in the first: one scan, two different things
    extra = tmp_path / "reference"
    extra.mkdir()
    (extra / "notes.md").write_text("already here too\n", encoding="utf-8")
    (tree / "edited.txt").write_text("after\n", encoding="utf-8")
    facade.patch_session(sid, {"roots": [tree, extra]})
    kinds = {tuple(sorted(Path(f["path"]).name for f in step["files"])): step["inventory"]
             for step in files.load_steps(sid)}
    assert kinds == {("edited.txt", "old.txt"): True, ("notes.md",): True, ("edited.txt",): False}
    topo = store.topology(hub, sid)
    assert [Path(a["path"]).name for a in topo["artifacts"]] == ["edited.txt"]
    task, = topo["tasks"]
    assert task["turn"] is None and [Path(p).name for p in task["files"]] == ["edited.txt"]


def test_file_event_digest_mismatch_and_deletion(foundation):
    hub, tree, sid = foundation
    tid = store.admit_turn(hub, sid, "worker")["turn"]["id"]
    target = tree / "file"
    target.write_bytes(b"abc")
    evidence = dict([workspace.turn_file_evidence(target, tree, tree)])
    target.write_bytes(b"xyz")
    mismatch = workspace.probe(hub, sid, turn_id=tid, own=tree, evidence=evidence)
    assert not mismatch["files_changed"] and mismatch["unknown_files"]
    target.unlink()
    evidence = dict([workspace.turn_file_evidence(target, tree, tree, "delete")])
    deletion = workspace.probe(hub, sid, turn_id=tid, own=tree, evidence=evidence)
    assert deletion["files_changed"][0]["change"] == "D"
    assert not rows(hub, "SELECT * FROM file_manifest")


def test_stale_probe_cannot_replace_current_manifest(foundation, monkeypatch):
    hub, tree, sid = foundation
    target = tree / "x"
    target.write_bytes(b"old")
    workspace.probe(hub, sid)
    target.write_bytes(b"slow")
    snapshot = workspace._file_snapshot
    hashed = threading.Event()
    finish = threading.Event()

    def intercept(path, keep):
        result = snapshot(path, keep)
        if threading.current_thread() is not threading.main_thread():
            hashed.set()
            assert finish.wait(timeout=10)
        return result

    monkeypatch.setattr(workspace, "_file_snapshot", intercept)
    with ThreadPoolExecutor(max_workers=1) as tasks:
        future = tasks.submit(workspace.probe, hub, sid)
        try:
            assert hashed.wait(timeout=10)
            target.write_bytes(b"fast")
            latest = workspace.probe(hub, sid)
        finally:
            finish.set()
        assert future.result()["stale"]
    assert rows(hub, "SELECT hash_digest,generation FROM file_manifest") == [
        {"hash_digest": latest["unknown_files"][0]["sha"], "generation": 2}]


def test_step_stream_file_events_correlate_success_and_ignore_repeats():
    parser = adapters.StepStream()

    def step(index, name, state, **other):
        return parser.feed_line(json.dumps({"event": "step_update", "step_update": {
            "step_index": index, "step_type": name, "state": state, **other}}))

    active = step(1, "tool_call", "ACTIVE", tool_name="write_to_file", arguments={"TargetFile": "a.txt"})
    assert not any(ev == "file" for ev, _, _ in active)
    finished = step(1, "tool_call", "DONE", result={"sha256": "digest", "path": "a.txt"})
    assert finished[-1] == ("file", "a.txt", {"tool": "write_to_file", "kind": "update", "sha256": "digest"})
    assert step(1, "tool_call", "DONE") == []
    denied = step(2, "replace_file_content", "DONE", input={"file_path": "b"}, result={"status": "DENIED"})
    assert all(ev != "file" for ev, _, _ in denied)
    multiple = step(3, "multi_replace_file_content", "DONE",
                    result={"files": [{"path": "x"}, {"path": "y"}]})
    assert [target for ev, target, _ in multiple if ev == "file"] == ["x", "y"]
    renamed = step(4, "rename_file", "DONE", input={"old_path": "x", "new_path": "z"})
    assert [(target, data["kind"]) for ev, target, data in renamed if ev == "file"] == [("x", "delete"), ("z", "add")]
    assert adapters.is_write_event(step(5, "run_command", "DONE")[-1])
    assert not adapters.is_write_event(step(6, "run_command", "DONE", exit_code=7)[-1])


def test_other_streams_emit_file_and_quota_events():
    claude = adapters.MessageStream({"file_tools": ["Edit"]})
    claude.feed({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "e", "name": "Edit", "input": {"file_path": "edit.txt"}}]}})
    assert claude.feed({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "e"}]}})[-1][0:2] == ("file", "edit.txt")
    assert claude.feed({"type": "rate_limit_event", "rate_limit_info": {"utilization": 0}})[0][0] == "quota"
    codex = adapters.ThreadJsonl()
    assert codex.feed({"type": "item.completed", "item": {"type": "file_change", "status": "completed",
                        "changes": [{"path": "edit.txt", "kind": "update"}]}})[-1][0:2] == ("file", "edit.txt")
    assert codex.feed({"type": "event_msg", "payload": {"rate_limits": {"primary": {"used_percent": 30}}}})[0][0] == "quota"


def test_agy_usage_separates_unique_steps_from_cumulative_result():
    parser = adapters.make_parser(adapters.load_adapters()["agy"])

    def step(index, state, **usage):
        return parser.feed({"event": "step_update", "step_update": {
            "step_index": index, "state": state, "step_type": "agent_response", "usage": usage}})

    assert step(8, "ACTIVE", input_tokens=800) == []
    assert step(8, "DONE", input_tokens=100, output_tokens=6)[0][2]["scope"] == "call"
    assert step(8, "DONE", input_tokens=100, output_tokens=6) == []
    step(9, "SUCCESS", input_tokens=30, cache_read_tokens=85, thinking_tokens=4)
    result = {"event": "result", "result": {"status": "SUCCESS", "response": "done", "usage": {
        "input_tokens": 900, "cache_read_tokens": 600, "output_tokens": 20}}}
    assert parser.feed(result) == [
        ("final", "done", {}),
        ("usage", "", {"input": 900, "cache_read": 600, "cache_write": 0, "output": 20,
                       "scope": "session", "thinking": 0, "cumulative": True}),
        ("usage", "", {"input": 130, "cache_read": 85, "cache_write": 0, "output": 6,
                       "scope": "turn", "thinking": 4}),
    ]
    del result["result"]["usage"]
    assert parser.feed(result)[-1][2]["input"] == 130


def test_result_only_usage_distinguishes_agy_from_gemini_web():
    ads = adapters.load_adapters()
    result = {"event": "result", "result": {"status": "SUCCESS", "response": "answer", "usage": {"input_tokens": 42}}}
    agy = adapters.make_parser(ads["agy"]).feed(result)
    assert [(data["scope"], data["cumulative"]) for event, _, data in agy if event == "usage"] == [
        ("session", True), ("turn", True)]
    web = adapters.make_parser(ads["gemini-web"])
    assert web.feed(result) == [
        ("final", "answer", {}),
        ("usage", "", {"input": 42, "cache_read": 0, "cache_write": 0, "output": 0, "scope": "turn", "thinking": 0}),
    ]
    del result["result"]["usage"]
    assert web.feed(result) == [("final", "answer", {})]


def test_a_claude_result_is_the_answer_only_once_its_background_work_is_over():
    def finals(parser, line):
        return [(value, data) for event, value, data in parser.feed(line) if event == "final"]

    def result(text):
        return {"type": "result", "subtype": "success", "result": text}

    parser = adapters.MessageStream()
    parser.feed({"type": "assistant", "message": {"content": [{"type": "text", "text": "starting"}]}})
    parser.feed({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "b"}]})
    parser.feed({"type": "system", "subtype": "task_started", "task_id": "b", "is_backgrounded": True})
    parser.feed({"type": "system", "subtype": "task_started", "task_id": "f", "is_backgrounded": False})
    assert finals(parser, result("started")) == [("started", {"background": 1})]
    parser.feed({"type": "system", "subtype": "task_updated", "task_id": "b", "patch": {"status": "completed"}})
    assert finals(parser, result("its own list still names it")) == [("its own list still names it", {"background": 1})]
    parser.feed({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
    assert finals(parser, result("finished")) == [("finished", {})]
    # a resumed CLI opens with an empty result before the agent has said anything: nothing was answered
    assert finals(adapters.MessageStream(), result("")) == [("", {"opening": True})]


def test_citations_in_a_reply_and_in_what_it_shows_are_checked_against_the_files(tmp_path):
    (tmp_path / "code.js").write_text("const a = 1;\nconst day = 14;\n", encoding="utf-8")
    shown = tmp_path / "report.md"
    shown.write_text("`code.js:1`「const a = 1」 and `code.js:1-2`「day = 14」 and `code.js:2`「not there」 `gone.js:1`「x」",
                     encoding="utf-8")
    policy = {"read": [".md"], "max_file_bytes": 10000, "list": 5}
    proof = evidence.check("as said: `code.js:2`「const day」", [str(shown)], [tmp_path], policy)
    assert (proof["cited"], proof["held"]) == (5, 3)
    assert [(row["in"], row["at"], row["why"]) for row in proof["missing"]] == [
        ("report.md", "code.js:2", "text not on that line"), ("report.md", "gone.js:1", "no such file")]
    assert evidence.check("nothing is cited here", [], [tmp_path], policy) == {}


def test_a_session_keeps_only_its_own_marker_changes_and_reads_the_rest_from_the_kit():
    kit = markers.marker_specs({}, include_acts=True)
    assert "show" in kit
    older = {"markers": {"worklog": kit["worklog"]}}        # a session created before the kit had `show`
    assert "show" in markers.marker_specs(older, include_acts=True)
    assert "show" not in markers.marker_specs({"markers": {"show": None}}, include_acts=True)


def test_a_claude_call_inside_a_sub_agent_is_marked_so_its_size_is_not_the_conversations():
    parser = adapters.MessageStream()

    def call(**extra):
        row = {"type": "assistant", "message": {"content": [], "usage": {"input_tokens": 5, "cache_read_input_tokens": 70}}, **extra}
        return [data for name, _, data in parser.feed(row) if name == "usage"][0]

    assert "side" not in call() and call()["cache_read"] == 70
    assert call(parent_tool_use_id="a")["side"] is True


def test_claude_subagent_lifecycle():
    parser = adapters.MessageStream()

    def events(row):
        return [data for name, _, data in parser.feed(row) if name == "subagent"]

    def tool(name, id_):
        return {"type": "tool_use", "name": name, "id": id_, "input": {"description": "Read tests"}}

    assert events({"type": "assistant", "uuid": "start", "message": {"content": [tool("Agent", "a")]}}) == [
        {"task_id": "a", "event_id": "start", "status": "start", "summary": "Read tests", "parent_tool_use_id": None}]
    assert events({"type": "assistant", "uuid": "progress", "parent_tool_use_id": "a", "summary": "Found tests"}) == [
        {"task_id": "a", "event_id": "progress", "status": "progress", "summary": "Found tests",
         "parent_tool_use_id": "a"}]
    parser.feed({"type": "assistant", "message": {"content": [tool("Task", "b")]}})
    finished = events({"type": "user", "uuid": "end", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "a", "content": "Reviewed"},
        {"type": "tool_result", "tool_use_id": "b", "is_error": True},
        {"type": "tool_result", "tool_use_id": "other"},
    ]}})
    assert [(data["task_id"], data["status"]) for data in finished] == [("a", "completed"), ("b", "failed")]
    assert finished[0]["summary"] == "Reviewed"


def test_live_plan_updates_from_all_three_streams():
    todo = {"content": "Read tests", "status": "in_progress"}
    create = {"subject": "Run tests", "description": "Run the foundation suite"}
    update = {"taskId": "1", "status": "completed"}
    tools = [("TodoWrite", {"todos": [todo]}), ("TaskCreate", create), ("TaskUpdate", update)]
    content = [{"type": "tool_use", "id": str(i), "name": name, "input": data}
               for i, (name, data) in enumerate(tools)]
    events = adapters.MessageStream().feed({"type": "assistant", "message": {"content": content}})
    assert [data for event, _, data in events if event == "plan_update"] == [
        {"steps": [todo], "tool": "TodoWrite"}, {"steps": [create], "tool": "TaskCreate"},
        {"steps": [update], "tool": "TaskUpdate"}]

    plan = [{"step": "Run tests", "status": "pending"}]
    args = {"plan": plan, "explanation": "Changes are ready"}
    codex = adapters.ThreadJsonl()
    events = codex.feed({"type": "item.completed", "item": {
        "type": "mcp_tool_call", "tool": "update_plan", "arguments": json.dumps(args)}})
    assert events == [("plan_update", "", {"steps": plan, "explanation": args["explanation"]}),
                      ("tool_end", "mcp_tool_call", {"tool": "mcp_tool_call", "id": None})]
    items = [{"text": "Run tests", "completed": True}]
    assert codex.feed({"type": "item.updated", "item": {"type": "todo_list", "items": items}}) == [
        ("plan_update", "", {"steps": items, "explanation": None})]

    agy = adapters.StepStream()
    events = agy.feed({"event": "step_update", "step_update": {"step_index": 1, "state": "DONE",
        "step_type": "tool_call", "tool_call": {"name": "update_steps", "arguments": {"Steps": plan}}}})
    assert events[-1] == ("plan_update", "", {"steps": plan})
    assert agy.feed({"event": "update_steps", "update_steps": {"steps": []}}) == [
        ("plan_update", "", {"steps": []})]


def test_live_compact_and_rate_limit_backoff_preserve_quota():
    claude = adapters.MessageStream()
    metadata = {"trigger": "auto", "pre_tokens": 100_000}
    assert claude.feed({"type": "system", "subtype": "compact_boundary", "compact_metadata": metadata}) == [
        ("compact", "", metadata)]
    for info in ({"status": "rejected", "resetsAt": 1796292000}, {"status": "waiting"}, {"resetsAt": 1796292000}):
        assert claude.feed({"type": "rate_limit_event", "rate_limit_info": info}) == [
            ("quota", "", {"format": "claude", "value": info}),
            ("rate_limit_backoff", "", {"resets_at": info.get("resetsAt"), "status": info.get("status"), "info": info})]
    assert [event for event, _, _ in claude.feed({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed_warning", "resetsAt": 1796292000, "overageStatus": "rejected"}})] == ["quota"]

    codex = adapters.ThreadJsonl()
    assert codex.feed({"type": "compacted"}) == [("compact", "", {})]
    assert codex.feed({"type": "event_msg", "payload": {"type": "context_compacted"}}) == [("compact", "", {})]


def test_codex_session_log_prefers_unique_response_records_and_reads_window(tmp_path):
    ad = adapters.load_adapters()["codex"]
    ad["session_log"] = {**ad["session_log"], "glob": [str(tmp_path / "rollout-*-{handle}.jsonl")]}

    def record(t, response_id, input_tokens, cached):
        return {"type": "token_usage_record", "timestamp": f"2026-12-01T00:00:{t:02}Z", "payload": {
            "response_id": response_id, "usage": {"input_tokens": input_tokens, "cached_input_tokens": cached}}}

    def count(t, input_tokens, cached):
        return {"type": "event_msg", "timestamp": f"2026-12-01T00:00:{t:02}Z", "payload": {
            "type": "token_count", "info": {"model_context_window": 500000,
                "last_token_usage": {"input_tokens": input_tokens, "cached_input_tokens": cached}}}}

    def write_log(handle, *rows):
        (tmp_path / f"rollout-date-{handle}.jsonl").write_text(
            "\n".join(map(json.dumps, rows)) + '\n{"partial":', encoding="utf-8")

    write_log("modern", record(1, "r1", 100, 25), count(2, 100, 25),
              {"type": "event_msg", "payload": {"type": "context_compacted"}},
              record(3, "r2", 60, 30), count(4, 60, 30), record(5, "r1", 100, 25))
    assert adapters.read_session_log(ad, "modern") == {
        "ctx": 60, "window": 500000, "compacted": True, "last_call_ts": "2026-12-01T00:00:03Z",
        "first_call_hit_ratio": .25}
    write_log("legacy", count(1, 10, 0), count(2, 90, 20), {"type": "compacted"})
    assert adapters.read_session_log(ad, "legacy") == {
        "ctx": 90, "window": 500000, "compacted": True, "last_call_ts": "2026-12-01T00:00:02Z",
        "first_call_hit_ratio": 0}
    write_log("unknown-ratio", record(1, "r1", 100, None), record(2, "r2", 200, 100))
    assert adapters.read_session_log(ad, "unknown-ratio")["first_call_hit_ratio"] is None
    assert adapters.read_session_log(ad, "missing") == {
        "ctx": None, "window": None, "compacted": False, "last_call_ts": None, "first_call_hit_ratio": None}


def test_effective_context_window_prefers_observed_then_local_catalog(tmp_path, monkeypatch):
    ads = adapters.load_adapters()
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(adapters, "_MODEL_DISCOVER_CACHE", {})
    codex = tmp_path / ".codex" / "models_cache.json"
    codex.parent.mkdir()
    codex.write_text(json.dumps({"models": [{"slug": "sol", "context_window": 500000}]}), encoding="utf-8")
    claude = tmp_path / ".claude" / "cache" / "model-catalog" / "catalog.json"
    claude.parent.mkdir(parents=True)
    claude.write_text(json.dumps({"catalog": {"config": {
        "models": [{"id": "claude-model", "runtime": {"max_input_tokens": 1000000}}],
        "provider_alias_targets": {"opus": {"default": "claude-model"}},
    }}}), encoding="utf-8")
    assert adapters.effective_ctx_window(ads["codex"], "sol", 123456) == 123456
    assert adapters.effective_ctx_window(ads["codex"], "sol", True) == 500000
    assert adapters.effective_ctx_window(ads["claude"], "claude-model") == 1000000
    assert adapters.effective_ctx_window(ads["claude"], "opus", 0) == 1000000
    assert adapters.effective_ctx_window(ads["codex"], "unknown") == 400000
    assert adapters.effective_ctx_window({"model_catalog": [{"id": "local", "ctx_window": 8000}]}, "local") == 8000
    assert adapters.effective_ctx_window({"ctx_window": -1}, observed=1.5) is None


def test_cli_model_discovery_returns_immediately_and_reuses_disk_cache(tmp_path, monkeypatch):
    script = tmp_path / "models.py"
    script.write_text(
        "import time\n"
        "from pathlib import Path\n"
        "with Path(__file__).with_suffix('.runs').open('a', encoding='utf-8') as runs:\n"
        "    runs.write('run\\n')\n"
        "time.sleep(0.35)\n"
        "print('slow-model\\tSlow Model')\n",
        encoding="utf-8",
    )
    definition = {"exe": [[sys.executable, str(script)]], "model_discovery": {"kind": "cli-tsv"}}
    definitions = {name: {"exe": [], "model_discovery": None} for name in adapters.load_adapters(tmp_path)}
    definitions["slow"] = definition
    (tmp_path / "adapters.json").write_text(json.dumps(definitions), encoding="utf-8")
    monkeypatch.setattr(adapters, "_MODEL_DISCOVER_CACHE", {})

    start = time.monotonic()
    entry = adapters.adapters_public(non_blocking=True, hub_dir=tmp_path)["slow"]
    assert time.monotonic() - start < 0.25
    assert entry["discovering"] is True
    assert "models" not in entry
    adapters.adapters_public(non_blocking=True, hub_dir=tmp_path)

    deadline = time.monotonic() + 5
    while adapters.is_discovering("slow", definition) and time.monotonic() < deadline:
        time.sleep(0.025)
    entry = adapters.adapters_public(non_blocking=True, hub_dir=tmp_path)["slow"]
    assert entry["models"] == ["slow-model"]
    assert "discovering" not in entry
    assert (tmp_path / "adapter_models_cache.json").is_file()

    with adapters._MODEL_DISCOVER_LOCK:
        adapters._MODEL_DISCOVER_CACHE.clear()
    start = time.monotonic()
    entry = adapters.adapters_public(non_blocking=True, hub_dir=tmp_path)["slow"]
    assert time.monotonic() - start < 0.25
    assert entry["models"] == ["slow-model"]
    assert "discovering" not in entry
    assert script.with_suffix(".runs").read_text(encoding="utf-8").splitlines() == ["run"]


def test_hub_info_can_skip_drives_and_report_active_hub_usage(tmp_path):
    with facade.hub_pinned(tmp_path):
        info = facade.hub_info(include_drives=False)
    assert info["drives"] == []
    assert info["hub"] == tmp_path.as_posix()
    assert info["total_bytes"] > 0
    assert 0 <= info["free_bytes"] <= info["total_bytes"]


def test_adapter_fork_uses_source_handle_and_calibrated_cache_ttls(tmp_path, monkeypatch):
    ads = adapters.load_adapters(tmp_path)
    assert ads["codex"]["cache_ttl_sec"] == 3600
    assert ads["agy"]["cache_ttl_sec"] is None
    codex = ads["codex"]
    assert codex["fork"][:3] == ["exec", "fork", "{handle}"]
    assert codex["handle"] == "stream" and "{new_handle}" not in json.dumps(codex["fork"])
    assert not adapters.resume_switches_handle(codex)
    monkeypatch.setattr(adapters, "cli_probe", lambda *_args, **_kw: {
        "argv": ["codex"], "optional_unavailable": {"fork": {}, "new": {}}, "signals": []})
    command = adapters.prepare_cli_argv(tmp_path, "codex", "fork", {
        "handle": "source-handle", "new_handle": "unused", "model": "sol", "effort": None, "cwd": "project",
        "add_dir": ["scratch", "out"], "image": [], "receipt_schema": "receipt.json",
        "mcp_args": [], "extra_args": [],
    }, access="write", adapter=codex)["argv"]
    assert command == [
        "codex", "exec", "-s", "workspace-write", "-C", "project", "--add-dir", "scratch", "--add-dir", "out",
        "fork", "source-handle", "-m", "sol", "-c", "approval_policy=never",
        "-c", "windows.sandbox=unelevated", "--skip-git-repo-check", "--json", "--ignore-user-config",
        "--output-schema", "receipt.json", "-"]
    max_codex = adapters.prepare_cli_argv(tmp_path, "codex", "new", {
        "model": "sol", "effort": None, "cwd": "project", "add_dir": ["scratch"], "image": [],
        "receipt_schema": "", "mcp_args": [], "extra_args": []}, access="max", adapter=codex)["argv"]
    assert "--ignore-user-config" not in max_codex and "danger-full-access" in max_codex
    claude = ads["claude"]
    assert "--safe-mode" in adapters.prepare_cli_argv(tmp_path, "claude", "new", {
        "new_handle": "h-1", "model": "opus", "effort": None, "cwd": "project", "add_dir": [], "image_dir": [],
        "mcp_args": [], "extra_args": []}, access="read", adapter=claude)["argv"]
    assert "WebSearch,WebFetch" in ",".join(adapters.access_spec(claude, {"access": "read"})["args"])
    max_claude = adapters.prepare_cli_argv(tmp_path, "claude", "new", {
        "new_handle": "h-2", "model": "opus", "effort": None, "cwd": "project", "add_dir": [], "image_dir": [],
        "mcp_args": [], "extra_args": []}, access="max", adapter=claude)["argv"]
    assert "--safe-mode" not in max_claude and "--permission-mode" in max_claude


def test_cli_probe_tracks_script_subcommands_and_fails_closed(foundation, tmp_path):
    hub, _, _ = foundation
    script = tmp_path / "local_cli.py"
    counter = tmp_path / "calls"
    source = """
import pathlib, sys
p = pathlib.Path(__file__).with_name("calls")
with p.open("a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if "--version" in sys.argv:
    print("local-cli 1")
elif sys.argv[1:] == ["--help"]:
    print("Commands:\\n  exec  Execute\\nOptions:\\n  --root-flag  Root only")
else:
    print("Options:\\n  --required  Required security check")
"""
    script.write_text(source, encoding="utf-8")
    ad = {"exe": [[sys.executable, str(script)]],
          "new": ["exec", "--required", ["--optional", "{optional}"], "{extra_args}"],
          "hard_security": {"new": ["--required"]}, "optional_flags": {"report": "--optional"}}
    cap = adapters.cli_probe(hub, "fixture", adapter=ad)
    assert cap["version"] == "local-cli 1"
    assert cap["subcommands"] == ["exec"]
    assert cap["flags_by_command"]["exec"] == ["--required"]
    assert cap["signals"] == ["cap_unavailable:report"]
    log = counter.read_text()
    assert adapters.cli_probe(hub, "fixture", adapter=ad)["argv_fingerprint"] == cap["argv_fingerprint"]
    assert counter.read_text() == log
    assert adapters.prepare_cli_argv(hub, "fixture", "new", {"optional": "payload"}, adapter=ad)["argv"][-2:] == [
        "exec", "--required"]
    with pytest.raises(contracts.BoardError, match="cannot override"):
        adapters.prepare_cli_argv(hub, "fixture", "new", {"extra_args": ["--required=no"]}, adapter=ad)
    script.write_text(source.replace("--required  Required security check", "--other  Unrelated option"), encoding="utf-8")
    with pytest.raises(contracts.BoardError, match="security flags unavailable") as error:
        adapters.cli_probe(hub, "fixture", adapter=ad)
    assert error.value.extra["missing"] == ["--required"]
    assert counter.read_text() != log
    with pytest.raises(contracts.BoardError, match="security flags unavailable"):
        adapters.cli_probe(hub, "fixture", adapter={**ad, "hard_security": ["--root-flag"]})


def test_three_quota_states_and_separate_pools(foundation):
    hub, _, _ = foundation
    assert adapters.record_quota(hub, "claude", "claude", {"utilization": 0}, account="a")[0]["status_state"] == "zero"
    assert adapters.record_quota(hub, "claude", "claude", {}, account="b")[0]["status_state"] == "unknown"
    codex = adapters.record_quota(hub, "codex", "codex", {"primary": {"used_percent": 35}, "secondary": {}})
    assert [(p["status_state"], p["used_ratio"]) for p in codex] == [("nonzero", 0.35), ("unknown", None)]
    adapters.record_quota(hub, "gemini-web", "web", {}, account="a")
    adapters.record_quota(hub, "agy", "agy", "Pro: 100% remaining\nFlash: 75% remaining", account="a")
    got = adapters.get_quotas(hub)
    assert len(got) == len({r["pool_key"] for r in got}) == 7
    assert {p["window_name"]: p["used_ratio"] for p in got if p["harness"] == "agy"} == {"Pro": 0, "Flash": 0.25}


def test_agy_quota_cache_and_subprocess_contract(foundation, tmp_path, monkeypatch):
    hub, _, _ = foundation
    script = tmp_path / "quota.py"
    script.write_text("import os, sys\nassert sys.argv[1:] == ['-p','/quota']\n"
                      "assert os.environ['MSYS_NO_PATHCONV'] == '1'\nprint('Pro: 20% used')\n", encoding="utf-8")
    ad = {"exe": [[sys.executable, str(script)]], "vendor": "Google"}
    measured, = adapters.collect_agy_quota(hub, adapter=ad)
    assert measured["used_ratio"] == 0.2
    script.unlink()
    cached, = adapters.collect_agy_quota(hub, adapter=ad)
    assert cached == measured
    unknown, = adapters.collect_agy_quota(hub, adapter=ad, refresh=True)
    assert unknown["status_state"] == "unknown" and unknown["used_ratio"] is None
    assert adapters.get_quotas(hub, harness="agy") == [unknown]


def test_agy_windows_and_normalized_snapshot(foundation, monkeypatch):
    hub, _, _ = foundation
    tsv = ("Gemini Models\tWeekly Limit Remaining\t91%\t2026-12-08T06:03:56Z\n"
           "Gemini Models\tFive Hour Limit Remaining\t100%\t2026-12-01T11:03:56Z\n"
           "Claude and GPT models\tWeekly Limit Remaining\t0%\t2026-12-03T14:33:04Z\n"
           "Claude and GPT models\tFive Hour Limit Remaining\tdisabled\t\n")
    windows = adapters.quota_windows("agy", tsv + "| other window | 25% used | resets 2026-12-08T00:00:00Z |")
    assert windows[0] == {"window_name": "Gemini Models Weekly Limit Remaining", "used_ratio": .09,
                          "status_state": "nonzero", "resets_at": "2026-12-08T06:03:56Z"}
    assert [(row["used_ratio"], row["status_state"]) for row in windows] == [
        (.09, "nonzero"), (0.0, "zero"), (1.0, "nonzero"), (None, "unknown"), (.25, "nonzero")]
    assert windows[3]["resets_at"] is None
    empty = adapters.quota_snapshot(hub)
    assert [row["vendor"] for row in empty] == ["anthropic", "openai", "google"]
    assert all(row["status_state"] == "unknown" and row["source"] is row["observed_at"] is None for row in empty)
    adapters.record_quota(hub, "claude", "claude", {"utilization": 0.0})
    adapters.record_quota(hub, "codex", "codex", {"primary": {"used_percent": 15}})
    assert [row["status_state"] for row in adapters.quota_snapshot(hub)] == ["zero", "nonzero", "unknown"]
    monkeypatch.setattr(adapters, "resolve_exe", lambda *_: ["agy.exe"])

    def probe(argv, *_args, **_kwargs):
        assert argv == ["agy.exe", "-p", "/quota"]
        return subprocess.CompletedProcess(argv, 0, stdout=tsv)

    monkeypatch.setattr(adapters, "_run_cli", probe)
    with store.write_transaction(hub) as db:
        snapshots = adapters.quota_snapshot(hub, refresh=True, conn=db)
        assert snapshots == adapters.quota_snapshot(hub, conn=db)
    by_vendor = {row["vendor"]: row for row in snapshots}
    assert by_vendor["anthropic"]["source"] == "claude" and by_vendor["anthropic"]["used_ratio"] == 0.0
    assert by_vendor["openai"]["source"] == "codex" and by_vendor["openai"]["used_ratio"] == 0.15
    assert by_vendor["google"]["source"] == "agy" and by_vendor["google"]["used_ratio"] == .09
    assert [len(by_vendor[v]["windows"]) for v in ("anthropic", "openai", "google")] == [1, 1, 4]


@pytest.mark.parametrize("name", ["log.jsonl", "state.json"])
def test_unimported_session_is_preserved(foundation, name):
    hub, cwd, _ = foundation
    source = hub / "sessions" / "legacy" / name
    source.parent.mkdir()
    original = b'{"old-record":12}\nunfinished legacy line'
    source.write_bytes(original)
    for action in (lambda: store.create_session(hub, "Legacy", cwd, session_id="legacy"),
                   lambda: store.project_state_snapshot(hub, "legacy")):
        with pytest.raises(contracts.BoardError) as error:
            action()
        assert error.value.status == 409 and str(source) in str(error.value)
        assert source.read_bytes() == original
    assert rows(hub, "SELECT id FROM sessions WHERE id='legacy'") == []
    if name == "state.json":
        assert not source.with_name("log.jsonl").exists()


def test_begin_contention_has_one_retry_deadline(foundation, monkeypatch):
    hub, _, sid = foundation
    monkeypatch.setattr(store, "_hub_wait", lambda root: .25)
    with store.write_transaction(hub):
        start = time.monotonic()
        with pytest.raises(contracts.BoardError) as error:
            store.append_entry(hub, sid, text="contention")
        assert .20 <= time.monotonic() - start < 1.5
    assert error.value.status == 503 and error.value.extra["retryable"]
    assert str(hub / store.DB_NAME) in str(error.value)
    assert store.append_entry(hub, sid, text="retry")["seq"] == 1


def test_mark_validates_target_and_words_before_appending(foundation):
    hub, _, sid = foundation
    ask = store.append_entry(hub, sid, kind="ask", text="question")
    with pytest.raises(contracts.BoardError) as error:
        inbox.do_action(hub, sid, "mark", {"re": ask["seq"], "op": "resovle"})
    assert error.value.status == 400 and error.value.extra["allowed_ops"] == ["dismiss", "done", "resolve"]
    assert len(store.get_log(hub, sid)) == 1
    inbox.do_action(hub, sid, "mark", {"re": ask["seq"], "op": "resolve"})
    # asking again for what already is so changes nothing and appends nothing; another operation is still refused
    assert inbox.do_action(hub, sid, "mark", {"re": ask["seq"], "op": "resolve"}) == {"unchanged": "resolved"}
    with pytest.raises(contracts.BoardError, match="state resolved"):
        inbox.do_action(hub, sid, "mark", {"re": ask["seq"], "op": "pin"})
    msg = store.append_entry(hub, sid, text="ordinary message")
    with pytest.raises(contracts.BoardError, match="allowed operations: none"):
        inbox.do_action(hub, sid, "mark", {"re": msg["seq"], "op": "pin"})
    assert sum(row["kind"] == "mark" for row in store.get_log(hub, sid)) == 1


def test_hub_pointer_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_HUB_DIR", raising=False)
    monkeypatch.delenv("HARNESS_HUB_POINTER", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    legacy = tmp_path / "HarnessBoard" / "hub.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({"hub_dir": str(tmp_path / "shared")}), encoding="utf-8")
    if os.name == "nt":
        assert config.hub() == tmp_path / "shared"
    pointer = tmp_path / "AmeHarness" / "hub.json"
    pointer.parent.mkdir()
    pointer.write_text(json.dumps({"hub_dir": str(tmp_path / "preferred")}), encoding="utf-8")
    if os.name == "nt":
        assert config.hub() == tmp_path / "preferred"
    monkeypatch.setenv("HARNESS_HUB_POINTER", str(legacy))
    assert config.hub() == tmp_path / "shared"
    monkeypatch.setenv("HARNESS_HUB_DIR", str(tmp_path / "isolated"))
    assert config.hub() == tmp_path / "isolated"
    assert config.hub(tmp_path / "direct") == tmp_path / "direct"

