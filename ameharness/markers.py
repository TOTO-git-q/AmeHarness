"""Scan board markers without interpreting examples inside Markdown fences."""

import re
import textwrap

from .config import dflt, merge_defaults

_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})([^\r\n]*)$")
_QUOTE = re.compile(r"^ {0,3}>[ \t]?")
_LIST = re.compile(r"^ {0,3}(?:[-+*]|\d{1,9}[.)])(?: {1,4}(?! )| (?= )|\t)")
_PROPOSE = re.compile(r"^(.*?)\s*=>\s*@([A-Za-z0-9_-]+)\s*[:：]?\s*(.*)$", re.S)
_NEWLINE = re.compile(r"\r\n?|\n")


def session_markers(session=None, hub_dir=None):
    """The kit's markers with the session's own on top. A session names only what it changes (a null removes one),
    so a marker the kit gains later is known to every session, the ones created before it included."""
    kit = dflt("markers", fallback={}, hub_dir=hub_dir) or {}
    own = (session or {}).get("markers")
    return merge_defaults(kit, own) if isinstance(own, dict) else kit


def marker_specs(session=None, *, include_acts=False, hub_dir=None):
    specs = session_markers(session, hub_dir)
    return {name.lower(): spec for name, spec in specs.items()
            if not name.startswith("_") and isinstance(spec, dict)
            and (include_acts or spec.get("act") is not True)}


def act_policy(session, hub_dir=None):
    return session.get("act") or dflt("act", fallback={}, hub_dir=hub_dir)


def acting_seats(session, policy):
    lead = session.get("lead_seat") or session.get("lead")
    return {lead if name == "$lead" else name for name in policy.get("seats") or []}


def _fence(line):
    match = _FENCE.fullmatch(line)
    if match:
        return match[1], match[2].strip(" \t")
    return None, ""


class MarkerScanner:
    """Recognize complete lines in a block or in incremental text deltas."""

    def __init__(self, names):
        self.acts = {name.lower() for name, spec in names.items() if spec.get("act") is True
                     } if isinstance(names, dict) else set()
        choices = "|".join(re.escape(name) for name in sorted({str(n).lower() for n in names}))
        self.marker = re.compile(r"^ {0,3}\[(" + choices + r")\][ \t]*(.*)$", re.I) if choices else None
        self.reset()

    def reset(self):
        self.buf = ""
        self.token = self.info = None
        self.source = []
        self.fence_context = (0, 0)
        self.list_context = (0, 0)

    @staticmethod
    def _unquote(line):
        depth = 0
        stripped = line.lstrip(" \t")
        indent = line[:len(line) - len(stripped)]
        line = indent.expandtabs(4) + stripped
        while prefix := _QUOTE.match(line):
            depth += 1
            line = line[prefix.end():]
        return depth, line

    def _content(self, line):
        depth, content = self._unquote(line)
        last_depth, indent = self.list_context
        if last_depth != depth or (content.strip() and not content.startswith(" " * indent)):
            indent = 0
        if indent:
            content = content[indent:]
        while prefix := _LIST.match(content):
            indent += len(prefix[0].expandtabs(4))
            content = content[prefix.end():]
        if content.strip():
            self.list_context = (depth, indent)
        return depth, indent, content

    def _line(self, line, commands):
        content = line
        if self.token and self.fence_context != (0, 0):
            depth, content = self._unquote(line)
            fence_depth, indent = self.fence_context
            if depth != fence_depth or (content.strip() and not content.startswith(" " * indent)):
                self.token = self.info = None
                self.source = []
            else:
                content = content[indent:]
        if self.token:
            token, info = _fence(content)
            if token and token[0] == self.token[0] and len(token) >= len(self.token) and not info:
                act, source = self.info, self.source
                self.token = self.info = None
                self.source = []
                command = next((row.strip() for row in source[1:] if row.strip()), "")
                if act in self.acts:
                    if not command:
                        return None, ("empty", source[0])
                    start = next(i for i, row in enumerate(source[1:], 1) if row.strip())
                    body = textwrap.dedent("\n".join(source[start + 1:])).strip("\n")
                    return (act, ("\n".join([*source, line]), command, body)), None
                if act == "" and command and command.split()[0] in commands and " --" in command:
                    return None, ("unlabeled", command)
            elif self.info in self.acts or self.info in ("", "hb"):
                self.source.append(line)
            return None, None

        depth, indent, content = self._content(line)
        nested = bool(depth or indent)
        token, info = _fence(content)
        if token and (token[0] == "~" or "\x60" not in info):
            info = info.lower()
            self.token, self.info = token, info if not nested else None
            self.fence_context = (depth, indent)
            self.source = [line] if self.info in self.acts or self.info in ("", "hb") else []
            if not nested and info.split() and info.split()[0] in self.acts and info not in self.acts:
                return None, ("malformed", line)
            return None, None

        leading = line[:len(line) - len(line.lstrip(" \t"))]
        match = self.marker.fullmatch(content) if self.marker and len(leading.expandtabs(4)) <= 3 else None
        if match:
            name, body = match[1].lower(), match[2].strip()
            # An adjacent destination or reference label is Markdown link syntax.
            if content[match.end(1) + 1:].startswith(("(", "[", ":")):
                return None, None
            if name in self.acts:
                if nested:
                    return None, None
                if not body:
                    return None, ("empty", line)
                if f"[{name}]" in body.lower():
                    return None, ("double", line)
                return (name, (line, body, "")), None
            if body:
                return (name, body), None
        bare = line.lstrip(" ")
        if len(line) - len(bare) <= 3 and any(
            re.match(r"\[" + re.escape(name) + r"(?:[ \t]|$)", bare, re.I) for name in self.acts
        ):
            return None, ("malformed", line)
        return None, None

    def block(self, text, collect_acts=False):
        scanner = MarkerScanner({name: {"act": True} for name in self.acts})
        scanner.marker = self.marker
        found, _ = scanner._scan(_NEWLINE.split(text or ""), collect_acts)
        if problem := scanner._unclosed():
            found.append(("protocol_error", problem))
        return found

    def _unclosed(self):
        if self.token and (self.info in self.acts or self.info == "hb"):
            return {"reason": "unclosed", "source": "\n".join(self.source[:4])}
        return None

    def problems(self, text, commands):
        scanner = MarkerScanner({name: {"act": True} for name in self.acts})
        scanner.marker = self.marker
        _, issues = scanner._scan(_NEWLINE.split(text or ""), False, commands)
        if problem := scanner._unclosed():
            issues.append((problem["reason"], problem["source"]))
        return issues

    def _scan(self, lines, collect_acts, commands=()):
        found, issues = [], []
        for line in lines:
            marker, issue = self._line(line, commands)
            if marker and (collect_acts or marker[0] not in self.acts):
                found.append(marker)
            if issue:
                issues.append(issue)
        return found, issues

    def stream(self, text):
        self.buf += text or ""
        # A trailing CR can be the start of CRLF split across two deltas.
        pending_cr = self.buf.endswith("\r")
        parts = _NEWLINE.split(self.buf[:-1] if pending_cr else self.buf)
        self.buf = parts.pop() + ("\r" if pending_cr else "")
        return self._scan(parts, False)[0]

    def flush(self):
        parts = _NEWLINE.split(self.buf)
        self.buf = ""
        found, _ = self._scan(parts, False)
        if problem := self._unclosed():
            found.append(("protocol_error", problem))
        self.reset()
        return found


def extract_markers(text, specs=None):
    return MarkerScanner(marker_specs() if specs is None else specs).block(text)


def marker_entry(name, body, seat, to, reply_seq, specs=None):
    spec = (marker_specs() if specs is None else specs).get(name.lower()) or {}
    entry = {"kind": spec.get("kind") or "msg", "from": seat, "to": list(spec.get("to") or to),
             "re": reply_seq, "text": body}
    if spec.get("propose"):
        match = _PROPOSE.fullmatch(body)
        proposal = {"label": body, "action": None}
        if match:
            proposal = {"label": match[1].strip() or body, "action": {
                "method": "POST", "path": f"/seats/{match[2]}/run", "body": {"text": match[3].strip()}}}
        entry["data"] = {"propose": proposal}
    return entry
