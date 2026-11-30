# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
_ECACHE: dict = {}
_ECACHE_LOCK = threading.Lock()


def _file_ident(st) -> tuple:
    """What tells one file from another that later took its name (a session deleted and re-created with the same id
    by another process): volume + file id, plus the creation time where the platform records one."""
    born = getattr(st, 'st_birthtime_ns', None)
    if born is None and IS_WIN:
        born = st.st_ctime_ns
    return (st.st_dev, st.st_ino, born)


def load_entries(sid_or_dir) -> list:
    d = sid_or_dir if isinstance(sid_or_dir, Path) else sdir(sid_or_dir)
    path = d / 'log.jsonl'
    key = str(path)
    with _ECACHE_LOCK:
        ident, off, rows = _ECACHE.get(key, (None, 0, []))
        try:
            st = path.stat()
        except FileNotFoundError:
            _ECACHE.pop(key, None)
            return []
        now_ident = _file_ident(st)
        if now_ident != ident or st.st_size < off:  # another file under the same name, or truncated: start over
            off, rows = 0, []
        if st.st_size > off:
            new, off = read_jsonl_from(path, off)
            rows = rows + new
        _ECACHE[key] = (now_ident, off, rows)
        return rows


def _norm_to(to):
    if to is None:
        return []
    if isinstance(to, str):
        return [t.strip() for t in to.split(',') if t.strip()]
    return [str(t) for t in to]


def append_entry(sid, e: dict) -> dict:
    d = sdir(sid)
    with file_lock(d / '.log.lock'):
        rows = load_entries(d)
        seq = (rows[-1].get('seq', 0) if rows else 0) + 1
        re_ = e.get('re')
        entry = {'seq': seq, 'ts': now_iso(), 'from': str(e.get('from') or HUMAN), 'to': _norm_to(e.get('to')),
                 're': int(re_) if re_ not in (None, '') else None, 'kind': str(e.get('kind') or 'msg'),
                 'text': '' if e.get('text') is None else str(e.get('text')),
                 'refs': e.get('refs') or [], 'data': e.get('data') or {}}
        for k, v in e.items():  # unknown fields are stored and forwarded as-is
            if k not in entry:
                entry[k] = v
        effect = _SETTLE_EFFECT.get()
        if effect and effect.sid == sid:
            entry, exists = effect.log_entry(rows, entry)
            if exists:
                return entry
        append_jsonl(d / 'log.jsonl', entry)
        load_entries(d)
        save_state(sid)
    return entry


# kind -> op -> (states it applies to, resulting state).  Unknown kinds/ops are stored and ignored.
TRANSITIONS = {
    'pin': {'accept': (('proposed',), 'active'), 'unpin': (('active', 'proposed'), 'removed'),
            'dismiss': (('active', 'proposed'), 'removed'), 'veto': (('proposed',), 'removed')},
    'ask': {'resolve': (('open',), 'resolved'), 'done': (('open',), 'resolved'), 'dismiss': (('open',), 'resolved')},
    'worklog': {'pin': (('open', 'vetoed', 'acked'), 'pinned'), 'veto': (('open', 'pinned', 'acked'), 'vetoed'),
                'ack': (('open',), 'acked')},
    'note': {'resolve': (('open',), 'resolved'), 'done': (('open',), 'resolved'), 'dismiss': (('open',), 'dismissed')},
}
PROPOSE_OPS = {'done': 'done', 'dismiss': 'dismissed', 'veto': 'dismissed'}


def has_propose(e) -> bool:
    return isinstance(e.get('data'), dict) and isinstance(e['data'].get('propose'), dict)


def reduce_entries(rows, trust) -> tuple:
    """seq -> state for stateful kinds, seq -> state for proposals."""
    st, pst, by = {}, {}, {}
    trust = set(trust or [HUMAN])
    for e in rows:
        s, k = e.get('seq'), e.get('kind')
        by[s] = e
        if k == 'pin':
            st[s] = 'active' if e.get('from') in trust else 'proposed'
        elif k in TRANSITIONS:
            st[s] = 'open'
        if has_propose(e):
            pst[s] = 'open'
        tgt = by.get(e.get('re'))
        if tgt is None:
            continue
        r = tgt['seq']
        if k == 'mark':
            op = (e.get('data') or {}).get('op')
            if r in pst and pst[r] == 'open' and op in PROPOSE_OPS:
                pst[r] = PROPOSE_OPS[op]
            rule = TRANSITIONS.get(tgt.get('kind'), {}).get(op)
            if rule and st.get(r) in rule[0]:
                st[r] = rule[1]
        elif tgt.get('kind') == 'ask' and st.get(r) == 'open':
            asked = tgt.get('to') or []
            if e.get('from') != tgt.get('from') and (e.get('from') in asked or '*' in asked or not asked):
                st[r] = 'resolved'
    return st, pst


def with_state(e, st, pst) -> dict:
    v = dict(e)
    s = e.get('seq')
    v['state'] = st.get(s, pst.get(s))
    if s in pst:
        v['propose_state'] = pst[s]
    return v


# ----------------------------------------------------------------------------------------------------------------------
# adapters (kit/adapters.json, overridden/extended per harness name by HUB/adapters.json)

