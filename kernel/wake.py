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
    wid = int(wid)
    gone = []
    effect = _SETTLE_EFFECT.get()
    def remove(sess):
        gone.extend(w for w in sess.get('wakes') or [] if w.get('id') == wid)
        if effect:
            if gone:
                effect.remember('cancelled_wake', gone[0])
            elif effect.values.get('cancelled_wake'):
                gone.append(effect.values['cancelled_wake'])
        sess['wakes'] = [w for w in sess.get('wakes') or [] if w.get('id') != wid]
    d = sdir(sid)
    with file_lock(d / '.seats.lock'):
        w = next((w for w in load_session(sid).get('wakes') or [] if w.get('id') == wid), None)
        seat = next((s for s in load_seats(d) if w and s['id'] == w['seat']), None)
        if seat and _delivery_receiver(d, seat, f'wake:{wid}')[0]:
            raise BoardError(f'alarm #{wid} was already delivered', 409)
        update_session(sid, remove)
    if not gone:
        raise BoardError(f'no alarm #{wid}', 404)
    append_entry(sid, {'kind': 'mark', 'from': _caller(sid), 'to': [], 're': wid, 'text': '', 'data': {'op': 'dismiss'}})
    return {'cancelled': gone[0]}


def fire_due_wakes(sid, now=None) -> list:
    """Close a due alarm only after its receiver has taken ownership."""
    d = sdir(sid)
    sess = load_session(sid)
    if not sess.get('wakes') or (sess.get('status') or 'active') == 'archived':
        return []
    now = time.time() if now is None else float(now)
    due = [w for w in sess['wakes'] if (parse_iso(w.get('at')) or 0) <= now]
    words = wake_policy().get('words') or {}
    voice = act_policy(sess).get('sender') or HUMAN
    out = []
    for w in due:
        wid = w['id']
        fill_ = _Blank({'text': w['text'], 'at': str(w.get('at') or '')[11:16], 'by': str(w.get('by') or '')})
        try:
            accepted = start_turn(sid, w['seat'], text=str(words.get('fire') or '{text}').format_map(fill_),
                                  from_=voice, re_=wid, detach=True, internal=True, delivery_id=f'wake:{wid}',
                                  separate=True, before_accept=lambda: _require_pending_wake(sid, wid))
        except BoardError as ex:
            if ex.status == 409:
                continue  # an archive or stop racing the sweep leaves the registration pending
            if ex.status != 404:
                raise
            with file_lock(d / '.seats.lock'):
                if not any(x['id'] == wid for x in load_session(sid).get('wakes') or []):
                    continue
                failure_id = f'wake-failure:{wid}'
                if not any(e.get('delivery_id') == failure_id for e in load_entries(d)):
                    append_entry(sid, {'kind': 'msg', 'from': voice, 'to': [HUMAN], 're': wid, 'delivery_id': failure_id,
                                       'text': str(words.get('failed') or '{error}').format_map(_Blank({'error': str(ex)}))})
                _close_wake(sid, wid)
        else:
            delivery_id = f'wake:{wid}'
            if accepted.get('delivery_id') != delivery_id and delivery_id not in (accepted.get('delivery_ids') or []):
                raise BoardError(f'alarm #{wid} has no receiver receipt', 503)
            out.append(accepted)
            _close_wake(sid, wid)
    return out


def _require_pending_wake(sid, wid):
    check_active(sid)
    if not any(w['id'] == wid for w in load_session(sid).get('wakes') or []):
        raise BoardError('alarm is already closed', 404)


def _close_wake(sid, wid):
    update_session(sid, lambda s: s.__setitem__('wakes', [w for w in s.get('wakes') or [] if w['id'] != wid]))


