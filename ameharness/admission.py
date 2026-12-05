"""Start eligible turns from the board records."""

import time

from . import config, mail, orders, store
from .contracts import HUMAN, INFLIGHT, INFLIGHT_SQL


def role(seat, session) -> str:
    return seat["role"] or ("lead" if seat["id"] == session["lead_seat"] else "worker")


def kind(seat) -> tuple:
    return tuple(seat[field] for field in ("harness", "model", "effort", "access", "role"))


def _kind(seat, session):
    return kind({**seat, "role": role(seat, session)})


def _seats(db, sid):
    return {seat["id"]: seat for seat in store._select_all(
        db, f"SELECT s.*, EXISTS (SELECT 1 FROM turns t WHERE t.session_id=s.session_id AND t.seat_id=s.id "
        f"AND t.status IN ({INFLIGHT_SQL})) AS inflight FROM seats s WHERE s.session_id=? ORDER BY s.created_at, s.id",
        *INFLIGHT, sid)}


def _busy(seat):
    return seat["running_turn"] is not None or seat["inflight"]


def _order_turn_inflight(db, sid, name=None):
    sql = f"SELECT 1 FROM turns WHERE session_id=? AND order_name IS NOT NULL AND status IN ({INFLIGHT_SQL})"
    args = (sid, *INFLIGHT)
    if name is not None:
        sql += " AND order_name=?"
        args += (name,)
    return db.execute(sql + " LIMIT 1", args).fetchone() is not None


def _folder_busy(db, session):
    if session["workspace_kind"] != "plain":
        return False
    sid = session["id"]
    return _order_turn_inflight(db, sid) or db.execute(
        "SELECT 1 FROM jobs WHERE session_id=? AND kind='check' AND status='running' LIMIT 1", (sid,)
    ).fetchone() is not None


def _quota_blocked(db, root, session, seat, now):
    limit = (session["auto_cfg"] or {}).get("max_quota_ratio")
    if limit is None:
        limit = config.dflt("orders", "max_quota_ratio", hub_dir=root)
    pools = store._select_all(db, "SELECT * FROM quotas WHERE harness=?", seat["harness"])
    ratio = store.active_quota_ratio(pools, now)
    return ratio is not None and ratio >= limit


def _pool(seats, template, session):
    target = _kind(template, session)
    return [seat for seat in seats.values() if _kind(seat, session) == target]


def cause(db, root, sid, order) -> str | None:
    if order["state"] != "queued":
        return None
    session = store._select_one(db, "SELECT * FROM sessions WHERE id=?", sid)
    seats = _seats(db, sid)
    if order["assignee"] is not None:
        seat = seats[order["assignee"]]
        if seat["held"]:
            return "held"
        if _busy(seat):
            return "seat_busy"
    else:
        seat = seats[order["like_seat"]]
        pool = _pool(seats, seat, session)
        if len(pool) >= config.dflt("pool", "max_seats", hub_dir=root) and all(
            _busy(peer) or peer["held"] for peer in pool
        ):
            return "pool_full"
    if _folder_busy(db, session):
        return "folder_busy"
    if _order_turn_inflight(db, sid, name=order["name"]):
        return "seat_busy"
    if _quota_blocked(db, root, session, seat, time.time()):
        return "quota"
    return None


def _start(db, root, session, seat, order):
    sid, seat_id = session["id"], seat["id"]
    name = order["name"] if order else None
    num = db.execute("SELECT COALESCE(MAX(turn_num), 0)+1 FROM turns WHERE session_id=?", (sid,)).fetchone()[0]
    turn_id = f"t-{num}"
    if order and order["assignee"] is None and seat_id != order["like_seat"]:
        # Until the pool picks a seat, the template holds the order's mail.
        db.execute("UPDATE entries SET to_json=json_array(?) WHERE session_id=? AND seq IN ("
                   "SELECT seq FROM turn_queue WHERE session_id=? AND order_name=? AND seat_id=? AND taken_by IS NULL)",
                   (seat_id, sid, sid, name, order["like_seat"]))
        db.execute("UPDATE turn_queue SET seat_id=? WHERE session_id=? AND order_name=? AND seat_id=? "
                   "AND taken_by IS NULL", (seat_id, sid, name, order["like_seat"]))
    store._insert(db, "turns", {"session_id": sid, "id": turn_id, "turn_num": num, "seat_id": seat_id,
                                "harness": seat["harness"], "model": seat["model"], "effort": seat["effort"],
                                "status": "starting", "order_name": name, "cwd": None if order else session["cwd"],
                                "fresh": int(bool(order and order["fresh"] and order["turn_id"] is None))})
    messages = mail.take(db, sid, seat_id=seat_id, turn_id=turn_id, order=name)
    first = messages[0] if messages else {}
    # A reply answers whoever started the turn; a turn the board itself started (an event, an alarm) answers the
    # person, who would otherwise never see what the seat made of it.
    reply_to = order["owner_seat"] if order else HUMAN if first["from_seat"] == mail.BOARD else first["from_seat"]
    db.execute("UPDATE turns SET trigger_seq=?, trigger_from=?, reply_to_json=?, fresh=fresh OR ? "
               "WHERE session_id=? AND id=?",
               (first.get("seq"), first.get("from_seat"), store.dumps([reply_to]),
                int(any(message["fresh"] for message in messages)), sid, turn_id))
    db.execute("UPDATE seats SET running_turn=? WHERE session_id=? AND id=?", (turn_id, sid, seat_id))
    seat["running_turn"] = turn_id
    if order:
        orders._move(db, root, sid, order, "start", turn_id=turn_id, assignee=seat_id)
    return {"turn_id": turn_id, "seat_id": seat_id, "order": name, "kind": "order" if order else "conversation",
            "seqs": [message["seq"] for message in messages]}


def admit(db, root, sid, *, now=None) -> list[dict]:
    session = store._select_one(db, "SELECT * FROM sessions WHERE id=?", sid)
    seats = _seats(db, sid)
    queued = store._select_all(db, "SELECT * FROM orders WHERE session_id=? AND state='queued' ORDER BY queued_at, rowid",
                               sid)
    pending = {order["name"]: order for order in queued
               if not _order_turn_inflight(db, sid, name=order["name"])}
    now = time.time() if now is None else now
    started = []
    for seat in seats.values():
        if _busy(seat) or seat["held"]:
            continue
        order = None
        if (role(seat, session) == "worker" and pending and not _folder_busy(db, session)
                and not _quota_blocked(db, root, session, seat, now)):
            order = next((row for row in pending.values() if row["assignee"] == seat["id"]), None)
            if order is None:
                target = _kind(seat, session)
                order = next((row for row in pending.values() if row["assignee"] is None
                              and _kind(seats[row["like_seat"]], session) == target), None)
        if order is not None:
            started.append(_start(db, root, session, seat, order))
            del pending[order["name"]]
        elif mail.waiting(db, sid, seat_id=seat["id"]):
            started.append(_start(db, root, session, seat, None))

    limit = config.dflt("pool", "max_seats", hub_dir=root)
    for order in pending.values():
        if order["assignee"] is not None or _folder_busy(db, session):
            continue
        template = seats[order["like_seat"]]
        if len(_pool(seats, template, session)) >= limit or _quota_blocked(db, root, session, template, now):
            continue
        number = 2
        while f"{template['id']}-{number}" in seats:
            number += 1
        seat_id = f"{template['id']}-{number}"
        fields = ("model", "effort", "access", "preset", "role", "label", "env", "extra_args", "add_dirs", "mounts",
                  "scope")
        seat = store.add_seat(root, sid, seat_id, template["harness"], conn=db,
                              **{field: template[field] for field in fields})
        seats[seat_id] = seat
        started.append(_start(db, root, session, seat, order))
    return started
