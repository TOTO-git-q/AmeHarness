"""Run the board's jobs and close procedures, and sweep interrupted work."""

import os
import sys

from . import admission, checkouts, config, engine, jobs, mail, orders, runner, store, workspace as processes
from .contracts import BoardError


def workspace(root, sid) -> dict:
    with store._read_snapshot(root) as db:
        session = runner._session(db, sid)
    if session is None:
        raise BoardError(f"no session {sid!r}", 404)
    cwd = session["cwd"]
    if session["workspace_kind"] is None:
        kind = "git" if checkouts.is_git(cwd) else "plain"
        branch = checkouts.current_branch(cwd) if kind == "git" else None
        with store.write_transaction(root) as db:
            db.execute("UPDATE sessions SET workspace_kind=?, main_branch=? WHERE id=? AND workspace_kind IS NULL",
                       (kind, branch, sid))
            session = runner._session(db, sid)
    return {"kind": session["workspace_kind"], "main_branch": session["main_branch"], "cwd": cwd}


def launch(root, sid, started) -> list[int]:
    return [pid for row in started if (pid := runner.spawn_runner(root, sid, row["turn_id"])) is not None]


def _job_dir(root, sid, job_id):
    return config.session_dir(root, sid) / "jobs" / str(job_id)


def _order_dir(root, sid, name):
    return config.session_dir(root, sid) / "orders" / config.path_component(name)


def _job_lock(root):
    return store._projection_lock(config.hub(root) / ".job-launch.lock")


def start_jobs(root) -> list[int]:
    root = config.hub(root)
    pids = []
    with _job_lock(root):
        while True:
            with store.write_transaction(root) as db:
                job = jobs.claim(db, root)
            if job is None:
                return pids
            job_id = job["id"]
            try:
                process = runner._spawn(_job_dir(root, job["session_id"], job_id) / "job.log",
                                        "ameharness.work", "job", root, job_id)
            except OSError:
                with store.write_transaction(root) as db:
                    jobs.requeue(db, job_id=job_id)
                raise
            identity = runner._child_identity(process)
            with store.write_transaction(root) as db:
                jobs.started(db, job_id=job_id, pid=process.pid, pid_ctime=identity)
            pids.append(process.pid)


def admit_and_launch(root, sid) -> list[dict]:
    workspace(root, sid)
    with store.write_transaction(root) as db:
        started = admission.admit(db, root, sid)
    launch(root, sid, started)
    start_jobs(root)
    return started


def _scan(root, cwd):
    return checkouts.scan(cwd, config.dflt("probe", "ignore", hub_dir=root))


def _check_candidate(root, job, order, out, timeout):
    cwd = order["checkout"]
    if not order["branch"]:
        if _scan(root, cwd)["tree"] != job["key"]:
            return {"exit_code": None, "timed_out": True, "output": "the folder changed since the turn ended"}
        return engine._run_gate(job["command"], cwd, timeout, env=out)
    candidate = order["candidate"]
    tree = checkouts._git(cwd, "rev-parse", f"{candidate}^{{tree}}").stdout.strip()
    if tree != job["key"]:
        return {"exit_code": None, "timed_out": True, "output": ""}
    checkouts.reset_to(cwd, candidate)
    try:
        return engine._run_gate(job["command"], cwd, timeout, env=out)
    finally:
        checkouts.reset_to(cwd, candidate)


def _pending_checks(db, sid, order):
    return store._select_one(db, "SELECT id FROM jobs WHERE session_id=? AND kind='check' "
                             "AND (order_name=? OR (key=? AND command IN (SELECT value FROM json_each(?)))) "
                             "AND status IN ('queued','running') LIMIT 1",
                             sid, order["name"], order["candidate_tree"], store.dumps(order["checks"]))


def _run_claimed_job(root, sid, job):
    job_id = job["id"]
    out = _job_dir(root, sid, job_id) / "out"
    config.native_path(out).mkdir(parents=True, exist_ok=True)
    with store.write_transaction(root) as db:
        db.execute("UPDATE jobs SET out_dir=? WHERE id=?", (str(out), job_id))
    timeout = config.dflt("jobs", "timeout_sec", hub_dir=root)
    env = dict(os.environ, HB_JOB_OUT=str(out), HARNESS_BOARD_OUT=str(out))
    if job["kind"] == "check":
        with store._read_snapshot(root) as db:
            order = orders._get(db, sid, job["order_name"])
        try:
            if order["state"] in ("checking", "closing") and order["candidate_tree"] == job["key"]:
                result = _check_candidate(root, job, order, env, timeout)
            else:
                result = {"exit_code": None, "timed_out": True, "output": ""}
        except (checkouts.CheckoutError, OSError) as error:
            result = {"exit_code": None, "timed_out": True, "output": str(error)}
    else:
        result = engine._run_gate(job["command"], job["cwd"], timeout, env=env)
    with store.write_transaction(root) as db:
        finished = jobs.finish(db, root, job_id=job_id, exit_code=result["exit_code"],
                               timed_out=result["timed_out"], tail=result["output"])
        closing = [order["name"] for order in orders.list_orders(db, root, sid, states=("closing",))
                   if job["kind"] == "check" and (order["name"] == job["order_name"] or
                       order["candidate_tree"] == job["key"] and job["command"] in order["checks"])
                   and not _pending_checks(db, sid, order)]
        started = admission.admit(db, root, sid)
    return finished, started, closing


def run_job(root, job_id) -> dict:
    root, job_id = config.hub(root), int(job_id)
    # The launcher records the process identity before it releases this lock.
    with _job_lock(root), store._read_snapshot(root) as db:
        job = store._select_one(db, "SELECT * FROM jobs WHERE id=?", job_id)
    if not job or job["status"] != "running" or job["pid"] != os.getpid():
        return job or {}
    sid = job["session_id"]
    if job["kind"] == "check":
        # Multiple configured slots can claim checks from the same order.
        name = config.path_component(job["order_name"])
        with store._projection_lock(config.session_dir(root, sid) / "jobs" / f".{name}.lock"):
            finished, started, closing = _run_claimed_job(root, sid, job)
    else:
        finished, started, closing = _run_claimed_job(root, sid, job)
    launch(root, sid, started)
    for name in closing:
        advance_close(root, sid, name)
    start_jobs(root)
    return finished


def _finish_close(root, sid, name, result, *, files=(), commit=None, error=None):
    with store.write_transaction(root) as db:
        order = orders.close_result(db, root, sid, name=name, result=result, files=files, commit=commit)
        if error is not None:
            mail.send(db, root, sid, sender=mail.BOARD, to=order["owner_seat"], text=str(error))
    return order


def _close_candidate(root, sid, order, checkout, *, commit=None):
    if commit is None:
        candidate = tree = _scan(root, checkout)["tree"]
    else:
        candidate = commit
        tree = checkouts._git(checkout, "rev-parse", f"{commit}^{{tree}}").stdout.strip()
    with store.write_transaction(root) as db:
        if candidate != order["candidate"] or tree != order["candidate_tree"]:
            orders.set_candidate(db, sid, order["name"], candidate=candidate, tree=tree)
        return jobs.settle(db, root, sid, name=order["name"])


def _close_git(root, sid, order, main, branch):
    name, checkout = order["name"], order["checkout"]
    ref = f"refs/heads/{branch}"
    if (published := order["publish_commit"]) and checkouts.contains(main, ref, published):
        return _finish_close(root, sid, name, "merged", commit=published)
    candidate = order["candidate"]
    while True:
        expected = checkouts._git(main, "rev-parse", "--verify", ref).stdout.strip()
        checkouts.reset_to(checkout, candidate)
        merged = checkouts.integrate(checkout, ref)
        if merged["result"] == "conflict":
            return _finish_close(root, sid, name, "conflict", files=merged["files"])
        candidate = merged["commit"]
        if not checkouts.contains(checkout, candidate, expected):
            continue
        result = _close_candidate(root, sid, order, checkout, commit=candidate)
        if result != "passed":
            return _close_verdict(root, sid, order, result)
        published = checkouts.make_publish_commit(main, candidate, expected, f'{name}: {order["goal"]}')
        with store.write_transaction(root) as db:
            orders.set_publish(db, sid, name, expected_main=expected, publish_commit=published)
        moved = checkouts.fast_forward(main, branch, published, expected)
        if moved["result"] == "published":
            return _finish_close(root, sid, name, "merged", commit=published)
        if moved["result"] == "dirty":
            return _finish_close(root, sid, name, "main_dirty", files=moved["files"])
        with store._read_snapshot(root) as db:
            order = orders._get(db, sid, name)


def _close_verdict(root, sid, order, result):
    if result == "waiting":
        with store._read_snapshot(root) as db:
            return orders._get(db, sid, order["name"])
    verdict = {"passed": "merged", "failed": "check_failed", "undecided": "undecided"}[result]
    return _finish_close(root, sid, order["name"], verdict)


def _remove_checkout(root, sid, order, main):
    if order["branch"] and order["checkout"]:
        if config.native_path(order["checkout"]).exists():
            checkouts.remove(main, order["checkout"])
        with store.write_transaction(root) as db:
            orders.set_checkout(db, sid, order["name"], checkout=None, branch=order["branch"], base=order["base"])


def advance_close(root, sid, name) -> dict:
    root = config.hub(root)
    space = workspace(root, sid)
    # The order can be resumed by a job or by the sweep. Serialize publication in this session.
    with store._projection_lock(config.session_dir(root, sid) / ".close.lock"):
        with store._read_snapshot(root) as db:
            order = orders._get(db, sid, name)
            if order["state"] != "closing" or _pending_checks(db, sid, order):
                return order
        try:
            if space["kind"] == "git":
                order = _close_git(root, sid, order, space["cwd"], space["main_branch"])
            else:
                result = _close_candidate(root, sid, order, space["cwd"])
                order = _close_verdict(root, sid, order, result)
        except checkouts.CheckoutError as error:
            order = _finish_close(root, sid, name, "failed", error=error)
        if order["state"] == "merged":
            _remove_checkout(root, sid, order, space["cwd"])
    admit_and_launch(root, sid)
    return order


def spawn_close(root, sid, name) -> int | None:
    root = config.hub(root)
    directory = _order_dir(root, sid, name).with_name(config.path_component(name) + ".close")
    with store._projection_lock(directory / ".launch.lock"):
        with store._read_snapshot(root) as db:
            order = orders._get(db, sid, name)
            if order["state"] != "closing" or _pending_checks(db, sid, order):
                return None
        path = directory / "process.json"
        prior = config.read_json(path, {})
        if prior and processes.pid_alive(prior["pid"], prior["ctime"]):
            return None
        process = runner._spawn(directory / "close.log", "ameharness.work", "close", root, sid, name)
        config.atomic_write(path, store.dumps({"pid": process.pid, "ctime": runner._child_identity(process)}).encode())
        return process.pid


def sweep(root, sid) -> dict:
    root = config.hub(root)
    space = workspace(root, sid)
    reaped = runner.reap(root, sid)
    with _job_lock(root):
        with store._read_snapshot(root) as db:
            running = store._select_all(db, "SELECT * FROM jobs WHERE session_id=? AND status='running'", sid)
        dead = [job["id"] for job in running if not processes.pid_alive(job["pid"], job["pid_ctime"])]
        with store.write_transaction(root) as db:
            for job_id in dead:
                jobs.requeue(db, job_id=job_id)
    with store.write_transaction(root) as db:
        for order in orders.list_orders(db, root, sid, states=("checking",)):
            jobs.settle(db, root, sid, name=order["name"])
        closing = [order["name"] for order in orders.list_orders(db, root, sid, states=("closing",))
                   if not _pending_checks(db, sid, order)]
        started = admission.admit(db, root, sid)
    for name in closing:
        spawn_close(root, sid, name)
    launch(root, sid, started)
    start_jobs(root)
    if space["kind"] == "git":
        with store._read_snapshot(root) as db:
            merged = store._select_all(db, "SELECT * FROM orders WHERE session_id=? AND state='merged' "
                                       "AND checkout IS NOT NULL", sid)
        if merged:
            with store._projection_lock(config.session_dir(root, sid) / ".close.lock"):
                for order in merged:
                    _remove_checkout(root, sid, order, space["cwd"])
    return {"reaped": reaped, "requeued": dead, "started": started}


if __name__ == "__main__":
    # A check's command tree dies with this process: engine._run_local_command puts it in a job of its own that is
    # killed when its handle closes. This process is not in that job, so the turns it launches outlive it.
    command, *args = sys.argv[1:]
    {"job": run_job, "close": advance_close}[command](*args)
