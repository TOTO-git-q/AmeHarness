# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def receipt_policy() -> dict:
    p = dflt('receipt', fallback={})
    return p if isinstance(p, dict) else {}


def receipt_mode(sess, seat, allow_prose=False):
    """Resolve the explicit mode, the boolean alias, then the legacy harness policy."""
    seat = seat or {}
    want, alias = seat.get('receipt'), seat.get('tool_json_only')
    # Legacy seats used null to inherit the harness policy. Presets can explicitly opt out.
    explicit = 'receipt' in seat and (want is not None or 'preset' in seat or isinstance(alias, bool))
    if not explicit:
        if isinstance(alias, bool):
            want = 'json' if alias else None
        else:
            listed = seat.get('harness') in (receipt_policy().get('harnesses') or [])
            want = 'json' if listed and seat.get('id') != (sess or {}).get('lead') else None
    if want in ('prose', 'advisory') or (want == 'json' and allow_prose):
        return 'prose'
    return 'json' if want == 'json' else None


def _load_receipt_schema(pol):
    """Return the path, object and whether an unreadable hub override was skipped."""
    name = pol.get('schema') or 'receipt.schema.json'
    fallback = False
    for path in (hub() / name, ROOT / 'kit' / 'receipt.schema.json'):
        try:
            schema = json.loads(path.read_text(encoding='utf-8-sig'))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            schema = None
        if isinstance(schema, dict):
            return path, schema, fallback
        fallback = True
    return None, None, fallback


def receipt_schema_file():
    return _load_receipt_schema(receipt_policy())[0]


def _schema_error(v, s, where='$'):
    """The first way `v` breaks the JSON Schema subset receipts use (type, enum, required, properties,
    additionalProperties false, items), or None."""
    kinds = s.get('type')
    if kinds is not None:
        kinds = kinds if isinstance(kinds, list) else [kinds]
        ok = {'string': lambda x: isinstance(x, str), 'boolean': lambda x: isinstance(x, bool),
              'integer': lambda x: isinstance(x, int) and not isinstance(x, bool),
              'number': lambda x: (isinstance(x, int) and not isinstance(x, bool))
              or (isinstance(x, float) and math.isfinite(x)),
              'object': lambda x: isinstance(x, dict), 'array': lambda x: isinstance(x, list),
              'null': lambda x: x is None}
        if not any(ok.get(k, lambda x: False)(v) for k in kinds):
            return f'{where}: not {"/".join(kinds)}'
    if 'enum' in s and v not in s['enum']:
        return f'{where}: not one of {s["enum"]}'
    if isinstance(v, dict):
        props = s.get('properties') or {}
        for k in s.get('required') or []:
            if k not in v:
                return f'{where}.{k}: missing'
        if s.get('additionalProperties') is False:
            extra = sorted(set(v) - set(props))
            if extra:
                return f'{where}: fields not allowed: {", ".join(extra)}'
        for k, sub in props.items():
            if k in v:
                err = _schema_error(v[k], sub, f'{where}.{k}')
                if err:
                    return err
    if isinstance(v, list) and isinstance(s.get('items'), dict):
        for i, x in enumerate(v):
            err = _schema_error(x, s['items'], f'{where}[{i}]')
            if err:
                return err
    return None


def parse_receipt(text, schema):
    """(receipt dict, None) or (None, why). The reply may be bare JSON or one fenced block; nothing else is read."""
    s = str(text or '').strip()
    if not s:
        return None, 'empty'
    m = re.fullmatch(r'```(?:json)?\s*\n(.*)\n```', s, re.S)
    if m:
        s = m.group(1).strip()
    try:
        obj = json.loads(s)
    except ValueError:
        return None, 'not_json'
    if not isinstance(obj, dict):
        return None, 'not_an_object'
    err = _schema_error(obj, schema or {})
    return (None, f'schema: {err}') if err else (obj, None)


def _receipt_files(d: Path, tid, cwd):
    confirmed, unknown = {}, {}
    if tid is None:
        return [], []
    for s in load_steps(d):
        if s.get('turn') == tid:
            seen = confirmed
        elif s.get('observed_turn') == tid and s.get('provenance') == 'unknown':
            seen = unknown
        else:
            continue
        for f in s.get('files') or []:
            p = norm_path(f.get('path') or '')
            rel = os.path.relpath(p, cwd).replace(os.sep, '/') if cwd and under(p, cwd) else p
            seen[rel] = f.get('change') or '?'
    return tuple([{'path': p, 'change': c} for p, c in sorted(seen.items())] for seen in (confirmed, unknown))


def turn_files(d: Path, tid, cwd) -> list:
    """Read the confirmed changes in a turn, including historical records."""
    return _receipt_files(d, tid, cwd)[0]


def reconcile_receipt(rec, changed, cwd, limits, *, unattributed=()) -> dict:
    """Limit model-supplied text and verify reported artifacts against the disk and change evidence."""
    lim = {'items': 20, 'item_chars': 160, 'blocker_chars': 200, 'cmd_chars': 200, 'metric_chars': 40, **(limits or {})}
    cut = []

    def short(x, n, field):
        x = str(x)
        if len(x) > n:
            cut.append(field)
            return x[: max(0, n - 1)] + '…'
        return x

    def few(xs, field):
        xs = list(xs or [])
        if len(xs) > lim['items']:
            cut.append(field)
        return xs[: lim['items']]
    status = rec.get('status')
    out = {'status': status,
           'completed': [short(x, lim['item_chars'], 'completed') for x in few(rec.get('completed'), 'completed')],
           'artifacts': [], 'files_changed': changed,
           'metrics': [{'name': short(m.get('name', ''), lim['metric_chars'], 'metrics'),
                        'value': short(m.get('value'), lim['metric_chars'], 'metrics') if isinstance(m.get('value'), str)
                        else m.get('value')} for m in few(rec.get('metrics'), 'metrics')],
           'commands': [{'cmd': short(c.get('cmd', ''), lim['cmd_chars'], 'commands'), 'exit_code': c.get('exit_code')}
                        for c in few(rec.get('commands'), 'commands')],
           'blocker': short(rec.get('blocker') or '', lim['blocker_chars'], 'blocker') if status != 'done' else ''}
    missing, unverified = [], []
    unknown = {ws_key(os.path.join(cwd or '', f['path'])) for f in unattributed}
    for a in few(rec.get('artifacts'), 'artifacts'):
        a = str(a)
        p = os.path.join(cwd or '', a)
        if not os.path.exists(p):
            missing.append(a)
        elif ws_key(p) in unknown:
            unverified.append(a)
        else:
            out['artifacts'].append(a)
    if missing:
        out['missing'] = missing
    if unverified:
        out['artifacts_unverified'] = unverified
    if cut:
        out['truncated'] = sorted(set(cut))
    return out


def fact_lines(text, pol=None) -> list:
    """The filter for raw output that has to reach the board after all (a turn without a valid receipt): only lines
    that carry a path, a line number, an exit code or a measured number, each cut short; patterns are data."""
    fl = (pol or receipt_policy()).get('fact_lines') or {}
    pats = [re.compile(p) for p in fl.get('patterns') or []]
    out = []
    for line in str(text or '').splitlines():
        line = line.strip().strip('`').strip()
        if line and any(p.search(line) for p in pats) and line not in out:
            out.append(clip(line, int(fl.get('chars') or 200)))
        if len(out) >= int(fl.get('max') or 12):
            break
    return out


def _receipt_runtime(t, rc, usage, ended):
    started, finished = parse_iso(t.get('started')), parse_iso(ended)
    usage = usage or {}
    return {'exit_code': rc,
            'duration_sec': finished - started if started is not None and finished is not None else None,
            'input_tokens': usage.get('input'), 'output_tokens': usage.get('output'),
            'trigger_reason': t.get('trigger_reason')}


def _receipt_traceback(path, limit):
    if limit <= 0:
        return []
    lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip() == 'Traceback (most recent call last):':
            if len(lines) - i <= limit:
                return lines[i:]
            return [lines[i], *lines[len(lines) - limit + 1:]]
    return []


def _missing_receipt_details(td, status, reply, pol):
    stderr = td / 'stderr.log'
    if status == 'failed':
        with contextlib.suppress(OSError):
            traceback = _receipt_traceback(stderr, int(pol.get('traceback_lines') or 0))
            if traceback:
                return {'traceback': traceback}
    try:
        tail = stderr.read_bytes()[-4000:].decode('utf-8', 'replace')
    except OSError:
        tail = ''
    facts = fact_lines(reply + '\n' + tail, pol)
    return {'facts': facts} if facts else {}


def receipt_close(d: Path, td: Path, t: dict, status, reply, cwd, rc=None, usage=None, ended=None):
    """Build the board reply. Receipt processing errors must leave the turn free to close."""
    mode = t.get('receipt')
    base = {'receipt_mode': mode, 'harness': t.get('harness')}
    details = {'files_changed': []}
    pol, raw_rel = {}, ''
    try:
        details['runtime'] = _receipt_runtime(t, rc, usage, ended)
        pol = receipt_policy()
        raw_name = str(pol.get('raw_file') or 'raw_reply.txt')
        raw_rel = f'turns/{td.name}/{raw_name}'
        reply = str(reply or '')
        if reply:
            (td / raw_name).write_bytes(reply.encode('utf-8'))
        if mode == 'prose':
            return reply, {**base, 'untrusted': True}
        _, schema, fallback = _load_receipt_schema(pol)
        if fallback:
            details['schema_fallback'] = True
        if schema is None:
            raise ValueError('receipt schema unavailable')
        changed, unknown = _receipt_files(d, t.get('id'), cwd)
        details['files_changed'] = changed
        if unknown:
            details['files_unattributed'] = unknown
        rec, why = parse_receipt(reply, schema)
        if rec is not None:
            evidence = {'unattributed': unknown} if unknown else {}
            rec = {**reconcile_receipt(rec, changed, cwd, pol.get('limits'), **evidence), **details}
            return '```json\n' + json.dumps(rec, ensure_ascii=False, indent=1) + '\n```', {**base, 'receipt': rec}
        # Fact lines can surface facts from prose. A rejected JSON object stays in the raw log.
        prose = reply if why == 'not_json' else ''
        if status != 'done':
            details.update(_missing_receipt_details(td, status, prose, pol))
            return '', {**base, 'receipt': {'status': 'no_receipt', **details}}
        facts = fact_lines(prose, pol)
        if facts:
            details['facts'] = facts
    except Exception as ex:
        why = type(ex).__name__
        details.setdefault('runtime', _receipt_runtime({}, rc, None, None))
    line = why
    try:
        words = pol.get('words') or {}
        line = str(words.get('invalid') or '{reason}').format_map(_Blank({'reason': why, 'raw': raw_rel}))
    except Exception as ex:
        line = why = type(ex).__name__
    return line, {**base, 'receipt': {'status': 'invalid_receipt', 'reason': why, **details}}


def _refuse_receipt_prose(sid):
    """Refuse writing, marking or saying from inside a JSON receipt turn."""
    _, t = turn_context(sid)
    if t and t.get('receipt') == 'json':
        raise BoardError(str((receipt_policy().get('words') or {}).get('refused') or 'receipt only'), 403)


# ----------------------------------------------------------------------------------------------------------------------
# seats

