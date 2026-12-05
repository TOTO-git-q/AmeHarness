"""Seat inboxes backed by the board's entries."""

from . import config, store
from .contracts import HUMAN

BOARD = "board"


def send(db, root, sid, *, sender, to, text, kind="msg", refs=None, order=None, data=None, delivery_id=None,
         fresh=False) -> int:
    if delivery_id is not None:
        prior = store._select_one(db, "SELECT seq FROM entries WHERE session_id=? AND delivery_id=? ORDER BY seq",
                                  sid, delivery_id)
        if prior:
            return prior["seq"]
    recipients = list(dict.fromkeys(store._recipients(to)))
    entry = store.append_entry(root, sid, conn=db, from_seat=sender, to=recipients, text=text, kind=kind,
                               refs=refs, data=data, delivery_id=delivery_id)
    for seat_id in recipients:
        if seat_id == HUMAN:
            continue
        store._insert(db, "turn_queue", {"session_id": sid, "seat_id": seat_id, "seq": entry["seq"],
                                         "from_seat": sender, "text": entry["text"], "refs_json": store.dumps(entry["refs"]),
                                         "order_name": order, "delivery_id": delivery_id, "created_at": entry["ts"],
                                         "fresh": int(bool(fresh))})
        if sender == HUMAN:
            release(db, sid, seat_id=seat_id)
    return entry["seq"]


def waiting(db, sid, *, seat_id, order=None) -> list[dict]:
    return [store._queue_view(row) for row in store._select_all(
        db, "SELECT q.*, e.kind, e.data_json FROM turn_queue q LEFT JOIN entries e "
        "ON e.session_id=q.session_id AND e.seq=q.seq WHERE q.session_id=? AND q.seat_id=? "
        "AND q.taken_by IS NULL AND (q.order_name IS NULL OR q.order_name=?) ORDER BY q.from_seat=? DESC, q.id",
        sid, seat_id, order, HUMAN)]


def _take(db, sid, seat_id, turn_id, order, how):
    rows = waiting(db, sid, seat_id=seat_id, order=order)
    db.executemany("UPDATE turn_queue SET taken_by=?, taken_how=? WHERE id=?",
                   [(turn_id, how, row["id"]) for row in rows])
    return [{**row, "taken_by": turn_id, "taken_how": how} for row in rows]


def take(db, sid, *, seat_id, turn_id, order=None) -> list[dict]:
    rows = _take(db, sid, seat_id, turn_id, order, "prompt")
    db.execute("UPDATE turns SET drained_json=? WHERE session_id=? AND id=?",
               (store.dumps([row["seq"] for row in rows]), sid, turn_id))
    return rows


def take_live(db, sid, *, seat_id, turn_id, order=None) -> list[dict]:
    return _take(db, sid, seat_id, turn_id, order, "live")


def ack_live(db, sid, *, turn_id, seq) -> None:
    db.execute("UPDATE turn_queue SET taken_how='read' WHERE session_id=? AND taken_by=? AND seq=? AND taken_how='live'",
               (sid, turn_id, seq))


def finish(db, root, sid, *, turn_id, died) -> list[int]:
    rows = store._select_all(
        db, "SELECT q.*, o.owner_seat, o.state AS order_state FROM turn_queue q LEFT JOIN orders o "
        "ON o.session_id=q.session_id AND o.name=q.order_name WHERE q.session_id=? AND q.taken_by=? ORDER BY q.id",
        sid, turn_id)
    put_back = []
    for row in rows:
        # A dropped order has no future turn to take its messages.
        if row["order_state"] != "dropped" and (
                (died and not row["put_back"]) or (not died and row["taken_how"] == "live")):
            db.execute("UPDATE turn_queue SET taken_by=NULL, taken_how=NULL, put_back=? WHERE id=?",
                       (int(died) or row["put_back"], row["id"]))
            put_back.append(row["seq"])
        else:
            db.execute("DELETE FROM turn_queue WHERE id=?", (row["id"],))
            if died and row["put_back"]:
                prompt = config.dflt("prompt", hub_dir=root)
                excerpt = row["text"]
                limit = prompt["excerpt_chars"]
                if len(excerpt) > limit:
                    excerpt = prompt["formats"]["clipped"].format(text=excerpt[:max(0, limit - 1)])
                template = config.dflt("orders", "words", hub_dir=root)["failed_twice"]
                send(db, root, sid, sender=BOARD, to=row["owner_seat"] or row["from_seat"],
                     text=template.format(seat=row["seat_id"], excerpt=excerpt))
    return put_back


def withdraw(db, sid, *, order) -> list[int]:
    rows = store._select_all(db, "SELECT id, seq FROM turn_queue WHERE session_id=? AND order_name=? "
                                 "AND taken_by IS NULL ORDER BY id", sid, order)
    db.executemany("DELETE FROM turn_queue WHERE id=?", [(row["id"],) for row in rows])
    return [row["seq"] for row in rows]


def hold(db, sid, *, seat_id) -> None:
    db.execute("UPDATE seats SET held=1 WHERE session_id=? AND id=?", (sid, seat_id))


def release(db, sid, *, seat_id) -> None:
    db.execute("UPDATE seats SET held=0 WHERE session_id=? AND id=?", (sid, seat_id))
