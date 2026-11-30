# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def _close_turn(sid, td, seat_id, status, rc, reply, usage, signals, error, live, marks=None) -> dict:
    """Post the reply (+ markers not already posted live), settle the seat, drain its queue (not after a manual
    stop), and run the 8.2 callback to the seat that dispatched this turn."""
    d = sdir(sid)
    t = read_json(td / 'turn.json', {})
    sess = load_session(sid)
    active = (sess.get('status') or 'active') != 'archived'
    to = list(t.get('reply_to') or [t.get('trigger_from') or HUMAN])
    board_voice = act_policy(sess).get('sender')  # the board's own notes are read by the person: answer the person
    to = list(dict.fromkeys(HUMAN if board_voice and x == board_voice else x for x in to))
    seat_ids = {s['id'] for s in load_seats(d)}
    hop = int(t.get('hop') or 0)
    relay_to = None
    signals = list(signals)
    # a turn the CLI abandoned on a denied permission (its adapter says how to nudge it) is run once more with that
    # nudge instead of being reported back as a failure; a retry is never retried
    nudge = (load_adapters().get(t.get('harness')) or {}).get('denied_retry')
    retry = bool(status == 'failed' and 'denied' in signals and nudge and not t.get('retry_of') and active)
    if retry:
        signals.append('retry:denied')
    if status in ('done', 'failed', 'timeout') and active and not retry:
        tgt = next((x for x in to if x in seat_ids and x != seat_id), None)
        if tgt:
            auto = session_auto(sess)
            if not auto.get('relay'):
                signals.append('relay_held')
            elif hop + 1 > int(auto.get('max_hops') or 0):
                signals.append('relay_paused:max_hops')
            else:
                relay_to = tgt
                signals.append(f'relay:{tgt}')
    text, rdata = reply or '', {}
    ended = now_iso()
    if t.get('receipt'):  # 8.20: the raw reply stays in the turn folder; the board gets the checked receipt
        text, rdata = receipt_close(d, td, t, status, reply, t.get('cwd') or sess.get('cwd'),
                                   rc=rc, usage=usage, ended=ended)
        reply = ''  # nothing of the raw text is read for markers or acts
    msg = append_entry(sid, {'kind': 'msg', 'from': seat_id, 'to': to, 're': t.get('trigger'), 'text': text,
                             'data': {'turn': t['id'], 'usage': usage, 'signals': signals,
                                      **({'status': status, 'exit_code': rc} if status != 'done' else {}),
                                      **({'error': error} if error else {}), **rdata}})
    specs = marker_specs(sess, include_acts=True)
    left = dict(marks or {})
    acts = []
    for name, body in MarkerScanner(specs).block(reply, collect_acts=True):
        if specs[name].get('act') is True:
            acts.append(body)
            continue
        if left.get((name, body)):
            left[(name, body)] -= 1
            continue
        settle_own(sid, append_entry(sid, marker_entry(name, body, seat_id, to, msg['seq'], specs)), sess)
    if acts:
        failures = _run_reply_acts(sid, sess, t, msg['seq'], acts)
        if failures:
            signals.append(f'act_failed:{failures}')
    t = update_turn(td, status=status, ended=ended, exit_code=rc, usage=usage, reply_seq=msg['seq'],
                    signals=signals, waiting_on=None)
    # live input (§8.16): what went into this turn but got no answer waits in the queue again, ahead of later arrivals
    answered = set(t.get('injected') or []) if status == 'done' else set()
    cur_after = int(((t.get('lease_after') or {}).get('cursor') or 0)) if status == 'done' else 0
    back = [i for i in read_jsonl(td / 'inbox.jsonl')
            if i.get('seq') not in answered and not (cur_after and (i.get('seq') or 0) <= cur_after)]
    next_tid = None
    with contextlib.suppress(BoardError):
        with seat_txn(sid, seat_id) as (_, seat):
            if back and seat.get('running_turn') == t['id']:
                seat['queue'] = back + list(seat.get('queue') or [])
            next_tid = _settle_seat(sid, d, seat, t['id'], status != 'stopped' and active)
    live('end', status, {'status': status, 'exit_code': rc, 'reply_seq': msg['seq'], 'signals': signals,
                         **({'next_turn': next_tid} if next_tid else {})})
    save_state(sid)
    if next_tid:
        spawn_runner(sid, next_tid)
    if retry and not next_tid:
        with contextlib.suppress(BoardError):
            note = append_entry(sid, {'kind': 'msg', 'from': act_policy(sess).get('sender') or HUMAN, 'to': [seat_id],
                                      're': msg['seq'], 'text': nudge})
            start_turn(sid, seat_id, trigger=note['seq'], detach=True, parent_turn=t.get('parent_turn'), hop=hop,
                       reply_to=to, internal=True, retry_of=t['id'])
    if relay_to:
        parent = read_json(d / 'turns' / str(t.get('parent_turn')) / 'turn.json') if t.get('parent_turn') else None
        back = (parent.get('reply_to') or [parent.get('trigger_from') or HUMAN]) if isinstance(parent, dict) \
            else [HUMAN]
        with contextlib.suppress(BoardError):
            start_turn(sid, relay_to, trigger=msg['seq'], detach=True, parent_turn=t['id'], hop=hop + 1, relay=True,
                       reply_to=back, internal=True)
    return t


def stop(sid, seat_id=None, tid=None) -> dict:
    d = sdir(sid)
    if not tid:
        tid = get_seat(sid, seat_id).get('running_turn')
    if not tid:
        return {'stopped': []}
    td = tdir_of(sid, tid)
    (td / 'stop').touch()
    t = read_json(td / 'turn.json', {}) or {}
    if t.get('status') not in BUSY:
        return {'stopped': []}
    killed = kill_tree(t['pid'], t.get('pid_ctime')) if t.get('pid') else False
    if not _runner_alive(t):
        _finish_orphan(sid, td, t, 'stopped', 'stopped')
        save_state(sid)
    else:  # the runner reports the final status; wait briefly so callers see it settle
        for _ in range(100):
            if (read_json(td / 'turn.json', {}) or {}).get('status') not in BUSY:
                break
            time.sleep(0.1)
    return {'stopped': [tid], 'killed': killed, 'turn': read_json(d / 'turns' / tid / 'turn.json', {})}


def stop_all(sid, clear_queues=False) -> dict:
    d = sdir(sid)
    with file_lock(d / '.seats.lock'):
        ids = [t['id'] for t in _busy_turns(d)]
        for tid in ids:
            (d / 'turns' / tid / 'stop').touch()
        if clear_queues:
            with seat_txn(sid) as (seats, _):
                for seat in seats:
                    seat['queue'] = []
    for tid in ids:
        stop(sid, tid=tid)
    if clear_queues:
        save_state(sid)
    statuses = [(tid, (read_json(d / 'turns' / tid / 'turn.json', {}) or {}).get('status')) for tid in ids]
    return {'stopped': [tid for tid, status in statuses if status == 'stopped'],
            'pending': [tid for tid, status in statuses if status in (*BUSY, 'stopping')]}


# ----------------------------------------------------------------------------------------------------------------------
# inbox: file-drop action interface (§7)

