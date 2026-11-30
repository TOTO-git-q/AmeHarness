# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
SETTLE_STEPS = ('reply', 'markers', 'acts', 'requeue', 'turn_end', 'relay', 'next')
_SETTLE_EFFECT = contextvars.ContextVar('settle_effect', default=None)
_SETTLING = contextvars.ContextVar('settling', default=frozenset())


class _SettlementEffect:
    """An operation's replay record. Reservations are written under the destination's own lock."""
    def __init__(self, ctx, name):
        self.sid = ctx['sid']
        self.ctx = ctx
        self.values = ctx['rec']['effects'].setdefault(name, {})
        self.ordinal = 0

    def remember(self, key, value):
        self.values[key] = value
        _save_settlement(self.ctx)
        return value

    def log_entry(self, rows, entry):
        key = f'entry_{self.ordinal}'
        self.ordinal += 1
        planned = self.values.get(key)
        if planned:
            existing = next((r for r in reversed(rows) if r['seq'] == planned['seq']), None)
            if existing == planned:
                return planned, True
            # Another writer used the reserved seq before this writer recovered.
            entry = {**planned, 'seq': entry['seq']}
        return self.remember(key, entry), False


def _save_settlement(ctx):
    write_json_atomic(ctx['td'] / 'settle.json', ctx['rec'])


def _effect(ctx, key, fn, *args):
    effect = _SettlementEffect(ctx, key)
    if 'result' not in effect.values:
        token = _SETTLE_EFFECT.set(effect)
        try:
            effect.remember('result', fn(*args))
        finally:
            _SETTLE_EFFECT.reset(token)
    return effect.values['result']


def _settling_index(d, tid, add):
    with file_lock(d / '.settling.lock'):
        path = d / 'settling.json'
        ids = (read_json(path, {}) or {}).get('turns', [])
        ids = list(dict.fromkeys([*ids, tid])) if add else [x for x in ids if x != tid]
        write_json_atomic(path, {'turns': ids})


def _settlement_record(sid, seat, turn, outcome):
    sess = load_session(sid)
    voice = act_policy(sess).get('sender')
    to = turn.get('reply_to') or [turn.get('trigger_from') or HUMAN]
    to = list(dict.fromkeys(HUMAN if voice and x == voice else x for x in to))
    status = outcome['status']
    signals = list(outcome['signals'])
    active = sess.get('status') != 'archived'
    nudge = (load_adapters().get(turn.get('harness')) or {}).get('denied_retry')
    retry = bool(active and not outcome.get('orphan') and status == 'failed' and 'denied' in signals
                 and nudge and not turn.get('retry_of'))
    relay = None
    if retry:
        signals.append('retry:denied')
    elif active and not outcome.get('orphan') and status in ('done', 'failed', 'timeout'):
        seats = {s['id'] for s in load_seats(sdir(sid))}
        dest = next((x for x in to if x in seats and x != seat), None)
        if dest:
            auto = session_auto(sess)
            if not auto.get('relay'):
                signals.append('relay_held')
            elif int(turn.get('hop') or 0) + 1 > int(auto.get('max_hops') or 0):
                signals.append('relay_paused:max_hops')
            else:
                relay = dest
                signals.append(f'relay:{dest}')
    return {'seat': seat, 'outcome': outcome, 'signals': signals, 'ended': now_iso(), 'to': to,
            'retry': nudge if retry else None, 'relay': relay, 'done': [], 'effects': {},
            'next_tid': None, 'entry_seq': None}


def settle(sid, td, seat_id, outcome, live=None):
    with file_lock(td / '.settle.lock'):
        d = sdir(sid)
        rec = read_json(td / 'settle.json')
        turn = read_json(td / 'turn.json', {})
        if rec and rec['done'] == list(SETTLE_STEPS):
            # A restored legacy index can still identify this fully-settled turn as busy.
            # Repair its recorded terminal state without dispatching any effects again.
            if turn.get('status') in BUSY:
                _settle_turn_end({'td': td, 'rec': rec})
            _settling_index(d, td.name, False)
            return read_json(td / 'turn.json', {})
        if rec is None:
            if turn.get('status') not in BUSY:
                return turn
            # The turn stays in busy until turn_end. Recovery can find a journal even if the
            # process died between its creation and registering it in the pending index.
            rec = _settlement_record(sid, seat_id, turn, outcome)
            write_json_atomic(td / 'settle.json', rec)
        _settling_index(d, td.name, True)
        return _settle_run(sid, td, rec, live)


def _settle_run(sid, td, rec, live=None):
    ctx = {'sid': sid, 'td': td, 'rec': rec, 'turn': read_json(td / 'turn.json', {}),
           'sess': load_session(sid), 'live': live}
    outer_effect = _SETTLE_EFFECT.set(None)
    token = _SETTLING.set(_SETTLING.get() | {str(td)})
    try:
        for name in SETTLE_STEPS:
            if name not in rec['done']:
                globals()['_settle_' + name](ctx)
                rec['done'].append(name)
                # Only the unfinished step can be replayed. Drop its reservation payloads
                # in the same atomic write as the checkpoint.
                rec['effects'].clear()
                _save_settlement(ctx)
        _settling_index(sdir(sid), td.name, False)
        return read_json(td / 'turn.json', {})
    finally:
        _SETTLING.reset(token)
        _SETTLE_EFFECT.reset(outer_effect)


def _settle_reply(ctx):
    rec, t = ctx['rec'], ctx['turn']
    o = rec['outcome']
    if o.get('orphan'):
        return
    text, data = o['reply'], {}
    if t.get('receipt'):
        text, data = receipt_close(sdir(ctx['sid']), ctx['td'], t, o['status'], text,
                                   t.get('cwd') or ctx['sess'].get('cwd'), rc=o['rc'],
                                   usage=o['usage'], ended=rec['ended'])
    entry = {'kind': 'msg', 'from': rec['seat'], 'to': rec['to'], 're': t.get('trigger'), 'text': text,
             'data': {'turn': t['id'], 'usage': o['usage'], 'signals': list(rec['signals']),
                      **({'status': o['status'], 'exit_code': o['rc']} if o['status'] != 'done' else {}),
                      **({'error': o['error']} if o['error'] else {}), **data}}
    rec['entry_seq'] = _effect(ctx, 'reply', append_entry, ctx['sid'], entry)['seq']


def _marker_input(ctx):
    # Receipt-mode raw text is private, including on every recovery path.
    t, rec = ctx['turn'], ctx['rec']
    specs = marker_specs(ctx['sess'], include_acts=True)
    return specs, MarkerScanner(specs), '' if t.get('receipt') else rec['outcome']['reply']


def _settle_markers(ctx):
    rec = ctx['rec']
    if rec['entry_seq'] is None:
        return
    specs, scanner, text = _marker_input(ctx)
    left = {(name, body): n for name, body, n in rec['outcome']['marks']}
    def post(entry):
        settle_own(ctx['sid'], append_entry(ctx['sid'], entry), ctx['sess'])
    for i, (name, body) in enumerate(scanner.block(text)):
        if left.get((name, body)):
            left[name, body] -= 1
        else:
            entry = marker_entry(name, body, rec['seat'], rec['to'], rec['entry_seq'], specs)
            _effect(ctx, f'marker_{i}', post, entry)


def _settle_acts(ctx):
    rec, sess = ctx['rec'], ctx['sess']
    if rec['entry_seq'] is None:
        return
    specs, scanner, text = _marker_input(ctx)
    policy, words = act_policy(sess), act_words(sess)
    failures = 0
    def note(key, message):
        _effect(ctx, key, append_entry, ctx['sid'], {'kind': 'msg', 'from': policy.get('sender'),
                'to': [rec['seat'], HUMAN], 're': rec['entry_seq'], 'text': message})
    if rec['seat'] in acting_seats(sess):
        for i, (kind, source) in enumerate(scanner.problems(text, set(policy.get('commands') or []))):
            note(f'problem_{i}', words[kind].format(source=source))
            failures += 1
    status = rec['outcome']['status']
    for i, (name, action) in enumerate(scanner.block(text, collect_acts=True)):
        if not specs[name].get('act'):
            continue
        if status == 'done' and load_session(ctx['sid']).get('status') != 'archived':
            failures += _effect(ctx, f'act_{i}', _run_reply_acts, ctx['sid'], sess, ctx['turn'],
                                rec['entry_seq'], [action])
        else:
            label = (policy.get('status_words') or dflt('act', 'status_words', {})).get(status, status)
            note(f'withheld_{i}', words['withheld'].format(status=label, source=action[0]))
            failures += 1
    if failures:
        signal_ = f'act_failed:{failures}'
        if signal_ not in rec['signals']:
            rec['signals'].append(signal_)


def _settle_requeue(ctx):
    rec, t = ctx['rec'], ctx['turn']
    done = rec['outcome']['status'] == 'done'
    answered = set(t.get('injected') or []) if done else set()
    cursor = int((t.get('lease_after') or {}).get('cursor') or 0) if done else 0
    back = [i for i in read_jsonl(ctx['td'] / 'inbox.jsonl')
            if i.get('seq') not in answered and not (cursor and (i.get('seq') or 0) <= cursor)]
    if back:
        with seat_txn(ctx['sid'], rec['seat']) as (_, seat):
            if seat.get('running_turn') == t['id']:
                ids = {i['seq'] for i in back}
                seat['queue'] = back + [i for i in seat.get('queue') or [] if i.get('seq') not in ids]


def _settle_turn_end(ctx):
    rec = ctx['rec']
    o = rec['outcome']
    fields = {} if o.get('orphan') else {'exit_code': o['rc'], 'usage': o['usage'], 'reply_seq': rec['entry_seq']}
    update_turn(ctx['td'], status=o['status'], ended=rec['ended'], waiting_on=None, signals=rec['signals'], **fields)


def _settle_relay(ctx):
    rec, t, sid = ctx['rec'], ctx['turn'], ctx['sid']
    if rec['relay'] and load_session(sid).get('status') != 'archived':
        parent = read_json(sdir(sid) / 'turns' / str(t.get('parent_turn')) / 'turn.json', {}) or {}
        def dispatch():
            with contextlib.suppress(BoardError):
                start_turn(sid, rec['relay'], trigger=rec['entry_seq'], detach=True, parent_turn=t['id'],
                           hop=int(t.get('hop') or 0) + 1, relay=True,
                           reply_to=parent.get('reply_to') or [parent.get('trigger_from') or HUMAN], internal=True)
        _effect(ctx, 'relay', dispatch)


def _settle_next(ctx):
    sid, td, t, rec = ctx['sid'], ctx['td'], ctx['turn'], ctx['rec']
    o = rec['outcome']
    active = load_session(sid).get('status') != 'archived'
    def reserve():
        with seat_txn(sid, rec['seat']) as (_, seat):
            effect = _SETTLE_EFFECT.get()
            planned = effect.values.get('child_record')
            if planned:
                child = read_json(sdir(sid) / 'turns' / planned['id'] / 'turn.json')
                if child and all(child.get(k) == planned[k] for k in ('started', 'trigger', 'seat')):
                    if seat.get('running_turn') == t['id']:
                        seat['running_turn'] = child['id']
                        drained = set(child.get('drained') or [])
                        seat['queue'] = [i for i in seat.get('queue') or [] if i.get('seq') not in drained]
                    return child['id']
            if seat.get('running_turn') != t['id']:
                return None
            if active and rec['retry']:
                note = append_entry(sid, {'kind': 'msg', 'from': act_policy(ctx['sess']).get('sender') or HUMAN,
                                          'to': [rec['seat']], 're': rec['entry_seq'], 'text': rec['retry']})
                return _new_turn(sdir(sid), seat, note['seq'], note['from'], retry_of=t['id'],
                                 parent_turn=t.get('parent_turn'), hop=t.get('hop') or 0, reply_to=rec['to'])
            drain = active and o.get('drain', o['status'] != 'stopped')
            return _settle_seat(sid, sdir(sid), seat, t['id'], drain)
    try:
        rec['next_tid'] = _effect(ctx, 'next_turn', reserve)
    except BoardError as exc:
        if exc.status != 404:
            raise
    data = {'status': o['status']}
    if not o.get('orphan'):
        data.update(exit_code=o['rc'], reply_seq=rec['entry_seq'], signals=rec['signals'])
    if rec['next_tid']:
        data['next_turn'] = rec['next_tid']
    if not any(e.get('ev') == 'end' for e in read_jsonl(td / 'live.jsonl')):
        if ctx['live']:
            ctx['live']('end', o['status'], data)
        else:
            append_jsonl(td / 'live.jsonl', {'i': _live_count(td)+1, 'ts': now_iso(), 'turn': t['id'],
                         'seat': rec['seat'], 'ev': 'end', 'text': o['status'], 'data': data})
    save_state(sid)
    if rec['next_tid']:
        spawn_runner(sid, rec['next_tid'])


def _close_turn(sid, td, seat_id, status, rc, reply, usage, signals, error, live, marks=None):
    return settle(sid, td, seat_id, {'status': status, 'rc': rc, 'reply': reply or '', 'usage': usage,
                  'signals': list(signals), 'error': error,
                  'marks': [[name, text, n] for (name, text), n in (marks or {}).items()]}, live)


def stop(sid, seat_id=None, tid=None) -> dict:
    d = sdir(sid)
    if not tid:
        effect = _SETTLE_EFFECT.get()
        if effect and 'stop_target' in effect.values:
            tid = effect.values['stop_target']
        else:
            tid = get_seat(sid, seat_id).get('running_turn')
            if effect:
                effect.remember('stop_target', tid)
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

