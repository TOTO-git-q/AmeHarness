"""SQLite step history and file serving for board clients."""
from contextlib import suppress
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import quote

from . import config, facade, store, work, workspace
from .contracts import BoardError, STEP_INVENTORY, STEPS_NO_SEAT_WORK
from .rail import declared_by_turn, rail_filter


def load_steps(sid, after=-1):
    with store._read_snapshot(facade.hub()) as db:
        steps = store._select_all(db, "SELECT * FROM steps WHERE session_id=? AND n>? ORDER BY n", sid, int(after))
        files = store._select_all(db, "SELECT step_n,path,change,sha,size,stored,provenance FROM step_files "
                                      "WHERE session_id=? AND step_n>? ORDER BY id", sid, int(after))
    by_step = {step["n"]: [] for step in steps}
    for row in files:
        by_step[row.pop("step_n")].append(row)
    return [step_view(row, by_step[row["n"]]) for row in steps]


def step_view(row, files):
    """A step as every reader gets it. baseline: no seat did this; inventory: it is not a change at all."""
    return {**row, "turn": row["turn_id"], "seat": row["seat_id"], "files": files,
            "baseline": row["cause"] in STEPS_NO_SEAT_WORK, "inventory": row["cause"] == STEP_INVENTORY}


def _allowed(sid, path):
    session = facade.load_session(sid)
    directory = config.session_dir(facade.hub(), sid)
    if not path:
        raise BoardError("path is required")
    path = Path(path)
    if not path.is_absolute():
        path = Path(session["cwd"]) / path
    path = _merged_home(sid, session, directory, path.resolve())
    if not any(workspace.under(path, root) for root in [*(session.get("roots") or []), directory]):
        raise BoardError("path outside session roots", 403)
    # Hub internals are outside the file contract, including when the hub is nested inside a workspace.
    if workspace.under(path, facade.hub()) and not workspace.under(path, directory):
        raise BoardError("path outside session roots", 403)
    return path


def _merged_home(sid, session, directory, path):
    """A file a reply pointed at inside an order's checkout. The checkout goes once the order is merged, and from then
    on that file is the same path in the main folder; anything else is left as it is."""
    orders_dir = directory / "orders"
    if not workspace.under(path, orders_dir):
        return path
    rel = Path(os.path.relpath(path, orders_dir.resolve()))
    checkout = orders_dir / rel.parts[0]
    if config.native_path(checkout).exists():
        return path
    merged = any(workspace.ws_key(work._order_dir(facade.hub(), sid, row["name"])) == workspace.ws_key(checkout)
                 for row in facade._rows("SELECT name FROM orders WHERE session_id=? AND state='merged'", sid))
    return (Path(session["cwd"]) / Path(*rel.parts[1:])).resolve() if merged else path


def fs_url(sid, step, path):
    return f"/fs/{quote(sid)}/{step}/" + quote(Path(path).as_posix(), safe="/:")


def upload(sid, name, data):
    session = facade.load_session(sid)
    if session["status"] != "active":
        raise BoardError("session archived", 409)
    base = re.sub(r"[^\w.-]+", "_", os.path.basename(name).strip())[:120].lstrip(".") or "upload"
    sha = hashlib.sha256(data).hexdigest()
    path = config.session_dir(facade.hub(), sid) / "uploads" / f"{sha[:12]}-{base}"
    if not config.native_path(path).is_file():
        config.atomic_write(path, data)
    return {"path": path.as_posix(), "url": fs_url(sid, "live", path), "sha": sha, "size": len(data)}


def _history(sid, path):
    match = "replace(path,char(92),'/')=? COLLATE NOCASE" if os.name == "nt" else "path=?"
    return facade._rows(f"SELECT step_n,change,sha,size,stored FROM step_files WHERE session_id=? AND {match} "
                        "ORDER BY step_n", sid, path.as_posix())


def _historical_source(sid, path, row):
    if not row:
        directory = config.session_dir(facade.hub(), sid)
        return path if workspace.under(path, directory / "uploads") and config.native_path(path).is_file() else None
    if row["change"] == "D":
        return None
    if row["sha"]:
        blob = workspace.blob_path(facade.hub(), sid, row["sha"])
        if config.native_path(blob).is_file():
            return blob
        snapshot = workspace._file_snapshot(config.native_path(path))
        if snapshot and snapshot[1] == row["sha"]:
            return path
    return None


def resolve(sid, path, step="live"):
    path = _allowed(sid, path)
    disk = config.native_path(path)
    history = _history(sid, path)
    live = step in (None, "", "live")
    if live:
        exists = disk.is_file()
        row = history[-1] if exists and history and history[-1]["change"] != "D" else None
        if row:
            snapshot = workspace._file_snapshot(disk)
            if not snapshot or snapshot[1] != row["sha"]:
                row = None
        source, size = (path, disk.stat().st_size) if exists else (None, None)
    else:
        step = int(step)
        history = [row for row in history if row["step_n"] <= step]
        row = history[-1] if history else None
        source = _historical_source(sid, path, row)
        exists = row["change"] != "D" if row else bool(source)
        size = row["size"] if exists and row else disk.stat().st_size if exists else None
    older = history[:-1] if row else history
    sha = row["sha"] if row else None
    prev = next((prior for prior in reversed(older)
                 if prior["change"] != "D" and prior["sha"] != sha and
                 _historical_source(sid, path, prior)), None)
    return {"path": path.as_posix(), "step": "live" if live else step, "version_step": row["step_n"] if row else None,
            "exists": exists, "stored": bool(source), "size": size, "sha": sha,
            "url": fs_url(sid, "live" if live else step, path),
            "prev": {"url": fs_url(sid, prev["step_n"], path), "step": prev["step_n"]} if prev else None}


def fs_locate(sid, step, path):
    path = _allowed(sid, path)
    if step == "live":
        source = path if config.native_path(path).is_file() else None
    else:
        n = int(step)
        row = next((row for row in reversed(_history(sid, path)) if row["step_n"] <= n), None)
        if row and row["change"] == "D":
            raise BoardError("deleted at that step", 404)
        source = _historical_source(sid, path, row)
    if source is None:
        raise BoardError("not found" if step == "live" else "not stored", 404)
    return str(config.native_path(source))


def manual_step(sid, label=""):
    if facade.load_session(sid)["status"] != "active":
        raise BoardError("session archived", 409)
    for _ in range(3):
        result = workspace.probe(facade.hub(), sid, label=label, force=True)
        if result["steps"]:
            step = result["steps"][-1]
            return step_view(step, step["files"])
    raise BoardError("files changed during snapshot, retry the step", 409)


def restore(sid, n, paths=None):
    session = facade.load_session(sid)
    if session["status"] != "active" or store.get_state(facade.hub(), sid)["inflight_turns"]:
        raise BoardError("stop running turns before restoring files", 409)
    steps = load_steps(sid)
    if not any(step["n"] == n for step in steps):
        raise BoardError(f"no step {n}", 404)
    paths = (list(dict.fromkeys(Path(file["path"]) for step in steps for file in step["files"]))
             if paths is None else [_allowed(sid, path) for path in paths])
    restored, deleted, skipped = [], [], []
    root = facade.hub()
    if not paths:
        return {"step": None, "restored": [], "deleted": [], "skipped": []}
    for path in paths:
        path = _allowed(sid, path)
        disk = config.native_path(path)
        hist = _history(sid, path)
        if not hist:
            skipped.append(path.as_posix())
            continue
        row = next((row for row in reversed(hist) if row["step_n"] <= n), None)
        if row is None or row["change"] == "D":
            if disk.is_file():
                disk.unlink()
                deleted.append(path.as_posix())
        elif source := _historical_source(sid, path, row):
            if source != path:
                config.atomic_write(path, config.native_path(source).read_bytes())
            restored.append(path.as_posix())
        else:
            skipped.append(path.as_posix())
    result = workspace.probe(root, sid, cause="restore", label=f"restore step {n}")
    return {"restored": restored, "deleted": deleted, "skipped": skipped,
            "step": result["steps"][-1] if result and result["steps"] else None}


def targets(sid, all_=False, q=None, limit=None):
    session = facade.load_session(sid)
    product_root = config.session_dir(facade.hub(), sid) / "turns"
    with store._read_snapshot(facade.hub()) as db:
        declared = declared_by_turn(db, sid)
    shown = rail_filter(facade.hub(), sid, session.get("roots") or [session.get("cwd")],
                        [path for paths in declared.values() for path in paths])
    records = {}

    def record(path):
        path = Path(path).as_posix()
        return records.setdefault(path, {"kind": "file", "path": path, "steps": [], "last_step": None,
                                         "change": None, "size": None})

    for step in load_steps(sid):
        if all_ or not step["baseline"]:
            for file in step["files"]:
                item = record(file["path"])
                item["steps"].append(step["n"])
                item.update(last_step=step["n"], change=file["change"], size=file["size"],
                            provenance=file["provenance"])
    if all_:
        for row in facade._rows("SELECT path,size FROM file_manifest WHERE session_id=?", sid):
            record(row["path"])["size"] = row["size"]
    for out in product_root.glob("t-*/out"):
        for path in out.rglob("*"):
            if shown(path) and path.is_file():
                record(path.as_posix()).update(turn=out.parent.name, size=path.stat().st_size)
    items = [item for path, item in records.items() if (not q or q.casefold() in path.casefold()) and shown(path)]
    items.sort(key=lambda item: (-(item["last_step"] if item["last_step"] is not None else -1), item["path"]))
    total = len(items)
    limit = int(limit) if limit else config.dflt("targets", "page", 0, hub_dir=facade.hub()) if all_ else 0
    if limit > 0:
        items = items[:limit]
    for item in items:
        path = Path(item["path"])
        item.update(name=path.name, ext=path.suffix.lower(), exists=False, mtime=None, url=fs_url(sid, "live", path))
        with suppress(OSError):
            item.update(exists=True, mtime=config.native_path(path).stat().st_mtime)
    if not all_ and isinstance(session.get("targets"), list):
        items.extend({"kind": "url", **(url if isinstance(url, dict) else {"url": url})} for url in session["targets"])
    return {"targets": items, "total": total}


def _lens_bases(sid):
    out = [("builtin", config.ROOT / "lenses"), ("hub", facade.hub() / "lenses")]
    if sid:
        out.append(("session", facade.sdir(sid) / "lenses"))
    return out


def lenses_scan(sid=None):
    found, sig = {}, []
    for origin, base in _lens_bases(sid):
        if not base.is_dir():
            continue
        for path in sorted(base.iterdir()):
            if path.name.startswith(("_", ".")) or not (path / "lens.json").is_file():
                continue
            own = []
            for file in path.rglob("*"):
                with suppress(OSError):
                    if file.is_file():
                        attrs = file.stat()
                        own.append((origin, str(file.relative_to(base)), attrs.st_mtime_ns, attrs.st_size))
            sig.extend(own)
            try:
                meta = config.read_json(path / "lens.json")
            except ValueError:
                meta = None
            if not isinstance(meta, dict):
                meta = {"id": path.name, "error": "bad lens.json"}
            url = f"/lenses/~{sid}/{path.name}/" if origin == "session" else f"/lenses/{path.name}/"
            rev = hashlib.sha1(json.dumps(sorted(own)).encode()).hexdigest()[:12]
            found[path.name] = {**meta, "id": meta.get("id") or path.name, "base": url, "origin": origin, "rev": rev}
    rev = hashlib.sha1(json.dumps(sorted(sig)).encode()).hexdigest()[:12]
    return rev, sorted(found.values(), key=lambda item: (-(item.get("priority") or 0), item["id"]))


def lens_locate(rest):
    rest = rest.lstrip("/")
    sid = None
    if rest.startswith("~"):
        sid, _, rest = rest[1:].partition("/")
    if not rest or rest.endswith("/"):
        rest += "index.html"
    for _, base in reversed(_lens_bases(sid)):
        path = (base / rest).resolve()
        if workspace.under(path, base) and path.is_file():
            return str(path)
    raise BoardError("not found", 404)
