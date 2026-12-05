"""SUPER AME file-drop actions, with SQLite request identity and durable results."""

from contextlib import contextmanager, suppress
from hashlib import sha256
import json
import os
import time

from . import admission, config, mail, store, work, workspace
from .contracts import BoardError, HUMAN, PROPOSE_OPS, TRANSITIONS, now_iso


@contextmanager
def _action_unit(db):
    """Keep a rejected action's partial database writes out of the enclosing commit."""
    db.execute("SAVEPOINT action_unit")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK TO action_unit")
        raise
    finally:
        db.execute("RELEASE action_unit")


def _mark(hub_dir, sid, body, sender, db):
    seq, op = body.get("re"), body.get("op")
    if seq is None or not op:
        raise BoardError("mark needs re and op")
    target = store.row_dict(db.execute("SELECT * FROM entries WHERE session_id=? AND seq=?",
                                       (sid, int(seq))).fetchone())
    if not target:
        raise BoardError(f"no entry #{seq}", 404)
    kind, state = target["kind"], target["state"]
    words = config.dflt("words", fallback={}, hub_dir=hub_dir)
    allowed = {name for name, (states, _) in TRANSITIONS.get(kind, {}).items() if state in states}
    if state == "open" and isinstance((target["data"] or {}).get("propose"), dict):
        allowed.update(PROPOSE_OPS)
    for name, policy in words.get(kind, {}).get("ops", {}).items():
        if isinstance(policy, dict) and policy.get("on") and state not in policy["on"]:
            allowed.discard(name)
    if not isinstance(op, str) or op not in allowed:
        # Asking for what already is so (closing a question that is closed) changes nothing and is no error.
        known = TRANSITIONS.get(kind, {}).get(op) if isinstance(op, str) else None
        if known and known[1] == state:
            return {"unchanged": state}
        operations = sorted(allowed)
        raise BoardError(f"invalid mark {op!r} for {kind} in state {state}; "
                         f"allowed operations: {', '.join(operations) or 'none'}", 400, allowed_ops=operations)
    entry = store.append_entry(hub_dir, sid, kind="mark", from_seat=sender, re=seq,
                               to=body.get("to") or ([target["from_seat"]] if op == "veto" else []),
                               text=body.get("text"), data={**(body.get("data") or {}), "op": op}, conn=db)
    result = {"entry": entry}
    if op == "pin" and target["kind"] != "pin":
        result["pin"] = store.append_entry(hub_dir, sid, kind="pin", from_seat=sender, to=["*"],
                                           re=seq, text=body.get("text") or target["text"],
                                           data={"source": seq}, conn=db)
    if op == "veto" and body.get("run") and db.execute(
        "SELECT 1 FROM seats WHERE session_id=? AND id=?", (sid, target["from_seat"])
    ).fetchone():
        seat = target["from_seat"]
        seq = send_message(db, hub_dir, sid, sender=sender, to=seat, text=entry["text"],
                           refs=entry["refs"], re=entry["seq"])
        result["started"] = admission.admit(db, hub_dir, sid)
        result["turn"] = message_result(db, hub_dir, sid, seat, seq, result["started"])
    return result


def send_message(db, root, sid, *, sender, to, text, refs=None, kind="msg", data=None, re=None,
                 delivery_id=None, fresh=False):
    seq = mail.send(db, root, sid, sender=sender, to=to, text=text, refs=refs, kind=kind,
                    data=data, delivery_id=delivery_id, fresh=fresh)
    if re is not None:
        # Preserve the entry reply and question transition in the message's transaction.
        row = store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", sid, seq)
        if row["re_seq"] is None:
            reply = int(re)
            db.execute("UPDATE entries SET re_seq=? WHERE session_id=? AND seq=?", (reply, sid, seq))
            store._apply_entry_transition(db, sid, reply, row["kind"], sender, row["data"], row["ts"])
    return seq


def run_message(db, root, sid, seat, body, sender, delivery_id=None):
    if not db.execute("SELECT 1 FROM seats WHERE session_id=? AND id=?", (sid, seat)).fetchone():
        raise BoardError("seat not found", 404)
    text, refs, reply = body.get("text"), body.get("refs"), body.get("re")
    if reply is not None and text is None and refs is None:
        entry = store._select_one(db, "SELECT text, refs_json FROM entries WHERE session_id=? AND seq=?", sid, reply)
        if entry:
            text, refs = entry["text"], entry["refs"]
    seq = send_message(db, root, sid, sender=sender, to=seat, text=text, refs=refs, re=reply,
                       delivery_id=delivery_id, fresh=bool(body.get("fresh")))
    return seq, admission.admit(db, root, sid)


def message_result(db, root, sid, seat, seq, started):
    item = next((item for item in started if item["seat_id"] == seat and seq in item["seqs"]), None)
    turn = store.get_turn(root, sid, item["turn_id"], conn=db) if item else None
    return {"seq": seq, "seat": seat, "queued": turn is None, "turn": turn}


def do_action(hub_dir, session_id, action, body, *, conn=None, delivery_id=None, sender=None, person=False):
    """Apply a file action. Database actions can join the caller's transaction."""
    from . import runner

    sid = session_id
    body = {key: value for key, value in body.items() if key != "action"}
    sender = sender or body.get("from") or HUMAN
    if action == "step":
        if conn is not None:
            raise ValueError("probe requires its own transaction")
        return workspace.probe(hub_dir, sid, label=body.get("label") or "")
    if action == "stop" and conn is None:
        return runner.stop(hub_dir, sid, body.get("seat"), body.get("turn"))
    with store.write_transaction(hub_dir, conn=conn) as db:
        if action != "stop":
            session = store._select_one(db, "SELECT lead_seat FROM sessions WHERE id=? AND status='active'", sid)
            if not session:
                raise BoardError("session archived", 409)
        match action:
            case "entry" | "say":
                if action == "say" and body.get("run", True):
                    recipients = store._recipients(body.get("to"))
                    if person and not recipients:
                        recipients = [session["lead_seat"]]
                    seats = {row["id"] for row in store._select_all(db, "SELECT id FROM seats WHERE session_id=?", sid)}
                    targets = [seat for seat in dict.fromkeys(recipients) if seat in seats or seat == HUMAN]
                    if person and any(seat not in targets for seat in recipients):
                        raise BoardError("seat not found", 404)
                    seq = send_message(db, hub_dir, sid, sender=sender, to=targets, text=body.get("text"),
                                       refs=body.get("refs"), kind=body.get("kind") or "msg", data=body.get("data"),
                                       re=body.get("re"), delivery_id=delivery_id)
                    if recipients != targets:
                        db.execute("UPDATE entries SET to_json=? WHERE session_id=? AND seq=?",
                                   (store.dumps(recipients), sid, seq))
                    entry = store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", sid, seq)
                    started = admission.admit(db, hub_dir, sid)
                    return {"entry": store._entry_view(entry), "started": started,
                            "turns": [message_result(db, hub_dir, sid, seat, seq, started)
                                      for seat in targets if seat != HUMAN]}
                entry = store.append_entry(hub_dir, sid, kind=body.get("kind"), from_seat=sender,
                                           to=body.get("to"), re=body.get("re"), text=body.get("text"),
                                           refs=body.get("refs"), data=body.get("data"), conn=db)
                if action == "entry":
                    return entry
                return {"entry": entry, "turns": []}
            case "mark":
                return _mark(hub_dir, sid, body, sender, db)
            case "run":
                seat = body.get("seat")
                seq, started = run_message(db, hub_dir, sid, seat, body, sender, delivery_id)
                return {**message_result(db, hub_dir, sid, seat, seq, started), "started": started}
            case "stop":
                return {"stopped": runner.request_stop(hub_dir, sid, body.get("seat"), body.get("turn"), conn=db)}
            case "release":
                seat = store.row_dict(db.execute("SELECT * FROM seats WHERE session_id=? AND id=?",
                                                 (sid, body.get("seat"))).fetchone())
                if not seat:
                    raise BoardError("seat not found", 404)
                if seat.get("running_turn"):
                    raise BoardError("seat is busy", 409)
                lease = seat.get("lease")
                if lease:
                    history = [*(seat.get("past_leases") or []),
                               {**lease, "ended": now_iso(), "reason": body.get("reason") or "manual"}]
                    db.execute("UPDATE seats SET lease_json=NULL,past_leases_json=? WHERE session_id=? AND id=?",
                               (store.dumps(history), sid, seat["id"]))
                    store._defer_projection(db, hub_dir, sid)
                    seat.update(lease=None, past_leases=history)
                return seat
            case _:
                raise BoardError(f"unknown action {action!r}")


def _inputs(directory):
    return sorted(path for path in directory.glob("*.json")
                  if not path.name.endswith(".result.json") and path.is_file())


def _result_path(done, path):
    return done / f"{path.stem}.result.json"


def inbox_has_work(session_directory):
    inbox = config.native_path(session_directory / "inbox")
    done = inbox / "done"
    return bool(_inputs(inbox) or _inputs(inbox / ".pending")
                or any(not _result_path(done, p).is_file() for p in _inputs(done)))


def _read_body(raw):
    try:
        return json.loads(raw.decode("utf-8-sig")), True
    except (UnicodeError, ValueError, RecursionError):
        return None, False


def _uncertain(action):
    return {"ok": False, "uncertain": True,
            "error": f"inbox {action or 'action'} was interrupted; inspect the session before submitting again"}


def _request_result(hub_dir, sid, filename, raw, body, *, legacy=False):
    request_id = sha256(os.path.normcase(filename).encode("utf-8") + b"\0" + raw).hexdigest()
    action = body.get("action") if isinstance(body, dict) else None
    invalid = not isinstance(action, str)
    action = None if invalid else action
    with store.write_transaction(hub_dir) as db:
        prior = db.execute("SELECT status,result_json FROM inbox_requests WHERE session_id=? AND request_id=?",
                           (sid, request_id)).fetchone()
        external = action == "step"
        if prior and prior["result_json"] is not None:
            return json.loads(prior["result_json"]), action
        if prior or legacy:
            result = _uncertain(action)
        elif invalid:
            result = {"ok": False, "error": "inbox request needs a JSON object with an action"}
        elif not external:
            try:
                with _action_unit(db):
                    value = do_action(hub_dir, sid, action, body, conn=db, delivery_id=f"inbox:{request_id}")
                result = {"ok": True, "result": value}
            except (BoardError, TypeError, ValueError) as error:
                if isinstance(error, BoardError) and error.status >= 500:
                    raise
                result = {"ok": False, "error": str(error)}
        else:
            result = None
        state = "applying" if result is None else "uncertain" if result.get("uncertain") else "done"
        db.execute("""INSERT INTO inbox_requests VALUES (?,?,?,?,?,?,?)
                     ON CONFLICT(session_id,request_id) DO UPDATE
                     SET status=excluded.status,result_json=excluded.result_json""",
                   (sid, request_id, filename, action, state, store.dumps(result) if result is not None else None,
                    now_iso()))
    if result is None:
        # A crash after marking applying can leave an external effect. Recovery reports uncertainty.
        result = {"ok": True, "result": do_action(hub_dir, sid, action, body)}
        with store.write_transaction(hub_dir) as db:
            db.execute("UPDATE inbox_requests SET status='done',result_json=? WHERE session_id=? AND request_id=?",
                       (store.dumps(result), sid, request_id))
    return result, action


def _resume_action(hub_dir, sid, action, result):
    from . import runner

    if not result.get("ok"):
        return
    value = result.get("result") or {}
    if action == "stop":
        for tid in value["stopped"]:
            runner._finish_stop(hub_dir, sid, tid)
    elif "started" in value:
        work.launch(hub_dir, sid, value["started"])
        work.start_jobs(hub_dir)


def ingest_inbox(hub_dir, session_id, *, min_age=0.2, partial_age=10):
    """Claim completed requests, leaving recent partial JSON available to its producer."""
    directory = config.session_dir(hub_dir, session_id)
    if not inbox_has_work(directory):
        return []
    inbox = config.native_path(directory / "inbox")
    done, pending = inbox / "done", inbox / ".pending"
    completed = []
    with store._projection_lock(inbox / ".scan.lock"):
        done.mkdir(exist_ok=True)
        pending.mkdir(exist_ok=True)

        def finish(path, *, legacy=False):
            raw = path.read_bytes()
            body, _ = _read_body(raw)
            result, action = _request_result(hub_dir, session_id, path.name, raw, body, legacy=legacy)
            if not legacy:
                config.atomic_write(done / path.name, raw)
            config.atomic_write(_result_path(done, path), (store.dumps(result) + "\n").encode("utf-8"))
            _resume_action(hub_dir, session_id, action, result)
            if not legacy:
                path.unlink()
            completed.append(path.name)

        for path in _inputs(done):
            if not _result_path(done, path).is_file() and not (pending / path.name).exists():
                finish(path, legacy=True)
        for path in _inputs(pending):
            finish(path)
        for path in _inputs(inbox):
            with suppress(OSError):
                stat = path.stat()
                age = time.time() - stat.st_mtime
                _, complete = _read_body(path.read_bytes())
                current = path.stat()
                if (age < min_age or not complete and age < partial_age
                        or (stat.st_size, stat.st_mtime_ns) != (current.st_size, current.st_mtime_ns)):
                    continue
                claimed = pending / path.name
                os.replace(path, claimed)
                # The producer can still have a handle open after rename on some filesystems.
                if complete and not _read_body(claimed.read_bytes())[1]:
                    os.replace(claimed, path)
                    continue
            if (pending / path.name).is_file():
                finish(pending / path.name)
    return completed
