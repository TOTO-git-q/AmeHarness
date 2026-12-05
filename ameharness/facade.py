"""Board operations shared by the CLI and loopback server."""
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

from . import adapters, admission, config, engine, inbox, jobs, mail, orders, prompt, runner, store, work, workspace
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
        if busy:
            raise BoardError("stop running turns before switching hub directory", 409, running=busy)
        migrated = []
        if migrate and path_key(old) != path_key(dst):
            # An open order's checkout is a Git worktree registered at its old path: a copy of it is not one.
            held = _rows(f"SELECT session_id, name FROM orders WHERE checkout IS NOT NULL "
                         f"AND state NOT IN ({', '.join('?' for _ in orders.FINAL)})", *orders.FINAL)
            if held:
                raise BoardError("merge or drop the open work orders before moving the hub", 409, orders=held)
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
                      "subtasks", "subtask_events"):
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
    return {**row, "lead": row["lead_seat"], "created": row["created_at"], "updated": row["updated_at"],
            "auto": row["auto_cfg"], "probe": row["probe_cfg"], "prompt": row["prompt_cfg"],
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
    work.workspace(root, sid)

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
        aliases = {"lead": "lead_seat", "auto": "auto_cfg", "probe": "probe_cfg", "prompt": "prompt_cfg"}
        for key, value in patch.items():
            field = aliases.get(key, key)
            if field in ("title", "cwd", "lead_seat"):
                if field == "lead_seat" and value is not None:
                    _seat(db, sid, value)
                values[field] = str(Path(value).resolve()) if field == "cwd" and value else value
            elif field in ("roots", "trust", "probe_cfg", "prompt_cfg", "auto_cfg", "targets"):
                if field == "roots" and value is not None:
                    value = [str(Path(item).resolve()) for item in value]
                    known = row["roots"] if row["roots"] is not None else [row["cwd"]]
                    added_roots = [item for item in value if not any(under(item, old) for old in known)]
                if isinstance(value, dict) and isinstance(row[field], dict):
                    value = config.merge_defaults(row[field], value)
                values[field + "_json"] = store.dumps(value)
            elif field == "formats":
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
        leases = [seat["lease"] or {}, *(seat["past_leases"] or [])]
        tombstone["seats"].append({"id": seat["id"], "harness": seat["harness"],
                                  "handles": [lease["handle"] for lease in leases if lease.get("handle")]})
    with store.write_transaction(hub()) as db:
        for table in ("settle_effects", "wakes", "inbox_requests", "step_files", "steps", "file_manifest",
                      "heartbeat_log", "meta_guards", "turn_tokens", "browser_bindings", "subtasks",
                      "subtask_events", "subtask_conflicts", "turn_live_events", "turn_api_calls", "jobs", "verdicts"):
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


def _seat(db, sid, seat):
    row = store._select_one(db, "SELECT * FROM seats WHERE session_id=? AND id=?", sid, seat)
    if not row:
        raise BoardError(f"no seat {seat!r}", 404)
    return row


_SEAT_FIELDS = set("""label harness access preset model effort cwd add_dirs mounts env extra_args scope
lease_policy auto_policy capabilities
parent_seat timeout_sec args meta_role""".split())
_SEAT_JSON = {"add_dirs", "mounts", "env", "extra_args", "lease_policy", "auto_policy", "capabilities",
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
        cwd = lease.get("cwd") or last.get("cwd") or row["cwd"] or session["cwd"]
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
                                       for key in ("harness", "access", "cwd")):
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
    rows = store._select_all(db, "SELECT seq FROM turn_queue WHERE session_id=? AND seat_id=? "
                             "AND taken_by IS NULL ORDER BY id", sid, seat)
    db.execute("DELETE FROM turn_queue WHERE session_id=? AND seat_id=? AND taken_by IS NULL", (sid, seat))
    store._defer_projection(db, hub(), sid)
    return rows


def clear_queue(sid, seat):
    with store.write_transaction(hub()) as db:
        _session(db, sid, active=True)
        _seat(db, sid, seat)
        rows = _clear_queue(db, sid, seat)
    return {"seat": seat, "cleared": [row["seq"] for row in rows]}


def delete_seat(sid, seat):
    with store.write_transaction(hub()) as db:
        sess = _session(db, sid, active=True)
        row = _seat(db, sid, seat)
        if row["running_turn"] or db.execute(
            "SELECT 1 FROM orders WHERE session_id=? AND (assignee=? OR like_seat=?) AND state NOT IN (?,?)",
            (sid, seat, seat, *orders.FINAL)
        ).fetchone():
            raise BoardError("seat is busy", 409)
        _clear_queue(db, sid, seat)
        db.execute("DELETE FROM seats WHERE session_id=? AND id=?", (sid, seat))
        db.execute("UPDATE wakes SET status='cancelled' WHERE session_id=? AND seat_id=? AND status='pending'", (sid, seat))
        if seat == sess["lead_seat"]:
            next_seat = db.execute(
                "SELECT id FROM seats WHERE session_id=? ORDER BY created_at,id LIMIT 1", (sid,)).fetchone()
            db.execute("UPDATE sessions SET lead_seat=?,updated_at=? WHERE id=?",
                       (next_seat[0] if next_seat else None, now_iso(), sid))
    return {"deleted": seat}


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
    view = {**seat, "cache": cache, "idle_sec": idle,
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


def _order_verdicts(db, sid, order):
    result = jobs._check_results(db, sid, order)
    if order["state"] == "review" and order["reason"] == "check_undecided":
        event = store._select_one(
            db, "SELECT data_json FROM entries WHERE session_id=? AND kind='event' "
            "AND json_extract(data_json,'$.order')=? AND json_extract(data_json,'$.revision')=? ORDER BY seq DESC",
            sid, order["name"], order["revision"])
        if event:
            for command, status in (event["data"].get("verdicts") or {}).items():
                if status == "undecided" and result.get(command) == "missing":
                    result[command] = status
    return result


def _order_summaries(db, root, sid, rows):
    """One shape for a work order wherever the person sees it (standing, /orders): its own fields, its required
    checks' results on its current candidate, how often it came back, and what its turns cost."""
    costs = {row["order_name"]: row for row in store._select_all(
        db, "SELECT order_name, COUNT(*) AS turns, SUM(json_extract(usage_json,'$.cost_usd')) AS cost_usd "
        "FROM turns WHERE session_id=? AND order_name IS NOT NULL GROUP BY order_name", sid)}
    most = config.dflt("orders", "max_returns", hub_dir=root)
    return [{**order, "verdicts": _order_verdicts(db, sid, order), "returns_used": max(0, most - order["returns_left"]),
             "turns": costs.get(order["name"], {}).get("turns", 0),
             "cost_usd": costs.get(order["name"], {}).get("cost_usd") or 0} for order in rows]


def _standing_work(sid, after):
    root = hub()
    with store._read_snapshot(root) as db:
        states = None if after is not None else [state for state in orders.STATES if state not in orders.FINAL]
        finalized, since = set(), None
        if after is not None:
            since = db.execute("SELECT MAX(ts) FROM entries WHERE session_id=? AND seq<=?",
                               (sid, after)).fetchone()[0] or ""
            finalized = {row["name"] for row in store._select_all(
                db, "SELECT json_extract(data_json,'$.order') AS name FROM entries WHERE session_id=? "
                "AND seq>? AND kind='event' AND from_seat=? AND json_extract(data_json,'$.state') IN (?,?)",
                sid, after, mail.BOARD, *orders.FINAL)}
        rows = [order for order in orders.list_orders(db, root, sid, states=states)
                if order["state"] not in orders.FINAL or order["name"] in finalized or order["updated_at"] > since]
        return _order_summaries(db, root, sid, rows)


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
        working.append({"seat": turn["seat_id"], "label": labels.get(turn["seat_id"]), "turn": turn["id"],
                        "status": turn["status"], "started": turn.get("started_at"), "from": turn.get("trigger_from"),
                        "doing": (last[0].get("data") or {}).get("current_action") if last else None,
                        "last_event": last[0]["ts"] if last else None,
                        "takes_input": taking[turn["seat_id"]]})
    rows = get_log(sid, after or 0) if after is not None else get_log(sid)
    by_reply = {turn["reply_seq"]: turn for turn in state["turns"] if turn.get("reply_seq")}

    def said(row):
        turn = by_reply.get(row["seq"]) or {}
        shown = [ref.get("path") or ref.get("url") for ref in row.get("refs") or [] if isinstance(ref, dict)]
        return {"seq": row["seq"], "ts": row["ts"], "from": row["from"], "kind": row["kind"], "text": row["text"],
                "shows": [path for path in dict.fromkeys(shown) if path], "turn": turn.get("id"),
                "evidence": (row.get("data") or {}).get("evidence"),
                "cost_usd": (turn.get("usage") or {}).get("cost_usd"), "signals": turn.get("signals") or []}

    to_you = [said(row) for row in rows if HUMAN in (row.get("to") or []) and row["kind"] in ("msg", "ask", "note")
              and row["from"] != HUMAN and (after is not None or row.get("state") == "open")]
    waiting = [{"seq": item.get("seq"), "seat": seat["id"], "text": (item.get("text") or "")[:200],
                "heard": "now" if taking.get(seat["id"]) else "after its turn" if seat.get("running_turn") else "next sweep"}
               for seat in state["seats"] for item in seat.get("queue") or []
               if item.get("from_seat") == HUMAN and item["taken_by"] is None]
    spent = {}
    for turn in state["turns"]:
        if after is None or (turn.get("trigger_seq") or 0) > after:
            spent[turn["seat_id"]] = round(spent.get(turn["seat_id"], 0) + ((turn.get("usage") or {}).get("cost_usd") or 0), 2)
    return {
        "session": {key: state["session"].get(key) for key in ("id", "title", "status")}, "seq": state["seq"],
        "working": working, "work": _standing_work(sid, after), "to_you": to_you,
        "asks": [said(row) for row in state["asks"] if row.get("state") == "open" and HUMAN in (row.get("to") or [])],
        # only what is held for the person's word; what the seats settled themselves is listed apart, to glance at
        "to_decide": [{"seq": row["seq"], "from": row["from"], "kind": row["kind"], "text": row["text"]}
                      for row in state["pins"] if row.get("state") == "proposed"],
        "decided_for_you": [{"seq": row["seq"], "from": row["from"], "text": row["text"]}
                            for row in state["worklog"] if row.get("state") == "open"
                            and (after is None or row["seq"] > after)],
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
    return work.sweep(hub(), sid)


def stop(sid, seat=None, tid=None):
    if tid is None and seat is None:
        caller = _caller(sid)
        seat = caller if caller != HUMAN else load_session(sid)["lead"]
    # The runner requests the stop and holds the seat in one transaction before signalling the process.
    return runner.stop(hub(), sid, seat, tid)


def stop_all(sid, clear_queues=False):
    load_session(sid)
    return runner.stop_all(hub(), sid, clear_queues)


def carry_on(sid, seat):
    root = hub()
    with store.write_transaction(root) as db:
        _session(db, sid, active=True)
        _seat(db, sid, seat)
        mail.release(db, sid, seat_id=seat)
        started = admission.admit(db, root, sid)
        store._defer_projection(db, root, sid)
    work.launch(root, sid, started)
    work.start_jobs(root)
    return get_seat(sid, seat)


def _action(sid, action, body, *, sender=None, person=False):
    root = hub()
    result = inbox.do_action(root, sid, action, body, sender=sender or body.get("from") or _caller(sid),
                             person=person)
    if "started" in result:
        started = result.pop("started")
        work.launch(root, sid, started)
        work.start_jobs(root)
        if action == "say":
            result["turns"] = [item.get("turn") or item for item in result["turns"]]
    return result


def post_entry(sid, body):
    return _action(sid, "entry", body)


def say(sid, body):
    return _action(sid, "say", {**body, "run": True}, sender=HUMAN, person=True)


def mark(sid, body):
    if body.get("op") == "accept":
        rows = _rows("SELECT kind,data_json FROM entries WHERE session_id=? AND seq=?", sid, body.get("re"))
        if rows and rows[0]["kind"] != "pin" and isinstance((rows[0]["data"] or {}).get("propose"), dict):
            body = {**body, "op": "done"}
    return _action(sid, "mark", body)


def start_turn(sid, seat, *, text=None, refs=None, fresh=False, re_=None, trigger=None, delivery_id=None):
    root = hub()
    with store.write_transaction(root) as db:
        _session(db, sid, active=True)
        _seat(db, sid, seat)
        if trigger is not None:
            row = store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", sid, trigger)
            if type(trigger) is not int or not row or seat not in (row["to"] or []):
                raise BoardError("trigger must address this seat")
            text, refs, re_ = row["text"], row["refs"], trigger
        seq, started = inbox.run_message(db, root, sid, seat,
                                         {"text": text, "refs": refs, "re": re_, "fresh": fresh}, HUMAN, delivery_id)
        result = inbox.message_result(db, root, sid, seat, seq, started)
    work.launch(root, sid, started)
    work.start_jobs(root)
    return result


def wait_for_delivery(sid, seat, seq):
    if _called_turn(sid).get("seat") == seat:
        raise BoardError("cannot wait for a delivery to the calling seat", 409)
    root = hub()
    while True:
        with store._read_snapshot(root) as db:
            turn = store._select_one(
                db, "SELECT t.* FROM turns t WHERE t.session_id=? AND t.seat_id=? AND ("
                "EXISTS (SELECT 1 FROM json_each(t.drained_json) WHERE value=?) OR "
                "EXISTS (SELECT 1 FROM turn_live_events e WHERE e.session_id=t.session_id AND e.turn_id=t.id "
                "AND e.ev='inject_acked' AND json_extract(e.data_json, '$.seq')=?) OR "
                "(t.status='done' AND EXISTS (SELECT 1 FROM json_each(t.frozen_outcome_json, '$.read_all') WHERE value=?))) "
                "ORDER BY t.turn_num LIMIT 1", sid, seat, seq, seq, seq)
            if turn and turn["status"] not in INFLIGHT:
                return store._turn_view(turn)
            if not turn and not db.execute(
                "SELECT 1 FROM turn_queue WHERE session_id=? AND seat_id=? AND seq=?", (sid, seat, seq)
            ).fetchone():
                raise BoardError("the queued request no longer has a receiver", 409)
        time.sleep(0.1)


def preview(sid, seat_id, text=None, fresh=False):
    state = store.get_state(hub(), sid)
    seat = next((row for row in state["seats"] if row["id"] == seat_id), None)
    if seat is None:
        raise BoardError("seat not found", 404)
    session = state["session"]
    ad = adapters.get_adapter(seat["harness"], hub())
    mode, _ = runner._lease_mode({"fresh": fresh}, seat, ad)
    rendered, _, _, images = prompt.build_prompt(hub(), sid, seat, mode, session=session, adapter=ad)
    if text:
        row = {"seq": state["seq"] + 1, "kind": "msg", "from": HUMAN, "to": [seat_id], "text": text}
        sample = prompt.render_entry(row, seat.get("cwd") or session["cwd"], prompt.formats_of(session, hub()))
        initial = mode in ("new", "fresh")
        slot = "pending" if initial else "new"
        template = prompt.kit_text(hub(), "prompt.fresh.md" if initial else "prompt.resume.md")
        section = next((part[0] for part in prompt._SECTION.finditer(template) if part[1] == slot), "")
        sample = prompt.render_template(section, {slot: sample}, (slot,))
        rendered = rendered.rstrip() + "\n\n" + sample + "\n"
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
    at = row["fire_at"]
    return {**row, "seat": row["seat_id"], "by": row["created_by"],
            "at": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds") if at is not None else None}


def list_wakes(sid, *, conn=None):
    with store._read_snapshot(hub(), conn) as db:
        rows = store._select_all(db, "SELECT * FROM wakes WHERE session_id=? AND status='pending' ORDER BY id", sid)
    return [_wake_view(row) for row in rows]


_WAKE_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _wake_time(delay, at, now, earliest):
    """When an alarm goes off: `delay` from now (90s, 30m, 1h30m) or at the ISO time `at` (local when it names no
    zone), and not before `earliest`."""
    if bool(delay) == bool(at):
        raise BoardError("wake needs either --in or --at")
    if at:
        return max(datetime.fromisoformat(at).timestamp(), earliest)
    pattern, delay = r"(\d+(?:\.\d+)?)\s*([smhd])", delay.strip().lower()
    tokens = re.findall(pattern, delay)
    if not tokens or re.sub(pattern, "", delay).strip():
        raise BoardError("wake --in wants a duration like 90s, 30m, 2h or 1h30m")
    return max(now + sum(float(number) * _WAKE_UNITS[unit] for number, unit in tokens), earliest)


def _wake_kind(when):
    return next((key for key in ("command", "on_job", "on_order") if key in (when or {})), "time")


def schedule_wake(sid, body, now=None, *, conn=None, caller=None):
    root = hub()
    now = time.time() if now is None else now
    policy = wake_policy()
    text = str(body.get("text") or "").strip()
    if not text:
        raise BoardError("wake needs --text")
    command = body.get("when_command") or body.get("when")
    on_job, on_order = body.get("on_job"), body.get("on_order")
    delay, at = body.get("in"), body.get("at")
    event = on_job is not None or on_order is not None
    if event and (command or delay or at or on_job is not None and on_order is not None):
        raise BoardError("choose one alarm kind")
    fire = None if event else _wake_time(str(delay or ""), at, now, now + float(policy["min_sec"]))
    caller = _caller(sid) if caller is None else caller
    with store.write_transaction(root, conn=conn) as db:
        session = _session(db, sid, active=True)
        seat = body.get("seat") or (caller if caller != HUMAN else session["lead_seat"])
        cwd = _seat(db, sid, seat).get("cwd") or session["cwd"]
        if on_job is not None:
            if type(on_job) is not int or not db.execute(
                "SELECT 1 FROM jobs WHERE session_id=? AND id=?", (sid, on_job)
            ).fetchone():
                raise BoardError("not found", 404)
            when = {"on_job": on_job}
        elif on_order is not None:
            if not isinstance(on_order, dict) or on_order.get("state") not in orders.STATES:
                raise BoardError("invalid order state")
            orders.view(db, root, sid, on_order.get("name"))
            when = {"on_order": {"name": on_order["name"], "state": on_order["state"]}}
        else:
            when = {"command": command, "cwd": cwd} if command else None
        kind = _wake_kind(when)
        for pending in list_wakes(sid, conn=db):
            if pending["seat"] == seat and _wake_kind(pending["when"]) == kind:
                db.execute("UPDATE wakes SET status='cancelled' WHERE id=?", (pending["id"],))
        wake = {"session_id": sid, "seat_id": seat, "fire_at": fire, "text": text, "created_by": caller,
                "delivery_id": f"wake:{uuid4().hex}", "created_at": now_iso(),
                "when_json": store.dumps(when) if when else None}
        wake["id"] = store._insert(db, "wakes", wake).lastrowid
        view = _wake_view(store.row_dict(wake))
        entry = store.append_entry(root, sid, kind="wake", from_seat=caller, text=text,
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


def _wake_event_due(db, sid, when):
    if "on_job" in when:
        return db.execute("SELECT 1 FROM jobs WHERE session_id=? AND id=? AND status IN ('done','skipped')",
                          (sid, when["on_job"])).fetchone() is not None
    order = when["on_order"]
    return db.execute("SELECT 1 FROM orders WHERE session_id=? AND name=? AND state IN (?,?,?)",
                      (sid, order["name"], order["state"], *orders.FINAL)).fetchone() is not None


def fire_due_wakes(sid, now=None):
    root = hub()
    now = time.time() if now is None else now
    policy = wake_policy()
    words = policy.get("words") or {}
    results = []
    for wake in list_wakes(sid):
        kind = _wake_kind(wake["when"])
        timed = kind in ("time", "command")
        happened = kind == "command" and _wake_happened(wake, policy["when"], now)
        if timed and not happened and wake["fire_at"] > now:
            continue
        with store.write_transaction(root) as db:
            row = store._select_one(db, "SELECT * FROM wakes WHERE id=? AND status='pending'", wake["id"])
            if not row or _session(db, sid)["status"] != "active":
                continue
            if not timed and not _wake_event_due(db, sid, row["when"]):
                continue
            if not db.execute("SELECT 1 FROM seats WHERE session_id=? AND id=?", (sid, row["seat_id"])).fetchone():
                db.execute("UPDATE wakes SET status='failed' WHERE id=?", (row["id"],))
                store.append_entry(root, sid, kind="msg", from_seat=mail.BOARD, to=[HUMAN], conn=db,
                                   text=(words.get("failed") or "{error}").format(error="seat not found"))
                continue
            text = row["text"]
            if timed:
                said = "fire_happened" if happened else "fire_not_yet" if kind == "command" else "fire"
                text = (words.get(said) or "{text}").format(
                    text=text, at=wake["at"][11:16], by=row["created_by"],
                    **{key: (wake["when"] or {}).get(key) for key in ("command", "exit_code", "output")})
            seq = mail.send(db, root, sid, sender=mail.BOARD, to=row["seat_id"], kind="wake", text=text,
                            delivery_id=row["delivery_id"] or f"wake:{row['id']}")
            db.execute("UPDATE wakes SET status='fired' WHERE id=?", (row["id"],))
            started = admission.admit(db, root, sid, now=now)
        work.launch(root, sid, started)
        work.start_jobs(root)
        results.append({"wake": row["id"], "seq": seq})
    return results


def quotas(refresh=False, *, collect=False):
    if collect and not refresh:
        if "agy" in adapters.load_adapters(hub()):
            adapters.collect_agy_quota(hub())
    return adapters.quota_snapshot(hub(), refresh=refresh)


def list_orders(sid):
    root = hub()
    with store._read_snapshot(root) as db:
        _session(db, sid)
        return _order_summaries(db, root, sid, orders.list_orders(db, root, sid))


def get_order(sid, name):
    root = hub()
    with store._read_snapshot(root) as db:
        _session(db, sid)
        order, = _order_summaries(db, root, sid, [orders.view(db, root, sid, name)])
        reply = store._select_one(db, "SELECT e.data_json FROM turns t JOIN entries e "
                                  "ON e.session_id=t.session_id AND e.seq=t.reply_seq "
                                  "WHERE t.session_id=? AND t.id=?", sid, order["turn_id"])
        return {**order, "changes": (reply["data"] or {}).get("changes", []) if reply else []}


def order_action(sid, name, action, body=None):
    root = hub()
    body = body or {}
    with store.write_transaction(root) as db:
        _session(db, sid, active=True)
        match action:
            case "close":
                order = orders.close(db, root, sid, actor=HUMAN, name=name)
            case "send_back":
                order = orders.send_back(db, root, sid, actor=HUMAN, name=name, text=body.get("text", ""))
            case "drop":
                order = orders.drop(db, root, sid, actor=HUMAN, name=name, reason=body.get("reason", body.get("text", "")))
            case _:
                raise BoardError("not found", 404)
        started = admission.admit(db, root, sid)
    if action == "close":
        work.spawn_close(root, sid, name)
    work.launch(root, sid, started)
    work.start_jobs(root)
    return order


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
    return engine.run_heartbeat_once(hub(), sid, now=now)


def run_meta(sid, role):
    return engine.run_meta(hub(), sid, role)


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
