"""Workspace locks, content versions and file provenance."""

from collections import defaultdict
import difflib
import fnmatch
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import time

from . import config, store
from .contracts import BoardError, STEP_INVENTORY, STEP_TURN, now_iso


def ws_key(path) -> str:
    return _lexical_key(_realpath(path))


def _ordinary_path(path):
    if os.name == "nt":
        if path.startswith("\\\\?\\UNC\\"):
            return "\\\\" + path[8:]
        if path.startswith("\\\\?\\"):
            return path[4:]
    return path


def _realpath(path):
    return _ordinary_path(os.path.realpath(config.native_path(path)))


def _lexical_key(path):
    return os.path.normcase(path).casefold() if os.name == "nt" else os.fspath(path)


def _under_key(path, base):
    try:
        return os.path.commonpath((path, base)) == base
    except ValueError:
        return False


def under(path, base):
    return _under_key(ws_key(path), ws_key(base))


def git_state_capsule(cwd) -> dict:
    """Summarize a Git worktree without refreshing its index or running diff drivers."""
    if not cwd:
        return {"is_git": False}
    deadline = time.monotonic() + 2

    def git(*args):
        result = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", os.fspath(cwd), *args],
                                stdin=subprocess.DEVNULL, capture_output=True, check=True,
                                timeout=max(.001, deadline - time.monotonic()))
        return result.stdout.decode("utf-8", errors="replace")

    try:
        status = git("status", "--porcelain=v2", "--branch", "-z", "--no-renames", "--untracked-files=all")
    except (OSError, subprocess.SubprocessError):
        return {"is_git": False}

    head = branch = None
    staged, unstaged, untracked = [], [], []
    for entry in status.split("\0"):
        if entry.startswith("# branch.oid "):
            value = entry.removeprefix("# branch.oid ")
            head = value if value != "(initial)" else None
        elif entry.startswith("# branch.head "):
            value = entry.removeprefix("# branch.head ")
            branch = value if value != "(detached)" else None
        elif entry.startswith("? "):
            untracked.append(entry[2:])
        elif entry.startswith(("1 ", "u ")):
            fields = entry.split(" ", 8 if entry[0] == "1" else 10)
            index, worktree = fields[1]
            if index != ".":
                staged.append(fields[-1])
            if worktree != ".":
                unstaged.append(fields[-1])

    stats = []
    for files, options in ((staged, ("--cached",)), (unstaged, ())):
        if files:
            try:
                stats.append(git("diff", "--stat", "--no-ext-diff", "--no-textconv", *options).strip())
            except (OSError, subprocess.SubprocessError):
                continue
    return {"is_git": True, "head_commit": head, "branch": branch, "dirty": bool(staged or unstaged or untracked),
            "staged_files": staged, "unstaged_files": unstaged, "untracked_files": untracked,
            "diff_stat": "\n".join(filter(None, stats))[:4000]}


def process_create_time(pid):
    """Return a process identity, None for a dead PID, or -1 if identity is unavailable."""
    if not isinstance(pid, int) or not 0 < pid <= 0xFFFFFFFF:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return -1 if ctypes.get_last_error() != 87 else None
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return -1
            if code.value != 259:
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return -1
            return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            kernel.CloseHandle(handle)
    if pid >= 2 ** 31:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return -1
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else int(fields[19])
    except (OSError, IndexError, ValueError):
        return -1


def pid_alive(pid, create_time=None):
    current = process_create_time(pid)
    # SQLite REAL stores Windows FILETIME at floating point precision.
    return current is not None and (current == -1 or create_time in (None, 0, -1)
                                    or float(current) == float(create_time))


def _paths(value):
    if isinstance(value, (str, os.PathLike)):
        return (value,)
    return value or ()


def guard_ancestor_locks(db, session_id, caller_id, paths):
    """Reject a synchronous wait whose workspace another turn in its call chain holds."""
    if not caller_id:
        return
    keys = [ws_key(path) for path in paths]
    locks = store._select_all(db, """
        WITH RECURSIVE ancestors(id) AS (
            SELECT ?
            UNION
            SELECT t.parent_turn FROM turns t JOIN ancestors a ON t.id=a.id
            WHERE t.session_id=? AND t.parent_turn IS NOT NULL
        )
        SELECT l.* FROM workspace_locks l JOIN ancestors a ON a.id=l.turn_id
        WHERE l.session_id=? ORDER BY l.acquired_at, l.ws_key
        """, caller_id, session_id, session_id)
    for lock in locks:
        key = lock["ws_key"]
        if (any(_under_key(path, key) or _under_key(key, path) for path in keys)
                and (lock["pid"] is None or pid_alive(lock["pid"], lock["pid_ctime"]))):
            raise BoardError(f"workspace lock held by turn {lock['turn_id']}; dispatch asynchronously without --wait",
                             409, waiting_on=lock)


def _harness_alive(db, lock):
    """Whether the CLI the lock's turn started still runs. Its runner can die first, and until the sweep reaps
    that CLI it is still writing in the folders the lock covers."""
    row = db.execute("SELECT harness_pid, harness_ctime FROM turns WHERE session_id=? AND id=?",
                     (lock["session_id"], lock["turn_id"])).fetchone()
    return bool(row and row[0]) and pid_alive(row[0], row[1])


def acquire_workspace_lock(hub_dir, session_id, turn_id, seat_id, cwd, dirs=(), pid=None, pid_ctime=None,
                           *, conn=None, waiting_caller=None):
    """Acquire every requested path together. A conflict returns the holder and records a waiter."""
    cwd = _realpath(cwd)
    paths = {ws_key(path): path for path in
             [cwd, *(_realpath(os.path.join(cwd, d)) for d in _paths(dirs))]}
    pid = os.getpid() if pid is None else pid
    if pid_ctime is None:
        pid_ctime = process_create_time(pid)
    identity = (session_id, turn_id, seat_id)
    with store.write_transaction(hub_dir, conn=conn) as db:
        guard_ancestor_locks(db, session_id, waiting_caller, paths.values())
        locks = store._select_all(db, "SELECT * FROM workspace_locks ORDER BY acquired_at, ws_key")
        owners, stale = {}, []
        blocker = None
        for row in locks:
            owner = (row["pid"], row["pid_ctime"])
            if owner not in owners:
                owners[owner] = row["pid"] is None or pid_alive(*owner)
            if not owners[owner] and not _harness_alive(db, row):
                stale.append((row["ws_key"],))
            elif (row["session_id"], row["turn_id"], row["seat_id"]) != identity and blocker is None:
                key = row["ws_key"]
                if any(_under_key(path, key) or _under_key(key, path) for path in paths):
                    blocker = row
        db.executemany("DELETE FROM workspace_locks WHERE ws_key=?", stale)
        if blocker:
            request = store.dumps(list(paths.values()))
            waiter = db.execute("SELECT id FROM workspace_waiters WHERE session_id=? AND turn_id=? AND seat_id=?",
                                identity).fetchone()
            if waiter:
                db.execute("UPDATE workspace_waiters SET requested_paths_json=? WHERE id=?", (request, waiter[0]))
            else:
                store._insert(db, "workspace_waiters", dict(zip(("session_id", "turn_id", "seat_id"), identity),
                                                            requested_paths_json=request, created_at=now_iso()))
            return {"ok": False, "acquired": False, "waiting_on": blocker}
        stamp = now_iso()
        db.executemany(
            "INSERT INTO workspace_locks (ws_key,session_id,turn_id,seat_id,cwd,canonical_path,pid,pid_ctime,acquired_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(ws_key) DO UPDATE SET pid=excluded.pid,pid_ctime=excluded.pid_ctime",
            [(key, *identity, cwd, path, pid, pid_ctime, stamp) for key, path in paths.items()],
        )
        db.execute("DELETE FROM workspace_waiters WHERE session_id=? AND turn_id=? AND seat_id=?", identity)
        return {"ok": True, "acquired": True, "paths": list(paths.values()), "waiting_on": None}


def release_workspace_lock(hub_dir, session_id, turn_id, *, conn=None):
    with store.write_transaction(hub_dir, conn=conn) as db:
        args = (session_id, turn_id)
        db.execute("DELETE FROM workspace_waiters WHERE session_id=? AND turn_id=?", args)
        return db.execute("DELETE FROM workspace_locks WHERE session_id=? AND turn_id=?", args).rowcount


def _file_snapshot(path, keep=None):
    """Hash one stable file version and retain its bytes when allowed by the storage limit."""
    path = config.native_path(path)
    def identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        with open(path, "rb") as file:
            before = os.fstat(file.fileno())
            if not stat.S_ISREG(before.st_mode):
                return None
            digest = hashlib.sha256()
            data = bytearray() if keep is not None and (not keep or before.st_size <= keep) else None
            for block in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(block)
                if data is not None:
                    data.extend(block)
                    if keep and len(data) > keep:
                        data = None
            after = os.fstat(file.fileno())
        current = os.stat(path)
    except OSError:
        return None
    if (identity(before) != identity(after) or identity(after) != identity(current)
            or before.st_ctime_ns != after.st_ctime_ns):
        return None
    return after, digest.hexdigest(), data


_UNSETTLED = -1  # recorded in place of a modification time too close to its scan to vouch for the file next time


def _unchanged(path, row):
    """The version the manifest holds, without reading the file, when its size and modification time are still
    what that scan recorded. None: it has to be read."""
    try:
        info = os.stat(config.native_path(path))
    except OSError:
        return None
    digest = row["hash_digest"] or row["sha"]
    if not digest or not stat.S_ISREG(info.st_mode) or (info.st_size, info.st_mtime_ns) != (row["size"], row["mtime_ns"]):
        return None
    return info, digest, None


def turn_file_evidence(path, cwd, scope, kind=None, *, digest=None):
    """Bind a successful file event to a stable version in its authorized scope."""
    if not path:
        return None
    target = Path(cwd) / path
    key = ws_key(target)
    if not any(_under_key(key, ws_key(Path(cwd) / base)) for base in _paths(scope)):
        return None
    if kind in ("delete", "deleted", "D"):
        return (key, None) if not os.path.lexists(config.native_path(target)) else None
    match = _file_snapshot(target)
    if not match or digest is not None and match[1] != digest:
        return None
    return key, match[1]


def blob_path(hub_dir, session_id, sha):
    if len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha):
        raise BoardError("invalid SHA-256 digest")
    return config.session_dir(hub_dir, session_id) / "blobs" / sha[:2] / sha


def _ignored(name, is_dir, patterns):
    return any((not p.endswith("/") or is_dir) and fnmatch.fnmatch(name, p.rstrip("/")) for p in patterns)


def _scan_paths(roots, patterns, hub_key):
    """Collect canonical file paths and record any subtrees we could not inspect."""
    found, blocked = {}, set()

    def failed(error):
        blocked.add(ws_key(error.filename))

    for root in roots:
        root_key = ws_key(root)
        native = config.native_path(root)
        # Explicit private paths are passed separately and may be inside the hub.
        skip_hub = not _under_key(root_key, hub_key)
        try:
            info = os.stat(native)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            blocked.add(root_key)
            continue
        if stat.S_ISREG(info.st_mode):
            found[root_key] = str(root)
            continue
        for current, dirs, names in os.walk(native, onerror=failed):
            # A plain file's real path is its folder's real path plus its name: resolve the folder once, and only
            # the entries that are links one by one (resolving 14,000 files separately took seconds per scan).
            real_current = _realpath(current)
            try:
                with os.scandir(current) as entries:
                    links = {entry.name for entry in entries if entry.is_symlink()}
            except OSError:
                links = set(names)

            def descend(name):
                if _ignored(name, True, patterns):
                    return False
                path = Path(current) / name
                return not path.is_symlink() and not path.is_junction()

            dirs[:] = [name for name in dirs if descend(name)]
            if skip_hub:
                dirs[:] = [name for name in dirs
                           if not _under_key(_lexical_key(_ordinary_path(os.path.join(current, name))), hub_key)]
            for name in names:
                if name == ".git" or _ignored(name, False, patterns):
                    continue
                path = Path(current) / name
                resolved = _realpath(path) if name in links else os.path.join(real_current, name)
                key = _lexical_key(resolved)
                if _under_key(key, root_key) and (not skip_hub or not _under_key(key, hub_key)):
                    found.setdefault(key, resolved)
    return found, blocked


def _manifest(db, sid):
    rows = store._select_all(db, "SELECT * FROM file_manifest WHERE session_id=? ORDER BY path", sid)
    head = db.execute("SELECT COALESCE(MAX(n),-1) FROM steps WHERE session_id=?", (sid,)).fetchone()[0]
    return {_lexical_key(row["path"]): row for row in rows}, head


def _manifest_stamp(rows):
    return {key: row["generation"] for key, row in rows.items()}


def _absolute_paths(paths, cwd):
    return [Path(_realpath(Path(cwd) / p)) for p in _paths(paths)]


def probe(hub_dir, session_id, *, cause="manual", label="", turn_id=None, seat_id=None, own=None, evidence=None,
          adapter_wrote=False, exclusive_scope=False, watch=(), exact=(), force=False, since_step=None,
          first_listing=()):
    """Hash outside SQLite and publish changes only against the scanned manifest generation.

    first_listing names folders this probe lists for the first time: files found there were already present, so
    they are recorded as an inventory step of their own, apart from the changes the same probe finds elsewhere."""
    hub_dir = config.hub(hub_dir)
    directory = config.session_dir(hub_dir, session_id)
    defaults = config.load_defaults(hub_dir)
    with store._read_snapshot(hub_dir) as db:
        session = store._select_one(db, "SELECT cwd, roots_json, probe_cfg_json FROM sessions WHERE id=?", session_id)
        if session is None:
            raise BoardError("session not found", 404)
        old, head = _manifest(db, session_id)
        turns = dict(db.execute("SELECT id, seat_id FROM turns WHERE session_id=?", (session_id,)))
        # folders another turn holds for writing right now: what changes there while it holds them is its work,
        # whichever probe happens to see it first
        held = db.execute("SELECT ws_key, turn_id FROM workspace_locks WHERE session_id=? AND turn_id IS NOT ?",
                          (session_id, turn_id)).fetchall()
        worktrees = [row[0] for row in db.execute(
            "SELECT worktree_dir FROM seats WHERE session_id=? AND worktree_dir IS NOT NULL", (session_id,))]
    if turn_id:
        config.path_component(turn_id)
        if turn_id in turns and seat_id is not None and turns[turn_id] != seat_id:
            raise BoardError("turn does not belong to seat", 409)
        turns.setdefault(turn_id, seat_id)
        seat_id = turns[turn_id]

    cwd = session["cwd"] or os.curdir
    # the session's own probe settings lie over the kit's, so a setting added since the session was made applies
    cfg = config.merge_defaults(defaults["probe"], session["probe_cfg"] or {})
    pattern = cfg.get("ignore") or ()
    max_bytes = int(cfg.get("max_file_bytes", 0) or 0)
    keep_bytes = int(cfg.get("inline_bytes", max_bytes) or 0)
    owned = _absolute_paths(own, cwd)
    owned_keys = [ws_key(p) for p in owned]
    private = {}
    for tid, owner in turns.items():
        out = directory / "turns" / config.path_component(tid) / "out"
        lexical = _lexical_key(out)
        if ws_key(out) == lexical:
            private[lexical] = (out, tid, owner)
    hub_key = ws_key(hub_dir)
    roots = _absolute_paths(session["roots"] if session["roots"] is not None else [cwd], cwd)
    roots += [*owned, *_absolute_paths(watch, cwd), *_absolute_paths(exact, cwd)]
    worktree_base = ws_key(directory / "worktrees")
    managed = [Path(path) for path in worktrees if _under_key(ws_key(path), worktree_base)]
    roots = [r for r in roots if not _under_key(ws_key(r), hub_key)] + managed
    found, blocked = _scan_paths(dict.fromkeys(roots), pattern, hub_key)
    private_found, private_blocked = _scan_paths((p[0] for p in private.values()),
                                                tuple(p for p in pattern if p.rstrip("/") != "out"), hub_key)
    found.update(private_found)
    blocked.update(private_blocked)
    root_keys = [*(ws_key(r) for r in roots), *private]
    versions, changes, scanned = {}, [], {}
    evidence = evidence or {}
    settle = cfg.get("stat_settle_sec")
    settle_ns = None if settle is None else int(float(settle) * 1e9)
    scan_ns = time.time_ns()
    for key, path in sorted(found.items()):
        previous = old.get(key)
        # Unchanged by size and time: take the recorded version. A file a tool reported writing is always read.
        snapshot = (_unchanged(path, previous)
                    if settle_ns is not None and previous is not None and key not in evidence else None)
        if snapshot is None:
            snapshot = _file_snapshot(path, keep_bytes)
            if snapshot is None or ws_key(path) != key:
                continue
        info, digest, data = snapshot
        scanned[key] = digest
        changed = previous is None or digest != (previous["hash_digest"] or previous["sha"])
        stored = previous["sha"] if not changed else None
        if changed and data is not None:
            blob = blob_path(hub_dir, session_id, digest)
            if not config.native_path(blob).exists():
                config.atomic_write(blob, data)
            stored = digest
        settled = settle_ns is None or scan_ns - info.st_mtime_ns > settle_ns
        current = (path, info.st_size, info.st_mtime_ns if settled else _UNSETTLED, stored, digest)
        if previous is None or current != tuple(previous[k] for k in ("path", "size", "mtime_ns", "sha", "hash_digest")):
            versions[key] = current
        if changed:
            changes.append((key, path, "M" if previous else "A", info.st_size, stored, digest))

    for key, row in old.items():
        if (key not in found and any(_under_key(key, base) for base in root_keys)
                and not any(_under_key(key, subtree) for subtree in blocked)):
            try:
                path = config.native_path(row["path"])
                info = os.stat(path)
                missing_file = not stat.S_ISREG(info.st_mode) or ws_key(path) != key
            except (FileNotFoundError, NotADirectoryError):
                missing_file = True
            except OSError:
                continue
            if missing_file:
                changes.append((key, row["path"], "D", 0, None, None))

    if not versions and not changes and not force and not (turn_id and seat_id and evidence):
        return None
    # A seat's worktree under which nothing is recorded yet is being listed for the first time: what is found there
    # came with the worktree. It is an inventory, not the work of whichever turn holds that folder.
    fresh = [base for base in (ws_key(path) for path in managed) if not any(_under_key(key, base) for key in old)]
    listed_keys = [ws_key(p) for p in _absolute_paths(first_listing, cwd)] + fresh
    groups = defaultdict(list)
    for key, path, change, size, sha, digest in sorted(changes):
        owner = next(((tid, seat) for base, (_, tid, seat) in private.items() if _under_key(key, base)), None)
        holder = next((tid for base, tid in held if _under_key(key, base)), None)
        why = cause
        if change == "A" and any(_under_key(key, base) for base in listed_keys):
            source, why = ("unknown", None, None, None), STEP_INVENTORY
        elif owner:
            source = ("private_out", *owner, None)
        elif turn_id and seat_id and key in evidence and (digest is not None or change == "D") and evidence[key] == digest:
            source = ("tool_verified", turn_id, seat_id, None)
        elif holder:
            source, why = ("observed_candidate", None, None, holder), STEP_TURN
        elif turn_id and exclusive_scope and adapter_wrote and any(_under_key(key, base) for base in owned_keys):
            source = ("observed_candidate", None, None, turn_id)
        else:
            source = ("unknown", None, None, turn_id)
        groups[(*source, why)].append({"path": path, "change": change, "sha": digest, "size": size, "stored": bool(sha),
                                       "provenance": source[0], "turn_id": source[1], "seat_id": source[2],
                                       "observed_turn": source[3]})
    if force and not groups:
        groups["unknown", None, None, turn_id, cause] = []

    stamp = now_iso()
    steps = []
    with store.write_transaction(hub_dir) as db:
        current, current_head = _manifest(db, session_id)
        if current_head != head or _manifest_stamp(current) != _manifest_stamp(old):
            return {"stale": True, "steps": [], "files_changed": [], "candidate_files": [], "unknown_files": []}
        if turn_id and seat_id and evidence:
            changed_keys = {row[0] for row in changes}
            for key, digest in evidence.items():
                if (key in changed_keys or not any(_under_key(key, base) for base in owned_keys)
                        or (digest is None and (key in found or key in old
                            or any(_under_key(key, base) for base in blocked)))
                        or (digest is not None and scanned.get(key) != digest)):
                    continue
                path = old[key]["path"] if key in old else key
                collation = "COLLATE NOCASE" if os.name == "nt" else ""
                previous = store._select_one(db, f"""
                    SELECT f.* FROM step_files f WHERE f.session_id=? AND f.path=? {collation}
                    AND f.step_n>? ORDER BY f.step_n DESC, f.id DESC LIMIT 1
                    """, session_id, path, since_step if since_step is not None else 0)
                # another probe saw this version first (as nobody's, or as this turn's while it held the folder):
                # the tool's own report of the same bytes settles whose it is
                if previous and previous["provenance"] in ("unknown", "observed_candidate") and previous["sha"] == digest:
                    groups["tool_verified", turn_id, seat_id, None, cause].append({
                        **{field: previous[field] for field in ("path", "change", "size", "sha", "stored")},
                        "provenance": "tool_verified", "turn_id": turn_id, "seat_id": seat_id, "observed_turn": None,
                    })
        for key, version in versions.items():
            if key in old and old[key]["path"] != version[0]:
                db.execute("DELETE FROM file_manifest WHERE session_id=? AND path=?", (session_id, old[key]["path"]))
            db.execute("INSERT INTO file_manifest (session_id,path,size,mtime_ns,sha,hash_digest,generation) "
                       "VALUES (?,?,?,?,?,?,?) ON CONFLICT(session_id,path) DO UPDATE SET "
                       "size=excluded.size, mtime_ns=excluded.mtime_ns, sha=excluded.sha, "
                       "hash_digest=excluded.hash_digest, generation=excluded.generation",
                       (session_id, *version, old.get(key, {}).get("generation", 0) + 1))
        for key, path, change, *_ in changes:
            if change == "D":
                db.execute("DELETE FROM file_manifest WHERE session_id=? AND path=?", (session_id, path))
        for n, ((provenance, turn, seat, observer, why), files) in enumerate(groups.items(), head + 1):
            metadata = {"n": n, "ts": stamp, "turn_id": turn, "seat_id": seat, "cause": why, "label": label,
                        "provenance": provenance, "observed_turn": observer}
            store._insert(db, "steps", {"session_id": session_id, **metadata})
            db.executemany("INSERT INTO step_files (session_id,step_n,path,change,sha,size,stored,provenance) "
                           "VALUES (?,?,?,?,?,?,?,?)",
                           [(session_id, n, f["path"], f["change"], f["sha"], f["size"], f["stored"], provenance)
                            for f in files])
            steps.append({**metadata, "turn": turn, "seat": seat, "files": files})
        if steps:
            store._defer_projection(db, hub_dir, session_id)

    candidates = [f for step in steps if step["provenance"] == "observed_candidate" for f in step["files"]]
    patches = {tid: project_candidate_patch(hub_dir, session_id, tid) for tid in dict.fromkeys(
        step["observed_turn"] for step in steps if step["provenance"] == "observed_candidate")}
    patch = patches.get(turn_id)
    verified = [f for step in steps if step["turn_id"] == turn_id
                and step["provenance"] in ("private_out", "tool_verified") for f in step["files"]]
    unknown = [f for step in steps if step["provenance"] == "unknown" for f in step["files"]]
    return {"steps": steps, "files": verified, "files_changed": verified, "candidate_files": candidates,
            "candidate_patch": str(patch) if patch else None, "unknown_files": unknown} if steps else None


def project_candidate_patch(hub_dir, session_id, turn_id):
    return _project_patch(hub_dir, session_id, turn_id, candidate=True)


def project_verified_diff(hub_dir, session_id, turn_id):
    return _project_patch(hub_dir, session_id, turn_id, candidate=False)


def _project_patch(hub_dir, session_id, turn_id, *, candidate):
    patch = config.turn_dir(hub_dir, session_id, turn_id) / ("candidate.patch" if candidate else "diff.patch")
    with store._projection_lock(patch.with_suffix(".lock")):
        with store._read_snapshot(hub_dir) as db:
            files = store._select_all(db, """
                SELECT f.*, (
                    SELECT CASE WHEN previous.stored THEN previous.sha END FROM step_files previous
                    WHERE previous.session_id=f.session_id AND previous.path=f.path AND previous.step_n<f.step_n
                          AND previous.sha IS NOT f.sha
                    ORDER BY previous.step_n DESC LIMIT 1
                ) AS before_sha
                FROM step_files f JOIN steps s ON s.session_id=f.session_id AND s.n=f.step_n
                WHERE s.session_id=? AND (
                    (? AND s.observed_turn=? AND s.provenance='observed_candidate') OR
                    (NOT ? AND s.turn_id=? AND s.provenance IN ('tool_verified','private_out')))
                ORDER BY f.step_n, f.path
                """, session_id, candidate, turn_id, candidate, turn_id)
            turn = store._select_one(db, "SELECT cwd FROM turns WHERE session_id=? AND id=?", session_id, turn_id)
            sess = store._select_one(db, "SELECT cwd FROM sessions WHERE id=?", session_id)
        cwd = (turn or {}).get("cwd") or (sess or {}).get("cwd")
        lines = []
        if not files and not candidate:
            lines.append("# No verified file changes.\n")
            if config.native_path(patch.with_name("candidate.patch")).is_file():
                lines.append("# See candidate.patch for observed changes.\n")
        for f in files:
            name = os.path.relpath(f["path"], cwd) if cwd and under(f["path"], cwd) else f["path"]
            name = name.replace(os.sep, "/")
            before = "/dev/null" if f["change"] == "A" else "a/" + name
            after = "/dev/null" if f["change"] == "D" else "b/" + name
            lines.append(f"# {f['provenance']} (step {f['step_n']})\n")
            try:
                a = "" if f["change"] == "A" else _read_patch_blob(hub_dir, session_id, f["before_sha"])
                b = "" if f["change"] == "D" else _read_patch_blob(hub_dir, session_id,
                                                                    f["sha"] if f["stored"] else None)
            except (OSError, UnicodeError):
                lines.append(f"Binary or unavailable content: {before} -> {after} (step {f['step_n']})\n")
                continue
            diff = list(difflib.unified_diff(a.splitlines(keepends=True), b.splitlines(keepends=True),
                                             fromfile=before, tofile=after))
            if not diff:
                # Preserve an observable creation/deletion even when the file is empty.
                diff = [f"--- {before}\n", f"+++ {after}\n"]
            lines.extend(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff)
        config.atomic_write(patch, "".join(lines).encode("utf-8"))
    return patch


def _read_patch_blob(hub_dir, session_id, sha):
    if not sha:
        raise FileNotFoundError("version has no stored blob")
    data = config.native_path(blob_path(hub_dir, session_id, sha)).read_bytes()
    if b"\x00" in data:
        raise UnicodeError("binary content")
    return data.decode("utf-8")

