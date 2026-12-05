"""Board record contracts on isolated SQLite hubs."""

from contextlib import closing
import json
from pathlib import Path
import shutil
import tempfile
from uuid import uuid4

import pytest

from ameharness import admission, config, jobs, mail, orders, store
from ameharness.contracts import BoardError, HUMAN


@pytest.fixture
def tmp_path():
    # Inherit the temp root's ACL on Windows.
    root = Path(tempfile.gettempdir()).resolve()
    directory = root / f"wave-a-orders-{uuid4().hex[:10]}"
    directory.mkdir()
    try:
        yield directory
    finally:
        resolved = directory.resolve()
        if resolved == directory and resolved.parent == root:
            shutil.rmtree(config.native_path(resolved, force=True))


@pytest.fixture
def foundation(tmp_path):
    hub, tree = tmp_path / "hub", tmp_path / "project"
    tree.mkdir()
    sid = "session"
    store.create_session(hub, "Foundation", tree, session_id=sid, lead_harness="codex")
    store.add_seat(hub, sid, "worker", "agy", model="default", effort="low", access="write",
                   label="Worker", env={"KEY": "value"}, preset="worker", role="worker",
                   extra_args=["--extra"], add_dirs=[str(tree)], mounts=["notes.md"], scope="addressed",
                   lease={"handle": "existing"}, handoff={"at": 1}, worktree_enabled=1, worktree_dir=str(tree))
    with closing(store.connect(hub)) as db:
        db.execute("BEGIN IMMEDIATE")
        mail.hold(db, sid, seat_id="lead")
        yield db, hub, sid


def dispatch(board, name="A", *, to="worker", like=None, checks=(), body=None, fresh=False):
    return orders.dispatch(*board, owner="lead", name=name, goal=f"Goal {name}", body=body or f"Body {name}",
                           to=to, like=like, checks=checks, fresh=fresh)


def inbox(board, seat="worker", order=None):
    db, _, sid = board
    return mail.waiting(db, sid, seat_id=seat, order=order)


def send(board, text, *, sender=HUMAN, to="worker", **fields):
    return mail.send(*board, sender=sender, to=to, text=text, **fields)


def start(board, name=None, seat="worker"):
    turn, = admission.admit(*board)
    assert (turn["order"], turn["seat_id"], turn["kind"]) == (
        name, seat, "conversation" if name is None else "order")
    return turn["turn_id"]


def turn_row(board, tid):
    db, _, sid = board
    return dict(db.execute("SELECT * FROM turns WHERE session_id=? AND id=?", (sid, tid)).fetchone())


def end(board, tid, *, how="normal", report=None, tree="tree", commit="candidate"):
    db, _, sid = board
    turn = turn_row(board, tid)
    if report is not None:
        # The runner has launched the admitted turn.
        db.execute("UPDATE turns SET status='running' WHERE session_id=? AND id=?", (sid, tid))
        payload = {"status": report, "summary": "Result", "decisions": [], "artifacts": [], "unverified": []}
        assert orders.record_hand_back(*board, turn_id=tid, payload=payload) == payload
    if turn["order_name"] and how == "normal":
        orders.set_candidate(db, sid, turn["order_name"], candidate=commit, tree=tree, turn_id=tid)
    return orders.turn_ended(*board, turn_id=tid, how=how)


def events(board, name):
    return [row for row in inbox(board, "lead") if row["kind"] == "event" and row["data"].get("order") == name]


def claim(board):
    db, hub, _ = board
    return jobs.claim(db, hub)


def finish(board, job_id, **result):
    db, hub, _ = board
    return jobs.finish(db, hub, job_id=job_id, **result)


def test_an_idle_worker_without_an_order_answers_a_person_in_a_conversation_turn(foundation):
    board = foundation
    seq = send(board, "Question")
    tid = start(board)
    turn = turn_row(board, tid)
    assert (tid, turn["turn_num"], turn["status"], turn["order_name"]) == ("t-1", 1, "starting", None)
    assert (turn["trigger_seq"], turn["trigger_from"], json.loads(turn["reply_to_json"])) == (seq, HUMAN, [HUMAN])
    assert json.loads(turn["drained_json"]) == [seq]
    assert turn["cwd"] == str(board[1].parent / "project")
    assert orders.list_orders(*board) == []
    assert admission.admit(*board) == []
    assert end(board, tid) is None
    assert inbox(board) == admission.admit(*board) == []


def test_dropping_an_order_withdraws_its_undelivered_mail(foundation):
    board = foundation
    dispatch(board)
    seq = inbox(board, order="A")[0]["seq"]
    assert orders.drop(*board, actor="lead", name="A", reason="Cancelled")["state"] == "dropped"
    assert inbox(board, order="A") == admission.admit(*board) == events(board, "A") == []
    assert board[0].execute("SELECT text FROM entries WHERE seq=?", (seq,)).fetchone()[0] == "Body A"
    dispatch(board, "B")
    tid = start(board, "B")
    dispatch(board, "B", body="Late addition")
    dropped = orders.drop(*board, actor=HUMAN, name="B", reason="Cancelled")
    assert turn_row(board, tid)["stop_requested"] == 1
    assert turn_row(board, tid)["status"] == "starting" and admission.admit(*board) == []
    assert end(board, tid, how="died") == dropped
    assert inbox(board, order="B") == admission.admit(*board) == []
    event, = events(board, "B")
    assert event["from_seat"] == mail.BOARD and event["data"]["reason"] == "dropped"
    with pytest.raises(BoardError) as refusal:
        orders.drop(*board, actor="lead", name="B", reason="Again")
    assert refusal.value.extra["state"] == "dropped"


def test_an_older_queued_order_starts_before_a_repeated_addition_to_another(foundation):
    board = foundation
    initial = dispatch(board, fresh=True)
    tid = start(board, "A")
    assert turn_row(board, tid)["fresh"] == 1
    dispatch(board, "B")
    assert end(board, tid, report="done")["state"] == "review"
    added = dispatch(board, body="First addition")
    repeated = dispatch(board, body="Second addition")
    assert (repeated["queued_at"], repeated["returns_left"]) == (added["queued_at"], initial["returns_left"])
    tid = start(board, "B")
    assert orders.view(*board, "A")["cause"] == "seat_busy"
    assert admission.admit(*board) == []
    seqs = [item["seq"] for item in inbox(board, order="A")]
    assert len(seqs) == 2
    end(board, tid)
    next_turn = turn_row(board, start(board, "A"))
    assert next_turn["fresh"] == 0 and json.loads(next_turn["drained_json"]) == seqs


def test_a_stopped_seat_waits_for_the_person_and_its_orders_show_held(foundation):
    board = foundation
    db, _, sid = board
    send(board, "Person's first message")
    tid = start(board)
    peer = send(board, "Peer input", sender="lead")
    dispatch(board)
    assert orders.view(*board, "A")["cause"] == "seat_busy"
    db.execute("UPDATE seats SET running_turn=NULL WHERE session_id=? AND id='worker'", (sid,))
    assert orders.view(*board, "A")["cause"] == "seat_busy" and admission.admit(*board) == []
    mail.hold(db, sid, seat_id="worker")  # what the person's stop does
    end(board, tid, how="stopped")
    assert admission.admit(*board) == []
    assert [row["seq"] for row in inbox(board)] == [peer]
    card = orders.view(*board, "A")
    assert (card["state"], card["cause"], card["turn_id"]) == ("queued", "held", None)
    mail.release(db, sid, seat_id="worker")
    assert orders.view(*board, "A")["cause"] is None
    assert json.loads(turn_row(board, start(board, "A"))["drained_json"])[0] == peer


def test_a_person_message_releases_a_held_seat_and_is_taken_first(foundation):
    board = foundation
    db, _, sid = board
    send(board, "Person's first message")
    tid = start(board)
    peer = send(board, "Peer input", sender="lead")
    buffered = send(board, "Buffered person input")
    mail.hold(db, sid, seat_id="worker")  # what the person's stop does
    end(board, tid, how="stopped")
    assert admission.admit(*board) == []
    release = send(board, "Person's next message")
    assert [row["seq"] for row in inbox(board)] == [buffered, release, peer]
    turn, = admission.admit(*board)
    assert turn["kind"] == "conversation" and turn["seqs"] == [buffered, release, peer]
    assert admission.admit(*board) == inbox(board) == []


def test_a_failed_check_requeues_the_order_while_its_seat_works_on_another(foundation):
    board = foundation
    db, hub, sid = board
    order = dispatch(board, checks=["check A"])
    tid = start(board, "A")
    dispatch(board, "B")
    assert end(board, tid, report="done")["state"] == "checking"
    check = claim(board)
    tid_b = start(board, "B")
    settings = config.dflt("jobs", hub_dir=hub)
    tail = "old" + "x" * settings["tail_chars"]
    assert finish(board, check["id"], exit_code=13, tail=tail)["result"] == "failed"
    card = orders.view(*board, "A")
    assert (card["state"], card["cause"], card["reason"], card["turn_id"]) == ("queued", "seat_busy", "check_failed", tid)
    assert card["returns_left"] == order["returns_left"] - 1
    assert orders.view(*board, "B")["turn_id"] == tid_b
    assert events(board, "A") == admission.admit(*board) == []
    returned, = inbox(board, order="A")
    words = settings["words"]
    failure = words["failed_row"].format(command="check A", exit_code=13, tail=tail[-settings["tail_chars"]:])
    assert returned["from_seat"] == mail.BOARD and returned["text"] == words["returned"].format(failed=failure)
    assert jobs.verdict(db, sid, command="check A", tree="tree")["passed"] == 0
    end(board, tid_b)
    assert json.loads(turn_row(board, start(board, "A"))["drained_json"]) == [returned["seq"]]


def test_an_order_with_no_checks_settles_as_passed_without_a_job(foundation):
    board = foundation
    dispatch(board)
    tid = start(board, "A")
    card = end(board, tid, report="done")
    assert (card["state"], card["reason"]) == ("review", "done")
    assert orders.close(*board, actor="lead", name="A")["state"] == "closing"
    assert jobs.settle(*board, name="A") == "passed"
    assert claim(board) is None and board[0].execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    event, = events(board, "A")
    assert event["data"]["verdicts"] == {} and event["data"]["hand_back"]["status"] == "done"


def test_known_verdicts_settle_without_a_job(foundation):
    board = foundation
    db, _, sid = board
    dispatch(board, "Seed", checks=["check"])
    assert end(board, start(board, "Seed"), report="done")["state"] == "checking"
    check = claim(board)
    finish(board, check["id"], exit_code=0)
    dispatch(board, checks=["check"])
    card = end(board, start(board, "A"), report="done")
    assert (card["state"], card["reason"]) == ("review", "checks_passed")
    assert claim(board) is None and db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert jobs.verdict(db, sid, command="check", tree="tree")["job_id"] == check["id"]
    event, = events(board, "A")
    assert event["data"]["verdicts"] == {"check": "passed"}
    pending = jobs.enqueue_check(db, sid, order="A", command="check", key="other tree")
    # The verdict arrived after the job was queued.
    db.execute("INSERT INTO verdicts (session_id, command, tree, passed, created_at) VALUES (?, ?, ?, 1, ?)",
               (sid, "check", "other tree", card["updated_at"]))
    assert claim(board) is None
    assert db.execute("SELECT status FROM jobs WHERE id=?", (pending,)).fetchone()[0] == "skipped"


def test_a_conflict_with_no_returns_left_goes_to_review_and_tells_the_owner(foundation):
    board = foundation
    initial = dispatch(board)
    card = end(board, start(board, "A"), report="done")
    for remaining in reversed(range(initial["returns_left"])):
        returned = orders.send_back(*board, actor="lead", name="A", text="Return")
        assert (returned["state"], returned["returns_left"]) == ("queued", remaining)
        card = end(board, start(board, "A"), report="done")
    with pytest.raises(BoardError) as refusal:
        orders.send_back(*board, actor="lead", name="A", text="No more returns")
    assert refusal.value.extra == {"state": "review", "reason": "no_returns"}
    assert orders.view(*board, "A") == card
    orders.close(*board, actor="lead", name="A")
    card = orders.close_result(*board, name="A", result="conflict", files=["shared.py"])
    assert (card["state"], card["reason"], card["returns_left"]) == ("review", "no_returns", 0)
    assert len(events(board, "A")) == initial["returns_left"] + 2
    event = events(board, "A")[-1]
    words = config.dflt("orders", "words", hub_dir=board[1])
    assert event["text"] == words["review"].format(name="A", reason=words["reasons"]["no_returns"])
    assert event["data"]["revision"] == card["revision"] and event["data"]["reason"] == "no_returns"
    assert inbox(board, order="A") == admission.admit(*board) == []


@pytest.mark.parametrize("result", ["failed", "missing", "undecided"])
def test_settle_needs_a_pass_for_every_required_command(foundation, result):
    board = foundation
    db, _, sid = board
    dispatch(board, checks=["one", "two"])
    tid = start(board, "A")
    end(board, tid, report=None if result == "missing" else "done")
    if result == "missing":
        assert events(board, "A")[-1]["data"]["verdicts"] == {"one": "missing", "two": "missing"}
        assert claim(board) is None
        orders.close(*board, actor="lead", name="A")
        assert jobs.settle(*board, name="A") == "waiting"
    first = claim(board)
    assert first["command"] == "one"
    finish(board, first["id"], exit_code=0)
    if result == "failed":
        second = claim(board)
        assert second["command"] == "two"
        finish(board, second["id"], exit_code=1)
        end(board, start(board, "A"))
        orders.close(*board, actor="lead", name="A")
        assert jobs.settle(*board, name="A") == "failed"
        assert claim(board) is None
        card = orders.close_result(*board, name="A", result="check_failed")
        assert card["state"] == "queued" and card["reason"] == "check_failed"
    elif result == "missing":
        assert jobs.settle(*board, name="A") == "waiting"
        second = claim(board)
        assert second["command"] == "two"
        assert jobs.verdict(db, sid, command="two", tree="tree") is None
        assert orders.view(*board, "A")["state"] == "closing"
    else:
        second = claim(board)
        assert second["command"] == "two"
        finish(board, second["id"], timed_out=True)
        assert events(board, "A")[-1]["data"]["verdicts"] == {"one": "passed", "two": "undecided"}
        orders.close(*board, actor="lead", name="A")
        assert jobs.settle(*board, name="A") == "waiting"
        retry = claim(board)
        assert retry["command"] == "two" and retry["id"] != second["id"]
        finish(board, retry["id"], timed_out=True)
        assert jobs.verdict(db, sid, command="two", tree="tree") is None
        assert jobs.settle(*board, name="A") == "undecided"
        assert orders.close_result(*board, name="A", result="undecided")["state"] == "review"
        assert jobs.settle(*board, name="A") == "waiting"
        assert claim(board)["command"] == "two"
    assert all(event["data"]["state"] != "merged" for event in events(board, "A"))
    assert orders.view(*board, "A")["publish_commit"] is None


def test_every_lead_call_on_a_closing_order_is_refused_with_its_state(foundation):
    board = foundation
    dispatch(board)
    end(board, start(board, "A"), report="done")
    card = orders.close(*board, actor="lead", name="A")
    for call in (
        lambda: orders.close(*board, actor="lead", name="A"),
        lambda: orders.send_back(*board, actor="lead", name="A", text="Return"),
        lambda: dispatch(board, body="Addition"),
        lambda: orders.drop(*board, actor="lead", name="A", reason="Cancel"),
    ):
        with pytest.raises(BoardError) as refusal:
            call()
        assert refusal.value.status == 409 and refusal.value.extra["state"] == "closing"
        assert orders.view(*board, "A") == card
    assert len(events(board, "A")) == 1
    assert inbox(board, order="A") == admission.admit(*board) == []
    review = orders.close_result(*board, name="A", result="main_dirty", files=["shared.py"])
    assert (review["state"], review["reason"], review["returns_left"]) == ("review", "main_dirty", card["returns_left"])
    assert events(board, "A")[-1]["data"]["reason"] == "main_dirty"
    assert inbox(board, order="A") == admission.admit(*board) == []
    orders.close(*board, actor="lead", name="A")
    board[0].execute("UPDATE sessions SET main_branch='trunk' WHERE id=?", (board[2],))
    returned = orders.close_result(*board, name="A", result="conflict", files=["shared.py", "other.py"])
    assert (returned["state"], returned["reason"], returned["returns_left"]) == (
        "queued", "conflict", card["returns_left"] - 1)
    words = config.dflt("orders", "words", hub_dir=board[1])
    assert [row["text"] for row in inbox(board, order="A")] == [
        words["conflict"].format(main="trunk", files="shared.py\nother.py")]


def test_a_check_result_is_kept_under_the_key_it_was_created_for_even_after_the_candidate_moved(foundation):
    board = foundation
    db, _, sid = board
    dispatch(board, checks=["check"])
    tid = start(board, "A")
    assert end(board, tid, report="done", tree="old")["state"] == "checking"
    check = claim(board)
    assert (check["command"], check["key"]) == ("check", "old")
    orders.set_candidate(db, sid, "A", candidate="new commit", tree="new")
    jobs.requeue(db, job_id=check["id"])
    recovered = claim(board)
    assert (recovered["id"], recovered["key"]) == (check["id"], "old")
    finish(board, recovered["id"], exit_code=0)
    assert jobs.verdict(db, sid, command="check", tree="old")["passed"] == 1
    assert jobs.verdict(db, sid, command="check", tree="new") is None
    assert orders.view(*board, "A")["state"] == "checking" and events(board, "A") == []
    replacement = claim(board)
    assert (replacement["command"], replacement["key"]) == ("check", "new")
    finish(board, replacement["id"], exit_code=0)
    event, = events(board, "A")
    assert event["data"]["candidate"] == "new commit" and event["data"]["verdicts"] == {"check": "passed"}


def test_a_died_turn_is_retried_once_then_goes_to_review_with_the_owner_told(foundation):
    board = foundation
    initial = dispatch(board)
    tid = start(board, "A")
    retry = end(board, tid, how="died")
    assert (retry["state"], retry["reason"], retry["retried"]) == ("queued", "retry", 1)
    assert retry["returns_left"] == initial["returns_left"] and events(board, "A") == []
    second = start(board, "A")
    assert second != tid
    card = end(board, second, how="died")
    assert (card["state"], card["reason"], card["returns_left"]) == ("review", "died_twice", initial["returns_left"])
    event, = events(board, "A")
    assert event["data"]["reason"] == "died_twice" and event["data"]["revision"] == card["revision"]
    assert admission.admit(*board) == [] and orders.list_orders(*board, states=["queued"]) == []
    dispatch(board, body="Try again")
    assert end(board, start(board, "A"), how="timeout")["retried"] == 0


def test_state_and_owner_event_roll_back_together(foundation):
    board = foundation
    db, hub, sid = board
    dispatch(board)
    tid = start(board, "A")
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    card = end(board, tid, report="done")
    event, = events(board, "A")
    assert card["state"] == event["data"]["state"] == "review"
    assert event["data"] == {
        "order": "A", "state": "review", "reason": "done", "revision": card["revision"],
        "hand_back": card["hand_back"], "verdicts": {}, "candidate": "candidate", "checks": [],
    }
    db.rollback()
    with closing(store.connect(hub)) as snapshot:
        assert orders.view(snapshot, hub, sid, "A")["state"] == "working"
        assert events((snapshot, hub, sid), "A") == []
        assert snapshot.execute("SELECT COUNT(*) FROM entries WHERE kind='event'").fetchone()[0] == 0
    db.execute("BEGIN IMMEDIATE")
    assert end(board, tid, report="done")["revision"] == card["revision"]
    db.commit()
    with closing(store.connect(hub)) as snapshot:
        assert orders.view(snapshot, hub, sid, "A")["state"] == "review"
        assert [row["data"] for row in events((snapshot, hub, sid), "A")] == [event["data"]]


def test_live_input_counts_only_when_shown_as_read(foundation):
    board = foundation
    db, _, sid = board
    send(board, "Start")
    tid = start(board)
    read = send(board, "Read")
    unread = send(board, "Unread")
    taken = mail.take_live(db, sid, seat_id="worker", turn_id=tid)
    assert [(row["seq"], row["taken_how"]) for row in taken] == [(read, "live"), (unread, "live")]
    assert inbox(board) == admission.admit(*board) == []
    mail.ack_live(db, sid, turn_id=tid, seq=read)
    end(board, tid)
    assert [row["seq"] for row in inbox(board)] == [unread]
    tid = start(board)
    assert json.loads(turn_row(board, tid)["drained_json"]) == [unread]
    pending = send(board, "Write before death")
    taken, = mail.take_live(db, sid, seat_id="worker", turn_id=tid)
    assert taken["seq"] == pending
    end(board, tid, how="died")
    assert [row["seq"] for row in inbox(board)] == [unread, pending]


def test_a_requeued_job_of_a_checking_order_runs_again_and_settles_it(foundation):
    board = foundation
    db, hub, sid = board
    store.add_seat(hub, sid, "peer", "agy", conn=db)
    dispatch(board, checks=["check"])
    assert end(board, start(board, "A"), report="done")["state"] == "checking"
    first = claim(board)
    jobs.started(db, job_id=first["id"], pid=321, pid_ctime=123.0)
    assert jobs.enqueue_check(db, sid, order="A", command="check", key="tree") is None
    assert claim(board) is None
    dispatch(board, "B", to="peer", checks=["check"])
    assert end(board, start(board, "B", "peer"), report="done")["state"] == "checking"
    jobs.requeue(db, job_id=first["id"])
    assert jobs.settle(*board, name="A") == "waiting"
    assert jobs.verdict(db, sid, command="check", tree="tree") is None and events(board, "A") == []
    second = claim(board)
    assert (second["id"], second["key"], second["pid"], second["pid_ctime"], second["result"]) == (
        first["id"], "tree", None, None, None)
    finish(board, second["id"], exit_code=0)
    assert orders.view(*board, "A")["state"] == "review"
    assert orders.view(*board, "B")["state"] == "review"
    assert events(board, "A")[0]["data"]["verdicts"] == {"check": "passed"}
    assert events(board, "B")[0]["data"]["verdicts"] == {"check": "passed"}
    assert claim(board) is None and db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_the_pool_grows_to_its_limit_and_then_the_order_shows_pool_full(foundation):
    board = foundation
    db, hub, sid = board
    store.add_seat(hub, sid, "advisor", "agy", conn=db, model="default", effort="low", access="write", role="advisor")
    for target in ({"to": "lead"}, {"to": None, "like": "advisor"}):
        with pytest.raises(BoardError) as refusal:
            dispatch(board, "Bad target", **target)
        assert refusal.value.status == 409
    assert orders.list_orders(*board) == []

    limit = config.dflt("pool", "max_seats", hub_dir=hub)
    for idx in range(limit + 1):
        assert dispatch(board, f"Order {idx}", to=None, like="worker")["assignee"] is None
    turns = admission.admit(*board)
    seat_ids = ["worker", *(f"worker-{idx}" for idx in range(2, limit + 1))]
    assert [(row["order"], row["seat_id"]) for row in turns] == [
        (f"Order {idx}", seat) for idx, seat in enumerate(seat_ids)]
    assert all(len(turn["seqs"]) == 1 for turn in turns)
    for turn in turns:
        assert json.loads(db.execute("SELECT to_json FROM entries WHERE seq=?", turn["seqs"]).fetchone()[0]) == [
            turn["seat_id"]]
    template, *copies = [dict(db.execute("SELECT * FROM seats WHERE session_id=? AND id=?", (sid, seat)).fetchone())
                         for seat in seat_ids]
    copy_fields = ("harness", "model", "effort", "access", "preset", "role", "label", "env_json",
                   "extra_args_json", "add_dirs_json", "mounts_json", "scope")
    for seat in copies:
        assert all(seat[field] == template[field] for field in copy_fields)
        assert seat["lease_json"] is seat["worktree_dir"] is seat["handoff_json"] is None
        assert seat["worktree_enabled"] == 0 and seat["running_turn"] != template["running_turn"]
    assert sum(seat["role"] == "worker" for seat in [template, *copies]) == limit
    pending = orders.view(*board, f"Order {limit}")
    assert (pending["state"], pending["assignee"], pending["cause"]) == ("queued", None, "pool_full")
    assert admission.admit(*board) == []
    end(board, turns[0]["turn_id"])
    start(board, f"Order {limit}")
    assert admission.admit(*board) == []


def test_a_plain_folder_runs_one_order_turn_at_a_time_and_no_check_beside_it(foundation):
    board = foundation
    db, hub, sid = board
    db.execute("UPDATE sessions SET workspace_kind='plain' WHERE id=?", (sid,))
    store.add_seat(hub, sid, "other", "codex", conn=db, role="worker")
    dispatch(board, checks=["check"])
    end(board, start(board, "A"), commit=None)
    dispatch(board, "B", to="other")
    tid_b = start(board, "B", "other")
    card = orders.send_back(*board, actor="lead", name="A", text="Returns to the shared folder")
    assert (card["state"], card["cause"]) == ("queued", "folder_busy")
    check_id = jobs.enqueue_check(db, sid, order="A", command="check", key="tree")
    assert claim(board) is None and admission.admit(*board) == []
    job_id = jobs.enqueue_job(db, sid, seat_id="lead", command="survey", cwd=hub.parent / "project", text="Survey")
    assert claim(board)["id"] == job_id and claim(board) is None
    db.execute("UPDATE jobs SET out_dir=? WHERE id=?", ("survey-output", job_id))
    finish(board, job_id, exit_code=0)
    event = inbox(board, "lead")[-1]
    words = config.dflt("jobs", "words", hub_dir=hub)
    assert event["from_seat"] == mail.BOARD and event["kind"] == "event"
    assert event["text"] == words["job_done"].format(text="Survey", result=words["results"]["passed"],
                                                    exit_code=0, out_dir="survey-output")
    assert claim(board) is None
    end(board, tid_b, commit=None)
    assert claim(board)["id"] == check_id
    assert orders.view(*board, "A")["cause"] == "folder_busy" and admission.admit(*board) == []
    seq = send(board, "Question during the check")
    conversation = start(board)
    assert json.loads(turn_row(board, conversation)["drained_json"]) == [seq]
    assert admission.admit(*board) == []
    end(board, conversation)
    finish(board, check_id, exit_code=0)
    start(board, "A")
    assert admission.admit(*board) == [] and claim(board) is None


@pytest.mark.parametrize("state", ["queued", "working", "checking", "review", "closing", "merged", "dropped"])
def test_dispatch_to_a_name_in_use_follows_its_state(foundation, state):
    board = foundation
    db, hub, sid = board
    initial = dispatch(board, checks=["check"] if state == "checking" else ())
    if state == "dropped":
        orders.drop(*board, actor=HUMAN, name="A", reason="Cancelled")
    elif state != "queued":
        tid = start(board, "A")
        if state != "working":
            end(board, tid, report="done")
        if state in ("closing", "merged"):
            orders.close(*board, actor="lead", name="A")
        if state == "merged":
            assert jobs.settle(*board, name="A") == "passed"
            orders.set_publish(db, sid, "A", expected_main="parent", publish_commit="published")
            orders.close_result(*board, name="A", result="merged", commit="published")
            event = events(board, "A")[-1]
            words = config.dflt("orders", "words", hub_dir=hub)
            assert event["text"] == words["merged"].format(name="A", commit="published")
    before = orders.view(*board, "A")
    assert before["state"] == state
    waiting = inbox(board, order="A")
    if state in ("closing", "merged", "dropped"):
        with pytest.raises(BoardError) as refusal:
            dispatch(board, to=None, like="worker", checks=["Different"], body="Add", fresh=True)
        assert refusal.value.status == 409 and refusal.value.extra["state"] == state
        assert orders.view(*board, "A") == before and inbox(board, order="A") == waiting
    else:
        card = dispatch(board, to=None, like="worker", checks=["Different"], body="Add", fresh=True)
        assert card["state"] == ("queued" if state == "review" else state)
        assert card["revision"] == before["revision"] + 1 and card["turn_id"] == before["turn_id"]
        assert all(card[field] == initial[field] for field in ("returns_left", "goal", "checks", "fresh", "assignee"))
        assert [row["text"] for row in inbox(board, order="A")] == [row["text"] for row in waiting] + ["Add"]
        if state == "review":
            assert card["reason"] == "added" and card["queued_at"] > before["queued_at"]
        else:
            assert card["queued_at"] == before["queued_at"]


def test_quota_holds_order_turns_but_not_a_persons_conversation(foundation):
    board = foundation
    db, _, sid = board
    db.execute("UPDATE sessions SET auto_cfg_json=json_set(auto_cfg_json, '$.max_quota_ratio', 0.5) WHERE id=?", (sid,))
    db.execute("INSERT INTO quotas (pool_key, harness, used_ratio, status_state, resets_at) VALUES (?, ?, ?, ?, ?)",
               ("pool", "agy", 0.5, "nonzero", "2099-01-01T00:00:00+00:00"))
    order = dispatch(board)
    assert order["cause"] == "quota" and admission.admit(*board) == []
    seq = send(board, "Please answer")
    tid = start(board)
    assert json.loads(turn_row(board, tid)["drained_json"]) == [seq]
    assert len(inbox(board, order="A")) == 1 and orders.view(*board, "A")["turn_id"] is None
    end(board, tid)
    assert orders.view(*board, "A")["cause"] == "quota" and admission.admit(*board) == []
    db.execute("UPDATE quotas SET used_ratio=0.49 WHERE pool_key='pool'")
    start(board, "A")


def test_a_message_to_a_seat_twice_with_one_delivery_id_is_one_message(foundation):
    board = foundation
    db, _, _ = board
    seq = send(board, "Original", to=["worker", HUMAN], delivery_id="request")
    assert send(board, "Duplicate", delivery_id="request") == seq
    assert [(row["seq"], row["text"]) for row in inbox(board)] == [(seq, "Original")]
    assert inbox(board, HUMAN) == []
    assert db.execute("SELECT COUNT(*) FROM entries WHERE delivery_id='request'").fetchone()[0] == 1
    tid = start(board)
    end(board, tid)
    assert send(board, "After delivery", delivery_id="request") == seq
    assert inbox(board) == admission.admit(*board) == []


def test_a_turn_the_board_started_answers_the_person(foundation):
    # the lab, 2026-12-05: the lead's report after an order merged went to "board", and the person never saw it
    board = foundation
    db, _, sid = board
    send(board, "An order came back", sender=mail.BOARD)
    tid = start(board)
    assert json.loads(turn_row(board, tid)["reply_to_json"]) == [HUMAN]
    end(board, tid)
    send(board, "A peer's question", sender="lead")
    tid = start(board)
    assert json.loads(turn_row(board, tid)["reply_to_json"]) == ["lead"]


def test_a_failing_check_takes_the_orders_waiting_checks_out_of_the_queue(foundation):
    board = foundation
    db, _, sid = board
    dispatch(board, checks=["slow one", "slow two", "slow three"])
    assert end(board, start(board, "A"), report="done")["state"] == "checking"
    first = claim(board)
    assert first["command"] == "slow one"
    finish(board, first["id"], exit_code=1)
    card = orders.view(*board, "A")
    assert (card["state"], card["reason"]) == ("queued", "check_failed")
    assert claim(board) is None
    statuses = dict(db.execute("SELECT command, status FROM jobs WHERE session_id=?", (sid,)).fetchall())
    assert statuses == {"slow one": "done", "slow two": "skipped", "slow three": "skipped"}


def test_a_turn_stopped_because_its_order_was_dropped_leaves_its_seat_free(foundation):
    board = foundation
    dispatch(board)
    tid = start(board, "A")
    orders.drop(*board, actor="lead", name="A", reason="Not needed")
    end(board, tid, how="stopped")
    dispatch(board, "B")
    assert orders.view(*board, "B")["cause"] is None
    start(board, "B")


def test_a_merged_orders_leftover_mail_is_withdrawn(foundation):
    board = foundation
    db, _, sid = board
    dispatch(board)
    end(board, start(board, "A"), report="done")
    send(board, "A note that arrives after the hand-back", sender="lead", order="A")
    assert len(inbox(board, order="A")) == 1
    orders.close(*board, actor="lead", name="A")
    assert jobs.settle(*board, name="A") == "passed"
    orders.set_publish(db, sid, "A", expected_main="parent", publish_commit="published")
    assert orders.close_result(*board, name="A", result="merged", commit="published")["state"] == "merged"
    assert inbox(board, order="A") == admission.admit(*board) == []


def test_a_git_failure_at_close_returns_the_order_to_review_and_tells_the_owner(foundation):
    board = foundation
    initial = dispatch(board)
    end(board, start(board, "A"), report="done")
    orders.close(*board, actor="lead", name="A")
    card = orders.close_result(*board, name="A", result="failed")
    assert (card["state"], card["reason"], card["returns_left"]) == ("review", "close_failed", initial["returns_left"])
    event = events(board, "A")[-1]
    words = config.dflt("orders", "words", hub_dir=board[1])
    assert event["text"] == words["review"].format(name="A", reason=words["reasons"]["close_failed"])
    assert inbox(board, order="A") == admission.admit(*board) == []


def test_a_died_turns_messages_come_back_once_then_the_sender_is_told(foundation):
    board = foundation
    db, hub, sid = board
    prompt = config.dflt("prompt", hub_dir=hub)
    limit = prompt["excerpt_chars"]
    text = "x" * (limit + 4)
    seq = send(board, text)
    tid = start(board)
    assert mail.finish(db, hub, sid, turn_id=tid, died=True) == [seq]
    end(board, tid, how="died")
    returned, = inbox(board)
    assert (returned["seq"], returned["put_back"], returned["taken_by"]) == (seq, 1, None)
    tid = start(board)
    assert mail.finish(db, hub, sid, turn_id=tid, died=True) == []
    end(board, tid, how="died")
    assert inbox(board) == inbox(board, HUMAN) == admission.admit(*board) == []
    words = config.dflt("orders", "words", hub_dir=hub)
    excerpt = prompt["formats"]["clipped"].format(text=text[:limit - 1])
    notification, = db.execute("SELECT to_json, text FROM entries WHERE from_seat=?", (mail.BOARD,)).fetchall()
    assert json.loads(notification[0]) == [HUMAN]
    assert notification[1] == words["failed_twice"].format(seat="worker", excerpt=excerpt)

    dispatch(board)
    send(board, "Order note", sender="peer", order="A")
    end(board, start(board, "A"), how="died")
    end(board, start(board, "A"), how="died")
    assert inbox(board, "peer") == inbox(board, order="A") == admission.admit(*board) == []
    assert {row["text"] for row in inbox(board, "lead") if row["kind"] == "msg"} == {
        words["failed_twice"].format(seat="worker", excerpt=message) for message in ("Body A", "Order note")}
