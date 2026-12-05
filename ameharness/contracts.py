"""Shared identities, errors."""

from datetime import datetime, timezone

HUMAN = "you"
INFLIGHT = ("queued", "starting", "running", "settling", "waiting_workspace")
INFLIGHT_SQL = ", ".join("?" for _ in INFLIGHT)
# Why a workspace step exists. Whoever writes a step and whoever reads one use these names, so "is this a change"
# and "did a seat do this" are each answered in one place instead of being guessed from labels.
STEP_INVENTORY = "inventory"  # a folder listed for the first time: what was already there, not a change
STEP_OUTSIDE = "baseline"     # changes found between turns that no turn made (someone edited by hand, a merge)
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
