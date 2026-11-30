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


def recover(sid, throttle=0) -> list:
    """Reclaim turns left running/queued by a dead runner (crash, reboot): kill the exact harness PID tree if it
    survived, drop its workspace lock, and — the turn counts as failed, not as a manual stop — let the seat's queue
    continue into its next turn.  Restart a baseline scan whose scanner died."""
    now = time.time()
    if throttle and now - _RECOVER_AT.get(sid, 0) < throttle:
        return []
    _RECOVER_AT[sid] = now
    d = sdir(sid)
    out = []
    pending = (read_json(d / 'settling.json', {}) or {}).get('turns', [])
    for tid in pending:
        td = d / 'turns' / tid
        if str(td) in _SETTLING.get():
            continue
        # Another recovery pass (or the runner) may still own this settlement.
        try:
            with file_lock(td / '.settle.lock', timeout=0):
                rec = read_json(td / 'settle.json', strict=True)
                if rec and rec['done'] == list(SETTLE_STEPS):
                    _settling_index(d, tid, False)
                elif rec:
                    _settle_run(sid, td, rec)
                    out.append(tid)
        except BoardError as exc:
            if 'timed out waiting for lock' not in str(exc):
                raise
    for t in _busy_turns(d):  # only turns that may still be alive, never every turn.json
        if t['id'] not in pending and not _runner_alive(t):
            _finish_orphan(sid, d / 'turns' / t['id'], t, 'failed', 'orphaned', drain=True)
            out.append(t['id'])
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
              allow_prose=False) -> str:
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
             'timeout_sec': timeout, 'mode': None, 'lease_before': seat.get('lease'), 'lease_after': None,
             'pid': None, 'pid_ctime': None, 'runner_pid': None, 'runner_ctime': None, 'started': now_iso(),
             'ended': None, 'status': 'running', 'waiting_on': None, 'exit_code': None, 'usage': None,
             'reply_seq': None, 'images': [], 'steps': [], 'signals': []}
        effect = _SETTLE_EFFECT.get()
        if effect:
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
                        return tid
            effect.values['child'] = tid
            effect.remember('child_record', t)
        (td / 'out').mkdir(parents=True, exist_ok=True)
        _busy_mark(d, tid, True)
        write_json_atomic(td / 'turn.json', t)
    seat['running_turn'] = tid
    return tid


def _turn_from_queue(d: Path, seat: dict, explicit=None) -> str:
    """Drain seat.queue into one new turn: trigger = last queued seq, overrides = last one given (§8.1).
    The trigger and its causal fields (from, parent_turn, hop, relay, reply_to) always come from the *same* record:
    the explicit call when it names a trigger (or nothing is queued), else the last queued item that carries a
    seq — a later text-less manual continue never lends its origin to someone else's message."""
    q, seat['queue'] = list(seat.get('queue') or []), []
    ex = dict(explicit or {})
    opts = {k: next((i[k] for i in reversed(q) if i.get(k) is not None and (k == 'effort' or i[k] != '')), None)
            for k in ('model', 'effort', 'fresh')}
    if ex.get('trigger') is not None or not q:
        src, trig = ex, ex.get('trigger')
    else:
        src = next((i for i in reversed(q) if i.get('seq') is not None), q[-1])
        trig = src.get('seq')
    try:
        return _create_from(d, seat, q, ex, opts, src, trig)
    except BoardError:
        seat['queue'] = q  # nothing was created (archived): the queue is as it was
        raise


def _create_from(d, seat, q, ex, opts, src, trig) -> str:
    effort = ex.get('effort')
    return _new_turn(d, seat, trig, src.get('from'), model=ex.get('model') or opts['model'],
                     effort=opts['effort'] if effort is None else effort, fresh=bool(ex.get('fresh') or opts['fresh']),
                     timeout=ex.get('timeout'), parent_turn=src.get('parent_turn'), hop=src.get('hop') or 0,
                     relay=bool(src.get('relay')), reply_to=src.get('reply_to'), retry_of=src.get('retry_of'),
                     drained=[i['seq'] for i in q if i.get('seq') is not None],
                     allow_prose=bool(ex.get('allow_prose') or src.get('allow_prose')))


def start_turn(sid, seat_id, text=None, model=None, effort=None, fresh=False, trigger=None, detach=False,
               timeout=None, refs=None, from_=None, parent_turn=None, hop=None, relay=False, reply_to=None,
               internal=False, re_=None, retry_of=None, allow_prose=False) -> dict:
    """Start a turn, or — when the seat is busy — queue the trigger and return {queued:true, seat, trigger}.
    allow_prose: a receipt seat (8.20) may answer this one turn in free text, marked untrusted.
    reply_to without relay: where the reply goes (a retry answers whoever the failed turn answered)."""
    d = sdir(sid)
    if not internal:
        check_active(sid)
        if text:
            _refuse_receipt_prose(sid)  # a receipt seat does not message other seats either (8.20)
    recover(sid)
    if not detach:
        _refuse_self_wait(sid, seat_id)
    queued, tid = None, None
    with seat_txn(sid, seat_id) as (_, seat):
        if text:
            trigger = append_entry(sid, {'from': from_ or _caller(sid), 'to': [seat_id], 're': re_, 'text': text,
                                         'refs': refs or []})['seq']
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
                **({'allow_prose': True} if allow_prose else {})}
        effect = _SETTLE_EFFECT.get()
        if effect and effect.values.get('delivery') and trigger:
            # A crash after queuing or draining this request must not dispatch it a second time.
            if any(i.get('seq') == trigger for i in seat.get('queue') or []):
                return {'queued': True, 'seat': seat_id, 'trigger': trigger}
            delivered_to = effect.values['delivery']
            if any(i.get('seq') == trigger for i in read_jsonl(d / 'turns' / delivered_to / 'inbox.jsonl')):
                return {'queued': True, 'seat': seat_id, 'turn': delivered_to, 'trigger': trigger}
            if any(trigger in old.get('drained', []) or old.get('trigger') == trigger
                   for old in list_turns(d, limit=10**9) if old.get('seat') == seat_id):
                return {'queued': True, 'seat': seat_id, 'trigger': trigger}
        planned = effect.values.get('child_record') if effect else None
        child = read_json(d / 'turns' / planned['id'] / 'turn.json') if planned else None
        if child and all(child.get(k) == planned[k] for k in ('started', 'trigger', 'seat')):
            tid = child['id']
            if not rt and child.get('status') in BUSY:
                seat['running_turn'] = tid
            drained = set(child.get('drained') or [])
            seat['queue'] = [i for i in seat.get('queue') or [] if i.get('seq') not in drained]
        elif rt and (cur.get('status') in BUSY or rt in (read_json(d / 'settling.json', {}) or {}).get('turns', [])):
            if effect:
                effect.remember('delivery', rt)
            same_way = not reply_to or list(reply_to) == list(cur.get('reply_to') or [cur.get('trigger_from') or HUMAN])
            if cur.get('status') in BUSY and not cur.get('retry_of') and same_way and try_inject(d, rt, item, trig):  # the running CLI reads it now (§8.16)
                queued = {'queued': True, 'injected': True, 'seat': seat_id, 'trigger': trigger, 'turn': rt}
            else:
                seat.setdefault('queue', []).append(item)
                queued = {'queued': True, 'seat': seat_id, 'trigger': trigger}
        else:
            if trigger is not None or not seat.get('queue'):
                explicit = {**item, 'trigger': trigger, 'timeout': timeout}
            else:  # manual continue: the queue supplies trigger and origin, the call may still override options
                explicit = {'timeout': timeout, 'model': model, 'effort': effort, 'fresh': fresh,
                            **({'allow_prose': True} if allow_prose else {})}
            tid = _turn_from_queue(d, seat, explicit)
    save_state(sid)
    if queued:
        return queued
    if detach:
        spawn_runner(sid, tid)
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
    seat = get_seat(sid, seat_id)
    if not needs_ws_lock(load_adapters().get(seat.get('harness')) or {}, seat):
        return
    cwd = _planned_cwd(sid, seat)
    if cwd is None:
        return
    holder = (read_json(_ws_file(_workspace_key(cwd)), {}) or {}).get('holder')
    if _same(holder, {'session': sid, 'turn': ctx.get('id')}):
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

