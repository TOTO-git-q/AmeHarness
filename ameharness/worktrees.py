"""Manage per-seat Git worktrees and expose their merge state."""
from hashlib import sha256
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


def _attached_repo(seat, cwd):
    repo = seat.get("worktree_repo")
    return Path(repo) if repo else _source(seat, cwd)


def _path(root, sid, seat_id):
    return config.session_dir(root, sid) / "worktrees" / config.path_component(seat_id)


def _worktree_fields(repo):
    return _git(repo, "worktree", "list", "--porcelain", "-z").decode("utf-8").split("\0")


def prepare(root, sid, seat, cwd):
    """Return the effective cwd, creating the seat's worktree on first use."""
    if not seat.get("worktree_enabled"):
        return seat.get("cwd") or cwd
    path = _path(root, sid, seat["id"])
    repo = _source(seat, cwd)
    branch = seat.get("worktree_branch") or f"hb/{sid}/{seat['id']}"
    with store._projection_lock(config.session_dir(root, sid) / f".worktree-{seat['id']}.lock"):
        if not config.native_path(path).is_dir():
            config.native_path(path.parent).mkdir(parents=True, exist_ok=True)
            if not seat.get("worktree_branch") and f"branch refs/heads/{branch}" in _worktree_fields(repo):
                # A migrated hub can share its source repository with the original hub.
                suffix = sha256(os.fsencode(workspace.ws_key(root))).hexdigest()[:12]
                branch = f"hb/hub-{suffix}/{sid}/{seat['id']}"
            if _branch_exists(repo, branch):
                _git(repo, "worktree", "add", str(path), branch)
            else:
                _git(repo, "worktree", "add", "-b", branch, str(path), "HEAD")
        actual = Path(_line(path, "rev-parse", "--show-toplevel"))
        if workspace.ws_key(actual) != workspace.ws_key(path):
            raise BoardError("worktree path is not a Git worktree", 409)
        base = seat.get("worktree_base") or _line(path, "rev-parse", "HEAD")
        with store.write_transaction(root) as db:
            db.execute("UPDATE seats SET worktree_dir=?,worktree_branch=?,worktree_base=?,"
                       "extra_json=json_set(COALESCE(extra_json,'{}'),'$.worktree_repo',?) WHERE session_id=? AND id=?",
                       (str(path), branch, base, str(repo), sid, seat["id"]))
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


def _branch_exists(repo, branch):
    ref = f"refs/heads/{branch}"
    return ref in _line(repo, "for-each-ref", "--format=%(refname)", ref).splitlines()


def status(root, seat, *, cwd=None):
    path, base = seat.get("worktree_dir"), seat.get("worktree_base")
    view = {"enabled": bool(seat.get("worktree_enabled")), "dir": path, "branch": seat.get("worktree_branch"),
            "base": base, "repo": None, "dirty": False, "uncommitted": [], "ahead": 0,
            "diff_stat": "", "patch": "", "merged": False}
    if path and not base:
        raise BoardError("worktree base is unavailable", 409, worktree=path)
    if path and base and config.native_path(path).is_dir():
        repo = _attached_repo(seat, path)
        changes = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
        tree = _tree(root, path)
        view.update(repo=repo.as_posix(), dirty=bool(changes),
                    uncommitted=[p[3:] for p in changes.decode("utf-8", "replace").split("\0") if p],
                    ahead=int(_line(path, "rev-list", "--count", f"{base}..HEAD")),
                    diff_stat=_diff(path, base, tree, "--stat").decode("utf-8", "replace").strip(),
                    patch=_diff(path, base, tree, "--binary")[:65536].decode("utf-8", "replace"),
                    merged=tree == seat.get("last_merged_tree"))
        branch = view["branch"]
        if branch and _branch_exists(repo, branch):
            ref = f"refs/heads/{branch}"
            head, tip = _line(path, "rev-parse", "HEAD", ref).splitlines()
            if tip != head:
                ahead = int(_line(repo, "rev-list", "--count", f"{base}..{ref}"))
                if ahead and _line(repo, "rev-parse", f"{ref}^{{tree}}") != seat.get("last_merged_tree"):
                    view.update(ahead=max(ahead, view["ahead"]), merged=False)
    elif path and base and view["branch"] and cwd is not None:
        repo = _attached_repo(seat, cwd)
        branch = view["branch"]
        if _branch_exists(repo, branch):
            ref = f"refs/heads/{branch}"
            view.update(ahead=int(_line(repo, "rev-list", "--count", f"{base}..{ref}")),
                        merged=_line(repo, "rev-parse", f"{ref}^{{tree}}") == seat.get("last_merged_tree"))
    return view


def _holds(root, sid, turn_id, repo):
    """Whether this turn holds the workspace the repository is in."""
    with store._read_snapshot(root) as db:
        keys = [row[0] for row in db.execute("SELECT ws_key FROM workspace_locks WHERE session_id=? AND turn_id=?",
                                             (sid, turn_id))]
    here = workspace.ws_key(repo)
    return any(key == here or workspace._under_key(here, key) for key in keys)


def merge(root, sid, seat, cwd, *, holder=None):
    """Bring what a seat did in its own worktree into the main repository, as changes to the working tree.
    holder: the turn that asks, when a seat asks from its own turn. A turn that already holds the main repository
    (the one that will commit the result) merges under its own hold; anyone else takes the repository for the merge."""
    path = seat.get("worktree_dir")
    if seat.get("running_turn"):
        raise BoardError("seat is busy", 409)
    if not path or not seat.get("worktree_base") or not config.native_path(path).is_dir():
        raise BoardError("worktree unavailable", 409)
    repo = _attached_repo(seat, cwd)
    lock_id = None if holder and _holds(root, sid, holder, repo) else f"merge-{uuid4().hex}"
    try:
        lock = workspace.acquire_workspace_lock(root, sid, lock_id, seat["id"], repo, [path]) if lock_id else None
        if lock and not lock["acquired"]:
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
        if lock_id:
            workspace.release_workspace_lock(root, sid, lock_id)


def remove(root, sid, seat, *, cwd, force=False):
    path, branch = seat.get("worktree_dir"), seat.get("worktree_branch")
    if not path:
        return None
    if workspace.ws_key(path) != workspace.ws_key(_path(root, sid, seat["id"])):
        raise BoardError("worktree is outside the seat directory", 409, worktree=path)
    if not force:
        state = status(root, seat, cwd=cwd)
        if (state["dirty"] or state["ahead"]) and not state["merged"]:
            raise BoardError("worktree has unmerged changes", 409, worktree=path,
                             dirty=state["dirty"], ahead=state["ahead"])
    repo = _attached_repo(seat, cwd)
    # A retry can arrive after the worktree was removed but before its branch was deleted.
    key = workspace.ws_key(path)
    exists = any(item.startswith("worktree ") and workspace.ws_key(item[9:]) == key
                 for item in _worktree_fields(repo))
    if exists:
        args = ["--force"] if force or state["merged"] else []
        _git(repo, "worktree", "remove", *args, str(path))
    elif config.native_path(path).exists():
        raise BoardError("worktree path is not registered with Git", 409, worktree=path)
    if branch and _branch_exists(repo, branch):
        _git(repo, "branch", "-D", branch)
    return path
