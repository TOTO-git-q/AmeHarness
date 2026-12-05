"""Work orders and their state transitions."""

from . import admission, config, jobs, mail, store
from .contracts import BoardError, HUMAN, INFLIGHT, INFLIGHT_SQL, now_iso

STATES = ("queued", "working", "checking", "review", "closing", "merged", "dropped")
FINAL = ("merged", "dropped")

MOVES = {
    (None, "dispatch"): "queued",
    ("queued", "start"): "working",
    ("working", "turn_done_checks"): "checking",
    ("working", "turn_done"): "review",
    ("working", "turn_blocked"): "review",
    ("working", "turn_failed"): "review",
    ("working", "turn_undeclared"): "review",
    ("working", "turn_timeout"): "review",
    ("working", "turn_stopped"): "review",
    ("working", "turn_died"): "queued",
    ("checking", "settle_passed"): "review",
    ("checking", "settle_failed"): "queued",
    ("checking", "settle_undecided"): "review",
    ("review", "send_back"): "queued",
    ("queued", "add"): "queued",
    ("working", "add"): "working",
    ("checking", "add"): "checking",
    ("review", "add"): "queued",
    ("review", "close"): "closing",
    ("closing", "close_merged"): "merged",
    ("closing", "close_conflict"): "queued",
    ("closing", "close_check_failed"): "queued",
    ("closing", "close_undecided"): "review",
    ("closing", "close_main_dirty"): "review",
    ("closing", "close_failed"): "review",
    ("queued", "drop"): "dropped",
    ("working", "drop"): "dropped",
    ("checking", "drop"): "dropped",
    ("review", "drop"): "dropped",
}

_REASONS = {
    "dispatch": "dispatched", "add": "added", "send_back": "sent_back", "close": "closing",
    "turn_done_checks": "done", "settle_passed": "checks_passed", "settle_failed": "check_failed",
    "settle_undecided": "check_undecided", "close_undecided": "check_undecided", "drop": "dropped",
    "close_failed": "close_failed",
}
_RETURNS = ("send_back", "settle_failed", "close_conflict", "close_check_failed")


def _get(db, sid, name):
    row = store._select_one(db, "SELECT * FROM orders WHERE session_id=? AND name=?", sid, name)
    if row is None:
        raise BoardError(f"there is no order named {name!r}", 404, state=None)
    return row


def _update(db, sid, name, fields):
    fields = {**fields, "updated_at": now_iso()}
    assignments = ", ".join(f"{column}=?" for column in fields)
    db.execute(f"UPDATE orders SET {assignments}, revision=revision+1 WHERE session_id=? AND name=?",
               (*fields.values(), sid, name))


def _owner_event(db, root, sid, order, previous):
    words = config.dflt("orders", "words", hub_dir=root)
    name, state, reason = order["name"], order["state"], order["reason"]
    mail.send(
        db, root, sid, sender=mail.BOARD, to=order["owner_seat"], kind="event",
        text=words[state].format(name=name, reason=words["reasons"][reason], commit=order["publish_commit"]),
        data={"order": name, "state": state, "reason": reason, "revision": order["revision"],
              "hand_back": order["hand_back"], "verdicts": jobs._check_results(db, sid, previous),
              "candidate": order["candidate"], "checks": order["checks"]},
    )


def _move(db, root, sid, order, op, *, actor=None, **fields):
    state = order.get("state")
    next_state = MOVES.get((state, op))
    if next_state is None:
        raise BoardError(f"{op} is not possible while order {order['name']!r} is {state}", 409, state=state)
    stamp = now_iso()
    reason = _REASONS.get(op, op.removeprefix("turn_").removeprefix("close_"))
    if op == "turn_died":
        if order["retried"]:
            next_state, reason = "review", "died_twice"
        else:
            reason = "retry"
            fields["retried"] = 1
    elif op.startswith("turn_"):
        fields["retried"] = 0
    if op in _RETURNS:
        if order["returns_left"]:
            fields["returns_left"] = order["returns_left"] - 1
        elif op == "send_back":
            raise BoardError(f"order {order['name']!r} has no returns left: close it, add to it or drop it", 409,
                             state=state, reason="no_returns")
        else:
            next_state, reason = "review", "no_returns"
    if next_state != state:
        fields.update(state=next_state, reason=order["reason"] if op == "start" else reason)
        if next_state == "queued":
            fields["queued_at"] = stamp
    name = order["name"]
    if state is None:
        store._insert(db, "orders", {"session_id": sid, "name": name, "created_at": stamp,
                                     "updated_at": stamp, **fields})
    else:
        _update(db, sid, name, fields)
    if next_state in FINAL:
        # No turn of a final order will ever take its waiting messages.
        mail.withdraw(db, sid, order=name)
    if next_state in ("review", "merged") or (next_state == "dropped" and actor == HUMAN):
        _owner_event(db, root, sid, _get(db, sid, name), order)
    if next_state == "checking" and state != next_state:
        jobs.settle(db, root, sid, name=name)


def dispatch(db, root, sid, *, owner, name, goal, body="", checks=(), to=None, like=None, fresh=False) -> dict:
    order = store._select_one(db, "SELECT * FROM orders WHERE session_id=? AND name=?", sid, name)
    if order is None:
        if (to is None) == (like is None):
            raise BoardError("a new order names exactly one of to (a seat) and like (a seat whose kind to use)", 409,
                             state=None)
        seat_id = to if to is not None else like
        session = store._select_one(db, "SELECT * FROM sessions WHERE id=?", sid)
        seat = store._select_one(db, "SELECT * FROM seats WHERE session_id=? AND id=?", sid, seat_id)
        if seat is None:
            raise BoardError(f"there is no seat named {seat_id!r}", 404, state=None)
        if (seat_role := admission.role(seat, session)) != "worker":
            raise BoardError(f"orders go to worker seats; {seat_id!r} is a {seat_role}", 409, state=None)
        _move(db, root, sid, {"name": name}, "dispatch", owner_seat=owner, goal=goal, body=body,
              checks_json=store.dumps(list(checks)), assignee=to, like_seat=like, fresh=int(fresh),
              returns_left=config.dflt("orders", "max_returns", hub_dir=root))
    else:
        _move(db, root, sid, order, "add")
        seat_id = order["assignee"] or order["like_seat"]
    mail.send(db, root, sid, sender=owner, to=seat_id, text=body, order=name)
    return view(db, root, sid, name)


def send_back(db, root, sid, *, actor, name, text) -> dict:
    order = _get(db, sid, name)
    _move(db, root, sid, order, "send_back")
    mail.send(db, root, sid, sender=actor, to=order["assignee"], text=text, order=name)
    return view(db, root, sid, name)


def close(db, root, sid, *, actor, name) -> dict:
    _move(db, root, sid, _get(db, sid, name), "close", expected_main=None, publish_commit=None)
    return view(db, root, sid, name)


def drop(db, root, sid, *, actor, name, reason) -> dict:
    order = _get(db, sid, name)
    _move(db, root, sid, order, "drop", actor=actor)
    if order["state"] == "working":
        db.execute("UPDATE turns SET stop_requested=1 WHERE session_id=? AND id=?", (sid, order["turn_id"]))
    return view(db, root, sid, name)


def record_hand_back(db, root, sid, *, turn_id, payload) -> dict:
    turn = store._select_one(db, "SELECT * FROM turns WHERE session_id=? AND id=?", sid, turn_id)
    order = _get(db, sid, turn["order_name"]) if turn and turn["order_name"] else None
    state = order["state"] if order else None
    if state != "working" or order["turn_id"] != turn_id or turn["status"] != "running":
        raise BoardError(state, 409, state=state)
    db.execute("UPDATE turns SET hand_back_json=? WHERE session_id=? AND id=?", (store.dumps(payload), sid, turn_id))
    return payload


def turn_ended(db, root, sid, *, turn_id, how) -> dict | None:
    turn = store._select_one(db, "SELECT * FROM turns WHERE session_id=? AND id=?", sid, turn_id)
    name, seat_id = turn["order_name"], turn["seat_id"]
    status = {"normal": "done", "timeout": "timeout", "stopped": "stopped", "died": "failed"}[how]
    db.execute(f"UPDATE turns SET status=?, ended_at=COALESCE(ended_at, ?) WHERE session_id=? AND id=? "
               f"AND status IN ({INFLIGHT_SQL})", (status, now_iso(), sid, turn_id, *INFLIGHT))
    # A seat is held by the person's stop itself (spec 6.4), not here: a turn also ends stopped when its order is dropped.
    db.execute("UPDATE seats SET running_turn=NULL WHERE session_id=? AND id=? AND running_turn=?",
               (sid, seat_id, turn_id))
    mail.finish(db, root, sid, turn_id=turn_id, died=how == "died")
    if name is None:
        return None
    order = _get(db, sid, name)
    if order["state"] == "working" and order["turn_id"] == turn_id:
        op = how
        if how == "normal":
            op = (turn["hand_back"] or {}).get("status", "undeclared")
            if op == "done" and order["checks"]:
                op = "done_checks"
        _move(db, root, sid, order, "turn_" + op, hand_back_json=store.dumps(turn["hand_back"]))
    return view(db, root, sid, name)


def close_result(db, root, sid, *, name, result, files=(), commit=None) -> dict:
    order = _get(db, sid, name)
    fields = {"publish_commit": commit} if result == "merged" and commit is not None else {}
    _move(db, root, sid, order, "close_" + result, **fields)
    if order["returns_left"] and result == "conflict":
        session = store._select_one(db, "SELECT main_branch FROM sessions WHERE id=?", sid)
        text = config.dflt("orders", "words", hub_dir=root)["conflict"].format(
            main=session["main_branch"], files="\n".join(files))
        mail.send(db, root, sid, sender=mail.BOARD, to=order["assignee"], text=text, order=name)
    elif order["returns_left"] and result == "check_failed":
        jobs._send_failures(db, root, sid, order)
    return view(db, root, sid, name)


def set_checkout(db, sid, name, *, checkout, branch, base) -> None:
    _update(db, sid, name, {"checkout": str(checkout) if checkout is not None else None,
                            "branch": branch, "base": base})


def set_candidate(db, sid, name, *, candidate, tree, turn_id=None) -> None:
    _update(db, sid, name, {"candidate": candidate, "candidate_tree": tree})
    if turn_id is not None:
        db.execute("UPDATE turns SET candidate_after=? WHERE session_id=? AND id=?", (candidate, sid, turn_id))


def set_publish(db, sid, name, *, expected_main, publish_commit) -> None:
    _update(db, sid, name, {"expected_main": expected_main, "publish_commit": publish_commit})


def view(db, root, sid, name) -> dict:
    order = _get(db, sid, name)
    if order["state"] == "queued":
        order["cause"] = admission.cause(db, root, sid, order)
    return order


def list_orders(db, root, sid, *, states=None) -> list[dict]:
    rows = store._select_all(db, "SELECT * FROM orders WHERE session_id=? ORDER BY created_at, name", sid)
    result = []
    for order in rows:
        if states is None or order["state"] in states:
            if order["state"] == "queued":
                order["cause"] = admission.cause(db, root, sid, order)
            result.append(order)
    return result
