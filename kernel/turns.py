# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def upload(sid, name, data: bytes) -> dict:
    """Raw bytes -> HUB/sessions/<sid>/uploads/<sha12>-<name> (content-addressed, so re-uploads are free)."""
    check_active(sid)
    d = sdir(sid)
    base = re.sub(r'[^\w.-]+', '_', os.path.basename(str(name or '')).strip())[:120].lstrip('.') or 'upload'
    sha = hashlib.sha256(data or b'').hexdigest()
    p = d / 'uploads' / f'{sha[:12]}-{base}'
    if not p.is_file():
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f'{p.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp')
        tmp.write_bytes(data or b'')
        for attempt in range(200):
            try:
                os.replace(tmp, p)
                break
            except OSError:
                # the name is content-addressed: a concurrent upload that already published it is our success
                if p.is_file() or attempt == 199:
                    with contextlib.suppress(OSError):
                        os.remove(tmp)
                    if p.is_file():
                        break
                    raise
                time.sleep(0.02)
    path = norm_path(p)
    return {'path': path, 'url': fs_url(sid, 'live', path), 'sha': sha, 'size': len(data or b'')}


# ----------------------------------------------------------------------------------------------------------------------
# turns.  Status: queued (waiting for the workspace lock) | running | done | failed | stopped | timeout.
# A seat runs one turn at a time; triggers that arrive meanwhile wait in seat.queue and are drained by the runner
# that finishes the current turn (§8.1).  Lock order: seats -> log, seats -> session, workspace guard alone.

BUSY = ('running', 'queued')
_RUNNER_ENV_DROP = ('HARNESS_BOARD_SESSION', 'HARNESS_BOARD_SEAT', 'HARNESS_BOARD_TURN', 'HARNESS_BOARD_OUT',
                    'HARNESS_BOARD_CLI', 'HARNESS_BOARD_PY', 'HARNESS_BOARD_SCRIPT')


def tdir_of(sid, tid) -> Path:
    if not re.match(r'^t-\d+$', str(tid)):
        raise BoardError('bad turn id', 400)
    p = sdir(sid) / 'turns' / tid
    if not (p / 'turn.json').is_file():
        raise BoardError(f'no such turn {tid}', 404)
    return p


def get_turn(sid, tid) -> dict:
    return read_json(tdir_of(sid, tid) / 'turn.json', {})


def turn_live(sid, tid, after=0) -> list:
    return [e for e in read_jsonl(tdir_of(sid, tid) / 'live.jsonl') if e.get('i', 0) > int(after or 0)]


def update_turn(td: Path, **fields) -> dict:
    st = fields.get('status')
    if st in BUSY:  # index first, status second: a crash in between leaves a stale entry, never a missing one
        _busy_mark(td.parent.parent, td.name, True)
    with file_lock(td / '.turn.lock'):
        t = read_json(td / 'turn.json', {}) or {}
        t.update(fields)
        write_json_atomic(td / 'turn.json', t)
    if st is not None and st not in BUSY:
        _busy_mark(td.parent.parent, td.name, False)
    return t


# ---- busy index: HUB/sessions/<sid>/busy.json = {"turns": [tid…]} — every turn that may be running or queued, so
# recover()/archive/delete never read all turn.json files.  Superset by construction (added before a busy status is
# written, removed after a final one); entries are verified against turn.json and pruned on read.

def _busy_load(d: Path) -> list:
    """Caller holds .busy.lock.  A session from before the index gets it built once by a full scan."""
    doc = read_json(d / 'busy.json')
    if isinstance(doc, dict) and isinstance(doc.get('turns'), list):
        return [str(x) for x in doc['turns']]
    ids = [t['id'] for t in list_turns(d, limit=10 ** 6) if t.get('status') in BUSY]
    write_json_atomic(d / 'busy.json', {'turns': ids})
    return ids


def _busy_mark(d: Path, tid, on: bool) -> None:
    with file_lock(d / '.busy.lock'):
        ids = _busy_load(d)
        if on and tid not in ids:
            write_json_atomic(d / 'busy.json', {'turns': ids + [tid]})
        elif not on and tid in ids:
            write_json_atomic(d / 'busy.json', {'turns': [x for x in ids if x != tid]})


def _busy_turns(d: Path) -> list:
    """turn.json of every running/queued turn: busy index ∪ each seat's running_turn, verified; stale index entries
    (final status, or a turn dir that never got its turn.json) are dropped."""
    with file_lock(d / '.busy.lock'):
        ids = _busy_load(d)
        cands = list(dict.fromkeys(ids + [s['running_turn'] for s in load_seats(d) if s.get('running_turn')]))
        out, keep = [], []
        for tid in cands:
            if not re.match(r'^t-\d+$', str(tid)):
                continue
            t = read_json(d / 'turns' / tid / 'turn.json')
            if isinstance(t, dict) and t.get('status') in BUSY:
                out.append(t)
                keep.append(tid)
            elif not isinstance(t, dict) and tid in ids:
                with contextlib.suppress(OSError):  # being created right now: keep it for a minute
                    if time.time() - os.stat(d / 'turns' / tid).st_mtime < 60:
                        keep.append(tid)
        if keep != ids:
            write_json_atomic(d / 'busy.json', {'turns': keep})
    return sorted(out, key=lambda t: int(t['id'][2:]))


def _runner_alive(t) -> bool:
    if t.get('runner_pid'):
        return pid_alive(t['runner_pid'], t.get('runner_ctime'))
    started = parse_iso(t.get('started'))
    return bool(started and time.time() - started < 60)  # spawn in progress


def _settle_seat(sid, d: Path, seat: dict, tid, drain: bool):
    """Shared by the normal close and the orphan path (caller holds the seats lock): free the seat if `tid` is the
    turn it is on and — when drain — turn its queue into the next turn.  Idempotent: only the first caller finds
    running_turn == tid.  Returns the new turn id or None."""
    if seat.get('running_turn') != tid:
        return None
    seat['running_turn'] = None
    if not drain or not seat.get('queue'):
        return None
    keep = list(seat['queue'])
    try:
        return _turn_from_queue(d, seat)
    except BoardError:  # archived meanwhile: the queue stays, nothing starts
        seat['queue'] = keep
        return None


def _finish_orphan(sid, td, t, status, signal_, drain=False):
    if t.get('pid'):
        kill_tree(t['pid'], t.get('pid_ctime'))
    ws_release_turn(sid, t['id'])
    return settle(sid, td, t['seat'], {'status': status, 'rc': None, 'reply': '', 'usage': None,
                  'signals': list(t.get('signals') or []) + [signal_], 'error': None, 'marks': [],
                  'orphan': True, 'drain': bool(drain)})


def _live_count(td: Path) -> int:
    rows = read_jsonl(td / 'live.jsonl')
    return rows[-1].get('i', 0) if rows else 0


_RECOVER_AT: dict = {}


def _baseline_orphan(b) -> str:
    """'scan' / 'inline' when that baseline phase's owner process is gone, else ''."""
    if not b.get('pid') or pid_alive(b['pid'], b.get('pid_ctime')):
        return ''
    if b.get('state') == 'scanning':
        return 'scan'
    if b.get('state') == 'ready' and b.get('inline') in ('pending', 'running'):
        return 'inline'
    return ''


def _claim_baseline(sid) -> str:
    claimed = []

    def fn(s):
        b = s.get('baseline') or {}
        what = _baseline_orphan(b)
        if what:
            s['baseline'] = {**b, 'pid': os.getpid(), 'pid_ctime': process_create_time(os.getpid())}
            claimed.append(what)
    update_session(sid, fn)
    return claimed[0] if claimed else ''


def _recover_unlaunched_delivery(sid, d, t):
    """Reattach a detached request accepted before its runner could launch."""
    if not t.get('delivery_launch') or t.get('runner_pid'):
        return False
    tid = t['id']
    td = d / 'turns' / tid
    if (td / '.executing').exists() or _settlement_stopped(td):
        return False
    with seat_txn(sid, t['seat']) as (_, seat):
        latest = read_json(td / 'turn.json', {})
        if latest.get('status') not in BUSY or _settlement_stopped(td):
            return False
        rt = seat.get('running_turn')
        if rt and rt != tid and _turn_inflight(d, read_json(d / 'turns' / rt / 'turn.json', {})):
            return True
        seat['running_turn'] = tid
        _remove_drained(seat, latest)
    spawn_runner(sid, tid)
    return True


def recover(sid, throttle=0) -> list:
    """Resume unfinished settlement and reclaim dead runners or baseline scanners."""
    now = time.time()
    if throttle and now - _RECOVER_AT.get(sid, 0) < throttle:
        return []
    _RECOVER_AT[sid] = now
    d = sdir(sid)
    out = []
    pending = list(dict.fromkeys(_settling_ids(d)))
    for tid in pending:
        if _resume_settlement(sid, d / 'turns' / tid):
            out.append(tid)
    for t in _busy_turns(d):  # repair the busy index as part of explicit maintenance
        tid = t['id']
        td = d / 'turns' / tid
        stopped = _settlement_stopped(td)
        if tid in pending:
            continue
        if not stopped:
            try:
                if _recover_unlaunched_delivery(sid, d, t):
                    continue
            except BoardError as exc:
                if exc.status != 404:
                    raise
        if not _runner_alive(t) or (stopped and not t.get('runner_pid')):
            _finish_orphan(sid, td, t, 'stopped' if stopped else 'failed',
                           'stopped' if stopped else 'orphaned', drain=not stopped)
            out.append(tid)
    b = load_session(sid).get('baseline') or {}
    what = _claim_baseline(sid) if _baseline_orphan(b) else ''
    if what == 'scan':
        _bg(scan_baseline, sid)
    elif what == 'inline':
        _bg(inline_baseline, sid, int(b.get('inline_step') or 0))
    if out:
        save_state(sid)
    return out


def _origin(sid, trig):
    """(trigger_from, parent_turn, hop) of a turn started now: inside a seat's turn (env) it is that turn's child."""
    caller, ctx = turn_context(sid)
    frm = (trig or {}).get('from') or caller or HUMAN
    if ctx:
        return frm, ctx.get('id'), int(ctx.get('hop') or 0) + 1
    return frm, None, 0


def _new_turn(d: Path, seat: dict, trigger, trigger_from, model=None, effort=None, fresh=False, timeout=None,
              parent_turn=None, hop=0, relay=False, reply_to=None, drained=None, retry_of=None,
              allow_prose=False, delivery_ids=(), delivery_launch=False) -> str:
    """Create turns/<tid>/turn.json (status running) for `seat`; caller holds the seats lock.
    The single place a turn comes into being — user start, queue continuation and relay alike.  It happens under
    the session lock, where archive_session decides: an archived session gets no new turn (409), and a turn being
    created is already visible to the archive's busy check (index entry and turn.json are written inside)."""
    with file_lock(d / '.session.lock'):
        if ((read_json(d / 'session.json', {}) or {}).get('status') or 'active') == 'archived':
            raise BoardError('archived', 409)
        nums = [int(n[2:]) for n in os.listdir(d / 'turns') if n.startswith('t-') and n[2:].isdigit()]
        tid = f't-{max(nums, default=0) + 1}'
        td = d / 'turns' / tid
        if effort is None:
            effort = seat.get('effort')
        if retry_of:
            trigger_reason = 'retry'
        elif relay:
            trigger_reason = 'relay'
        elif drained:
            trigger_reason = 'queue'
        elif trigger_from == HUMAN:
            trigger_reason = 'human'
        else:
            trigger_reason = 'dispatch'
        t = {'id': tid, 'seat': seat['id'], 'harness': seat.get('harness'), 'model': model or seat.get('model'),
             'effort': None if effort == '' else effort, 'trigger': trigger, 'trigger_from': trigger_from or HUMAN,
             'trigger_reason': trigger_reason,
             'reply_to': list(reply_to or [trigger_from or HUMAN]), 'parent_turn': parent_turn,
             'hop': int(hop or 0), 'relay': bool(relay), 'drained': list(drained or []), 'fresh': bool(fresh),
             **({'retry_of': retry_of} if retry_of else {}), **({'allow_prose': True} if allow_prose else {}),
             **({'delivery_ids': list(delivery_ids)} if delivery_ids else {}),
             **({'delivery_launch': True} if delivery_ids and delivery_launch else {}),
             'timeout_sec': timeout, 'mode': None, 'lease_before': seat.get('lease'), 'lease_after': None,
             'pid': None, 'pid_ctime': None, 'runner_pid': None, 'runner_ctime': None, 'started': now_iso(),
             'ended': None, 'status': 'running', 'waiting_on': None, 'exit_code': None, 'usage': None,
             'reply_seq': None, 'images': [], 'steps': [], 'signals': []}
        effect = _SETTLE_EFFECT.get()
        if effect and not getattr(effect, 'delivery_id', None):
            if effect.ctx['turn'].get('retry_of') and drained:
                t['retry_deferred'] = list(drained)
            planned = effect.values.get('child_record')
            if planned:
                prev = d / 'turns' / planned['id']
                observed = read_json(prev / 'turn.json')
                if not observed or all(observed.get(k) == planned[k] for k in ('started', 'trigger', 'seat')):
                    tid, td, t = planned['id'], prev, planned
                    if observed:
                        seat['running_turn'] = tid
                        _remove_drained(seat, t)
                        return tid
            effect.values['child'] = tid
            effect.remember('child_record', t)
        (td / 'out').mkdir(parents=True, exist_ok=True)
        _busy_mark(d, tid, True)
        write_json_atomic(td / 'turn.json', t)
    seat['running_turn'] = tid
    _remove_drained(seat, t)
    return tid


def _distinct_request(item) -> bool:
    return item.get('timeout') is not None or bool(item.get('allow_prose') or item.get('separate'))


def _turn_from_queue(d: Path, seat: dict, explicit=None, detached=False) -> str:
    """Drain the next compatible batch: trigger = last queued seq, overrides = last one given (§8.1).
    The trigger and its causal fields (from, parent_turn, hop, relay, reply_to) always come from the *same* record:
    the explicit call when it names a trigger (or nothing is queued), else the last queued item that carries a
    seq — a later text-less manual continue never lends its origin to someone else's message."""
    original = list(seat.get('queue') or [])
    ex = dict(explicit or {})
    boundary = next((i for i, item in enumerate(original) if _distinct_request(item)), None)
    size = len(original) if boundary is None else max(1, boundary)
    q, rest = original[:size], original[size:]
    if q and (rest or boundary == 0 or ('seq' in ex and _distinct_request(ex))):
        if 'seq' in ex:
            rest.append(ex)
            detached = True
            ex = {}
        else:
            ex = {'delivery_id': ex['delivery_id']} if ex.get('delivery_id') else {}
    seat['queue'] = rest
    opts = {k: next((i[k] for i in reversed(q) if i.get(k) is not None and (k == 'effort' or i[k] != '')), None)
            for k in ('model', 'effort', 'fresh')}
    if ex.get('trigger') is not None or not q:
        src, trig = ex, ex.get('trigger')
    else:
        src = next((i for i in reversed(q) if i.get('seq') is not None), q[-1])
        trig = src.get('seq')
    try:
        return _create_from(d, seat, q, ex, opts, src, trig, detached)
    except BoardError:
        seat['queue'] = original  # nothing was created (archived): the queue is as it was
        raise


def _create_from(d, seat, q, ex, opts, src, trig, detached=False) -> str:
    effort = ex.get('effort')
    ids = [item['delivery_id'] for item in [*q, ex] if item.get('delivery_id')]
    return _new_turn(d, seat, trig, src.get('from'), model=ex.get('model') or opts['model'],
                     effort=opts['effort'] if effort is None else effort, fresh=bool(ex.get('fresh') or opts['fresh']),
                     timeout=ex.get('timeout') if ex.get('timeout') is not None else src.get('timeout'),
                     parent_turn=src.get('parent_turn'), hop=src.get('hop') or 0,
                     relay=bool(src.get('relay')), reply_to=src.get('reply_to'), retry_of=src.get('retry_of'),
                     drained=[i['seq'] for i in q if i.get('seq') is not None],
                     allow_prose=bool(ex.get('allow_prose') or src.get('allow_prose')), delivery_ids=ids,
                     delivery_launch=detached)


def _remove_drained(seat, turn):
    seqs = set(turn.get('drained') or [])
    deliveries = set(turn.get('delivery_ids') or [])
    seat['queue'] = [item for item in seat.get('queue') or []
                     if item.get('seq') not in seqs and item.get('delivery_id') not in deliveries]
    if receipts := seat.get('delivery_receipts'):
        for delivery_id in deliveries:
            receipts.pop(delivery_id, None)
        if not receipts:
            seat.pop('delivery_receipts')


def _delivery_receiver(d, seat, delivery_id, trigger=None):
    """Resolve a request against receiver-owned turns, queue items and retained queue receipts."""
    if delivery_id is None and trigger is None:
        return None, None

    def matches(item):
        return item.get('delivery_id') == delivery_id if delivery_id else item.get('seq') == trigger

    queued = next((item for item in seat.get('queue') or [] if matches(item)), None)
    prior_injection = None
    for t in reversed(list_turns(d, limit=10**9)):
        if t.get('seat') != seat['id']:
            continue
        if delivery_id in (t.get('delivery_ids') or []) or (
                not delivery_id and (t.get('trigger') == trigger or trigger in (t.get('drained') or []))):
            return 'turn', t
        if queued is None and prior_injection is None:
            injected = next((item for item in read_jsonl(d / 'turns' / t['id'] / 'inbox.jsonl') if matches(item)), None)
            if injected:
                if _turn_inflight(d, t) or (t.get('status') == 'done' and 'no_reply' not in (t.get('signals') or [])
                                             and injected['seq'] in (t.get('injected') or [])):
                    return 'injected', t
                prior_injection = injected
    if queued is not None:
        return 'queued', queued
    receipt = (seat.get('delivery_receipts') or {}).get(delivery_id)
    if receipt is None and delivery_id and prior_injection:
        receipt = {'queued': True, 'seat': seat['id'], 'trigger': prior_injection['seq'], 'delivery_id': delivery_id}
    return ('cleared', receipt) if receipt is not None else (None, None)


def _queue_receipt(seat, item, persist=True):
    result = {'queued': True, 'seat': seat['id'], 'trigger': item.get('seq')}
    if item.get('delivery_id'):
        result['delivery_id'] = item['delivery_id']
        if persist:
            seat.setdefault('delivery_receipts', {})[item['delivery_id']] = result
    return result


def wait_for_delivery(sid, seat_id, submission):
    """Wait through queue drain and turn settlement for the receiver of this submission."""
    if not submission.get('queued'):
        return submission
    d = sdir(sid)
    _, caller = turn_context(sid)
    while True:
        with file_lock(d / '.seats.lock'):
            seat = get_seat(sid, seat_id)
            kind, item = _delivery_receiver(d, seat, submission.get('delivery_id'), submission.get('trigger'))
            if caller and caller.get('status') in BUSY and caller['seat'] == seat_id:
                raise BoardError('cannot wait for a delivery to the calling turn or its own queue', 409)
            if kind in ('turn', 'injected'):
                if not _turn_inflight(d, item):
                    return item
            elif kind != 'queued':
                raise BoardError('the queued request no longer has a receiver', 409)
            elif not seat.get('running_turn'):
                raise BoardError('the request is queued for manual continuation', 409)
        recover(sid, throttle=1)
        time.sleep(0.1)


def start_turn(sid, seat_id, text=None, model=None, effort=None, fresh=False, trigger=None, detach=False,
               timeout=None, refs=None, from_=None, parent_turn=None, hop=None, relay=False, reply_to=None,
               internal=False, re_=None, retry_of=None, allow_prose=False, delivery_id=None, separate=False,
               before_accept=None) -> dict:
    """Start a turn, or — when the seat is busy — queue the trigger and return {queued:true, seat, trigger}.
    allow_prose: a receipt seat (8.20) may answer this one turn in free text, marked untrusted.
    reply_to without relay: where the reply goes (a retry answers whoever the failed turn answered).
    before_accept checks source eligibility under the seat lock, after looking for an existing receipt."""
    d = sdir(sid)
    effect = _SETTLE_EFFECT.get()
    file_delivery = getattr(effect, 'delivery_id', None)
    if not internal and not file_delivery:
        check_active(sid)
        if text or refs or re_ is not None:
            _refuse_receipt_prose(sid)  # a receipt seat does not message other seats either (8.20)
    recover(sid)
    if not detach:
        _refuse_self_wait(sid, seat_id)
    queued, tid = None, None
    if file_delivery:
        delivery_id = delivery_id or f'{file_delivery}:{seat_id}'
    elif getattr(effect, 'name', '').startswith('act_'):
        delivery_id = delivery_id or f"action:{effect.ctx['td'].name}:{effect.name}:{seat_id}"
    with seat_txn(sid, seat_id) as (_, seat):
        if delivery_id:
            received, item = _delivery_receiver(d, seat, delivery_id)
            if received == 'turn':
                if not seat.get('running_turn') and _turn_inflight(d, item):
                    seat['running_turn'] = item['id']
                _remove_drained(seat, item)
                return item
            if received == 'queued':
                return _queue_receipt(seat, item)
            if received == 'cleared':
                return item
            if received == 'injected':
                matching = next(i for i in read_jsonl(d / 'turns' / item['id'] / 'inbox.jsonl')
                                if i.get('delivery_id') == delivery_id)
                return {**_queue_receipt(seat, matching, persist=False), 'injected': True, 'turn': item['id']}
        if file_delivery:
            check_active(sid)
            if text or refs or re_ is not None:
                _refuse_receipt_prose(sid)
        # Older effects have trigger reservations but no delivery ID on the receiver.
        if effect and not file_delivery and effect.values.get('delivery'):
            planned_entry = effect.values.get('entry_0')
            legacy_trigger = trigger
            if planned_entry and planned_entry in load_entries(d):
                legacy_trigger = planned_entry['seq']
            kind, receiver = _delivery_receiver(d, seat, None, legacy_trigger)
            if kind == 'turn':
                _remove_drained(seat, receiver)
                return receiver
            if kind in ('queued', 'injected'):
                receipt = {'queued': True, 'seat': seat_id, 'trigger': legacy_trigger}
                if kind == 'injected':
                    receipt.update(injected=True, turn=receiver['id'])
                return receipt
        effect = effect if not file_delivery else None
        planned = effect.values.get('child_record') if effect else None
        child = read_json(d / 'turns' / planned['id'] / 'turn.json') if planned else None
        if child and not all(child.get(k) == planned[k] for k in ('started', 'trigger', 'seat')):
            child = None
        if not file_delivery and not child:
            _check_settlement_dispatch(d)
        if before_accept:
            before_accept()
        if text or refs or re_ is not None:
            rows = load_entries(d)
            prior = next((e for e in reversed(rows) if e.get('delivery_id') == delivery_id), None) if delivery_id else None
            if prior:
                trigger = prior['seq']
            else:
                trigger = append_entry(sid, {'from': from_ or _caller(sid), 'to': [seat_id], 're': re_, 'text': text,
                                             'refs': refs or [], **({'delivery_id': delivery_id} if delivery_id else {})})['seq']
        trig = next((e for e in load_entries(d) if e['seq'] == trigger), None) if trigger else None
        frm, p_turn, p_hop = _origin(sid, trig)
        if hop is None:
            parent_turn, hop = p_turn, p_hop
        rt = seat.get('running_turn')
        cur = (read_json(d / 'turns' / rt / 'turn.json', {}) or {}) if rt else {}
        item = {'seq': trigger, 'from': frm, 'ts': now_iso(), 'hop': hop, 'parent_turn': parent_turn,
                **({'model': model} if model else {}), **({'effort': effort} if effort is not None else {}),
                **({'fresh': True} if fresh else {}), **({'relay': True} if relay else {}),
                **({'reply_to': reply_to} if reply_to else {}), **({'retry_of': retry_of} if retry_of else {}),
                **({'allow_prose': True} if allow_prose else {}),
                **({'timeout': timeout} if timeout is not None else {}),
                **({'separate': True} if separate or reply_to else {}),
                **({'delivery_id': delivery_id} if delivery_id else {})}
        if child:
            tid = child['id']
            if not rt and child.get('status') in BUSY:
                seat['running_turn'] = tid
            _remove_drained(seat, child)
        elif rt and _turn_inflight(d, cur):
            if effect:
                effect.remember('delivery', rt)
            same_way = not reply_to or list(reply_to) == list(cur.get('reply_to') or [cur.get('trigger_from') or HUMAN])
            if (cur.get('status') in BUSY and not cur.get('retry_of') and same_way and not _distinct_request(item)
                    and try_inject(d, rt, item, trig)):
                queued = {**_queue_receipt(seat, item, persist=False), 'injected': True, 'turn': rt}
            else:
                seat.setdefault('queue', []).append(item)
                queued = _queue_receipt(seat, item)
        else:
            if trigger is not None or not seat.get('queue'):
                explicit = {**item, 'trigger': trigger}
            else:  # manual continue: the queue supplies trigger and origin, the call may still override options
                explicit = {'timeout': timeout, 'model': model, 'effort': effort, 'fresh': fresh,
                            **({'allow_prose': True} if allow_prose else {}),
                            **({'delivery_id': delivery_id} if delivery_id else {})}
            tid = _turn_from_queue(d, seat, explicit, detached=detach)
            if explicit in seat['queue']:
                queued = _queue_receipt(seat, item)
    save_state(sid)
    if tid and (detach or queued):
        spawn_runner(sid, tid)
    if queued:
        return queued
    if detach:
        return read_json(d / 'turns' / tid / 'turn.json', {})
    return execute_turn(sid, tid)


def _planned_cwd(sid, seat):
    """The cwd a turn of `seat` would lock, without creating anything; None when it would get a worktree of its
    own that does not exist yet (a lock nobody can be holding)."""
    cwd = norm_path(seat.get('cwd') or load_session(sid).get('cwd') or os.getcwd())
    if not seat.get('worktree'):
        return cwd
    wt = seat.get('worktree_dir')
    if wt and os.path.isdir(wt):
        top = git_toplevel(cwd)
        rel = os.path.relpath(cwd, top) if top else '.'
        return norm_path(os.path.join(wt, rel)) if rel != '.' else norm_path(wt)
    return None if git_toplevel(cwd) else cwd


def _refuse_self_wait(sid, seat_id) -> None:
    """A synchronous run issued from inside a turn blocks that turn until the child ends.  If the child needs the
    workspace write lock the calling turn itself holds, neither can ever move: refuse instead of hanging."""
    caller, ctx = turn_context(sid)
    if not ctx or ctx.get('status') not in BUSY:
        return
    if caller == seat_id:
        raise BoardError('a synchronous run cannot wait for the calling seat; use --detach', 409)
    seat = get_seat(sid, seat_id)
    if not needs_ws_lock(load_adapters().get(seat.get('harness')) or {}, seat):
        return
    cwd = _planned_cwd(sid, seat)
    scope = workspace_lock_scope(cwd, workspace_dirs(cwd, seat))
    if ws_holder(scope, {'session': sid, 'turn': ctx.get('id')}):
        raise BoardError('a synchronous run would wait for the workspace write lock held by the calling turn; '
                         'run it without --wait (the reply is relayed back when it ends)', 409,
                         waiting_on={'cwd': cwd, 'turn': ctx.get('id'), 'seat': caller})


def spawn_detached(args, log_path):
    """`python board.py <args>` as an independent process (survives the caller and its console)."""
    # a process started from inside a seat's turn must not inherit that turn's identity
    env = {k: v for k, v in os.environ.items() if k not in _RUNNER_ENV_DROP}
    env.update(HARNESS_HUB_DIR=str(hub()), PYTHONIOENCODING='utf-8')
    flags = (_NO_WINDOW | 0x00000200) if IS_WIN else 0  # CREATE_NEW_PROCESS_GROUP: survives the caller's console
    with open(log_path, 'ab') as log:
        for extra in ((0x01000000,) if IS_WIN else ()) + (0,):  # try CREATE_BREAKAWAY_FROM_JOB first
            try:
                return subprocess.Popen([sys.executable, str(ROOT / 'board.py'), *args], cwd=str(ROOT),
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env,
                                        creationflags=flags | extra, start_new_session=not IS_WIN)
            except OSError:
                if not extra:
                    raise


def spawn_runner(sid, tid) -> None:
    td = sdir(sid) / 'turns' / tid
    with file_lock(td / '.launch.lock'):
        turn = read_json(td / 'turn.json', {})
        if turn.get('status') not in BUSY or turn.get('runner_pid'):
            return
        p = spawn_detached(['_exec', sid, tid], td / 'runner.log')
        update_turn(td, runner_pid=p.pid, runner_ctime=process_create_time(p.pid))


# ---- workspace write locks (§8.8): one per checkout or non-git cwd, across sessions, FIFO

