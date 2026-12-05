"""The board-wide job queue and tree-keyed check results."""

from datetime import datetime, timezone

from . import admission, config, mail, orders, store
from .contracts import now_iso


def verdict(db, sid, *, command, tree) -> dict | None:
    return store._select_one(db, "SELECT * FROM verdicts WHERE session_id=? AND command=? AND tree=?",
                             sid, command, tree)


def enqueue_check(db, sid, *, order, command, key) -> int | None:
    if verdict(db, sid, command=command, tree=key) or store._select_one(
        db, "SELECT id FROM jobs WHERE session_id=? AND command=? AND key=? AND kind='check' "
        "AND status IN ('queued', 'running')", sid, command, key
    ):
        return None
    return store._insert(db, "jobs", {"session_id": sid, "kind": "check", "order_name": order,
                                   "command": command, "key": key, "status": "queued", "created_at": now_iso()}).lastrowid


def enqueue_job(db, sid, *, seat_id, command, cwd, text="") -> int:
    return store._insert(db, "jobs", {"session_id": sid, "kind": "job", "seat_id": seat_id, "command": command,
                                   "cwd": str(cwd), "text": text, "status": "queued", "created_at": now_iso()}).lastrowid


def claim(db, root, *, now=None) -> dict | None:
    running = db.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
    if running >= config.dflt("jobs", "slots", hub_dir=root):
        return None
    stamp = now_iso() if now is None else datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="microseconds")
    queued = store._select_all(db, "SELECT * FROM jobs WHERE status='queued' ORDER BY id")
    for job in queued:
        sid = job["session_id"]
        if job["kind"] == "check":
            if verdict(db, sid, command=job["command"], tree=job["key"]):
                db.execute("UPDATE jobs SET status='skipped', ended_at=? WHERE id=?", (stamp, job["id"]))
                continue
            session = store._select_one(db, "SELECT workspace_kind FROM sessions WHERE id=?", sid)
            if session["workspace_kind"] == "plain" and admission._order_turn_inflight(db, sid):
                continue
        db.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (stamp, job["id"]))
        return {**job, "status": "running", "started_at": stamp}
    return None


def started(db, *, job_id, pid, pid_ctime) -> None:
    db.execute("UPDATE jobs SET pid=?, pid_ctime=? WHERE id=? AND status='running'", (pid, pid_ctime, job_id))


def finish(db, root, *, job_id, exit_code=None, timed_out=False, tail="") -> dict:
    job = store._select_one(db, "SELECT * FROM jobs WHERE id=?", job_id)
    if job["status"] != "running":
        return job
    result = "undecided" if timed_out else "passed" if exit_code == 0 else "failed"
    stamp = now_iso()
    db.execute("UPDATE jobs SET status='done', result=?, exit_code=?, tail=?, ended_at=? WHERE id=?",
               (result, exit_code, tail, stamp, job_id))
    sid, command, tree = job["session_id"], job["command"], job["key"]
    if job["kind"] == "check":
        if result != "undecided":
            db.execute("INSERT INTO verdicts (session_id, command, tree, passed, exit_code, tail, job_id, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(session_id, command, tree) DO UPDATE SET "
                       "passed=excluded.passed, exit_code=excluded.exit_code, tail=excluded.tail, "
                       "job_id=excluded.job_id, created_at=excluded.created_at",
                       (sid, command, tree, int(result == "passed"), exit_code, tail, job_id, stamp))
        for order in store._select_all(db, "SELECT * FROM orders WHERE session_id=? "
                                          "AND state IN ('checking', 'closing') AND (name=? OR candidate_tree=?)",
                                       sid, job["order_name"], tree):
            if order["name"] == job["order_name"] or command in order["checks"]:
                settle(db, root, sid, name=order["name"])
    else:
        words = config.dflt("jobs", "words", hub_dir=root)
        mail.send(db, root, sid, sender=mail.BOARD, to=job["seat_id"], kind="event",
                  text=words["job_done"].format(text=job["text"], result=words["results"][result],
                                                exit_code=exit_code, out_dir=job["out_dir"]))
    return store._select_one(db, "SELECT * FROM jobs WHERE id=?", job_id)


def requeue(db, *, job_id) -> None:
    db.execute("UPDATE jobs SET status='queued', result=NULL, exit_code=NULL, tail=NULL, pid=NULL, pid_ctime=NULL, "
               "started_at=NULL, ended_at=NULL WHERE id=? AND status='running'", (job_id,))


def _check_results(db, sid, order):
    tree = order["candidate_tree"]
    since = None
    if order["state"] == "checking":
        turn = store._select_one(db, "SELECT ended_at FROM turns WHERE session_id=? AND id=?", sid, order["turn_id"])
        since = turn["ended_at"]
    elif order["state"] == "closing":
        since = order["updated_at"]

    # A timeout can complete the current settlement but cannot satisfy a later one.
    results = {}
    for command in order["checks"]:
        kept = verdict(db, sid, command=command, tree=tree)
        if kept:
            results[command] = "passed" if kept["passed"] else "failed"
            continue
        last = None
        if since is not None:
            last = store._select_one(
                db, "SELECT result FROM jobs WHERE session_id=? AND kind='check' AND command=? AND key=? "
                "AND (ended_at>=? OR status IN ('queued', 'running')) ORDER BY id DESC LIMIT 1",
                sid, command, tree, since)
        results[command] = "undecided" if last and last["result"] == "undecided" else "missing"
    return results


def _send_failures(db, root, sid, order):
    settings = config.dflt("jobs", hub_dir=root)
    words, limit = settings["words"], settings["tail_chars"]
    rows = []
    for command in dict.fromkeys(order["checks"]):
        kept = verdict(db, sid, command=command, tree=order["candidate_tree"])
        if kept and not kept["passed"]:
            tail = (kept["tail"] or "")[-limit:] if limit else ""
            rows.append(words["failed_row"].format(command=command, exit_code=kept["exit_code"], tail=tail))
    if rows:
        mail.send(db, root, sid, sender=mail.BOARD, to=order["assignee"], order=order["name"],
                  text=words["returned"].format(failed="\n\n".join(rows)))


def settle(db, root, sid, *, name) -> str:
    order = orders._get(db, sid, name)
    results = _check_results(db, sid, order)
    tree = order["candidate_tree"]
    statuses = results.values()
    if "failed" in statuses:
        outcome = "failed"
        # The work goes back either way: its other checks of this tree would only hold the job slot.
        db.execute("UPDATE jobs SET status='skipped', ended_at=? WHERE session_id=? AND kind='check' "
                   "AND order_name=? AND key=? AND status='queued'", (now_iso(), sid, name, tree))
    elif "missing" in statuses:
        for command, result in results.items():
            if result == "missing" and tree is not None:
                enqueue_check(db, sid, order=name, command=command, key=tree)
        return "waiting"
    elif "undecided" in statuses:
        outcome = "undecided"
    else:
        outcome = "passed"
    if order["state"] == "checking":
        if outcome == "failed":
            _send_failures(db, root, sid, order)
        orders._move(db, root, sid, order, "settle_" + outcome)
    return outcome
