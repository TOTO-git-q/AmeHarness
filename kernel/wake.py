# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
_DUR_RX = re.compile(r'(\d+(?:\.\d+)?)\s*([smhd])', re.I)
_DUR_UNIT = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}


def wake_policy() -> dict:
    p = dflt('wake', fallback={})
    return p if isinstance(p, dict) else {}


def _parse_in(s) -> float:
    s = str(s or '').strip().lower()
    parts = _DUR_RX.findall(s)
    if not parts or _DUR_RX.sub('', s).strip():
        raise BoardError(f'wake --in wants a duration like 90s, 30m, 2h or 1h30m, got {s!r}')
    return sum(float(n) * _DUR_UNIT[u] for n, u in parts)


def schedule_wake(sid, body: dict, now=None) -> dict:
    check_active(sid)
    pol = wake_policy()
    sess = load_session(sid)
    caller = _caller(sid)
    seat = body.get('seat') or (caller if caller != HUMAN else sess.get('lead'))
    if seat not in {s['id'] for s in load_seats(sdir(sid))}:
        raise BoardError(f'no seat {seat!r} to wake', 404)
    text = str(body.get('text') or '').strip()
    if not text:
        raise BoardError('wake needs --text: what to pick up when it fires')
    now = time.time() if now is None else float(now)
    if body.get('at'):
        at = parse_iso(body['at'])
        if at is None:
            raise BoardError(f"wake --at wants an ISO time, got {body['at']!r}")
    else:
        at = now + _parse_in(body.get('in'))
    at = max(at, now + float(pol.get('min_sec', 60)))
    effect = _SETTLE_EFFECT.get()
    prior = (effect.values.get('entry_0') if effect else None) or {}
    if prior and any(w['id'] == prior['seq'] for w in sess.get('wakes') or []):
        return {'wake': next(w for w in sess['wakes'] if w['id'] == prior['seq']), 'entry': prior}
    if prior and any(e.get('re') == prior['seq'] for e in load_entries(sid)):
        return {'wake': None, 'entry': prior}
    if len([w for w in sess.get('wakes') or [] if w.get('seat') == seat]) >= int(pol.get('max_pending', 3)):
        raise BoardError(f'{seat} already has {int(pol.get("max_pending", 3))} alarms set; cancel one first', 409)
    at_iso = _dt.datetime.fromtimestamp(at).astimezone().isoformat(timespec='seconds')
    e = append_entry(sid, {'kind': 'wake', 'from': caller, 'to': [], 'text': text, 'data': {'seat': seat, 'at': at_iso}})
    w = {'id': e['seq'], 'seat': seat, 'at': e['data']['at'], 'text': text, 'by': caller}
    update_session(sid, lambda s: s.__setitem__('wakes', [*(s.get('wakes') or []), w]))
    return {'wake': w, 'entry': e}


def cancel_wake(sid, wid) -> dict:
    check_active(sid)
    gone = []
    effect = _SETTLE_EFFECT.get()
    def remove(sess):
        gone.extend(w for w in sess.get('wakes') or [] if w.get('id') == int(wid))
        if effect:
            if gone:
                effect.remember('cancelled_wake', gone[0])
            elif effect.values.get('cancelled_wake'):
                gone.append(effect.values['cancelled_wake'])
        sess['wakes'] = [w for w in sess.get('wakes') or [] if w.get('id') != int(wid)]
    update_session(sid, remove)
    if not gone:
        raise BoardError(f'no alarm #{wid}', 404)
    append_entry(sid, {'kind': 'mark', 'from': _caller(sid), 'to': [], 're': int(wid), 'text': '', 'data': {'op': 'dismiss'}})
    return {'cancelled': gone[0]}


def fire_due_wakes(sid, now=None) -> list:
    """Start the turns whose alarms are due (called by the server's sweep). An archived session keeps its alarms."""
    sess = load_session(sid)
    if not sess.get('wakes') or (sess.get('status') or 'active') == 'archived':
        return []
    now = time.time() if now is None else float(now)
    due = []

    def take(s):
        keep = []
        for w in s.get('wakes') or []:
            (due if (parse_iso(w.get('at')) or 0) <= now else keep).append(w)
        s['wakes'] = keep
    update_session(sid, take)
    words = wake_policy().get('words') or {}
    voice = act_policy(sess).get('sender') or HUMAN
    out = []
    for w in due:
        fill_ = _Blank({'text': w['text'], 'at': str(w.get('at') or '')[11:16], 'by': str(w.get('by') or '')})
        try:
            out.append(start_turn(sid, w['seat'], text=str(words.get('fire') or '{text}').format_map(fill_),
                                  from_=voice, re_=w['id'], detach=True, internal=True))
        except BoardError as ex:
            append_entry(sid, {'kind': 'msg', 'from': voice, 'to': [HUMAN], 're': w['id'],
                               'text': str(words.get('failed') or '{error}').format_map(_Blank({'error': str(ex)}))})
    return out


