"""Git worktrees and plain-folder snapshots for orders."""

from hashlib import file_digest, sha256
import os
from pathlib import Path
import subprocess

from . import config, workspace


_BOARD_IDENTITY = ("AmeHarness", "board@ameharness.local")


class CheckoutError(RuntimeError):
    def __init__(self, command, exit_code, stderr):
        self.command = command
        self.exit_code = exit_code
        self.stderr = stderr
        super().__init__(f"{command!r} (exit {exit_code}): {stderr.strip()}")


def _git(path, *args, allowed=(0,), board=False):
    command = ["git", "-c", "core.longpaths=true"]
    env = None
    if board:
        # The candidate is an internal snapshot. Project hooks belong in checks.
        command.extend(("-c", "core.hooksPath=/dev/null"))
        name, email = _BOARD_IDENTITY
        env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
                   GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    command.extend(args)
    try:
        result = subprocess.run(command, cwd=path, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, shell=False,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except OSError as error:
        raise CheckoutError(command, None, str(error)) from error
    result.stderr = result.stderr.decode("utf-8", "replace")
    if result.returncode not in allowed:
        raise CheckoutError(command, result.returncode, result.stderr)
    result.stdout = result.stdout.decode("utf-8", "replace")
    return result


def is_git(path) -> bool:
    result = _git(path, "rev-parse", "--is-inside-work-tree", allowed=(0, 128))
    return result.stdout.strip() == "true"


def current_branch(path) -> str | None:
    result = _git(path, "symbolic-ref", "--quiet", "HEAD", allowed=(0, 1))
    return result.stdout.strip().removeprefix("refs/heads/") or None


def create(main_path, checkout_path, branch, base) -> str:
    base = _git(main_path, "rev-parse", "--verify", f"{base}^{{commit}}").stdout.strip()
    exists = _git(main_path, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", allowed=(0, 1))
    path = os.path.abspath(checkout_path)
    if exists.returncode == 0:
        _git(main_path, "worktree", "add", "--", path, branch)
    else:
        _git(main_path, "worktree", "add", "-b", branch, "--", path, base)
    return base


def commit_candidate(checkout_path, message) -> dict:
    before = _git(checkout_path, "rev-parse", "HEAD").stdout.strip()
    _git(checkout_path, "add", "-A")
    staged = _git(checkout_path, "diff", "--cached", "--quiet", "HEAD", "--", allowed=(0, 1))
    if staged.returncode:
        _git(checkout_path, "commit", "--no-verify", "--no-gpg-sign", "-m", message, board=True)
    commit, tree = _git(checkout_path, "rev-parse", "HEAD", "HEAD^{tree}").stdout.splitlines()
    return {"commit": commit, "tree": tree,
            "changed": diff(checkout_path, before, commit) if before != commit else []}


def reset_to(checkout_path, commit) -> None:
    merge = _git(checkout_path, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", allowed=(0, 1))
    if merge.returncode == 0:
        _git(checkout_path, "merge", "--abort")
    _git(checkout_path, "reset", "--hard", commit)
    _git(checkout_path, "clean", "-fd")


def integrate(checkout_path, main_ref) -> dict:
    main = _git(checkout_path, "rev-parse", "--verify", f"{main_ref}^{{commit}}").stdout.strip()
    head = _git(checkout_path, "rev-parse", "HEAD").stdout.strip()
    if contains(checkout_path, head, main):
        return {"result": "current", "commit": head, "files": []}
    try:
        _git(checkout_path, "merge", "--no-ff", "--no-edit", "--no-verify", "--no-autostash",
             "--no-gpg-sign", main, board=True)
    except CheckoutError:
        names = _git(checkout_path, "diff", "--name-only", "--diff-filter=U", "-z").stdout
        if not names:
            raise
        _git(checkout_path, "merge", "--abort")
        return {"result": "conflict", "commit": head, "files": names.rstrip("\0").split("\0")}
    commit = _git(checkout_path, "rev-parse", "HEAD").stdout.strip()
    return {"result": "clean", "commit": commit, "files": []}


def make_publish_commit(repo_path, candidate, parent, message) -> str:
    return _git(repo_path, "commit-tree", f"{candidate}^{{tree}}", "-p", parent, "-m", message).stdout.strip()


def fast_forward(main_path, branch, publish, expected) -> dict:
    ref = f"refs/heads/{branch}"
    ref_args = ("rev-parse", "--verify", "--quiet", ref)
    if _git(main_path, *ref_args, allowed=(0, 1)).stdout.strip() != expected:
        return {"result": "moved", "files": []}
    _git(main_path, "merge-base", "--is-ancestor", expected, publish)
    if current_branch(main_path) == branch:
        publish_args = ("merge", "--ff-only", "--no-autostash", publish)
    else:
        publish_args = ("update-ref", ref, publish, expected)
    try:
        _git(main_path, *publish_args)
    except CheckoutError:
        if _git(main_path, *ref_args, allowed=(0, 1)).stdout.strip() != expected:
            return {"result": "moved", "files": []}
        status = _git(main_path, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                      "--no-renames").stdout
        modified = {entry[3:] for entry in status.split("\0") if entry}
        files = sorted(modified & {path for _, path in diff(main_path, expected, publish)})
        return {"result": "dirty", "files": files}
    return {"result": "published", "files": []}


def contains(repo_path, branch, commit) -> bool:
    result = _git(repo_path, "merge-base", "--is-ancestor", commit, branch, allowed=(0, 1))
    return result.returncode == 0


def remove(main_path, checkout_path) -> None:
    _git(main_path, "worktree", "remove", "--force", "--", os.path.abspath(checkout_path))
    _git(main_path, "worktree", "prune")


def diff(repo_path, before, after) -> list:
    output = _git(repo_path, "diff", "--name-status", "--no-renames", "-z", before, after, "--").stdout
    fields = output.split("\0")
    return [[status, path] for status, path in zip(fields[::2], fields[1::2])]


def scan(folder, ignore) -> dict:
    folder = Path(workspace._realpath(folder))
    found, _ = workspace._scan_paths([folder], ignore, workspace.ws_key(folder))
    files = {}
    for path in found.values():
        with config.native_path(path).open("rb") as stream:
            files[Path(path).relative_to(folder).as_posix()] = file_digest(stream, "sha256").hexdigest()
    tree = sha256()
    for path, digest in sorted(files.items()):
        tree.update(f"{path}\0{digest}\n".encode("utf-8"))
    return {"tree": tree.hexdigest(), "files": files}


def scan_diff(before_files, after_files) -> list:
    changed = []
    for path in sorted(before_files.keys() | after_files.keys()):
        if path not in before_files:
            changed.append(["A", path])
        elif path not in after_files:
            changed.append(["D", path])
        elif before_files[path] != after_files[path]:
            changed.append(["M", path])
    return changed
