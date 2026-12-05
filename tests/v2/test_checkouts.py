"""Wave B checkout tests using real temporary repositories."""

from hashlib import sha256
import os
import subprocess

import pytest

from ameharness import checkouts


def _git(path, *args, exit_code=0):
    result = subprocess.run(["git", "-c", "core.longpaths=true", *args], cwd=path,
                            stdin=subprocess.DEVNULL, capture_output=True,
                            encoding="utf-8", errors="replace",
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == exit_code, result.stderr
    return result.stdout.strip()


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _read(path):
    return path.read_text(encoding="utf-8")


def _commit(path, message):
    _git(path, "add", "-A")
    _git(path, "commit", "-m", message)
    return _git(path, "rev-parse", "HEAD")


def _order(main, branch, base):
    path = main.parent / f"checkout {branch}"
    assert checkouts.create(main, path, branch, base) == base
    return path


@pytest.fixture
def repo(tmp_path):
    main = tmp_path / "project with spaces"
    main.mkdir()
    _git(main, "init", "-b", "trunk")
    _git(main, "config", "user.name", "Person")
    _git(main, "config", "user.email", "person@example.test")
    _git(main, "config", "commit.gpgSign", "false")
    _git(main, "config", "core.autocrlf", "false")
    _write(main / "x.txt", "0\n")
    _write(main / "y.txt", "0\n")
    _write(main / "old.txt", "old\n")
    _write(main / ".gitignore", "*.cache\n")
    return main, _commit(main, "Initial")


def test_two_orders_closed_one_after_the_other_never_publish_a_tree_nobody_checked(repo):
    main, base = repo
    a = _order(main, "order-a", base)
    b = _order(main, "order-b", base)
    _write(a / "x.txt", "1\n")
    _write(b / "y.txt", "2\n")
    candidate_a = checkouts.commit_candidate(a, "Edit x")
    candidate_b = checkouts.commit_candidate(b, "Edit y")
    checkouts.reset_to(a, candidate_a["commit"])
    checkouts.reset_to(b, candidate_b["commit"])
    assert (_read(a / "x.txt"), _read(a / "y.txt")) == ("1\n", "0\n")
    assert (_read(b / "x.txt"), _read(b / "y.txt")) == ("0\n", "2\n")
    publish_a = checkouts.make_publish_commit(main, candidate_a["commit"], base, "Publish A")
    publish_b = checkouts.make_publish_commit(main, candidate_b["commit"], base, "Publish B")
    assert checkouts.fast_forward(main, "trunk", publish_a, base) == {"result": "published", "files": []}
    assert _git(main, "rev-parse", "HEAD^{tree}") == candidate_a["tree"]
    assert checkouts.fast_forward(main, "trunk", publish_b, base) == {"result": "moved", "files": []}
    assert _git(main, "rev-parse", "HEAD") == publish_a
    assert not checkouts.contains(main, "trunk", publish_b)
    assert (_read(main / "x.txt"), _read(main / "y.txt")) == ("1\n", "0\n")

    integrated = checkouts.integrate(b, "refs/heads/trunk")
    assert integrated["result"] == "clean"
    integrated_commit = integrated["commit"]
    checkouts.reset_to(b, integrated_commit)
    assert (_read(b / "x.txt"), _read(b / "y.txt")) == ("1\n", "2\n")
    checked_tree = _git(b, "rev-parse", "HEAD^{tree}")
    assert checked_tree not in (candidate_a["tree"], candidate_b["tree"])
    publish_b = checkouts.make_publish_commit(main, integrated_commit, publish_a, "Publish integrated B")
    assert checkouts.fast_forward(main, "trunk", publish_b, publish_a) == {"result": "published", "files": []}
    assert _git(main, "rev-parse", "HEAD", "HEAD^", "HEAD^{tree}").splitlines() == [
        publish_b, publish_a, checked_tree,
    ]


def test_a_person_commit_after_the_check_makes_publication_fail_without_moving_main(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    _write(order / "y.txt", "2\n")
    candidate = checkouts.commit_candidate(order, "Edit y")
    checkouts.reset_to(order, candidate["commit"])
    assert (_read(order / "x.txt"), _read(order / "y.txt")) == ("0\n", "2\n")
    publish = checkouts.make_publish_commit(main, candidate["commit"], base, "Publish order")
    _write(main / "x.txt", "3\n")
    person_commit = _commit(main, "Person edits x")
    assert checkouts.fast_forward(main, "trunk", publish, base) == {"result": "moved", "files": []}
    assert _git(main, "rev-parse", "HEAD") == person_commit
    assert not checkouts.contains(main, "trunk", publish)
    assert (_read(main / "x.txt"), _read(main / "y.txt")) == ("3\n", "0\n")


def test_the_published_tree_is_the_candidate_with_new_deleted_and_changed_files(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    hooks = main.parent / "project hooks"
    hook = hooks / "prepare-commit-msg"
    _write(hook, "#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _git(main, "config", "core.hooksPath", str(hooks))
    _write(order / "new folder" / "new.txt", "new\n")
    (order / "old.txt").unlink()
    _write(order / "x.txt", "edited\n")
    candidate = checkouts.commit_candidate(order, "Snapshot all changes")
    changes = [["A", "new folder/new.txt"], ["D", "old.txt"], ["M", "x.txt"]]
    assert candidate["changed"] == changes
    assert _git(order, "show", "-s", "--format=%an|%ae|%cn|%ce", candidate["commit"]) == (
        "AmeHarness|board@ameharness.local|AmeHarness|board@ameharness.local"
    )
    checkouts.reset_to(order, candidate["commit"])
    assert _git(order, "status", "--porcelain") == ""

    publish = checkouts.make_publish_commit(main, candidate["commit"], base, "Publish snapshot")
    assert _git(main, "rev-parse", "HEAD") == base
    assert _git(main, "show", "-s", "--format=%P|%an|%ae", publish) == f"{base}|Person|person@example.test"
    assert _git(main, "rev-parse", f"{publish}^{{tree}}") == candidate["tree"]
    assert checkouts.fast_forward(main, "trunk", publish, base) == {"result": "published", "files": []}
    assert _git(main, "rev-parse", "HEAD", "HEAD^{tree}").splitlines() == [publish, candidate["tree"]]
    assert _read(main / "new folder" / "new.txt") == "new\n"
    assert not (main / "old.txt").exists()
    assert _read(main / "x.txt") == "edited\n"


def test_integrating_main_twice_changes_nothing_the_second_time(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    _write(order / "y.txt", "2\n")
    candidate = checkouts.commit_candidate(order, "Edit y")
    _write(main / "x.txt", "1\n")
    latest = _commit(main, "Edit x")
    first = checkouts.integrate(order, "refs/heads/trunk")
    assert first["result"] == "clean"
    assert first["files"] == []
    assert _git(order, "show", "-s", "--format=%P", first["commit"]).split() == [candidate["commit"], latest]
    assert _git(order, "show", "-s", "--format=%an|%ae", first["commit"]) == "AmeHarness|board@ameharness.local"
    assert checkouts.integrate(order, "refs/heads/trunk") == {
        "result": "current", "commit": first["commit"], "files": [],
    }
    assert _git(order, "rev-parse", "HEAD") == first["commit"]
    assert _git(order, "status", "--porcelain") == ""
    assert _git(main, "rev-parse", "HEAD") == latest


def test_a_same_file_conflict_returns_the_files_and_leaves_the_checkout_clean_at_its_candidate(repo):
    main, base = repo
    a = _order(main, "order-a", base)
    b = _order(main, "order-b", base)
    _write(a / "x.txt", "1\n")
    _write(b / "x.txt", "2\n")
    a_commit = checkouts.commit_candidate(a, "A edits x")["commit"]
    b_commit = checkouts.commit_candidate(b, "B edits x")["commit"]
    publish_a = checkouts.make_publish_commit(main, a_commit, base, "Publish A")
    assert checkouts.fast_forward(main, "trunk", publish_a, base) == {"result": "published", "files": []}
    assert checkouts.integrate(b, "refs/heads/trunk") == {
        "result": "conflict", "commit": b_commit, "files": ["x.txt"],
    }
    assert _git(b, "rev-parse", "HEAD") == b_commit
    assert _git(b, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", exit_code=1) == ""
    assert _git(b, "status", "--porcelain") == ""
    assert _read(b / "x.txt") == "2\n"
    assert _git(main, "rev-parse", "HEAD") == publish_a
    assert _read(main / "x.txt") == "1\n"


def test_uncommitted_person_edits_in_a_file_the_order_changes_refuse_publication(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    _write(order / "x.txt", "order\n")
    _write(order / "new folder" / "new.txt", "order's new file\n")
    candidate = checkouts.commit_candidate(order, "Edit x and add a file")
    publish = checkouts.make_publish_commit(main, candidate["commit"], base, "Publish order")
    _git(main, "config", "merge.autostash", "true")
    _write(main / "x.txt", "person\n")
    _write(main / "new folder" / "new.txt", "person's new file\n")
    _write(main / "y.txt", "unrelated\n")
    assert checkouts.fast_forward(main, "trunk", publish, base) == {
        "result": "dirty", "files": ["new folder/new.txt", "x.txt"],
    }
    assert _git(main, "rev-parse", "HEAD") == base
    assert _read(main / "x.txt") == "person\n"
    assert _read(main / "new folder" / "new.txt") == "person's new file\n"
    assert _read(main / "y.txt") == "unrelated\n"
    assert _git(order, "rev-parse", "HEAD") == candidate["commit"]


def test_uncommitted_person_edits_elsewhere_survive_publication(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    _write(order / "x.txt", "order\n")
    candidate = checkouts.commit_candidate(order, "Edit x")
    publish = checkouts.make_publish_commit(main, candidate["commit"], base, "Publish order")
    _write(main / "y.txt", "person\n")
    _write(main / "notes.txt", "untracked notes\n")
    assert checkouts.fast_forward(main, "trunk", publish, base) == {"result": "published", "files": []}
    assert _git(main, "rev-parse", "HEAD", "HEAD^{tree}").splitlines() == [publish, candidate["tree"]]
    assert _read(main / "x.txt") == "order\n"
    assert _read(main / "y.txt") == "person\n"
    assert _read(main / "notes.txt") == "untracked notes\n"
    assert _git(main, "status", "--porcelain").splitlines() == ["M y.txt", "?? notes.txt"]


def test_publication_without_main_checked_out_moves_the_ref_only_from_the_expected_commit(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    _write(order / "x.txt", "order\n")
    candidate = checkouts.commit_candidate(order, "Edit x")
    publish = checkouts.make_publish_commit(main, candidate["commit"], base, "Publish order")
    stale = checkouts.make_publish_commit(main, candidate["commit"], base, "Publish from the old base")
    _git(main, "switch", "--detach")
    assert checkouts.is_git(main)
    assert checkouts.current_branch(main) is None
    assert checkouts.fast_forward(main, "trunk", publish, base) == {"result": "published", "files": []}
    assert checkouts.fast_forward(main, "trunk", stale, base) == {"result": "moved", "files": []}
    assert _git(main, "rev-parse", "refs/heads/trunk", "refs/heads/trunk^{tree}").splitlines() == [
        publish, candidate["tree"],
    ]
    assert _git(main, "rev-parse", "HEAD") == base
    assert _read(main / "x.txt") == "0\n"


def test_reset_to_removes_what_a_check_wrote_and_keeps_ignored_files(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    _write(order / "x.txt", "candidate\n")
    candidate = checkouts.commit_candidate(order, "Edit x")["commit"]
    _write(order / "x.txt", "check edit\n")
    _git(order, "add", "x.txt")
    (order / "y.txt").unlink()
    _write(order / "check output" / "untracked.txt", "check output\n")
    _write(order / "kept.cache", "ignored output\n")
    checkouts.reset_to(order, candidate)
    assert _git(order, "rev-parse", "HEAD") == candidate
    assert _git(order, "status", "--porcelain") == ""
    assert _read(order / "x.txt") == "candidate\n"
    assert _read(order / "y.txt") == "0\n"
    assert not (order / "check output").exists()
    assert _read(order / "kept.cache") == "ignored output\n"


def test_reset_to_aborts_an_unfinished_merge(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    _write(order / "x.txt", "order\n")
    candidate = checkouts.commit_candidate(order, "Order edits x")["commit"]
    _write(main / "x.txt", "person\n")
    latest = _commit(main, "Person edits x")
    _git(order, "merge", "--no-ff", "--no-edit", latest, exit_code=1)
    assert _git(order, "rev-parse", "--verify", "MERGE_HEAD") == latest
    assert _git(order, "status", "--porcelain") == "UU x.txt"
    checkouts.reset_to(order, candidate)
    assert _git(order, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", exit_code=1) == ""
    assert _git(order, "rev-parse", "HEAD") == candidate
    assert _git(order, "status", "--porcelain") == ""
    assert _read(order / "x.txt") == "order\n"
    assert _git(main, "rev-parse", "HEAD") == latest


def test_contains_tells_a_rerun_that_the_publication_already_happened(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    _write(order / "x.txt", "order\n")
    candidate = checkouts.commit_candidate(order, "Edit x")["commit"]
    publish = checkouts.make_publish_commit(main, candidate, base, "Publish order")
    assert not checkouts.contains(main, "trunk", publish)
    assert checkouts.fast_forward(main, "trunk", publish, base) == {"result": "published", "files": []}
    checkouts.remove(main, order)
    assert not order.exists()
    assert _git(main, "rev-parse", "refs/heads/order-a") == candidate
    _write(main / "y.txt", "person\n")
    latest = _commit(main, "Person edits y")
    assert latest != publish
    assert checkouts.contains(main, "trunk", publish)
    assert not checkouts.contains(main, "trunk", candidate)


def test_create_reuses_the_branch_after_its_checkout_was_removed(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    assert checkouts.current_branch(order) == "order-a"
    _write(order / "x.txt", "order\n")
    candidate = checkouts.commit_candidate(order, "Edit x")["commit"]
    checkouts.remove(main, order)
    assert not order.exists()
    assert _git(main, "rev-parse", "refs/heads/order-a") == candidate
    assert checkouts.create(main, order, "order-a", "trunk") == base
    assert checkouts.current_branch(order) == "order-a"
    assert _git(order, "rev-parse", "HEAD") == candidate
    assert _read(order / "x.txt") == "order\n"
    assert _git(main, "rev-parse", "HEAD") == base


def test_a_turn_without_changes_keeps_the_same_candidate(repo):
    main, base = repo
    order = _order(main, "order-a", base)
    _write(order / "x.txt", "order\n")
    first = checkouts.commit_candidate(order, "Edit x")
    _write(order / "ignored.cache", "ignored\n")
    same = checkouts.commit_candidate(order, "No changes")
    assert same == {"commit": first["commit"], "tree": first["tree"], "changed": []}
    assert _git(order, "rev-parse", "HEAD", "HEAD^").splitlines() == [first["commit"], base]
    assert _git(order, "log", "-1", "--format=%s") == "Edit x"


def test_diff_lists_added_modified_and_deleted_files(repo):
    main, base = repo
    _write(main / "a folder" / "café.txt", "old\n")
    (main / "old.txt").unlink()
    _write(main / "y.txt", "different\n")
    after = _commit(main, "Rename and edit")
    assert checkouts.diff(main, base, after) == [
        ["A", "a folder/café.txt"], ["D", "old.txt"], ["M", "y.txt"],
    ]
    assert checkouts.diff(main, after, base) == [
        ["D", "a folder/café.txt"], ["A", "old.txt"], ["M", "y.txt"],
    ]


def test_scan_sees_a_same_size_rewrite_and_skips_ignored_paths(tmp_path):
    folder = tmp_path / "plain folder"
    rewritten = folder / "nested" / "same.txt"
    _write(rewritten, "first")
    _write(folder / "gone.txt", "gone")
    _write(folder / "nested" / "ignored" / "omitted.txt", "omitted")
    _write(folder / "omitted.cache", "ignored")
    assert not checkouts.is_git(folder)
    ignores = ["ignored/", "*.cache"]
    before = checkouts.scan(folder, ignores)
    expected_files = {"gone.txt": sha256(b"gone").hexdigest(), "nested/same.txt": sha256(b"first").hexdigest()}
    expected_tree = sha256("".join(f"{path}\0{digest}\n" for path, digest in expected_files.items()).encode()).hexdigest()
    assert before == {"tree": expected_tree, "files": expected_files}

    original = rewritten.stat()
    _write(rewritten, "other")
    os.utime(rewritten, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert rewritten.stat().st_size == original.st_size
    assert rewritten.stat().st_mtime_ns == original.st_mtime_ns
    after = checkouts.scan(folder, ignores)
    assert after["tree"] != before["tree"]
    assert after["files"]["nested/same.txt"] == sha256(b"other").hexdigest()
    assert checkouts.scan_diff(before["files"], after["files"]) == [["M", "nested/same.txt"]]

    _write(folder / "nested" / "ignored" / "omitted.txt", "still omitted")
    _write(folder / "omitted.cache", "still ignored")
    assert checkouts.scan(folder, ignores) == after
    _write(folder / "added.txt", "added")
    (folder / "gone.txt").unlink()
    assert checkouts.scan_diff(before["files"], checkouts.scan(folder, ignores)["files"]) == [
        ["A", "added.txt"], ["D", "gone.txt"], ["M", "nested/same.txt"],
    ]
