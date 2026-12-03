"""What belongs on the file rail: one rule for every view that lists a session's files.

A turn's deliverables are what its reply points the reader at: the files and folders it names on `[show]` lines
and the artifacts its receipt reports (`declared_by_turn`). Those are always listed.

Everything else follows the kit's `rail` section. `ignore` names scratch that is never a deliverable (matched on
every folder and file name inside a watched folder, so a project that itself lives under a scratch-looking path is
not hidden). `out_depth` keeps only the top levels of a turn's own out/ folder for what the turn did not point at:
the caches and working copies below stay off the rail."""

import fnmatch
import json
from pathlib import Path

from . import config, workspace


def declared_by_turn(db, session_id):
    """{turn id: [path, ...]} in the order each reply gave them."""
    rows = db.execute(
        "SELECT t.id, e.refs_json, json_extract(e.data_json, '$.receipt.artifact_paths') FROM turns t "
        "JOIN entries e ON e.session_id=t.session_id AND e.seq=t.reply_seq WHERE t.session_id=?", (session_id,))
    declared = {}
    for turn_id, refs, reported in rows:
        paths = [ref.get("path") for ref in json.loads(refs or "[]") or [] if isinstance(ref, dict)]
        paths += json.loads(reported or "[]") or []
        paths = list(dict.fromkeys(Path(path).as_posix() for path in paths if path))
        if paths:
            declared[turn_id] = paths
    return declared


def covers(declared, path):
    """Whether path is one of the declared paths or lies inside a declared folder."""
    key = workspace._lexical_key(str(path))
    return any(workspace._under_key(key, base) for base in declared)


def declared_keys(paths):
    return [workspace._lexical_key(str(path)) for path in paths]


def rail_filter(hub_dir, session_id, roots=(), declared=()):
    """Return shown(path) for this session. declared: paths (files or folders) some turn pointed its reader at."""
    settings = config.dflt("rail", fallback={}, hub_dir=hub_dir) or {}
    rules = [rule.rstrip("/") for rule in settings.get("ignore") or []]
    depth = settings.get("out_depth")
    directory = config.session_dir(hub_dir, session_id)
    turns = directory / "turns"
    bases = [Path(root) for root in [*roots, directory] if root]
    pointed = declared_keys(declared)

    def inside(path, base):
        try:
            return path.relative_to(base).parts
        except ValueError:
            return None

    def shown(path):
        path = Path(path)
        produced = inside(path, turns)  # (<turn>, "out", ...) for a turn's own output
        working = depth is not None and produced is not None and len(produced) >= 3 and produced[1] == "out"
        parts = next((rel for rel in (inside(path, base) for base in bases) if rel is not None), path.parts)
        if not any(fnmatch.fnmatchcase(part, rule) for part in parts for rule in rules):
            if not working or len(produced) - 2 <= int(depth):
                return True
        return bool(pointed) and covers(pointed, path)

    return shown
