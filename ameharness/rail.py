"""What belongs on the file rail: one rule for every view that lists a session's files.

The settings are the kit's `rail` section. `ignore` names scratch that is never a deliverable (matched on every
folder and file name inside a watched folder, so a project that itself lives under a scratch-looking path is not
hidden). `out_depth` keeps only the top levels of a turn's own out/ folder: what the turn put there on purpose, not
the caches and working copies below."""

import fnmatch
from pathlib import Path

from . import config


def rail_filter(hub_dir, session_id, roots=()):
    """Return shown(path) for this session."""
    settings = config.dflt("rail", fallback={}, hub_dir=hub_dir) or {}
    rules = [rule.rstrip("/") for rule in settings.get("ignore") or []]
    depth = settings.get("out_depth")
    directory = config.session_dir(hub_dir, session_id)
    turns = directory / "turns"
    bases = [Path(root) for root in [*roots, directory] if root]

    def inside(path, base):
        try:
            return path.relative_to(base).parts
        except ValueError:
            return None

    def shown(path):
        path = Path(path)
        parts = next((rel for rel in (inside(path, base) for base in bases) if rel is not None), path.parts)
        if any(fnmatch.fnmatchcase(part, rule) for part in parts for rule in rules):
            return False
        produced = inside(path, turns)  # (<turn>, "out", ...) for a turn's own output
        if depth is None or produced is None or len(produced) < 3 or produced[1] != "out":
            return True
        return len(produced) - 2 <= int(depth)

    return shown
