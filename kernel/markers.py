# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
_FENCE_RX = re.compile(r'^\s{0,3}(`{3,}|~{3,})')
_PROPOSE_RX = re.compile(r'^(.*?)\s*=>\s*@([A-Za-z0-9_-]+)\s*[:：]?\s*(.*)$', re.S)


def board_words(sess=None) -> dict:
    """How the workbench names entry states and which marks it offers as buttons, per entry kind: data (defaults
    `words`; a session may replace a kind's entry). What may happen to an entry is TRANSITIONS, not this."""
    words = dict(dflt('words', fallback={}) or {})
    own = (sess or {}).get('words')
    if isinstance(own, dict):
        words.update({k: v for k, v in own.items() if isinstance(v, dict)})
    return {k: v for k, v in words.items() if isinstance(v, dict) and not str(k).startswith('_')}


def marker_specs(sess=None, *, include_acts=False) -> dict:
    m = (sess or {}).get('markers')
    if not isinstance(m, dict):
        m = dflt('markers', fallback={}) or {}
    specs = {str(k).lower(): (v if isinstance(v, dict) else {}) for k, v in m.items() if v is not None
             and not str(k).startswith('_')}
    return specs if include_acts else {n: spec for n, spec in specs.items() if spec.get('act') is not True}


class MarkerScanner:
    """block(): one complete text block (fence state is local to the block).  stream(): successive pieces of one
    continuous text (deltas or lines) — fence state and the unfinished last line carry over; flush() at the end."""

    def __init__(self, names):
        self.acts = {n for n, spec in names.items() if spec.get('act') is True} if isinstance(names, dict) else set()
        names = sorted({str(n).lower() for n in names}, key=len, reverse=True)
        self.rx = re.compile(r'^\s{0,3}(?:[-*+>]\s+)?\[(' + '|'.join(re.escape(n) for n in names) + r')\]\s*(.*)$',
                             re.I) if names else None
        self.fence, self.buf = None, ''

    def _lines(self, lines, fence, collect_acts=False):
        out = []
        act, source = None, []
        for line in lines:
            m = _FENCE_RX.match(line)
            if m:
                tok = m.group(1)
                info = line[m.end():].strip()
                if fence is None:
                    fence = tok
                    if collect_acts and info in self.acts:
                        act, source = info, [line]
                    continue
                if tok[0] == fence[0] and len(tok) >= len(fence) and not info:
                    fence = None
                    if act is not None:
                        rows = iter(source[1:])
                        command = next((row for row in rows if row.strip()), '')
                        text = textwrap.dedent('\n'.join(rows)).strip('\n')
                        out.append((act, ('\n'.join([*source, line]), command, text)))
                        act = None
                    continue
            if act is not None:
                source.append(line)
            if fence is not None or line.startswith(('    ', '\t')) or self.rx is None:
                continue
            m = self.rx.match(line)
            if m:
                name, body = m.group(1).lower(), m.group(2).strip()
                if name in self.acts:
                    if collect_acts and body and f'[{name}]' not in body.lower():
                        out.append((name, (line, body, '')))
                elif body:
                    out.append((name, body))
        return out, fence

    def block(self, text, collect_acts=False):
        return self._lines((text or '').splitlines(), None, collect_acts)[0]

    def problems(self, text, commands):
        issues = []
        fence, info, lines = None, '', []
        for line in (text or '').splitlines():
            match = _FENCE_RX.match(line)
            if match:
                token = match.group(1)
                label = line[match.end():].strip()
                if fence is None:
                    fence, info, lines = token, label, [line]
                    continue
                if not label and token[0] == fence[0] and len(token) >= len(fence):
                    first = next((s.strip() for s in lines[1:] if s.strip()), '')
                    if not info and first and first.split()[0] in commands and ' --' in first:
                        issues.append(('unlabeled', first))
                    fence = None
                    continue
            if fence:
                lines.append(line)
                continue
            m = self.rx.match(line) if self.rx and not line.startswith(('    ', '\t')) else None
            if m and m[1].lower() in self.acts:
                if not m[2].strip():
                    issues.append(('empty', line))
                elif f'[{m[1].lower()}]' in m[2].lower():
                    issues.append(('double', line))
        if fence and info in self.acts:
            issues.append(('unclosed', '\n'.join(lines[:4])))
        return issues

    def stream(self, text):
        self.buf += text or ''
        if '\n' not in self.buf:
            return []
        done, self.buf = self.buf.rsplit('\n', 1)
        out, self.fence = self._lines(done.split('\n'), self.fence)
        return out

    def flush(self):
        rest, self.buf = self.buf, ''
        out, self.fence = self._lines(rest.split('\n'), self.fence) if rest else ([], self.fence)
        return out


def extract_markers(text: str, specs=None) -> list:
    specs = marker_specs() if specs is None else specs
    return MarkerScanner(specs).block(text)


def marker_entry(name, body, seat, to, reply_seq, specs=None) -> dict:
    specs = marker_specs() if specs is None else specs
    spec = specs.get(str(name).lower()) or {}
    e = {'kind': spec.get('kind') or 'msg', 'from': seat, 'to': list(spec['to']) if spec.get('to') else list(to),
         're': reply_seq, 'text': body}
    if spec.get('propose'):
        m = _PROPOSE_RX.match(body)
        if m:
            prop = {'label': m.group(1).strip() or body, 'action': {'method': 'POST', 'path': f'/seats/{m.group(2)}/run',
                                                                   'body': {'text': m.group(3).strip()}}}
        else:
            prop = {'label': body, 'action': None}
        e['data'] = {'propose': prop}
    return e


# ----------------------------------------------------------------------------------------------------------------------
# tool receipts (ARCHITECTURE 8.20): an executing seat (the harnesses the data lists, never the lead) reports with a JSON receipt
# only. Its own words, thinking and logs stay in the turn folder; the board gets the receipt, checked against the
# schema, with the file list taken from the kernel's own snapshots and claimed artefacts checked on disk. Other seats
# read it inside an untrusted wrapper. Which seats, the schema, the limits, the wording: data (defaults `receipt`).

