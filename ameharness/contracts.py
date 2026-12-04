"""Shared identities, errors and admission rules."""

from datetime import datetime, timezone

HUMAN = "you"
INFLIGHT = ("queued", "starting", "running", "settling", "waiting_workspace")
INFLIGHT_SQL = ", ".join("?" for _ in INFLIGHT)
# Why a workspace step exists. Whoever writes a step and whoever reads one use these names, so "is this a change"
# and "did a seat do this" are each answered in one place instead of being guessed from labels.
STEP_INVENTORY = "inventory"  # a folder listed for the first time: what was already there, not a change
STEP_OUTSIDE = "baseline"     # changes found between turns that no turn made (someone edited by hand, a merge)
STEP_TURN = "turn"            # changes a seat's turn made
STEPS_NO_SEAT_WORK = (STEP_INVENTORY, STEP_OUTSIDE)


class BoardError(Exception):
    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


# The signal of a turn that failed because the hub itself could not be reached in time: not the seat's doing and
# not its model's. The turn is given once more, and no rule counts it against a vendor.
HUB_RETRY = "hub_retry"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def entry_seq(text) -> int:
    """A board entry's number the way it is shown and so the way seats write it back: `12` or `#12`."""
    return int(str(text).strip().removeprefix("#"))


def can_coalesce(first, second) -> bool:
    """Check two adjacent queue items before draining them into one turn."""
    a, b = dict(first), dict(second)
    if any(item.get("separate") or item.get("timeout_sec") is not None
           or item.get("allow_prose") or item.get("fresh")
           or item.get("retry_of") for item in (a, b)):
        return False
    return all(a.get(key) == b.get(key)
               for key in ("session_id", "seat_id", "project_id", "attempt_id", "model", "effort"))


def coalescible_prefix(items):
    """Return the first FIFO group. Leave each later delivery for a separate claim."""
    group = []
    for item in items:
        if group and not can_coalesce(group[-1], item):
            break
        group.append(item)
    return group


TRANSITIONS = {
    "pin": {"accept": (("proposed",), "active"), "unpin": (("active", "proposed"), "removed"),
            "dismiss": (("active", "proposed"), "removed"), "veto": (("proposed",), "removed")},
    "ask": {"resolve": (("open",), "resolved"), "done": (("open",), "resolved"),
            "dismiss": (("open",), "resolved")},
    "worklog": {"pin": (("open", "vetoed", "acked"), "pinned"),
                "veto": (("open", "pinned", "acked"), "vetoed"), "ack": (("open",), "acked")},
    "note": {"resolve": (("open",), "resolved"), "done": (("open",), "resolved"),
             "dismiss": (("open",), "dismissed")},
}
PROPOSE_OPS = {"done": "done", "dismiss": "dismissed", "veto": "dismissed"}


def admit_turn(hub_dir, session_id, seat_id, **kwargs):
    """Use the store's shared admission transaction from a contract-level caller."""
    from .store import admit_turn as admit
    return admit(hub_dir, session_id, seat_id, **kwargs)
