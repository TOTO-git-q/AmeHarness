"""Manage per-seat Git worktrees and expose their merge state."""
from contextlib import suppress
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from . import config, store, workspace
from .contracts import BoardError


def _git(cwd, *args, data=None, env=None):
    try:
        result = subprocess.run(["git", "-c", "core.longpaths=true", *args], cwd=cwd, env=env, input=data,
                                capture_output=True, timeout=60,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BoardError(f"worktree unavailable: {error}", 409) from error
    if result.returncode:
        raise BoardError(result.stderr.decode("utf-8", "replace").strip() or "git command failed", 409)
    return result.stdout


def _line(cwd, *args):
    return _git(cwd, *args).decode("utf-8").strip()


def _source(seat, cwd):
    return Path(_line(seat.get("cwd") or cwd, "rev-parse", "--show-toplevel"))


def _path(root, sid, seat_id):
    return config.session_dir(root, sid) / "worktrees" / config.path_component(seat_id)


def prepare(root, sid, seat, cwd):
    """Return the effective cwd, creating the seat's worktree on first use."""
    if not seat.get("worktree_enabled"):
        return seat.get("cwd") or cwd
    path = _path(root, sid, seat["id"])
    repo = _source(seat, cwd)
    branch = f"hb/{sid}/{seat['id']}"
    with store._projection_lock(config.session_dir(root, sid) / f".worktree-{seat['id']}.lock"):
        if not config.native_path(path).is_dir():
            config.native_path(path.parent).mkdir(parents=True, exist_ok=True)
            try:
                _line(repo, "show-ref", "--verify", f"refs/heads/{branch}")
            except BoardError:
                _git(repo, "worktree", "add", "-b", branch, str(path), "HEAD")
            else:
                _git(repo, "worktree", "add", str(path), branch)
        actual = Path(_line(path, "rev-parse", "--show-toplevel"))
        if workspace.ws_key(actual) != workspace.ws_key(path):
            raise BoardError("worktree path is not a Git worktree", 409)
        base = seat.get("worktree_base") or _line(path, "rev-parse", "HEAD")
        with store.write_transaction(root) as db:
            db.execute("UPDATE seats SET worktree_dir=?,worktree_branch=?,worktree_base=? WHERE session_id=? AND id=?",
                       (str(path), branch, base, sid, seat["id"]))
            store._defer_projection(db, root, sid)
    relative = Path(seat.get("cwd") or cwd).resolve().relative_to(repo.resolve())
    return str(path / relative)


def _tree(root, path):
    tmp = config.native_path(config.hub(root) / "scratch")
    tmp.mkdir(parents=True, exist_ok=True)
    index = tmp / f"index-{uuid4().hex}"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    try:
        _git(path, "read-tree", "HEAD", env=env)
        _git(path, "add", "-A", "--", ".", env=env)
        return _git(path, "write-tree", env=env).decode("ascii").strip()
    finally:
        index.unlink(missing_ok=True)
        index.with_suffix(".lock").unlink(missing_ok=True)


def _diff(path, base, tree, *args):
    return _git(path, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", *args, base, tree, "--")


def status(root, seat):
    path, base = seat.get("worktree_dir"), seat.get("worktree_base")
    view = {"enabled": bool(seat.get("worktree_enabled")), "dir": path, "branch": seat.get("worktree_branch"),
            "base": base, "repo": None, "dirty": False, "uncommitted": [], "ahead": 0,
            "diff_stat": "", "patch": "", "merged": False}
    if path and base and config.native_path(path).is_dir():
        repo = _source(seat, path)
        changes = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
        tree = _tree(root, path)
        view.update(repo=repo.as_posix(), dirty=bool(changes),
                    uncommitted=[p[3:] for p in changes.decode("utf-8", "replace").split("\0") if p],
                    ahead=int(_line(path, "rev-list", "--count", f"{base}..HEAD")),
                    diff_stat=_diff(path, base, tree, "--stat").decode("utf-8", "replace").strip(),
                    patch=_diff(path, base, tree, "--binary")[:65536].decode("utf-8", "replace"),
                    merged=tree == seat.get("last_merged_tree"))
    return view


def merge(root, sid, seat, cwd):
    path = seat.get("worktree_dir")
    if seat.get("running_turn"):
        raise BoardError("seat is busy", 409)
    if not path or not seat.get("worktree_base") or not config.native_path(path).is_dir():
        raise BoardError("worktree unavailable", 409)
    repo = _source(seat, cwd)
    lock_id = f"merge-{uuid4().hex}"
    try:
        lock = workspace.acquire_workspace_lock(root, sid, lock_id, seat["id"], repo, [path])
        if not lock["acquired"]:
            raise BoardError("main repo is busy", 409, waiting_on=lock["waiting_on"])
        tree = _tree(root, path)
        base = seat.get("last_merged_tree") or seat["worktree_base"]
        patch = _diff(path, base, tree, "--binary")
        if not patch:
            return {"merged": False, "reason": "no changes", "files_changed": 0, "diff_stat": ""}
        files = _diff(path, base, tree, "--name-only", "-z").count(b"\0")
        stats = _diff(path, base, tree, "--stat").decode("utf-8", "replace").strip()
        _git(repo, "apply", "--check", "--whitespace=nowarn", "-", data=patch)
        _git(repo, "apply", "--whitespace=nowarn", "-", data=patch)
        with store.write_transaction(root) as db:
            db.execute("UPDATE seats SET extra_json=json_set(COALESCE(extra_json,'{}'),'$.last_merged_tree',?) "
                       "WHERE session_id=? AND id=?", (tree, sid, seat["id"]))
            store._defer_projection(db, root, sid)
        workspace.probe(root, sid, cause="external", label="merge worktree")
        return {"merged": True, "files_changed": files, "diff_stat": stats}
    finally:
        workspace.release_workspace_lock(root, sid, lock_id)


def remove(root, sid, seat):
    path, branch = seat.get("worktree_dir"), seat.get("worktree_branch")
    if path and workspace.ws_key(path) == workspace.ws_key(_path(root, sid, seat["id"])):
        repo = _source(seat, path)
        _git(repo, "worktree", "remove", "--force", str(path))
        with suppress(BoardError):
            if branch:
                _git(repo, "branch", "-D", branch)
        return path
    return None
