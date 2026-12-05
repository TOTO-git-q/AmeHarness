"""Authoritative SQLite state and outward session projections."""

from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import random
import sqlite3
import time
from uuid import uuid4

from . import config
from .contracts import (BoardError, HUMAN, INFLIGHT, INFLIGHT_SQL, PROPOSE_OPS, STEP_INVENTORY, TRANSITIONS, now_iso)
from .rail import declared_by_turn, rail_filter

DB_NAME = "harness.db"
_HUB_WAITS = {}
log = logging.getLogger(__name__)

_SCHEMA_V1 = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    title TEXT,
    status TEXT DEFAULT 'active',
    lead_seat TEXT,
    cwd TEXT,
    roots_json TEXT,
    trust_json TEXT,
    probe_cfg_json TEXT,
    prompt_cfg_json TEXT,
    auto_cfg_json TEXT,
    markers_json TEXT,
    targets_json TEXT,
    baseline_json TEXT,
    lead_handoff_json TEXT,
    extra_json TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE seats (
    session_id TEXT,
    id TEXT,
    harness TEXT,
    label TEXT,
    access TEXT,
    preset TEXT,
    model TEXT,
    effort TEXT,
    cwd TEXT,
    add_dirs_json TEXT,
    mounts_json TEXT,
    env_json TEXT,
    extra_args_json TEXT,
    scope TEXT,
    receipt_override TEXT,
    tool_json_only INTEGER,
    worktree_enabled INTEGER DEFAULT 0,
    worktree_dir TEXT,
    worktree_branch TEXT,
    worktree_base TEXT,
    lease_json TEXT,
    lease_policy_json TEXT,
    past_leases_json TEXT,
    handoff_json TEXT,
    handoff_seen_json TEXT,
    metrics_json TEXT,
    auto_policy_json TEXT,
    capabilities_json TEXT,
    mcp_tools_json TEXT,
    parent_seat TEXT,
    forked_from_json TEXT,
    running_turn TEXT,
    extra_json TEXT,
    created_at TEXT,
    PRIMARY KEY (session_id, id),
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE entries (
    session_id TEXT,
    seq INTEGER,
    ts TEXT,
    kind TEXT,
    from_seat TEXT,
    to_json TEXT,
    re_seq INTEGER,
    text TEXT,
    refs_json TEXT,
    data_json TEXT,
    delivery_id TEXT,
    state TEXT,
    pinned_by TEXT,
    extra_json TEXT,
    updated_at TEXT,
    PRIMARY KEY (session_id, seq),
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE turns (
    session_id TEXT,
    id TEXT,
    turn_num INTEGER,
    seat_id TEXT,
    harness TEXT,
    status TEXT,
    delivery_status TEXT,
    project_id TEXT,
    attempt_id TEXT,
    trigger_seq INTEGER,
    trigger_from TEXT,
    parent_turn TEXT,
    hop INTEGER DEFAULT 0,
    relay INTEGER DEFAULT 0,
    retry_of TEXT,
    reply_to_json TEXT,
    model TEXT,
    effort TEXT,
    fresh INTEGER DEFAULT 0,
    allow_prose INTEGER DEFAULT 0,
    receipt_mode TEXT,
    cwd TEXT,
    probe_scope_json TEXT,
    images_json TEXT,
    eta_min REAL,
    timeout_sec REAL,
    waiting_on_json TEXT,
    runner_pid INTEGER,
    runner_ctime REAL,
    harness_pid INTEGER,
    harness_ctime REAL,
    exit_code INTEGER,
    lease_before_json TEXT,
    lease_after_json TEXT,
    drained_json TEXT,
    injected_json TEXT,
    signals_json TEXT,
    steps_json TEXT,
    reply_seq INTEGER,
    error_text TEXT,
    usage_json TEXT,
    frozen_outcome_json TEXT,
    stop_requested INTEGER DEFAULT 0,
    started_at TEXT,
    ended_at TEXT,
    extra_json TEXT,
    PRIMARY KEY (session_id, id),
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE settle_effects (
    session_id TEXT,
    turn_id TEXT,
    effect_key TEXT,
    step_name TEXT,
    status TEXT,
    result_json TEXT,
    created_at TEXT,
    PRIMARY KEY (session_id, turn_id, effect_key)
);

CREATE TABLE turn_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    seat_id TEXT,
    seq INTEGER,
    from_seat TEXT,
    text TEXT,
    refs_json TEXT,
    re_seq INTEGER,
    model TEXT,
    effort TEXT,
    fresh INTEGER DEFAULT 0,
    timeout_sec REAL,
    allow_prose INTEGER DEFAULT 0,
    project_id TEXT,
    attempt_id TEXT,
    delivery_id TEXT,
    separate INTEGER DEFAULT 0,
    created_at TEXT,
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE deliveries (
    session_id TEXT,
    delivery_id TEXT,
    kind TEXT,
    project_id TEXT,
    attempt_id TEXT,
    target_turn_id TEXT,
    target_queue_id INTEGER,
    status TEXT,
    result_json TEXT,
    created_at TEXT,
    PRIMARY KEY (session_id, delivery_id)
);

CREATE TABLE wakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    seat_id TEXT,
    project_id TEXT,
    attempt_id TEXT,
    fire_at REAL,
    text TEXT,
    created_by TEXT,
    status TEXT DEFAULT 'pending',
    delivery_id TEXT,
    created_at TEXT
);

CREATE TABLE inbox_requests (
    session_id TEXT,
    request_id TEXT,
    filename TEXT,
    action TEXT,
    status TEXT,
    result_json TEXT,
    created_at TEXT,
    PRIMARY KEY (session_id, request_id)
);

CREATE TABLE workspace_locks (
    ws_key TEXT PRIMARY KEY,
    session_id TEXT,
    turn_id TEXT,
    seat_id TEXT,
    cwd TEXT,
    canonical_path TEXT,
    pid INTEGER,
    pid_ctime REAL,
    acquired_at TEXT
);

CREATE TABLE workspace_waiters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    turn_id TEXT,
    seat_id TEXT,
    requested_paths_json TEXT,
    created_at TEXT
);

CREATE TABLE steps (
    session_id TEXT,
    n INTEGER,
    ts TEXT,
    turn_id TEXT,
    seat_id TEXT,
    cause TEXT,
    label TEXT,
    provenance TEXT,
    observed_turn TEXT,
    PRIMARY KEY (session_id, n)
);

CREATE TABLE step_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id,
    step_n INTEGER,
    path TEXT,
    change TEXT,
    sha TEXT,
    size INTEGER,
    stored INTEGER,
    provenance TEXT
);

CREATE TABLE file_manifest (
    session_id TEXT,
    path TEXT,
    size INTEGER,
    mtime_ns INTEGER,
    sha TEXT,
    hash_digest TEXT,
    generation INTEGER DEFAULT 1,
    PRIMARY KEY (session_id, path)
);

CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    goal TEXT,
    acceptance_json TEXT,
    owner_seat TEXT,
    stage TEXT,
    status TEXT DEFAULT 'active',
    paused INTEGER DEFAULT 0,
    max_auto_turns INTEGER DEFAULT 20,
    max_retries INTEGER DEFAULT 5,
    auto_turns_used INTEGER DEFAULT 0,
    retries_used INTEGER DEFAULT 0,
    checkpoint_version INTEGER DEFAULT 0,
    checkpoint_json TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE continuations (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    session_id TEXT,
    seat_id TEXT,
    attempt_id TEXT,
    kind TEXT,
    condition_json TEXT,
    prompt_text TEXT,
    status TEXT DEFAULT 'pending',
    delivery_id TEXT,
    created_at TEXT,
    fired_at TEXT
);

CREATE TABLE gate_evidence (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    session_id TEXT,
    attempt_id TEXT,
    criterion_id TEXT,
    command TEXT,
    exit_code INTEGER,
    cwd TEXT,
    git_commit TEXT,
    input_manifest_json TEXT,
    content_sha256 TEXT,
    passed INTEGER,
    output_tail TEXT,
    created_at TEXT
);

CREATE TABLE quotas (
    pool_key TEXT PRIMARY KEY,
    vendor TEXT,
    harness TEXT,
    account TEXT,
    source TEXT,
    status_state TEXT,
    used_ratio REAL,
    resets_at TEXT,
    window_name TEXT,
    pools_json TEXT,
    updated_at TEXT
);

CREATE TABLE cli_caps (
    harness TEXT PRIMARY KEY,
    argv_fingerprint TEXT,
    exe_path TEXT,
    script_path TEXT,
    mtime_ns INTEGER,
    size INTEGER,
    version TEXT,
    flags_json TEXT,
    subcommands_json TEXT,
    updated_at TEXT
);

CREATE TABLE heartbeat_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    ts TEXT,
    metrics_json TEXT,
    events_json TEXT
);

CREATE TABLE meta_guards (
    session_id TEXT,
    seat_role TEXT,
    last_run_at REAL,
    day_str TEXT,
    day_count INTEGER DEFAULT 0,
    last_notice_by_rule_json TEXT,
    PRIMARY KEY (session_id, seat_role)
);

CREATE TABLE turn_tokens (
    token TEXT PRIMARY KEY,
    hub_id TEXT,
    session_id TEXT,
    seat_id TEXT,
    turn_id TEXT,
    attempt_id TEXT,
    allowed_tools_json TEXT,
    revoked INTEGER DEFAULT 0,
    created_at TEXT,
    revoked_at TEXT
);

CREATE TABLE approvals (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    project_id TEXT,
    requester_seat TEXT,
    delivery_id TEXT,
    action TEXT,
    payload_json TEXT,
    status TEXT DEFAULT 'pending',
    decided_by TEXT,
    created_at TEXT,
    decided_at TEXT
);

CREATE TABLE browser_instances (
    id TEXT PRIMARY KEY,
    hub_id TEXT,
    profile_dir TEXT,
    cdp_port INTEGER,
    pid INTEGER,
    pid_ctime REAL,
    owned INTEGER,
    status TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE browser_bindings (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    seat_id TEXT,
    instance_id TEXT,
    cdp_target_id TEXT,
    page_url TEXT,
    conversation_id TEXT,
    job_id TEXT,
    message_ordinal INTEGER DEFAULT 0,
    submission_state TEXT,
    takeover_active INTEGER DEFAULT 0,
    updated_at TEXT
);

CREATE TABLE subtasks (
    session_id TEXT,
    task_id TEXT,
    attempt INTEGER,
    parent_turn_id TEXT,
    parent_task_id TEXT,
    project_id TEXT,
    native_task_id TEXT,
    assignee TEXT,
    input_ref TEXT,
    scope_cwd TEXT,
    acceptance_json TEXT,
    status TEXT,
    provenance TEXT,
    created_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (session_id, task_id, attempt)
);

CREATE TABLE subtask_events (
    hub_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    task_id TEXT,
    attempt INTEGER,
    event_id TEXT,
    producer_seq INTEGER,
    action_id TEXT,
    kind TEXT,
    source TEXT,
    target_summary TEXT,
    artifact_ref TEXT,
    payload_json TEXT,
    created_at TEXT
);

CREATE TABLE subtask_conflicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    task_id TEXT,
    attempt INTEGER,
    event_id TEXT,
    existing_payload_json TEXT,
    incoming_payload_json TEXT,
    created_at TEXT
);

CREATE TABLE turn_live_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    turn_id TEXT,
    i INTEGER,
    ts TEXT,
    seat_id TEXT,
    ev TEXT,
    text TEXT,
    data_json TEXT
);

CREATE INDEX idx_turns_inflight ON turns(session_id, status);

CREATE UNIQUE INDEX idx_queue_delivery ON turn_queue(session_id, delivery_id) WHERE delivery_id IS NOT NULL;

CREATE INDEX idx_wakes_due ON wakes(session_id, status, fire_at);

CREATE UNIQUE INDEX idx_subtask_event_dedup ON subtask_events(session_id, task_id, attempt, event_id);

CREATE UNIQUE INDEX idx_live_seq ON turn_live_events(session_id, turn_id, i);
"""
_MIGRATIONS = ((1, _SCHEMA_V1), (2, """
ALTER TABLE projects ADD COLUMN max_quota_ratio REAL;
ALTER TABLE projects ADD COLUMN blocked_reason TEXT;
ALTER TABLE projects ADD COLUMN closure_json TEXT;
ALTER TABLE turn_queue ADD COLUMN blocked_reason TEXT;
ALTER TABLE wakes ADD COLUMN blocked_reason TEXT;
ALTER TABLE gate_evidence ADD COLUMN verified_execution INTEGER NOT NULL DEFAULT 0;
ALTER TABLE gate_evidence ADD COLUMN checkpoint_version INTEGER;
ALTER TABLE gate_evidence ADD COLUMN stale INTEGER NOT NULL DEFAULT 0;
ALTER TABLE gate_evidence ADD COLUMN turn_id TEXT;
"""), (3, """
CREATE TABLE IF NOT EXISTS turn_api_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    turn_id TEXT,
    seat_id TEXT,
    provider TEXT,
    model TEXT,
    response_id TEXT,
    call_index INTEGER,
    is_first_call INTEGER,
    idle_since_prev_sec REAL,
    input_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_5m_tokens INTEGER,
    cache_write_1h_tokens INTEGER,
    output_tokens INTEGER,
    ctx_tokens INTEGER,
    ctx_window INTEGER,
    compacted INTEGER DEFAULT 0,
    ts TEXT,
    UNIQUE(session_id, turn_id, response_id)
);
"""), (4, f"""
-- Until now a folder's first inventory and changes found between turns were both written as cause 'baseline',
-- told apart only by the label the session-start and add-root scans carried. Give those inventories their own cause.
UPDATE steps SET cause='{STEP_INVENTORY}' WHERE cause='baseline' AND label IN ('baseline', 'add root');
"""), (5, """
-- Receipts now carry artifact_paths: where the artifacts a seat reported really are (the rail lists them and the
-- stage opens them). Earlier receipts only kept the names as reported, and those given as whole absolute paths are it.
UPDATE entries SET data_json = json_set(data_json, '$.receipt.artifact_paths', json((
    SELECT json_group_array(replace(value, char(92), '/'))
      FROM json_each(entries.data_json, '$.receipt.reported_artifacts')
     WHERE (value LIKE '_:%' OR value LIKE '/%') AND value NOT LIKE '%…')))
 WHERE json_type(data_json, '$.receipt.reported_artifacts') = 'array'
   AND json_type(data_json, '$.receipt.artifact_paths') IS NULL;
"""), (6, """
-- usage.cost_usd held what the CLI reported, and for a resumed conversation that is the conversation's running total,
-- so a seat that keeps one conversation looked dearer every turn. Keep the reported figure as cost_total_usd, make
-- cost_usd the turn's own (the total minus the previous turn's total on the same conversation, which a lease's
-- `born` identifies, since every resumed turn gets a new handle), and leave the running
-- total on the seat's lease for the next turn to subtract.
UPDATE turns SET usage_json = json_set(usage_json, '$.cost_total_usd', json_extract(usage_json, '$.cost_usd'))
 WHERE json_extract(usage_json, '$.cost_usd') IS NOT NULL AND json_extract(usage_json, '$.cost_total_usd') IS NULL;
UPDATE turns SET usage_json = json_set(usage_json, '$.cost_usd', max(0, json_extract(usage_json, '$.cost_total_usd') - (
        SELECT json_extract(p.usage_json, '$.cost_total_usd') FROM turns p
         WHERE p.session_id = turns.session_id AND p.seat_id = turns.seat_id AND p.turn_num < turns.turn_num
           AND json_extract(p.lease_after_json, '$.born') = json_extract(turns.lease_after_json, '$.born')
           AND json_extract(p.usage_json, '$.cost_total_usd') IS NOT NULL
         ORDER BY p.turn_num DESC LIMIT 1)))
 WHERE json_extract(usage_json, '$.cost_total_usd') IS NOT NULL
   AND json_extract(lease_after_json, '$.mode') = 'resume' AND EXISTS (
        SELECT 1 FROM turns p
         WHERE p.session_id = turns.session_id AND p.seat_id = turns.seat_id AND p.turn_num < turns.turn_num
           AND json_extract(p.lease_after_json, '$.born') = json_extract(turns.lease_after_json, '$.born')
           AND json_extract(p.usage_json, '$.cost_total_usd') IS NOT NULL);
UPDATE seats SET lease_json = json_set(lease_json, '$.cost_total', (
        SELECT json_extract(t.usage_json, '$.cost_total_usd') FROM turns t
         WHERE t.session_id = seats.session_id AND t.seat_id = seats.id
           AND json_extract(t.lease_after_json, '$.born') = json_extract(seats.lease_json, '$.born')
           AND json_extract(t.usage_json, '$.cost_total_usd') IS NOT NULL
         ORDER BY t.turn_num DESC LIMIT 1))
 WHERE json_extract(lease_json, '$.born') IS NOT NULL AND EXISTS (
        SELECT 1 FROM turns t
         WHERE t.session_id = seats.session_id AND t.seat_id = seats.id
           AND json_extract(t.lease_after_json, '$.born') = json_extract(seats.lease_json, '$.born')
           AND json_extract(t.usage_json, '$.cost_total_usd') IS NOT NULL);
"""), (7, """
-- An alarm may wait for something to happen instead of only for a time: the command that tells, where it runs,
-- and what the last look found.
ALTER TABLE wakes ADD COLUMN when_json TEXT;
"""), (8, """
-- step_files had no index: finding a file's earlier version, once per file of a step, read the whole table each
-- time. A step of 12,666 files took 127 s inside a read snapshot, and every writer waited for it.
CREATE INDEX IF NOT EXISTS idx_step_files_path ON step_files(session_id, path, step_n);
CREATE INDEX IF NOT EXISTS idx_step_files_step ON step_files(session_id, step_n);
"""), (9, """
CREATE TABLE orders (
    session_id TEXT NOT NULL,
    name TEXT NOT NULL,
    goal TEXT NOT NULL,
    body TEXT,
    checks_json TEXT NOT NULL DEFAULT '[]',
    owner_seat TEXT NOT NULL,
    assignee TEXT,
    like_seat TEXT,
    fresh INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    reason TEXT,
    returns_left INTEGER NOT NULL,
    retried INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 0,
    queued_at TEXT,
    turn_id TEXT,
    checkout TEXT,
    branch TEXT,
    base TEXT,
    candidate TEXT,
    candidate_tree TEXT,
    expected_main TEXT,
    publish_commit TEXT,
    hand_back_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, name),
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
);
CREATE INDEX idx_orders_state ON orders(session_id, state, queued_at);

CREATE TABLE verdicts (
    session_id TEXT NOT NULL,
    command TEXT NOT NULL,
    tree TEXT NOT NULL,
    passed INTEGER NOT NULL,
    exit_code INTEGER,
    tail TEXT,
    job_id INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, command, tree)
);

CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    order_name TEXT,
    seat_id TEXT,
    command TEXT NOT NULL,
    key TEXT,
    cwd TEXT,
    text TEXT,
    status TEXT NOT NULL,
    result TEXT,
    exit_code INTEGER,
    tail TEXT,
    out_dir TEXT,
    pid INTEGER,
    pid_ctime REAL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT
);
CREATE INDEX idx_jobs_status ON jobs(status, id);
CREATE INDEX idx_jobs_key ON jobs(session_id, command, key);

ALTER TABLE seats ADD COLUMN role TEXT;
ALTER TABLE seats ADD COLUMN held INTEGER NOT NULL DEFAULT 0;
ALTER TABLE turns ADD COLUMN order_name TEXT;
ALTER TABLE turns ADD COLUMN hand_back_json TEXT;
ALTER TABLE turns ADD COLUMN candidate_before TEXT;
ALTER TABLE turns ADD COLUMN candidate_after TEXT;
ALTER TABLE turn_queue ADD COLUMN order_name TEXT;
ALTER TABLE turn_queue ADD COLUMN taken_by TEXT;
ALTER TABLE turn_queue ADD COLUMN taken_how TEXT;
ALTER TABLE turn_queue ADD COLUMN put_back INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sessions ADD COLUMN workspace_kind TEXT;
ALTER TABLE sessions ADD COLUMN main_branch TEXT;
"""), (10, """
-- Orders, jobs, mail and alarms now own the state these tables held.
DROP TABLE projects;
DROP TABLE continuations;
DROP TABLE gate_evidence;
DROP TABLE approvals;
DROP TABLE workspace_locks;
DROP TABLE workspace_waiters;
DROP TABLE deliveries;
"""))


def journal_mode_for_runtime(version_info=None) -> str:
    v = sqlite3.sqlite_version_info if version_info is None else tuple(version_info)
    affected = (3, 45, 0) <= v < (3, 50, 7) or (3, 51, 0) <= v < (3, 51, 3)
    return "DELETE" if affected else "WAL"


def db_runtime_info() -> dict:
    mode = journal_mode_for_runtime()
    return {"sqlite_version": sqlite3.sqlite_version, "journal_mode": mode,
            "synchronous": "FULL", "wal_bug_mitigated": mode == "DELETE"}


def _hub_wait(root):
    """Seconds a read or a write waits for the hub before giving up (kit server.hub_wait_sec), read once per
    process. With the DELETE journal a reader keeps writers out, and a turn that gives up on its write is lost."""
    if root not in _HUB_WAITS:
        _HUB_WAITS[root] = float(config.dflt("server", "hub_wait_sec", hub_dir=root))
    return _HUB_WAITS[root]


def _busy(error):
    code = getattr(error, "sqlite_errorcode", 0) & 255
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or (
        not code and any(word in str(error).lower() for word in ("busy", "locked"))
    )


def _retry_busy(operation, path, deadline):
    while True:
        try:
            return operation()
        except sqlite3.OperationalError as error:
            if not _busy(error):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BoardError(f"hub database is busy: {path}", 503, retryable=True) from error
            time.sleep(min(remaining, random.uniform(0.01, 0.05)))


class _HubCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=(), /):
        connection = self.connection
        before = connection.in_transaction
        result = super().execute(sql, parameters)
        connection._transaction_finished(before, sql)
        return result


class _HubConnection(sqlite3.Connection):
    """Publish committed entry/state changes for writes sharing this connection."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.projections = set()

    def _publish(self):
        pending = sorted(self.projections)
        self.projections.clear()
        for hub_dir, sid in pending:
            try:
                _project(hub_dir, sid)
            except (OSError, sqlite3.Error, BoardError, ValueError):
                log.warning("Session projection can be rebuilt for %s", sid, exc_info=True)

    def _transaction_finished(self, before, sql):
        if before and not self.in_transaction and self.projections:
            if sql.lstrip().upper().startswith("ROLLBACK"):
                self.projections.clear()
            else:
                self._publish()

    def execute(self, sql, parameters=(), /):
        before = self.in_transaction
        result = super().execute(sql, parameters)
        self._transaction_finished(before, sql)
        return result

    def cursor(self, factory=_HubCursor):
        return super().cursor(factory)

    def commit(self):
        super().commit()
        self._publish()

    def rollback(self):
        super().rollback()
        self.projections.clear()

    def __exit__(self, exc_type, value, traceback):
        try:
            result = super().__exit__(exc_type, value, traceback)
        except BaseException:
            self.projections.clear()
            raise
        if exc_type is None:
            self._publish()
        else:
            self.projections.clear()
        return result


def _initialize(conn, path, deadline):
    # A second check under the migration transaction handles simultaneous first opens.
    def applied_versions():
        table = conn.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()
        return {row[0] for row in conn.execute("SELECT version FROM schema_migrations")} if table else set()

    expected = {version for version, _ in _MIGRATIONS}
    if expected <= _retry_busy(applied_versions, path, deadline):
        return
    _retry_busy(lambda: conn.execute("BEGIN IMMEDIATE"), path, deadline)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT)")
        applied = applied_versions()
        for version, migration in _MIGRATIONS:
            if version in applied:
                continue
            for statement in migration.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?)", (version, now_iso()))
        _retry_busy(conn.commit, path, deadline)
    except BaseException:
        conn.rollback()
        raise


def connect(hub_dir=None) -> sqlite3.Connection:
    root = config.hub(hub_dir)
    wait = _hub_wait(root)
    db = _connect(root, time.monotonic() + wait)
    db.execute(f"PRAGMA busy_timeout={int(wait * 1000)}")
    return db


def _connect(root, deadline):
    config.native_path(root).mkdir(parents=True, exist_ok=True)
    path = root / DB_NAME
    conn = sqlite3.connect(config.native_path(path), timeout=0, isolation_level=None,
                           factory=_HubConnection)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        wanted = journal_mode_for_runtime()

        def set_mode():
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0].upper()
            if mode != wanted:
                mode = conn.execute(f"PRAGMA journal_mode={wanted}").fetchone()[0].upper()
            if mode != wanted:
                raise sqlite3.OperationalError(f"Could not set journal mode to {wanted}: {mode}")

        _retry_busy(set_mode, path, deadline)
        _retry_busy(lambda: conn.execute("PRAGMA synchronous=FULL"), path, deadline)
        _initialize(conn, path, deadline)
        return conn
    except BaseException:
        conn.close()
        raise


@contextmanager
def write_transaction(hub_dir=None, *, conn=None):
    """Reuse an open caller transaction or own a short IMMEDIATE transaction."""
    if conn is not None:
        if not conn.in_transaction:
            raise ValueError("conn must have an open write transaction")
        yield conn
        return
    root = config.hub(hub_dir)
    path = root / DB_NAME
    wait = _hub_wait(root)
    deadline = time.monotonic() + wait
    with closing(_connect(root, deadline)) as db:
        _retry_busy(lambda: db.execute("BEGIN IMMEDIATE"), path, deadline)
        try:
            yield db
            _retry_busy(db.commit, path, time.monotonic() + wait)
        except BaseException:
            db.rollback()
            raise


@contextmanager
def _read_snapshot(hub_dir, conn=None):
    if conn is not None:
        if conn.in_transaction:
            yield conn
        else:
            conn.execute("BEGIN")
            try:
                yield conn
            finally:
                conn.rollback()
        return
    with closing(connect(hub_dir)) as db:
        db.execute("BEGIN")
        yield db


def backup_hub_db(src_hub, dst_hub):
    src, dst = config.hub(src_hub), config.hub(dst_hub)
    if (src / DB_NAME).resolve() == (dst / DB_NAME).resolve():
        raise ValueError("source and destination databases must differ")
    if not (src / DB_NAME).is_file():
        raise FileNotFoundError(src / DB_NAME)
    if (dst / DB_NAME).exists() and os.path.samefile(src / DB_NAME, dst / DB_NAME):
        raise ValueError("source and destination databases must differ")
    with closing(connect(src)) as source, closing(connect(dst)) as destination:
        source.backup(destination)
    return dst / DB_NAME


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def row_dict(row):
    """Decode JSON columns and merge extension fields, keeping typed columns authoritative."""
    if row is None:
        return None
    fields = dict(row)
    extra = json.loads(fields.pop("extra_json", None) or "{}")
    return {**extra, **{key.removesuffix("_json"): json.loads(value)
                        if key.endswith("_json") and value is not None else value
                        for key, value in fields.items()}}


def _select_one(conn, sql, *args):
    cursor = conn.execute(sql, args)
    row = cursor.fetchone()
    if row is None:
        return None
    return row_dict(dict(zip((column[0] for column in cursor.description), row)))


def _select_all(conn, sql, *args):
    cursor = conn.execute(sql, args)
    columns = [c[0] for c in cursor.description]
    return [row_dict(dict(zip(columns, row))) for row in cursor]


def _insert(conn, table, values):
    columns = ", ".join(values)
    args = ", ".join("?" for _ in values)
    return conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({args})", tuple(values.values()))


def _defer_projection(conn, hub_dir, sid):
    # Plain sqlite3 connections can explicitly call project_state_snapshot after commit.
    if isinstance(conn, _HubConnection):
        conn.projections.add((str(hub_dir), sid))


def _refuse_unimported_session(root, sid, db):
    directory = config.session_dir(root, sid)
    if not db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
        for name in ("log.jsonl", "state.json"):
            source = directory / name
            if os.path.lexists(config.native_path(source)):
                raise BoardError(f"unimported legacy session at {source}; import it before using this session ID",
                                 409, path=str(source))


def create_session(hub_dir, title, cwd, *, session_id=None, lead_seat="lead", lead_harness=None,
                   roots=None, trust=None, probe_cfg=None, auto_cfg=None, prompt_cfg=None, conn=None):
    root = config.hub(hub_dir)
    defaults = config.load_defaults(root)
    stamp = now_iso()
    sid = config.path_component(session_id if session_id is not None else f"s-{uuid4().hex[:16]}")
    cwd = str(Path(cwd).resolve())
    settings = {"roots": [str(Path(p).resolve()) for p in roots] if roots is not None else [cwd],
                "trust": trust if trust is not None else defaults.get("trust", [HUMAN]),
                "probe_cfg": config.merge_defaults(defaults.get("probe", {}), probe_cfg or {}),
                "prompt_cfg": config.merge_defaults(defaults.get("prompt", {}), prompt_cfg or {}),
                "auto_cfg": config.merge_defaults(defaults.get("auto", {}), auto_cfg or {}),
                "targets": defaults.get("targets", {})}
    with write_transaction(root, conn=conn) as db:
        _refuse_unimported_session(root, sid, db)
        _insert(db, "sessions", {"id": sid, "title": title, "cwd": cwd, "lead_seat": lead_seat,
                                 "created_at": stamp, "updated_at": stamp,
                                 **{key + "_json": dumps(value) for key, value in settings.items()}})
        if lead_harness:
            lead = {k: v for k, v in defaults.get("lead_seat", {}).items()
                    if k in ("label", "scope", "lease_policy", "access")}
            lead.setdefault("mounts", defaults.get("lead_mounts", []))
            add_seat(root, sid, lead_seat, lead_harness, conn=db, **lead)
        _defer_projection(db, root, sid)
        return _select_one(db, "SELECT * FROM sessions WHERE id=?", sid)


def add_seat(hub_dir, session_id, seat_id, harness, *, conn=None, **fields):
    root = config.hub(hub_dir)
    config.path_component(session_id)
    config.path_component(seat_id)
    with write_transaction(root, conn=conn) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(seats)")}
        values, extra = {}, {}
        for key, value in fields.items():
            if key in {"session_id", "id", "harness", "created_at", "extra_json"}:
                raise ValueError(f"Reserved seat field {key}")
            if key in columns:
                values[key] = str(value) if isinstance(value, Path) else value
            elif key + "_json" in columns:
                values[key + "_json"] = dumps(value)
            else:
                extra[key] = value
        _insert(db, "seats", {"session_id": session_id, "id": seat_id, "harness": harness,
                              "created_at": now_iso(), "extra_json": dumps(extra), **values})
        _defer_projection(db, root, session_id)
        return _select_one(db, "SELECT * FROM seats WHERE session_id=? AND id=?", session_id, seat_id)


def _entry_view(row, *, include_state=True):
    entry = {**row, "from": row["from_seat"], "re": row["re_seq"]}
    for key in ("session_id", "from_seat", "re_seq", "updated_at"):
        entry.pop(key, None)
    if not include_state:
        entry.pop("state", None)
        entry.pop("pinned_by", None)
    elif isinstance((entry.get("data") or {}).get("propose"), dict):
        entry["propose_state"] = entry["state"]
    for key in ("delivery_id", "pinned_by"):
        if entry.get(key) is None:
            entry.pop(key, None)
    return entry


def _recipients(value):
    return [part.strip() for part in value.split(",") if part.strip()] if isinstance(value, str) else [
        str(item) for item in (value or ())
    ]


def append_entry(hub_dir, session_id, entry=None, *, conn=None, **fields):
    root = config.hub(hub_dir)
    config.path_component(session_id)
    fields = {**(entry or {}), **fields}
    kind = fields.pop("kind", None) or "msg"
    sender = fields.pop("from", None) or fields.pop("from_seat", None) or HUMAN
    to = _recipients(fields.pop("to", []))
    reply = fields.pop("re", fields.pop("re_seq", None))
    reply = int(reply) if reply not in (None, "") else None
    text, refs, data = fields.pop("text", None), fields.pop("refs", None), fields.pop("data", None)
    state, delivery = fields.pop("state", None), fields.pop("delivery_id", None)
    for key in ("seq", "ts", "session_id", "updated_at", "pinned_by", "propose_state"):
        fields.pop(key, None)
    stamp = now_iso()
    with write_transaction(root, conn=conn) as db:
        session = _select_one(db, "SELECT trust_json FROM sessions WHERE id=?", session_id)
        if not session:
            raise BoardError("session not found", 404)
        if state is None:
            if kind == "pin":
                state = "active" if sender in (session["trust"] or [HUMAN]) else "proposed"
            elif kind in TRANSITIONS or isinstance((data or {}).get("propose"), dict):
                state = "open"
        seq = db.execute("SELECT COALESCE(MAX(seq), 0)+1 FROM entries WHERE session_id=?",
                         (session_id,)).fetchone()[0]
        _insert(db, "entries", {"session_id": session_id, "seq": seq, "ts": stamp, "kind": kind,
                                "from_seat": str(sender), "to_json": dumps(to), "re_seq": reply,
                                "text": str(text) if text is not None else "", "refs_json": dumps(refs or []),
                                "data_json": dumps(data or {}), "delivery_id": delivery, "state": state,
                                "extra_json": dumps(fields), "updated_at": stamp})
        if reply is not None:
            _apply_entry_transition(db, session_id, reply, kind, sender, data or {}, stamp)
        _defer_projection(db, root, session_id)
        return _entry_view(_select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", session_id, seq))


def _apply_entry_transition(db, sid, reply, kind, sender, data, stamp):
    target = _select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", sid, reply)
    if not target:
        return
    state, pinned_by = target["state"], target["pinned_by"]
    if kind == "mark":
        op = data.get("op")
        rule = TRANSITIONS.get(target["kind"], {}).get(op)
        if rule and state in rule[0]:
            state = rule[1]
            pinned_by = sender if state == "pinned" else None
        elif state == "open" and isinstance((target["data"] or {}).get("propose"), dict):
            state = PROPOSE_OPS.get(op, state)
    elif target["kind"] == "ask" and state == "open" and sender != target["from_seat"]:
        if not target["to"] or sender in target["to"] or "*" in target["to"]:
            state = "resolved"
    if state != target["state"]:
        db.execute("UPDATE entries SET state=?, pinned_by=?, updated_at=? WHERE session_id=? AND seq=?",
                   (state, pinned_by, stamp, sid, reply))


def mark_entry(hub_dir, session_id, seq, op, *, from_seat=HUMAN, text=None, conn=None):
    return append_entry(hub_dir, session_id, kind="mark", from_seat=from_seat, re=seq, text=text,
                        data={"op": op}, conn=conn)


def get_log(hub_dir, session_id, after=0, limit=None, *, conn=None):
    sql = "SELECT * FROM entries WHERE session_id=? AND seq>? ORDER BY seq"
    args = (session_id, int(after or 0))
    if limit is not None:
        sql += " LIMIT ?"
        args += (int(limit),)
    with _read_snapshot(hub_dir, conn) as db:
        return [_entry_view(row) for row in _select_all(db, sql, *args)]



def _turn_view(turn):
    return {**turn, "seat": turn["seat_id"], "trigger": turn["trigger_seq"],
            "started": turn["started_at"], "ended": turn["ended_at"]}


def _queue_view(item):
    return {**item, "from": item["from_seat"], "re": item["re_seq"], "ts": item["created_at"]}


def active_quota_ratio(pools, now):
    ratios = []
    for pool in pools:
        if resets := pool.get("resets_at"):
            try:
                reset = datetime.fromisoformat(resets)
                if (reset if reset.tzinfo else reset.replace(tzinfo=timezone.utc)).timestamp() <= now:
                    continue
            except (ValueError, TypeError, OverflowError, OSError):
                pass
        if pool.get("status_state") == "exhausted":
            ratios.append(1.0)
        elif pool.get("used_ratio") is not None:
            ratios.append(pool["used_ratio"])
    return max(ratios, default=None)


def _state(db, sid, defaults):
    sess = _select_one(db, "SELECT * FROM sessions WHERE id=?", sid)
    if not sess:
        raise BoardError("session not found", 404)
    session = {**sess, "lead": sess["lead_seat"], "probe": sess["probe_cfg"], "prompt": sess["prompt_cfg"],
               "auto": {**defaults.get("auto", {}), **(sess["auto_cfg"] or {})},
               "created": sess["created_at"], "updated": sess["updated_at"]}
    rows = [_entry_view(row) for row in
            _select_all(db, "SELECT * FROM entries WHERE session_id=? ORDER BY seq", sid)]
    inflight = [_turn_view(row) for row in _select_all(
        db, f"SELECT * FROM turns WHERE session_id=? AND status IN ({INFLIGHT_SQL}) ORDER BY turn_num", sid, *INFLIGHT)]
    history = [_turn_view(row) for row in _select_all(
        db, "SELECT * FROM turns WHERE session_id=? ORDER BY turn_num DESC LIMIT 200", sid)]
    turns = sorted({t["id"]: t for t in [*history, *inflight]}.values(), key=lambda t: t["turn_num"])
    busy_by_seat = {t["seat"]: t for t in inflight}
    busy_by_id = {t["id"]: t for t in inflight}
    queues = defaultdict(list)
    for item in _select_all(db, "SELECT * FROM turn_queue WHERE session_id=? ORDER BY CASE WHEN from_seat=? THEN 0 ELSE 1 END, id",
                            sid, HUMAN):
        queues[item["seat_id"]].append(_queue_view(item))
    seats = _select_all(db, "SELECT * FROM seats WHERE session_id=? ORDER BY created_at, id", sid)
    for seat in seats:
        active = busy_by_id.get(seat["running_turn"]) or busy_by_seat.get(seat["id"]) or {}
        status = active.get("status")
        seat.update(created=seat["created_at"], queue=queues[seat["id"]],
                    settling=status == "settling", running=status in ("running", "settling"),
                    status=("running" if status in ("running", "settling") else "queued" if status else "idle"))
    last = rows[-1] if rows else {}
    return {"session": session, "seq": last.get("seq", 0), "last_ts": last.get("ts"), "seats": seats,
            "pins": [e for e in rows if e["kind"] == "pin"],
            "asks": [e for e in rows if e["kind"] == "ask"],
            "worklog": [e for e in rows if e["kind"] == "worklog"],
            "notes": [e for e in rows if e["kind"] == "note"],
            "proposals": [e for e in rows if e.get("propose_state") is not None],
            "turns": turns, "inflight_turns": [t["id"] for t in inflight],
            "steps_head": db.execute("SELECT MAX(n) FROM steps WHERE session_id=?", (sid,)).fetchone()[0],
            "lenses_rev": None, "words": {**defaults.get("words", {}), "order": _order_words(defaults)},
            "transitions": {kind: {op: {"from": list(rule[0]), "to": rule[1]} for op, rule in ops.items()}
                            for kind, ops in TRANSITIONS.items()}}


def _order_words(defaults):
    """What the workbench calls an order's state, the reason of its last move, what keeps it queued and a check's
    result: the same words the board itself uses (orders.words, jobs.words.results)."""
    words = defaults["orders"]["words"]
    return {"states": words["states"], "reasons": words["reasons"], "causes": words["causes"],
            "checks": defaults["jobs"]["words"]["results"]}


def get_state(hub_dir=None, session_id=None, *, conn=None):
    if session_id is None:
        hub_dir, session_id = None, hub_dir
    defaults = config.load_defaults(hub_dir)
    with _read_snapshot(hub_dir, conn) as db:
        return _state(db, session_id, defaults)


@contextmanager
def _projection_lock(path):
    """Serialize snapshot reads and disk publication across processes."""
    path = config.native_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 5
            while True:
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.025)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def _log_tail(file):
    """Read the last complete line and its ending byte offset."""
    end = file.seek(0, os.SEEK_END)
    position, tail = end, b""
    while position > 0:
        length = min(position, 65536)
        position -= length
        file.seek(position)
        tail = file.read(length) + tail
        last = tail.rfind(b"\n")
        previous = tail.rfind(b"\n", 0, last)
        if last >= 0 and (previous >= 0 or position == 0):
            return tail[previous + 1:last], position + last + 1
    return b"", 0


def _project(hub_dir, sid):
    directory = config.session_dir(hub_dir, sid)
    defaults = config.load_defaults(hub_dir)
    with _projection_lock(directory / ".projection.lock"):
        log_path = config.native_path(directory / "log.jsonl")
        try:
            with log_path.open("rb") as file:
                line, offset = _log_tail(file)
        except FileNotFoundError:
            line, offset = b"", 0
        try:
            last = json.loads(line)["seq"] if line else 0
        except (ValueError, TypeError, KeyError):
            last, offset = 0, 0
        if not isinstance(last, int) or last < 0:
            last, offset = 0, 0
        # the database is held for these reads only: files written under a snapshot kept every writer out
        with _read_snapshot(hub_dir) as db:
            _refuse_unimported_session(hub_dir, sid, db)
            state = _state(db, sid, defaults)
            if last > state["seq"]:
                last, offset = 0, 0
            entries = _select_all(db, "SELECT * FROM entries WHERE session_id=? AND seq>? ORDER BY seq", sid, last)
        with log_path.open("a+b") as file:
            if file.seek(0, os.SEEK_END) != offset:
                file.truncate(offset)
            for row in entries:
                entry = _entry_view(row, include_state=False)
                file.write((dumps(entry) + "\n").encode("utf-8"))
        config.atomic_write(directory / "state.json", (dumps(state) + "\n").encode("utf-8"))
        return state


def project_state_snapshot(hub_dir=None, session_id=None):
    """Refresh the outward state and catch up any missed log entries after commit."""
    if session_id is None:
        hub_dir, session_id = None, hub_dir
    return _project(config.hub(hub_dir), session_id)



def get_turn(hub_dir, session_id, turn_id, *, conn=None):
    with _read_snapshot(hub_dir, conn) as db:
        row = _select_one(db, "SELECT * FROM turns WHERE session_id=? AND id=?", session_id, turn_id)
        if row is None:
            raise BoardError("turn not found", 404)
        return _turn_view(row)


_API_CALL_FIELDS = (
    "provider", "model", "response_id", "call_index", "is_first_call", "idle_since_prev_sec",
    "input_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens",
    "output_tokens", "ctx_tokens", "ctx_window", "compacted", "ts",
)


def record_api_call(hub_dir, session_id, turn_id, seat_id, record, *, conn=None) -> dict:
    """Upsert a request by response ID, or by its turn-local index for ID-less providers."""
    values = {key: record[key] for key in _API_CALL_FIELDS if key in record}
    changes = {"seat_id": seat_id, **values}
    values = {"session_id": session_id, "turn_id": turn_id, **changes}
    values.setdefault("ts", now_iso())
    conflict = "session_id, turn_id, response_id"
    with write_transaction(hub_dir, conn=conn) as db:
        if values.get("response_id") is None:
            # SQLite's UNIQUE constraint allows multiple NULL IDs. Match inside the write transaction.
            prior = db.execute("SELECT id FROM turn_api_calls WHERE session_id=? AND turn_id=? "
                               "AND response_id IS NULL AND call_index IS ?",
                               (session_id, turn_id, values.get("call_index"))).fetchone()
            values["id"] = prior[0] if prior else None
            conflict = "id"
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        updates = ", ".join(f"{key}=excluded.{key}" for key in changes)
        return _select_one(db, f"INSERT INTO turn_api_calls ({columns}) VALUES ({placeholders}) "
                           f"ON CONFLICT ({conflict}) DO UPDATE SET {updates} RETURNING *", *values.values())


def list_api_calls(hub_dir, session_id, *, turn_id=None, conn=None) -> list[dict]:
    with _read_snapshot(hub_dir, conn) as db:
        if turn_id is None:
            return _select_all(db, "SELECT * FROM turn_api_calls WHERE session_id=? ORDER BY id", session_id)
        return _select_all(db, "SELECT * FROM turn_api_calls WHERE session_id=? AND turn_id=? "
                           "ORDER BY call_index IS NULL, call_index, id", session_id, turn_id)


def topology(hub_dir=None, session_id=None, *, conn=None):
    """Reduce the same snapshot as state into seats, dispatch/reply edges and artifacts."""
    if session_id is None:
        hub_dir, session_id = None, hub_dir
    defaults = config.load_defaults(hub_dir)
    with _read_snapshot(hub_dir, conn) as db:
        state = _state(db, session_id, defaults)
        entries = {e["seq"]: e for e in get_log(hub_dir, session_id, conn=db)}
        turns = [_turn_view(t) for t in _select_all(db, "SELECT * FROM turns WHERE session_id=? ORDER BY turn_num",
                                                   session_id)]
        # the rail shows changes: an inventory step lists what a folder already held, so it has no place there
        files = _select_all(db, "SELECT f.*, s.turn_id, s.seat_id, s.ts, s.label, s.observed_turn "
                                "FROM step_files f JOIN steps s ON s.session_id=f.session_id AND s.n=f.step_n "
                                "WHERE s.session_id=? AND s.cause<>? ORDER BY s.n, f.id", session_id, STEP_INVENTORY)
        declared = declared_by_turn(db, session_id)
    session = state["session"]
    shown = rail_filter(hub_dir, session_id, session.get("roots") or [session.get("cwd")],
                        [path for paths in declared.values() for path in paths])
    files = [file for file in files if shown(file["path"])]
    rail = defaults["rail"]
    inflight = set(state["inflight_turns"])
    edges, nodes, artifacts, tasks = {}, [], {}, {}
    by_turn = {t["id"]: t for t in turns}

    def edge(kind, sender, receiver, seq=None, tid=None, ts=None, live=False):
        item = edges.setdefault((kind, sender, receiver), {"kind": kind, "from": sender, "to": receiver,
                                                           "count": 0, "last_ts": None, "live": False})
        item["count"] += 1
        item["live"] |= live
        if not item["last_ts"] or ts and ts >= item["last_ts"]:
            item.update(seq=seq, turn=tid, last_ts=ts)

    for seat in state["seats"]:
        sid = seat["id"]
        waiting = [item for item in seat["queue"] if item["taken_by"] is None]
        leases = [{**lease, "current": False} for lease in seat["past_leases"] or []]
        if (seat["lease"] or {}).get("handle"):
            leases.append({**seat["lease"], "current": True})
        nodes.append({"id": sid, "harness": seat["harness"], "label": seat["label"] or sid,
                      "model": seat["model"], "status": seat["status"], "parent_seat": seat["parent_seat"],
                      "created_by": seat.get("created_by"), "spawned_by_seq": seat.get("spawned_by_seq"),
                      "forked_from": seat["forked_from"], "leases": leases,
                      "running_turn": seat["running_turn"] if seat["status"] != "idle" else None,
                      "queue": [item["seq"] for item in waiting],
                      "open_asks": [e["seq"] for e in state["asks"] if e["from"] == sid and e["state"] == "open"],
                      "worklog_open": [e["seq"] for e in state["worklog"] if e["from"] == sid and e["state"] == "open"]})
        if seat["parent_seat"]:
            edge("spawn", seat["parent_seat"], sid, seat.get("spawned_by_seq"), ts=seat["created"])
        if (fork := seat["forked_from"] or {}).get("seat"):
            edge("fork", fork["seat"], sid, fork.get("seq"), ts=seat["created"])
        for queued in waiting:
            edge("dispatch", queued["from"], sid, queued["seq"], ts=queued["ts"], live=True)

    for turn in turns:
        tid, sid = turn["id"], turn["seat"]
        edge("dispatch", turn["trigger_from"] or HUMAN, sid, turn["trigger"], tid,
             turn["started"] or entries.get(turn["trigger"], {}).get("ts"), tid in inflight)
        if turn["reply_seq"]:
            for recipient in turn["reply_to"] or [turn["trigger_from"] or HUMAN]:
                edge("reply", sid, recipient, turn["reply_seq"], tid, turn["ended"])

    def task_of(tid, sid=None, label=""):
        turn = by_turn.get(tid, {})
        return tasks.setdefault(tid, {
            "turn": tid, "seat": sid or turn.get("seat"), "status": turn.get("status"),
            "from": turn.get("trigger_from"), "trigger": turn.get("trigger"),
            "started": turn.get("started"), "ended": turn.get("ended"),
            "title": _task_title(turn, entries, rail["title_chars"]) if tid else rail["untracked_title"],
            "label": label, "files": {}, "declared": declared.get(tid, []), "live": tid in inflight,
            "last_step": -1, "last_ts": turn.get("ended") or turn.get("started")})

    for file in files:
        path, tid, sid = file["path"], file["turn_id"], file["seat_id"]
        observed = file["observed_turn"]
        artifact = artifacts.setdefault(path, {"path": path, "name": Path(path).name, "seats": {}})
        artifact.update(last_step=file["step_n"], last_ts=file["ts"], turn=tid, observed_turn=observed,
                        provenance=file["provenance"], live_turn=tid if tid in inflight else None)
        if sid:
            owner = artifact["seats"].setdefault(sid, {"seat": sid, "steps": 0})
            owner.update(steps=owner["steps"] + 1, last_step=file["step_n"])
        task = task_of(tid, sid, file["label"])
        task["files"][path] = file["step_n"]
        task.update(last_step=file["step_n"], last_ts=file["ts"])
    for tid in declared:  # a turn that only pointed at things (made nothing new) still has something to show
        task_of(tid)
    for tid in inflight:  # work under way has a name before it has touched any file
        task_of(tid)

    for item in artifacts.values():
        item["seats"] = list(item["seats"].values())
    for item in tasks.values():
        item["files"] = list(item["files"])
    return {"root": state["session"]["lead"], "auto": state["session"]["auto"], "seats": nodes,
            "edges": sorted(edges.values(), key=lambda e: (e["last_ts"] or "", e["kind"])),
            "artifacts": sorted(artifacts.values(), key=lambda a: (-a["last_step"], a["path"])),
            "tasks": sorted(tasks.values(), key=lambda t: (t["last_ts"] or "", t["last_step"]), reverse=True)}


def _task_title(turn, entries, limit):
    asked, answered = entries.get(turn.get("trigger")) or {}, entries.get(turn.get("reply_seq")) or {}
    text = asked.get("text") or answered.get("text") or ""
    return next((" ".join(line.split()) for line in text.splitlines() if line.strip()), "")[:limit]

