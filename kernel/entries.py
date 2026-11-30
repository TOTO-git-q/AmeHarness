# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def post_entry(sid, body: dict) -> dict:
    check_active(sid)
    _refuse_receipt_prose(sid)
    body = dict(body or {})
    body.setdefault('from', _caller(sid))
    e = append_entry(sid, body)
    settle_own(sid, e)
    return e


def _caller(sid) -> str:
    """Who is acting: a seat when called from inside one of this session's turns, else the human."""
    act = _ACT_CALLER.get()
    if act:
        return act[1]['seat'] if act[0] == sid else HUMAN
    if os.environ.get('HARNESS_BOARD_SEAT') and os.environ.get('HARNESS_BOARD_SESSION') == sid:
        return os.environ['HARNESS_BOARD_SEAT']
    return HUMAN


def settle_own(sid, e, sess=None):
    """What a seat that may act for the session (the lead) writes is settled at once, as a mark by that same seat so
    the log shows who did it and the person can still undo it: its pins take effect (accept), its decisions are
    recorded as already seen (ack) — they are its own calls, nobody else has to sign them off. Other seats' pins and
    decisions wait for the lead or the person; entries from before this rule keep their state."""
    if not isinstance(e, dict) or e.get('kind') not in ('pin', 'worklog'):
        return
    sess = sess or load_session(sid)
    frm = e.get('from')
    if frm not in acting_seats(sess) or (e['kind'] == 'pin' and frm in (sess.get('trust') or [HUMAN])):
        return
    op = 'accept' if e['kind'] == 'pin' else 'ack'
    append_entry(sid, {'kind': 'mark', 'from': frm, 'to': [], 're': e['seq'], 'text': '', 'data': {'op': op}})


def mark(sid, body: dict) -> dict:
    check_active(sid)
    _refuse_receipt_prose(sid)
    d = sdir(sid)
    re_, op = body.get('re'), body.get('op')
    if re_ is None or not op:
        raise BoardError('mark needs re and op')
    by = {e['seq']: e for e in load_entries(d)}
    tgt = by.get(int(re_))
    if tgt is None:
        raise BoardError(f'no entry #{re_}', 404)
    frm = body.get('from') or _caller(sid)
    to = body.get('to') or ([tgt.get('from')] if op == 'veto' else [])
    m = append_entry(sid, {'kind': 'mark', 'from': frm, 'to': to, 're': tgt['seq'], 'text': body.get('text') or '',
                           'data': {**(body.get('data') or {}), 'op': op}})
    out = {'entry': m}
    if op == 'pin' and tgt.get('kind') != 'pin':
        out['pin'] = append_entry(sid, {'kind': 'pin', 'from': frm, 'to': ['*'], 're': tgt['seq'],
                                        'text': body.get('text') or tgt.get('text') or '',
                                        'data': {'source': tgt['seq']}})
        settle_own(sid, out['pin'])
    if op == 'veto' and body.get('run') and tgt.get('from') in {s['id'] for s in load_seats(d)}:
        out['turn'] = start_turn(sid, tgt['from'], trigger=m['seq'], detach=body.get('detach', True))
    return out


def say(sid, body: dict) -> dict:
    check_active(sid)
    _refuse_receipt_prose(sid)
    to = _norm_to(body.get('to'))
    e = {'kind': body.get('kind') or 'msg', 'from': body.get('from') or _caller(sid), 'to': to,
         'text': body.get('text') or '', 'refs': body.get('refs') or [], 're': body.get('re'),
         'data': body.get('data') or {}}
    entry = append_entry(sid, e)
    turns = []
    if body.get('run', True):
        seat_ids = {s['id'] for s in load_seats(sdir(sid))}
        for t in to:
            if t in seat_ids:
                try:
                    turns.append(start_turn(sid, t, trigger=entry['seq'], model=body.get('model'),
                                            effort=body.get('effort'), detach=body.get('detach', True)))
                except BoardError as ex:
                    turns.append({'seat': t, 'error': str(ex)})
    return {'entry': entry, 'turns': turns}


# ----------------------------------------------------------------------------------------------------------------------
# wake (2026-11-30): a seat — normally the lead — sets an alarm to carry on later by itself ("hb wake --in 30m --text
# …", or the same as a reply act). The alarm is a board entry plus a row in session.json `wakes`; the server's
# background sweep fires it: the board's voice says the alarm's text to that seat and starts its turn (queued when the
# seat is busy), and the reply goes to the person like any answer to the board. Limits and wording: defaults `wake`.

