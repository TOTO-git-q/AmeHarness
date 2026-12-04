"""Board operations shared by the CLI and loopback server."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from uuid import uuid4

from . import adapters, config, engine, inbox, mcp_bridge, prompt, receipt, runner, store, workspace, worktrees
from .contracts import BoardError, HUMAN, INFLIGHT, INFLIGHT_SQL, STEP_INVENTORY, STEP_OUTSIDE, now_iso
from .workspace import process_create_time, under, ws_key as path_key

ROOT = config.ROOT
read_json = config.read_json
_PIN = ContextVar("hub_root", default=None)
HUB_GATE = threading.RLock()
_DRIVES_CACHE_LOCK = threading.Lock()
_DRIVES_CACHE = None
_DRIVES_CACHE_TTL = 30.0


def hub():
    return _PIN.get() or config.hub()


@contextmanager
def hub_pinned(path=None):
    token = _PIN.set(config.hub(path) if path is not None else hub())
    try:
        yield
    finally:
        _PIN.reset(token)


def write_json_atomic(path, value):
    config.atomic_write(path, store.dumps(value).encode("utf-8"))


def _disk_stats(path):
    try:
        while not path.exists() and path.parent != path:
            path = path.parent
        stats = shutil.disk_usage(path)
        return {"free_bytes": stats.free, "total_bytes": stats.total}
    except OSError:
        return {"free_bytes": None, "total_bytes": None}


def _list_drives_stats(force: bool = False) -> list:
    global _DRIVES_CACHE
    with _DRIVES_CACHE_LOCK:
        if _DRIVES_CACHE is not None and not force:
            saved, cached = _DRIVES_CACHE
            if time.monotonic() - saved < _DRIVES_CACHE_TTL:
                return [dict(d) for d in cached]
        drives = [Path(drive) for drive in (os.listdrives() if os.name == "nt" else ["/"])]
        executor = ThreadPoolExecutor(max_workers=min(8, max(1, len(drives))))
        stats = []
        try:
            probes = [(drive, executor.submit(_disk_stats, drive)) for drive in drives]
            done, _ = wait([future for _, future in probes], timeout=1.5)
            for drive, future in probes:
                if future in done:
                    result = future.result()
                    if result["total_bytes"]:
                        stats.append({"root": drive.as_posix(), **result})
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        _DRIVES_CACHE = (time.monotonic(), stats)
        return [dict(d) for d in stats]


def _hub_location():
    pointer = os.environ.get("HARNESS_HUB_POINTER")
    if pointer:
        return Path(pointer)
    if os.name == "nt" and os.environ.get("APPDATA"):
        for app_dir in ("AmeHarness", "HarnessBoard"):
            shared = Path(os.environ["APPDATA"]) / app_dir / "hub.json"
            if shared.is_file():
                return shared
    return Path(os.environ.get("HARNESS_HUB_LOCATION") or ROOT / "hub_location.json")


def hub_info(include_drives: bool = True):
    try:
        saved = read_json(_hub_location())
    except (OSError, ValueError):
        saved = None
    configured = (saved.get("hub_dir") or saved.get("hubDir")) if isinstance(saved, dict) else saved
    configured = configured if isinstance(configured, str) else None
    locked = bool(os.environ.get("HARNESS_HUB_DIR"))
    usable = bool(configured and Path(Path(configured).absolute().anchor).exists())
    root = hub()
    return {"hub": root.as_posix(), "source": "env" if locked else "config" if usable else "default",
            "locked_by_env": locked, "configured": configured, "config_unavailable": bool(configured and not usable),
            **_disk_stats(root), "drives": _list_drives_stats() if include_drives else []}


def hub_set(path, migrate=False):
    global _DRIVES_CACHE
    if os.environ.get("HARNESS_HUB_DIR"):
        raise BoardError("HARNESS_HUB_DIR env is set (demo/test mode)", 409)
    if not isinstance(path, str) or not path.strip():
        raise BoardError("hub_dir is required")
    with HUB_GATE:
        old, dst = hub(), Path(os.path.expandvars(path.strip())).expanduser().resolve()
        busy = _rows(f"SELECT session_id,seat_id,id FROM turns WHERE status IN ({INFLIGHT_SQL})", *INFLIGHT)
        if migrate and path_key(old) != path_key(dst):
            seats = _rows("SELECT seats.*,sessions.cwd AS session_cwd FROM seats JOIN sessions "
                          "ON sessions.id=seats.session_id WHERE worktree_dir IS NOT NULL")
            active_seats = {(row["session_id"], row["seat_id"]) for row in busy}
            blocked = []
            for seat in seats:
                if seat["running_turn"] or (seat["session_id"], seat["id"]) in active_seats:
                    blocked.append(seat["worktree_dir"])
                    continue
                try:
                    status = worktrees.status(old, seat, cwd=seat["session_cwd"])
                except BoardError:
                    blocked.append(seat["worktree_dir"])
                else:
                    if (status["dirty"] or status["ahead"]) and not status["merged"]:
                        blocked.append(seat["worktree_dir"])
            if blocked:
                paths = sorted(set(blocked))
                raise BoardError("resolve active or unmerged worktrees before migrating: " + ", ".join(paths),
                                 409, worktrees=paths)
        if busy:
            raise BoardError("stop running turns before switching hub directory", 409, running=busy)
        migrated = []
        if migrate and path_key(old) != path_key(dst):
            if under(dst, old) or under(old, dst):
                raise BoardError("hub directories must not overlap when migrating", 409)
            if config.native_path(dst / store.DB_NAME).exists():
                raise BoardError("destination already has a hub database", 409)
            migrated = [row["id"] for row in _rows("SELECT id FROM sessions")]
            for name in ("sessions", "lenses", "demo"):
                if (old / name).is_dir():
                    shutil.copytree(config.native_path(old / name, force=True), config.native_path(dst / name, force=True),
                                    dirs_exist_ok=True, ignore=shutil.ignore_patterns("*.lock", "worktrees"))
            for name in ("defaults.json", "adapters.json", ".hb_token", "health_hooks.json", "trash.jsonl"):
                if (old / name).is_file() and not (dst / name).exists():
                    dst.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(old / name, dst / name)
            store.backup_hub_db(old, dst)
            _relocate_paths(old, dst, migrated)
        else:
            dst.mkdir(parents=True, exist_ok=True)
        write_json_atomic(_hub_location(), {"hub_dir": dst.as_posix(), "updated": now_iso()})
        with _DRIVES_CACHE_LOCK:
            _DRIVES_CACHE = None
        with hub_pinned(dst):
            return {**hub_info(), "previous": old.as_posix(), "migrated": migrated}


set_hub_dir = hub_set


def _relocate_paths(old, dst, sessions):
    prefix = old.as_posix().rstrip("/") + "/sessions/"
    destination = dst.as_posix().rstrip("/") + "/sessions/"

    def relocate(value):
        if isinstance(value, dict):
            return {key: relocate(item) for key, item in value.items()}
        if isinstance(value, list):
            return [relocate(item) for item in value]
        if isinstance(value, str) and value.replace("\\", "/").casefold().startswith(prefix.casefold()):
            return destination + value.replace("\\", "/")[len(prefix):]
        return value

    with store.write_transaction(dst) as db:
        for table in ("sessions", "seats", "entries", "turns", "steps", "step_files", "file_manifest", "turn_queue",
                      "deliveries", "projects", "subtasks", "subtask_events"):
            columns = [row["name"] for row in db.execute(f"PRAGMA table_info({table})")
                       if row["name"].endswith("_json") or row["name"] in ("cwd", "path", "scope_cwd")]
            for row in db.execute(f"SELECT rowid,* FROM {table}").fetchall():
                changes = {}
                for column in columns:
                    original = row[column]
                    if original is None:
                        continue
                    decoded = column.endswith("_json")
                    value = json.loads(original) if decoded else original
                    updated = relocate(value)
                    if updated != value:
                        changes[column] = store.dumps(updated) if decoded else updated
                _update(db, table, changes, "rowid=?", row[0])
        db.execute("UPDATE seats SET worktree_dir=NULL,worktree_branch=NULL,worktree_base=NULL,"
                   "extra_json=json_remove(COALESCE(extra_json,'{}'),'$.last_merged_tree','$.worktree_repo')")
    for sid in sessions:
        config.native_path(config.session_dir(dst, sid) / "log.jsonl").unlink(missing_ok=True)
        store.project_state_snapshot(dst, sid)


def _rows(sql, *args):
    with store._read_snapshot(hub()) as db:
        return store._select_all(db, sql, *args)


def _update(db, table, values, where, *args):
    if values:
        assignments = ", ".join(f"{key}=?" for key in values)
        db.execute(f"UPDATE {table} SET {assignments} WHERE {where}", (*values.values(), *args))


def _set_extra(db, table, where, args, fields):
    raw = db.execute(f"SELECT extra_json FROM {table} WHERE {where}", args).fetchone()[0]
    return store.dumps({**json.loads(raw or "{}"), **fields})


def session_ref(ref=None):
    ref = ref or os.environ.get("HARNESS_BOARD_SESSION")
    if not ref:
        raise BoardError("no session given (use --session or HARNESS_BOARD_SESSION)")
    return config.path_component(ref)


def _session(db, sid, *, active=False):
    config.path_component(sid)
    row = store._select_one(db, "SELECT * FROM sessions WHERE id=?", sid)
    if not row:
        raise BoardError("session not found", 404)
    if active and row["status"] != "active":
        raise BoardError("session archived", 409)
    return row


def _session_view(row):
    auto = row["auto_cfg"] or {}
    return {**row, "lead": row["lead_seat"], "created": row["created_at"], "updated": row["updated_at"],
            "auto": row["auto_cfg"], "probe": row["probe_cfg"], "prompt": row["prompt_cfg"],
            "confirm_dispatch": bool(auto.get("confirm_dispatch")), "relay": auto.get("relay", True),
            "archived": row["status"] == "archived"}


def sdir(sid):
    with store._read_snapshot(hub()) as db:
        _session(db, sid)
    return config.session_dir(hub(), sid)


def load_session(sid):
    with store._read_snapshot(hub()) as db:
        return {**_session_view(_session(db, sid)), "wakes": list_wakes(sid, conn=db)}


def create_session(title="", cwd=None, roots=None, sid=None, background=False, inline="sync", *, populate=None):
    root = hub()
    sid = config.path_component(sid or f"s-{uuid4().hex[:16]}")
    cwd = Path(cwd or os.getcwd()).resolve()
    with store.write_transaction(root) as db:
        if db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
            raise BoardError(f"session {sid} exists", 409)
        store.create_session(root, title or sid, cwd, session_id=sid, roots=roots or [cwd], conn=db)
        db.execute("UPDATE sessions SET lead_seat=NULL,baseline_json=? WHERE id=?",
                   (store.dumps({"state": "scanning"}), sid))
    directory = config.session_dir(root, sid)
    for name in ("turns", "blobs", "inbox"):
        config.native_path(directory / name).mkdir(parents=True, exist_ok=True)
    config.native_path(directory / "log.jsonl").touch(exist_ok=True)

    if populate is not None:
        populate(cwd)

    def baseline():
        with hub_pinned(root):
            _baseline(sid)

    if background:
        threading.Thread(target=baseline, daemon=True).start()
    elif inline == "detach":
        import subprocess
        import sys
        subprocess.Popen([sys.executable, "-B", str(ROOT / "board.py"), "_inline", sid, "0"],
                         env={**os.environ, "HARNESS_HUB_DIR": str(root)}, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    else:
        baseline()
    return load_session(sid)


def _baseline(sid):
    baseline = load_session(sid).get("baseline") or {}
    result = workspace.probe(hub(), sid, cause=STEP_INVENTORY, label="baseline",
                             force=baseline.get("state") in (None, "scanning"))
    with store.write_transaction(hub()) as db:
        stats = db.execute("SELECT COUNT(*),COALESCE(SUM(size),0),"
                           "COALESCE(SUM(CASE WHEN sha IS NOT NULL THEN size ELSE 0 END),0) "
                           "FROM file_manifest WHERE session_id=?", (sid,)).fetchone()
        baseline = {"state": "ready", "files": stats[0], "bytes": stats[1], "stored_bytes": stats[2]}
        _update(db, "sessions", {"baseline_json": store.dumps(baseline)}, "id=?", sid)
        store._defer_projection(db, hub(), sid)
    return result


def inline_baseline(sid, n):
    return _baseline(sid)


def list_sessions():
    rows = _rows(f"""SELECT s.*, (SELECT COUNT(*) FROM seats WHERE session_id=s.id) AS seats,
        (SELECT COUNT(*) FROM turns WHERE session_id=s.id AND status IN ({INFLIGHT_SQL})) AS running,
        (SELECT COUNT(*) FROM entries WHERE session_id=s.id AND kind='ask' AND state='open') AS open_asks,
        (SELECT COALESCE(MAX(n)+1,0) FROM steps WHERE session_id=s.id) AS steps,
        (SELECT ts FROM entries WHERE session_id=s.id ORDER BY seq DESC LIMIT 1) AS last_ts
        FROM sessions s ORDER BY created_at DESC""", *INFLIGHT)
    fields = ("id", "title", "cwd", "roots", "lead", "created", "status", "archived_at",
              "last_ts", "seats", "running", "open_asks", "steps")
    return [{key: _session_view(row).get(key) for key in fields} for row in rows]


def patch_session(sid, patch):
    with store.write_transaction(hub()) as db:
        row = _session(db, sid, active=True)
        values, extra, added_roots = {}, {}, []
        if "relay" in patch:
            patch = {**patch, "auto": {**(patch.get("auto_cfg") or {}), **(patch.get("auto") or {}),
                                      "relay": patch["relay"]}}
            patch.pop("auto_cfg", None)
        aliases = {"lead": "lead_seat", "auto": "auto_cfg", "probe": "probe_cfg", "prompt": "prompt_cfg"}
        for key, value in patch.items():
            field = aliases.get(key, key)
            if field in ("title", "cwd", "lead_seat"):
                if field == "lead_seat" and value is not None:
                    _seat(db, sid, value)
                values[field] = str(Path(value).resolve()) if field == "cwd" and value else value
            elif field in ("roots", "trust", "probe_cfg", "prompt_cfg", "auto_cfg", "markers", "targets"):
                if field == "roots" and value is not None:
                    value = [str(Path(item).resolve()) for item in value]
                    known = row["roots"] if row["roots"] is not None else [row["cwd"]]
                    added_roots = [item for item in value if not any(under(item, old) for old in known)]
                if isinstance(value, dict) and isinstance(row[field], dict):
                    value = config.merge_defaults(row[field], value)
                values[field + "_json"] = store.dumps(value)
            elif field in ("formats", "act", "receipt", "meta_brief"):
                extra[field] = value
        if extra:
            values["extra_json"] = _set_extra(db, "sessions", "id=?", (sid,), extra)
        _update(db, "sessions", {**values, "updated_at": now_iso()}, "id=?", sid)
        store._defer_projection(db, hub(), sid)
    if "roots" in patch:
        # what a newly added folder already holds is inventory; anything else this scan finds is an outside change
        workspace.probe(hub(), sid, cause=STEP_OUTSIDE, label="add root", first_listing=added_roots)
    return load_session(sid)


def _change_status(sid, status):
    with store.write_transaction(hub()) as db:
        _session(db, sid)
        busy = [r[0] for r in db.execute(
            f"SELECT id FROM turns WHERE session_id=? AND status IN ({INFLIGHT_SQL})", (sid, *INFLIGHT))]
        if busy and status == "archived":
            raise BoardError("session has running or queued turns", 409, running=busy)
        stamp = now_iso()
        extra = _set_extra(db, "sessions", "id=?", (sid,), {"archived_at": stamp if status == "archived" else None})
        _update(db, "sessions", {"status": status, "updated_at": stamp, "extra_json": extra}, "id=?", sid)
        store._defer_projection(db, hub(), sid)
    return load_session(sid)


def archive_session(sid, stop_=False):
    if stop_:
        stopped = stop_all(sid, clear_queues=True)
        deadline = time.monotonic() + 5
        while stopped["pending"] and time.monotonic() < deadline:
            time.sleep(0.05)
            stopped["pending"] = [tid for tid in stopped["pending"] if get_turn(sid, tid)["status"] in INFLIGHT]
    return _change_status(sid, "archived")


def unarchive_session(sid):
    return _change_status(sid, "active")


def delete_session(sid, confirm):
    if sid != confirm:
        raise BoardError("confirm must equal the session id")
    directory = sdir(sid)
    if directory.resolve().parent != (hub() / "sessions").resolve():
        raise BoardError("session directory is outside the hub", 409)
    archived = archive_session(sid, stop_=True)
    seats = _rows("SELECT * FROM seats WHERE session_id=? ORDER BY created_at,id", sid)
    tombstone = {"id": sid, "title": archived["title"], "cwd": archived["cwd"], "created": archived["created"],
                 "deleted": now_iso(), "seats": []}
    for seat in seats:
        worktrees.remove(hub(), sid, seat, cwd=archived["cwd"], force=True)
        leases = [seat["lease"] or {}, *(seat["past_leases"] or [])]
        tombstone["seats"].append({"id": seat["id"], "harness": seat["harness"],
                                  "handles": [lease["handle"] for lease in leases if lease.get("handle")]})
    with store.write_transaction(hub()) as db:
        for table in ("settle_effects", "deliveries", "wakes", "inbox_requests", "workspace_locks", "workspace_waiters",
                      "step_files", "steps", "file_manifest", "continuations", "gate_evidence", "projects",
                      "heartbeat_log", "meta_guards", "turn_tokens", "approvals", "browser_bindings", "subtasks",
                      "subtask_events", "subtask_conflicts", "turn_live_events", "turn_api_calls"):
            db.execute(f"DELETE FROM {table} WHERE session_id=?", (sid,))
        db.execute("DELETE FROM sessions WHERE id=?", (sid,))
    if directory.exists():
        shutil.rmtree(config.native_path(directory, force=True))
    with store._projection_lock(hub() / ".trash.lock"):
        with config.native_path(hub() / "trash.jsonl").open("ab") as stream:
            stream.write((store.dumps(tombstone) + "\n").encode("utf-8"))
    return {"deleted": sid, "killed": [], "tombstone": tombstone}


def _caller(sid):
    if os.environ.get("HARNESS_BOARD_SESSION") == sid:
        return os.environ.get("HARNESS_BOARD_SEAT") or HUMAN
    return HUMAN


def _called_turn(sid, conn=None):
    tid = os.environ.get("HARNESS_BOARD_TURN") if _caller(sid) != HUMAN else None
    if tid:
        with suppress(BoardError):
            turn = store.get_turn(hub(), sid, tid, conn=conn)
            if turn["seat"] == _caller(sid):
                return turn
    return {}


def _check_prose(sid):
    turn = _called_turn(sid)
    if turn.get("receipt_mode") == "json" and not turn.get("allow_prose"):
        raise BoardError("receipt seat cannot post prose from this turn", 403)


def _seat(db, sid, seat):
    row = store._select_one(db, "SELECT * FROM seats WHERE session_id=? AND id=?", sid, seat)
    if not row:
        raise BoardError(f"no seat {seat!r}", 404)
    return row


_SEAT_FIELDS = set("""label harness access preset model effort cwd add_dirs mounts env extra_args scope
receipt receipt_override tool_json_only worktree worktree_enabled lease_policy auto_policy capabilities mcp_tools
parent_seat timeout_sec args meta_role""".split())
_SEAT_JSON = {"add_dirs", "mounts", "env", "extra_args", "lease_policy", "auto_policy", "capabilities", "mcp_tools",
              "lease", "past_leases", "forked_from", "metrics", "handoff"}


def _seat_fields(fields):
    return {key: value for key, value in fields.items() if key in _SEAT_FIELDS}


def _seat_settings(fields, ad, defaults, session, *, creating=False):
    if fields.get("preset"):
        name = fields["preset"]
        shared = (defaults.get("seat_presets") or {}).get(name)
        specific = (ad.get("seat_presets") or {}).get(name)
        if shared is None and specific is None:
            raise BoardError(f"unknown seat preset {fields['preset']!r}")
        preset = {**(shared or {}), **(specific or {})}
        preset.pop("harness", None)
        fields = {**_seat_fields(preset), **fields}
    if creating or "access" in fields:
        fields["access"] = adapters.seat_access(ad, fields.get("access"))
    if fields.get("cwd") or creating:
        fields["cwd"] = str(Path(fields.get("cwd") or session["cwd"]).resolve())
    for old, new in (("receipt", "receipt_override"), ("worktree", "worktree_enabled")):
        if old in fields:
            fields[new] = fields.pop(old)
    for field in ("model", "effort"):
        if fields.get(field) == "":
            fields[field] = None
    default_effort = (ad.get("model_effort_defaults") or {}).get(fields.get("model"))
    if default_effort is not None and fields.get("effort") is None:
        fields["effort"] = default_effort
    return fields


def _add_seat(db, sid, body, *, source=None):
    sess = _session(db, sid, active=True)
    seat = body.get("id") or ""
    if not isinstance(seat, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,40}", seat) or seat == HUMAN:
        raise BoardError(f"bad seat id {seat!r}")
    if db.execute("SELECT 1 FROM seats WHERE session_id=? AND id=?", (sid, seat)).fetchone():
        raise BoardError(f"seat {seat} exists", 409)
    defaults = config.load_defaults(hub())
    preset = (defaults.get("seat_presets") or {}).get(body.get("preset")) or {}
    name = body.get("harness") or (source or {}).get("harness") or preset.get("harness")
    if not name:
        raise BoardError("seat needs a harness")
    ad = adapters.get_adapter(name, hub())
    fields = _seat_fields(body)
    if source:
        inherited = _seat_fields(source)
        for key in ("id", "label", "harness", "parent_seat"):
            inherited.pop(key, None)
        if name != source["harness"]:
            for key in ("model", "effort", "access", "preset"):
                inherited.pop(key, None)
        fields = {**inherited, **fields}
    fields.pop("harness", None)
    fields = _seat_settings(fields, ad, defaults, sess, creating=True)
    fields = {**_seat_fields(defaults.get("seat", {})), **fields}
    fields.pop("worktree", None)
    caller = _caller(sid)
    fields["label"] = fields.get("label") or seat
    fields["created_by"] = caller
    fields["spawned_by_seq"] = _called_turn(sid, db).get("trigger")
    fields.setdefault("parent_seat", source["id"] if source else caller if caller != HUMAN else None)
    if source:
        lease = source.get("lease") or {}
        fields["forked_from"] = {"seat": source["id"], "harness": source["harness"], "seq": lease.get("cursor"),
                                 "handle": lease.get("handle") if name == source["harness"] else None}
    return store.add_seat(hub(), sid, seat, name, conn=db, **fields)


def add_seat(sid, body):
    with store.write_transaction(hub()) as db:
        row = _add_seat(db, sid, body)
    return get_seat(sid, row["id"])


def fork_seat(sid, seat, body):
    with store.write_transaction(hub()) as db:
        row = _add_seat(db, sid, body, source=_seat(db, sid, seat))
    return get_seat(sid, row["id"])


def seal_golden_seat(sid, seat) -> dict:
    """Pin the idle seat's current lease for a later fork."""
    with store.write_transaction(hub()) as db:
        session = _session(db, sid, active=True)
        row = _seat(db, sid, seat)
        if row["running_turn"] or db.execute(
                f"SELECT 1 FROM turns WHERE session_id=? AND seat_id=? AND status IN ({INFLIGHT_SQL})",
                (sid, seat, *INFLIGHT)).fetchone():
            raise BoardError("seat is busy", 409)
        lease = row.get("lease") or {}
        handle = lease.get("handle")
        if not isinstance(handle, str) or not handle.strip():
            raise BoardError("seat has no valid lease handle", 409)
        last = store._select_one(db, """
            SELECT model, cwd, extra_json FROM turns WHERE session_id=? AND seat_id=? AND harness=?
            AND json_extract(lease_after_json, '$.handle')=? ORDER BY turn_num DESC LIMIT 1
            """, sid, seat, lease.get("harness") or row["harness"], handle) or {}
        cwd = lease.get("cwd") or last.get("cwd") or row["worktree_dir"] or row["cwd"] or session["cwd"]
        golden = {"handle": handle, "cursor": lease.get("cursor"), "harness": lease.get("harness") or row["harness"],
                  "model": lease.get("model", last.get("model", row["model"])), "cwd": cwd,
                  "git_head": workspace.git_state_capsule(cwd).get("head_commit"), "sealed_at": now_iso(),
                  "prefix_hash": lease.get("prefix_hash") or last.get("prefix_hash")}
        extra = _set_extra(db, "seats", "session_id=? AND id=?", (sid, seat), {"golden_lease": golden})
        _update(db, "seats", {"extra_json": extra}, "session_id=? AND id=?", sid, seat)
        store._defer_projection(db, hub(), sid)
    return golden


def patch_seat(sid, seat, body):
    with store.write_transaction(hub()) as db:
        sess, old = _session(db, sid, active=True), _seat(db, sid, seat)
        name = body.get("harness") or old["harness"]
        ad = adapters.get_adapter(name, hub())
        fields = _seat_settings(_seat_fields(body), ad, config.load_defaults(hub()), sess)
        if name != old["harness"]:
            # Changing vendor keeps what the seat is allowed to do when the new harness has that level too, and
            # only otherwise falls back to the new harness's default: a read-only seat must not turn into a writer.
            kept = old["access"] if old["access"] in (ad.get("access") or {}) else adapters.seat_access(ad)
            fields = {"model": None, "effort": None, "lease": None, "forked_from": None,
                      **({"access": kept} if "access" not in fields else {}), **fields}
            if old.get("lease"):
                fields["past_leases"] = [*(old.get("past_leases") or []),
                                         {**old["lease"], "reason": "harness changed", "ended": now_iso()}]
        if old["running_turn"] and any(key in fields and fields[key] != old.get(key)
                                       for key in ("harness", "access", "cwd", "worktree_enabled")):
            raise BoardError("seat is busy", 409)
        columns = {row[1] for row in db.execute("PRAGMA table_info(seats)")}
        values = {key + "_json" if key in _SEAT_JSON else key: store.dumps(value) if key in _SEAT_JSON else value
                  for key, value in fields.items() if key in columns or key in _SEAT_JSON}
        extra = {key: value for key, value in fields.items() if key not in columns and key not in _SEAT_JSON}
        values["extra_json"] = _set_extra(db, "seats", "session_id=? AND id=?", (sid, seat), extra)
        _update(db, "seats", values, "session_id=? AND id=?", sid, seat)
        store._defer_projection(db, hub(), sid)
    return get_seat(sid, seat)


def _clear_queue(db, sid, seat):
    rows = store.get_queue(hub(), sid, seat, conn=db)
    for item in rows:
        db.execute("UPDATE deliveries SET status='cancelled',target_queue_id=NULL WHERE session_id=? AND target_queue_id=?",
                   (sid, item["id"]))
        db.execute("UPDATE entries SET state='cancelled',updated_at=? WHERE session_id=? AND seq=? AND state='queued'",
                   (now_iso(), sid, item["seq"]))
    db.execute("DELETE FROM turn_queue WHERE session_id=? AND seat_id=?", (sid, seat))
    store._defer_projection(db, hub(), sid)
    return rows


def clear_queue(sid, seat):
    with store.write_transaction(hub()) as db:
        _session(db, sid, active=True)
        _seat(db, sid, seat)
        rows = _clear_queue(db, sid, seat)
    return {"seat": seat, "cleared": [row["seq"] for row in rows]}


def delete_seat(sid, seat, force=False):
    with store.write_transaction(hub()) as db:
        sess = _session(db, sid, active=True)
        row = _seat(db, sid, seat)
        if row["running_turn"]:
            raise BoardError("seat is busy", 409)
        removed = worktrees.remove(hub(), sid, row, cwd=sess["cwd"], force=force)
        _clear_queue(db, sid, seat)
        db.execute("DELETE FROM seats WHERE session_id=? AND id=?", (sid, seat))
        db.execute("UPDATE wakes SET status='cancelled' WHERE session_id=? AND seat_id=? AND status='pending'", (sid, seat))
        if seat == sess["lead_seat"]:
            next_seat = db.execute(
                "SELECT id FROM seats WHERE session_id=? ORDER BY created_at,id LIMIT 1", (sid,)).fetchone()
            db.execute("UPDATE sessions SET lead_seat=?,updated_at=? WHERE id=?",
                       (next_seat[0] if next_seat else None, now_iso(), sid))
    return {"deleted": seat, "worktree_removed": removed}


def worktree_status(sid, seat):
    return worktrees.status(hub(), get_seat(sid, seat))


def worktree_merge(sid, seat):
    session = load_session(sid)
    if session["status"] != "active":
        raise BoardError("session archived", 409)
    with runner._launch_lock(hub(), sid):
        return worktrees.merge(hub(), sid, get_seat(sid, seat), session["cwd"], holder=_called_turn(sid).get("id"))


def _seat_view(seat, definitions, first_call=None):
    lease = seat.get("lease") or {}
    last = lease.get("touched") or lease.get("born")
    idle = max(0, time.time() - datetime.fromisoformat(last).timestamp()) if last else None
    ad = definitions.get(seat["harness"], {})
    ttl = ad.get("cache_ttl_sec")
    if not lease.get("handle"):
        cache = "none"
    elif ttl is None:
        cache = "unknown"
    else:
        cache = "hot" if idle is not None and idle < ttl else "cold"
    observed = lease.get("ctx_window") or (first_call or {}).get("ctx_window")
    effective_window = getattr(adapters, "effective_ctx_window", None)
    window = (effective_window(ad, lease.get("model") or seat.get("model"), observed)
              if effective_window else observed or ad.get("ctx_window"))
    view = {**seat, "worktree": bool(seat["worktree_enabled"]), "cache": cache, "idle_sec": idle,
            "touched_estimated": lease.get("touched") is None, "ctx_window": window}
    if first_call is not None:
        view["first_call_cache"] = first_call
    return view


def _first_call_caches(db, sid, turn_ids):
    if not turn_ids:
        return {}
    params = ",".join("?" for _ in turn_ids)
    calls = store._select_all(db, f"""
        SELECT turn_id, response_id, call_index, idle_since_prev_sec, input_tokens, cache_read_tokens,
               cache_write_5m_tokens, cache_write_1h_tokens, ctx_window, ts
        FROM turn_api_calls WHERE session_id=? AND turn_id IN ({params})
        AND (is_first_call=1 OR (is_first_call IS NULL AND call_index IN (0, 1)))
        ORDER BY is_first_call DESC, call_index, id
        """, sid, *turn_ids)
    summaries = {}
    for call in calls:
        summaries.setdefault(call["turn_id"], call)
    return summaries


def get_state(sid):
    from .files import lenses_scan

    with store._read_snapshot(hub()) as db:
        value = store.get_state(hub(), sid, conn=db)
        value["session"]["wakes"] = list_wakes(sid, conn=db)
        first_calls = _first_call_caches(db, sid, [turn["id"] for turn in value["turns"]])
    by_seat = {}
    for turn in value["turns"]:
        if summary := first_calls.get(turn["id"]):
            turn["first_call_cache"] = summary
            by_seat[turn["seat_id"]] = summary
    definitions = adapters.load_adapters(hub())
    value["seats"] = [_seat_view(seat, definitions, by_seat.get(seat["id"])) for seat in value["seats"]]
    value["transitions"]["propose"] = {"accept": {"from": ["open"], "to": "done"},
                                       "dismiss": {"from": ["open"], "to": "dismissed"}}
    value["lenses_rev"] = lenses_scan(sid)[0]
    return value


def get_seat(sid, seat):
    with store._read_snapshot(hub()) as db:
        _seat(db, sid, seat)
        seats = store.get_state(hub(), sid, conn=db)["seats"]
    return _seat_view(next(row for row in seats if row["id"] == seat), adapters.load_adapters(hub()))


def get_log(sid, after=0, limit=None):
    return store.get_log(hub(), sid, int(after), int(limit) if limit not in (None, "") else None)


def _standing_work(sid, after, seats):
    with store._read_snapshot(hub()) as db:
        since = db.execute("SELECT MAX(ts) FROM entries WHERE session_id=? AND seq<=?", (sid, after)).fetchone()[0]
        projects = store._select_all(db, "SELECT * FROM projects WHERE session_id=? AND (status!='completed' "
                                     "OR (? IS NOT NULL AND json_extract(closure_json, '$.closed_at')>?)) "
                                     "ORDER BY created_at,id", sid, after, since or "")
        turns = store._select_all(db, "SELECT t.id,t.seat_id,t.project_id,t.status,t.retry_of,t.error_text,t.relay, "
                                  "json_extract(t.usage_json, '$.cost_usd') AS cost_usd, "
                                  "json_extract(e.data_json, '$.checks_returned') AS returned "
                                  "FROM turns t LEFT JOIN entries e ON t.session_id=e.session_id AND t.reply_seq=e.seq "
                                  "WHERE t.session_id=? AND t.project_id IS NOT NULL ORDER BY t.turn_num DESC", sid)
        gates = store._select_all(db, "SELECT project_id,turn_id,criterion_id,passed FROM gate_evidence "
                                  "WHERE session_id=? ORDER BY created_at DESC,rowid DESC", sid)
    by_project, by_gate = defaultdict(list), defaultdict(list)
    for turn in turns:
        by_project[turn["project_id"]].append(turn)
    for gate in gates:
        by_gate[gate["project_id"]].append(gate)
    waiting = {(item["project_id"], seat["id"]) for seat in seats for item in seat.get("queue") or []}
    work = []
    for project in projects:
        pid, owner = project["id"], project["owner_seat"]
        turns, gates = by_project[pid], by_gate[pid]
        latest = turns[0] if turns else {}
        finished = next((turn for turn in turns if turn["status"] not in INFLIGHT), {})
        # A returned turn remains visible while its retry is queued. The retry takes over once it starts.
        active = next((turn for turn in turns if turn["status"] in INFLIGHT
                       and not (turn["status"] == "queued" and turn["retry_of"] == finished.get("id")
                                and finished.get("returned"))), None)
        checks = {}
        for gate in gates:
            if gate["turn_id"] == gates[0]["turn_id"]:
                checks.setdefault(gate["criterion_id"], gate["passed"])
        reason = waiting_on = None
        if project["status"] == "completed":
            status = "closed"
        elif project["paused"]:
            status = "paused"
        elif active:
            status, waiting_on = "working", active["seat_id"]
        elif finished.get("returned"):
            status, waiting_on = "returned", finished["seat_id"]
        elif finished.get("status") in ("failed", "timeout", "stopped"):
            status, reason = "stuck", finished["error_text"] or finished["status"]
        elif checks and not all(checks.values()) and project["retries_used"] >= project["max_retries"]:
            status, reason = "stuck", "retry_budget_exhausted"
        elif checks and not all(checks.values()) and project["auto_turns_used"] >= project["max_auto_turns"]:
            status, reason = "stuck", "automatic_turn_budget_exhausted"
        elif project["blocked_reason"]:
            status, reason = "stuck", project["blocked_reason"]
        elif finished.get("status") == "done":
            status, waiting_on = "handed_back", owner if (pid, owner) in waiting else HUMAN
        else:
            status, reason = "stuck", "queued_turn" if any(key == pid for key, _ in waiting) else "missing_turn"
        # A return is the same seat getting the order again, whether the board or the dispatcher sent it back.
        orders = Counter(turn["seat_id"] for turn in turns if not turn["relay"])
        work.append({"id": pid, "name": store.project_name(pid), "goal": project["goal"], "state": status,
                     "seat": latest.get("seat_id"), "owner": owner,
                     "since": project["created_at"], "turns": len(turns),
                     "returns": sum(count - 1 for count in orders.values()),
                     "checks": [sum(checks.values()), len(checks)] if checks else None,
                     "cost_usd": sum(turn["cost_usd"] or 0 for turn in turns), "waiting_on": waiting_on,
                     **({"reason": reason} if reason else {})})
    return work


def standing(sid, after=None):
    """Where a session stands for the person, in one answer: who is working on what, what was said to them since
    `after` (a board seq), what waits for their word, which of their own messages are not taken yet and when they
    will be, what was spent. `quiet` is true when nothing is working and nothing of theirs is waiting."""
    state = get_state(sid)
    after = int(after) if after not in (None, "") else None
    labels = {seat["id"]: seat.get("label") or seat["id"] for seat in state["seats"]}
    live_ads = {seat["id"]: bool(adapters.get_adapter(seat["harness"], hub()).get("live_input")) for seat in state["seats"]}
    working, taking = [], {}
    for turn in state["turns"]:
        if turn["status"] not in INFLIGHT:
            continue
        last = _rows("SELECT ev, ts, data_json FROM turn_live_events WHERE session_id=? AND turn_id=? ORDER BY i DESC LIMIT 1",
                     sid, turn["id"])
        closed = _rows("SELECT text FROM turn_live_events WHERE session_id=? AND turn_id=? AND ev='input_closed' LIMIT 1",
                       sid, turn["id"])
        # A running turn takes what the person says at once only while its CLI still reads input.
        taking[turn["seat_id"]] = turn["status"] == "running" and live_ads.get(turn["seat_id"], False) and not closed
        holder = (turn.get("waiting_on") or {}).get("seat_id")
        working.append({"seat": turn["seat_id"], "label": labels.get(turn["seat_id"]), "turn": turn["id"],
                        "status": turn["status"], "started": turn.get("started_at"), "from": turn.get("trigger_from"),
                        "doing": (last[0].get("data") or {}).get("current_action") if last else None,
                        "last_event": last[0]["ts"] if last else None,
                        "waiting_on": holder, "look_only": bool(turn.get("look_only")), "takes_input": taking[turn["seat_id"]]})
    rows = get_log(sid, after or 0) if after is not None else get_log(sid)
    by_reply = {turn["reply_seq"]: turn for turn in state["turns"] if turn.get("reply_seq")}

    def said(row):
        turn = by_reply.get(row["seq"]) or {}
        shown = [ref.get("path") or ref.get("url") for ref in row.get("refs") or [] if isinstance(ref, dict)]
        shown += ((row.get("data") or {}).get("receipt") or {}).get("artifact_paths") or []
        return {"seq": row["seq"], "ts": row["ts"], "from": row["from"], "kind": row["kind"], "text": row["text"],
                "shows": [path for path in dict.fromkeys(shown) if path], "turn": turn.get("id"),
                "evidence": (row.get("data") or {}).get("evidence"),
                "cost_usd": (turn.get("usage") or {}).get("cost_usd"), "signals": turn.get("signals") or []}

    to_you = [said(row) for row in rows if HUMAN in (row.get("to") or []) and row["kind"] in ("msg", "ask", "note")
              and row["from"] != HUMAN and (after is not None or row.get("state") == "open")]
    waiting = [{"seq": item.get("seq"), "seat": seat["id"], "text": (item.get("text") or "")[:200],
                "heard": "now" if taking.get(seat["id"]) else "after its turn" if seat.get("running_turn") else "next sweep"}
               for seat in state["seats"] for item in seat.get("queue") or [] if item.get("from_seat") == HUMAN]
    spent = {}
    for turn in state["turns"]:
        if after is None or (turn.get("trigger_seq") or 0) > after:
            spent[turn["seat_id"]] = round(spent.get(turn["seat_id"], 0) + ((turn.get("usage") or {}).get("cost_usd") or 0), 2)
    return {
        "session": {key: state["session"].get(key) for key in ("id", "title", "status")}, "seq": state["seq"],
        "working": working, "work": _standing_work(sid, after, state["seats"]), "to_you": to_you,
        "asks": [said(row) for row in state["asks"] if row.get("state") == "open" and HUMAN in (row.get("to") or [])],
        # only what is held for the person's word; what the seats settled themselves is listed apart, to glance at
        "to_decide": [{"seq": row["seq"], "from": row["from"], "kind": row["kind"], "text": row["text"]}
                      for row in state["pins"] if row.get("state") == "proposed"]
                     + [{"approval": row["id"], "kind": "approval", "text": str(row.get("summary") or row.get("payload_json") or "")[:400]}
                        for row in list_approvals(sid, "pending")],
        "decided_for_you": [{"seq": row["seq"], "from": row["from"], "text": row["text"]}
                            for row in state["worklog"] if row.get("state") == "open"
                            and (after is None or row["seq"] > after)],
        # the work order checks the board ran itself on what a seat handed back
        "checked": [{"seq": row["seq"], "from": row["from"], "turn": (row.get("data") or {}).get("turn"),
                     "passed": sum(check["passed"] for check in row["data"]["checks"]), "total": len(row["data"]["checks"]),
                     "returned": bool(row["data"].get("checks_returned")),
                     "failed": [check["command"] for check in row["data"]["checks"] if not check["passed"]]}
                    for row in rows if (row.get("data") or {}).get("checks")],
        "yours_waiting": waiting, "alarms": state["session"].get("wakes") or [],
        "spent_usd": spent,
        "quota": [{"vendor": q["vendor"], "used": q.get("used_ratio"), "state": q.get("status_state")} for q in quotas()],
        "quiet": not working and not waiting,
    }


def list_turns(sid):
    return [store._turn_view(row) for row in _rows("SELECT * FROM turns WHERE session_id=? ORDER BY turn_num", sid)]


def get_turn(sid, tid):
    with store._read_snapshot(hub()) as db:
        turn = store.get_turn(hub(), sid, tid, conn=db)
        if summary := _first_call_caches(db, sid, [tid]).get(tid):
            turn["first_call_cache"] = summary
    return turn


def turn_live(sid, tid, after=0):
    return [{"turn": tid, "seat": row["seat_id"], **{key: row[key] for key in ("i", "ts", "ev", "text", "data")}}
            for row in _rows("SELECT * FROM turn_live_events WHERE session_id=? AND turn_id=? AND i>? ORDER BY i",
                             sid, tid, int(after))]


def topology(sid):
    return store.topology(hub(), sid)


def recover(sid):
    sdir(sid)
    return runner.recover(hub(), sid)


def stop(sid, seat=None, tid=None):
    if tid is None and seat is None:
        seat = _caller(sid) if _caller(sid) != HUMAN else load_session(sid)["lead"]
    return runner.stop(hub(), sid, seat, tid)


def stop_all(sid, clear_queues=False):
    return runner.stop_all(hub(), sid, clear_queues)


def release(sid, seat, reason="manual"):
    inbox.do_action(hub(), sid, "release", {"seat": seat, "reason": reason})
    return get_seat(sid, seat)


def _action(sid, action, body):
    _check_prose(sid)
    result = inbox.do_action(hub(), sid, action, body, sender=body.get("from") or _caller(sid))
    for admission in [*(result.get("turns") or []), result.get("turn")]:
        runner.spawn_admitted(hub(), sid, admission)
    return result


def post_entry(sid, body):
    return _action(sid, "entry", body)


def say(sid, body):
    result = _action(sid, "say", body)
    result["turns"] = [_admission_view(turn) for turn in result["turns"]]
    return result


def mark(sid, body):
    if body.get("op") == "accept":
        rows = _rows("SELECT kind,data_json FROM entries WHERE session_id=? AND seq=?", sid, body.get("re"))
        if rows and rows[0]["kind"] != "pin" and isinstance((rows[0]["data"] or {}).get("propose"), dict):
            body = {**body, "op": "done"}
    result = _action(sid, "mark", body)
    if "turn" in result:
        result["turn"] = _admission_view(result["turn"])
    return result


def _admission_view(result):
    if result.get("queued"):
        item = result["queued_item"]
        return {**result, "seat": item["seat_id"], "trigger": item["seq"], "delivery_id": item["delivery_id"]}
    return result.get("turn") or result


def start_turn(sid, seat, *, text=None, model=None, effort=None, fresh=False, refs=None, detach=False,
               timeout=None, re_=None, trigger=None, allow_prose=False, delivery_id=None, **options):
    if text or refs or re_ is not None:
        _check_prose(sid)
    caller = _called_turn(sid)
    if not detach and caller.get("seat") == seat and caller["status"] in INFLIGHT:
        raise BoardError("cannot wait for a delivery to the calling seat", 409)
    with store.write_transaction(hub()) as db:
        _session(db, sid, active=True)
        if trigger is not None:
            row = store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", sid, trigger)
            if type(trigger) is not int or not row or seat not in (row["to"] or []):
                raise BoardError("trigger must address this seat")
        target = _seat(db, sid, seat)
        if not (target["running_turn"] or text or refs or re_ is not None or trigger is not None
                or options.get("project_id") or options.get("attempt_id")) and store.get_queue(hub(), sid, seat, conn=db):
            overrides = {"model": model, "effort": effort, "fresh": fresh or None, "timeout_sec": timeout,
                         "allow_prose": allow_prose or None}
            tid = runner._promote(hub(), sid, seat, db, overrides=overrides)
            if tid is None:
                raise BoardError("queued delivery could not be started", 409)
            admission = {"ok": True, "queued": False, "turn": store.get_turn(hub(), sid, tid, conn=db)}
            store._record_delivery(db, sid, delivery_id, admission["turn"]["project_id"],
                                   admission["turn"]["attempt_id"], "admitted", admission, turn_id=tid)
        else:
            hop = options.pop("hop", (caller.get("hop") or 0) + 1 if caller.get("id") else 0)
            admission = store.admit_turn(hub(), sid, seat, text=text, model=model, effort=effort, fresh=fresh, refs=refs,
                                         timeout_sec=timeout, re_seq=trigger if trigger is not None else re_,
                                         from_seat=row["from_seat"] if trigger is not None else _caller(sid),
                                         parent_turn=caller.get("id"), hop=hop, allow_prose=allow_prose,
                                         order_text=row["text"] if trigger is not None else None,
                                         delivery_id=delivery_id, conn=db, **options)
    if admission.get("turn"):
        tid = admission["turn"]["id"]
        if detach:
            runner.spawn_admitted(hub(), sid, admission)
            return get_turn(sid, tid)
        return runner.execute_turn(hub(), sid, tid)
    return _admission_view(admission)


def wait_for_delivery(sid, seat, result):
    if _called_turn(sid).get("seat") == seat:
        raise BoardError("cannot wait for a delivery to the calling seat", 409)
    while True:
        rows = _rows("SELECT target_turn_id,status FROM deliveries WHERE session_id=? AND delivery_id=?",
                     sid, result["delivery_id"])
        if not rows or rows[0]["status"] == "cancelled":
            raise BoardError("the queued request no longer has a receiver", 409)
        if tid := rows[0]["target_turn_id"]:
            turn = get_turn(sid, tid)
            if turn["status"] not in INFLIGHT:
                return turn
        elif not get_seat(sid, seat)["running_turn"]:
            raise BoardError("the request is queued for manual continuation", 409)
        recover(sid)
        time.sleep(0.1)


def turn_delivery_status(turn):
    return turn.get("effective_delivery_status") or turn.get("delivery_status") or turn["status"]


def delivery_verdict(turn):
    frozen = turn.get("frozen_outcome") or {}
    return {
        "process_exit_code": turn.get("process_exit_code", frozen.get("process_exit_code", turn.get("exit_code"))),
        "claimed_receipt_status": turn.get("claimed_receipt_status", frozen.get("claimed_receipt_status")),
        "effective_delivery_status": turn_delivery_status(turn) if "status" in turn else None,
    }


def preview(sid, seat_id, text=None, fresh=False):
    state = store.get_state(hub(), sid)
    seat = next((row for row in state["seats"] if row["id"] == seat_id), None)
    if seat is None:
        raise BoardError("seat not found", 404)
    session = state["session"]
    ad = adapters.get_adapter(seat["harness"], hub())
    mode, _ = runner._lease_mode({"fresh": fresh}, seat, ad)
    rows = get_log(sid)
    seqs = None
    if text:
        seq = state["seq"] + 1
        seqs = [seq]
        rows.append({"seq": seq, "ts": now_iso(), "kind": "msg", "from": HUMAN, "to": [seat_id],
                     "text": text, "refs": [], "data": {}})
    rendered, _, _, images = prompt.build_prompt(hub(), sid, seat, mode, rows=rows, seats=state["seats"],
        trigger_seqs=seqs, receipt=receipt.receipt_mode(session, seat, False, hub_dir=hub()), session=session, adapter=ad,
        asked_fresh=bool(fresh))
    view = _seat_view(seat, {seat["harness"]: ad})
    return {"mode": mode, "reason": "fresh" if fresh else mode, "prompt_chars": len(rendered),
            "est_tokens": (len(rendered) + 3) // 4, "lease_ctx_tokens": (seat.get("metrics") or {}).get("ctx_tokens", 0)
            if mode == "resume" else 0, "cache": view["cache"], "idle_sec": view["idle_sec"], "images": images,
            "prompt": rendered}


def kit_list():
    defaults = config.load_defaults(hub())
    return {"files": sorted(path.name for path in config.KIT.iterdir() if path.is_file() and not path.name.startswith(".")),
            "lead_mounts": defaults.get("lead_mounts") or [], "lead_seat": defaults.get("lead_seat") or {}}


def kit_read(name):
    path = config.KIT / config.path_component(name)
    if not path.is_file():
        raise BoardError("not found", 404)
    return {"name": name, "text": path.read_text(encoding="utf-8-sig")}


def kit_write(name, text):
    path = config.KIT / config.path_component(name)
    data = str(text or "").encode("utf-8")
    config.atomic_write(path, data)
    return {"name": name, "bytes": len(data)}


def wake_policy():
    return config.dflt("wake", fallback={}, hub_dir=hub())


def _wake_view(row):
    return {**row, "seat": row["seat_id"], "by": row["created_by"],
            "at": datetime.fromtimestamp(row["fire_at"]).astimezone().isoformat(timespec="seconds")}


def list_wakes(sid, *, conn=None):
    with store._read_snapshot(hub(), conn) as db:
        rows = store._select_all(db, "SELECT * FROM wakes WHERE session_id=? AND status='pending' ORDER BY id", sid)
    return [_wake_view(row) for row in rows]


def schedule_wake(sid, body, now=None):
    now = time.time() if now is None else now
    policy = wake_policy()
    text = str(body.get("text") or "").strip()
    if not text:
        raise BoardError("wake needs --text")
    fire = runner.wake_time(str(body.get("in") or ""), body.get("at"), now, now + float(policy.get("min_sec", 60)))
    caller = _caller(sid)
    with store.write_transaction(hub()) as db:
        session = _session(db, sid, active=True)
        seat = body.get("seat") or (caller if caller != HUMAN else session["lead_seat"])
        cwd = _seat(db, sid, seat).get("cwd") or session["cwd"]
        if sum(row["seat"] == seat for row in list_wakes(sid, conn=db)) >= int(policy.get("max_pending", 3)):
            raise BoardError("wake pending limit reached", 409)
        wake = {"session_id": sid, "seat_id": seat, "fire_at": fire, "text": text, "created_by": caller,
                "project_id": body.get("project_id"), "attempt_id": body.get("attempt_id"),
                "delivery_id": f"wake:{uuid4().hex}", "created_at": now_iso(),
                "when_json": store.dumps({"command": body["when"], "cwd": cwd}) if body.get("when") else None}
        wake["id"] = store._insert(db, "wakes", wake).lastrowid
        view = _wake_view(store.row_dict(wake))
        entry = store.append_entry(hub(), sid, kind="wake", from_seat=caller, text=text,
                                   data={"seat": seat, "at": view["at"], "wake_id": wake["id"]}, conn=db)
    return {"wake": view, "entry": entry}


def cancel_wake(sid, wid):
    with store.write_transaction(hub()) as db:
        _session(db, sid, active=True)
        row = store._select_one(db, "SELECT * FROM wakes WHERE session_id=? AND id=? AND status='pending'", sid, wid)
        if row is None:
            raise BoardError(f"no alarm #{wid}", 404)
        db.execute("UPDATE wakes SET status='cancelled' WHERE id=?", (wid,))
        source = db.execute("SELECT seq FROM entries WHERE session_id=? AND kind='wake' "
                            "AND json_extract(data_json,'$.wake_id')=?", (sid, wid)).fetchone()
        if source:
            store.append_entry(hub(), sid, kind="mark", from_seat=_caller(sid), re=source[0],
                               data={"op": "dismiss"}, conn=db)
        store._defer_projection(db, hub(), sid)
    return {"cancelled": _wake_view(row)}


def _wake_happened(wake, looks, now):
    """Look at what an alarm waits for: its command, run where the seat works, tells by exit code 0 that it happened."""
    when = wake["when"]
    if now - when.get("looked_at", 0) < looks["every_sec"]:
        return False
    run = engine._run_gate(when["command"], when["cwd"], looks["timeout_sec"])
    when.update(looked_at=now, exit_code=run["exit_code"], output=run["output"].strip()[-looks["tail_chars"]:])
    with store.write_transaction(hub()) as db:
        db.execute("UPDATE wakes SET when_json=? WHERE id=? AND status='pending'", (store.dumps(when), wake["id"]))
    return run["passed"]


def fire_due_wakes(sid, now=None):
    now = time.time() if now is None else now
    policy = wake_policy()
    words = policy.get("words") or {}
    voice = config.dflt("act", "sender", HUMAN, hub_dir=hub()) or HUMAN
    results = []
    for wake in list_wakes(sid):
        # An alarm that waits for something goes off when it happens, and at its time whether or not it has.
        happened = bool(wake["when"]) and _wake_happened(wake, policy["when"], now)
        if not happened and wake["fire_at"] > now:
            continue
        said = "fire_happened" if happened else "fire_not_yet" if wake["when"] else "fire"
        with store.write_transaction(hub()) as db:
            row = store._select_one(db, "SELECT * FROM wakes WHERE id=? AND status='pending'", wake["id"])
            if not row:
                continue
            # A closed work order no longer holds an alarm set during it: the alarm fires as the seat's own.
            project = row["project_id"] and store._select_one(
                db, "SELECT status FROM projects WHERE id=?", row["project_id"])
            bound = bool(project and project["status"] == "active")
            try:
                admitted = store.admit_turn(hub(), sid, row["seat_id"], from_seat=voice,
                    text=(words.get(said) or "{text}").format(
                        text=row["text"], at=wake["at"][11:16], by=row["created_by"],
                        **{key: (wake["when"] or {}).get(key) for key in ("command", "exit_code", "output")}),
                    project_id=row["project_id"] if bound else None,
                    attempt_id=row["attempt_id"] if bound else None,
                    delivery_id=row["delivery_id"] or f"wake:{row['id']}", separate=True, conn=db)
            except BoardError as error:
                if error.status == 409:
                    continue
                if error.status != 404:
                    raise
                db.execute("UPDATE wakes SET status='failed' WHERE id=?", (row["id"],))
                store.append_entry(hub(), sid, kind="msg", from_seat=voice, to=[HUMAN], conn=db,
                                   text=(words.get("failed") or "{error}").format(error=str(error)))
                continue
            db.execute("UPDATE wakes SET status='fired' WHERE id=?", (row["id"],))
            store._defer_projection(db, hub(), sid)
        runner.spawn_admitted(hub(), sid, admitted)
        results.append(admitted)
    return results


def quotas(refresh=False, *, collect=False):
    if collect and not refresh:
        if "agy" in adapters.load_adapters(hub()):
            adapters.collect_agy_quota(hub())
    return adapters.quota_snapshot(hub(), refresh=refresh)


def list_projects(sid):
    return _rows("SELECT * FROM projects WHERE session_id=? ORDER BY created_at,id", sid)


def project_action(sid, action, pid=None, body=None):
    body = dict(body or {})
    if action == "create":
        if "id" in body:
            body.setdefault("project_id", body.pop("id"))
        return engine.create_project(hub(), sid, **body)
    if action == "event":
        result = engine.emit_external_event(hub(), sid, project_id=pid, **body)
        for admission in result["fired"]:
            runner.spawn_admitted(hub(), sid, admission)
        return result
    if action == "cancel-continuation":
        cid = body["continuation_id"]
        if pid is None:
            rows = _rows("SELECT project_id FROM continuations WHERE session_id=? AND id=?", sid, cid)
            if not rows:
                raise BoardError("continuation not found", 404)
            pid = rows[0]["project_id"]
        return engine.cancel_continuation(hub(), pid, cid, session_id=sid, actor=_caller(sid))
    if action == "gate-run":
        if not body.get("cwd"):
            body["cwd"] = load_session(sid)["cwd"]
        return engine.run_project_gate(hub(), sid, pid, **body)
    if action == "close":
        return engine.close_project(hub(), sid, pid, **body)
    methods = {"show": engine.get_project, "pause": engine.pause_project, "resume": engine.resume_project,
               "checkpoint": engine.record_checkpoint, "gate": engine.record_gate_evidence,
               "continuations": engine.list_continuations}
    return methods[action](hub(), pid, session_id=sid, **body)


def list_approvals(sid, status=None):
    if status is None:
        return _rows("SELECT * FROM approvals WHERE session_id=? ORDER BY created_at,id", sid)
    return _rows("SELECT * FROM approvals WHERE session_id=? AND status=? ORDER BY created_at,id", sid, status)


def decide_approval(sid, aid, decision):
    if _caller(sid) != HUMAN:
        raise BoardError("only the human can decide dispatch approvals", 403)
    result = mcp_bridge.decide_approval(hub(), sid, aid, decision, HUMAN)
    runner.spawn_admitted(hub(), sid, result)
    return result


def heartbeat_status(sid):
    rows = _rows("SELECT * FROM heartbeat_log WHERE session_id=? ORDER BY id DESC LIMIT 1", sid)
    return {"heartbeat": rows[0] if rows else None}


def health_hooks(sid, body=None):
    sdir(sid)
    if body is not None:
        return {"hooks": engine.set_health_hooks(hub(), body.get("hooks"), actor=_caller(sid))}
    path, _ = engine._hook_paths(hub())
    return {"hooks": engine._read_hooks(path), "observation": engine._health_tick(hub())}


def heartbeat_once(sid, now=None):
    result = engine.run_heartbeat_once(hub(), sid, now=now)
    for wake in result["wakes"]:
        runner.spawn_admitted(hub(), sid, wake)
    return result


def run_meta(sid, role):
    wake = engine.run_meta(hub(), sid, role)
    runner.spawn_admitted(hub(), sid, wake)
    return wake


def subtask_action(sid, action, body):
    from . import browser

    sdir(sid)
    methods = {"register": ("subtask", browser.register_subtask), "event": ("event", browser.ingest_subtask_event),
               "replay": ("events", browser.replay_subtask_events), "list": ("subtasks", browser.list_subtasks),
               "import": ("imported", browser.import_parent_summary),
               "conflicts": ("conflicts", browser.list_subtask_conflicts)}
    field, method = methods[action]
    body = dict(body)
    if action == "event":
        body.setdefault("attempt", 1)
    return {field: method(hub(), sid, **body)}


def bind_browser(*, instance_id, session_id, seat_id, target_id, url, conversation_id=None):
    from . import browser

    with store._read_snapshot(hub()) as db:
        _session(db, session_id, active=True)
        _seat(db, session_id, seat_id)
    return browser.bind_target(hub(), instance_id=instance_id, session_id=session_id, seat_id=seat_id,
                               target_id=target_id, url=url, conversation_id=conversation_id)
