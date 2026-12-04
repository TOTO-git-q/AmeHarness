"""Claims a machine can check.

A seat that states a fact about a file cites it as  `path:line`「text found on that line」  (a range `12-15` means the
text is on one of those lines; a path is relative to the seat's folder, or absolute). `check` reads every such
citation in a reply and in the text files the reply shows, opens the cited file and says how many hold. The kernel
runs it when a turn is settled and keeps the answer on the reply, so whoever reads the reply sees what was checked
without checking it again. It proves that the quoted text is where the seat says it is, not that the seat read it
right."""

import os
from pathlib import Path
import re

from . import config

_CITE = re.compile(r"`([^`\n]+?):(\d+)(?:-(\d+))?`\s*「([^」\n]+)」")


def _lines(path, bases, cache):
    """The lines of a cited file, looked for as written and then under each base folder; None when it is not there."""
    if path not in cache:
        cache[path] = None
        for candidate in ([Path(path)] if os.path.isabs(path) else [Path(base) / path for base in bases if base]):
            try:
                cache[path] = config.native_path(candidate).read_text(encoding="utf-8", errors="replace").splitlines()
                break
            except OSError:
                continue
    return cache[path]


def check(text, shown=(), bases=(), policy=None):
    """{"cited": n, "held": n, "missing": [...]} over the reply text and the text files it shows; {} when nothing is
    cited. policy (kit `evidence`): which file endings count as text to read, how large such a file may be, how many
    failures are listed."""
    policy = policy or {}
    endings = tuple(policy.get("read") or ())
    limit, listed = int(policy.get("max_file_bytes") or 0), int(policy.get("list") or 0)
    sources = [("", text or "")]
    for path in shown:
        try:
            native = config.native_path(Path(path))
            if str(path).lower().endswith(endings) and native.stat().st_size <= limit:
                sources.append((Path(path).name, native.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    cited = held = 0
    missing, cache = [], {}
    for origin, body in sources:
        for path, first, last, quote in _CITE.findall(body):
            cited += 1
            first, last = int(first), int(last or first)
            lines = _lines(path, bases, cache)
            why = ("no such file" if lines is None else "no such line" if first < 1 or last > len(lines)
                   else None if any(quote in line for line in lines[first - 1:last]) else "text not on that line")
            if why is None:
                held += 1
            elif len(missing) < listed:
                missing.append({"in": origin, "at": f"{path}:{first}", "why": why})
    return {"cited": cited, "held": held, "missing": missing} if cited else {}
