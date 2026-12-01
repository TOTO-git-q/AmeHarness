# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
SID_RX = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$')
SEAT_RX = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$')
SESSION_FACTS = ('id', 'created', 'status', 'archived_at', 'baseline', 'lead_handoff')  # kernel-owned
SESSION_COPIED = ('trust', 'probe', 'prompt', 'auto')  # copied from defaults at creation


def sessions_dir() -> Path:
    return hub() / 'sessions'


def sdir(sid) -> Path:
    if not sid or not SID_RX.match(str(sid)):
        raise BoardError(f'bad session id {sid!r}', 400)
    p = sessions_dir() / str(sid)
    if not _file_present(p / 'session.json'):
        raise BoardError(f'no such session {sid}', 404)
    return p


def _file_present(path, patience: float = 1.0) -> bool:
    """is_file that rides out a concurrent atomic replace: an absent name answers at once (a replace never removes
    the name), any other stat error (Windows: delete pending / access denied mid-replace) is retried briefly."""
    deadline = time.monotonic() + patience
    while True:
        try:
            return _stat.S_ISREG(os.stat(path).st_mode)
        except FileNotFoundError:
            return False
        except OSError:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.01)


def load_session(sid) -> dict:
    return read_json(sdir(sid) / 'session.json', {})


def session_ref(ref=None) -> str:
    ref = ref or os.environ.get('HARNESS_BOARD_SESSION')
    if not ref:
        raise BoardError('no session given (use --session or HARNESS_BOARD_SESSION)')
    return ref


def update_session(sid, fn) -> dict:
    d = sdir(sid)
    with file_lock(d / '.session.lock'):
        sess = load_session(sid)
        fn(sess)
        write_json_atomic(d / 'session.json', sess)
    return sess


def check_active(sid) -> None:
    """Every mutating entry point calls this: an archived session is read-only (§8.4)."""
    if (load_session(sid).get('status') or 'active') == 'archived':
        raise BoardError('archived', 409)


def create_session(title='', cwd=None, roots=None, sid=None, background=False, inline='sync') -> dict:
    """background=True (serve): returns at once, the baseline runs on a thread.  Otherwise the stat-only phase runs
    here and the small-file phase per `inline` ('sync' | 'detach' = separate process, used by CLI init)."""
    cwd = norm_path(cwd or os.getcwd())
    roots = [norm_path(r) for r in (roots or [cwd])]
    stamp = _dt.datetime.now().strftime('%Y%m%d-%H%M%S')
    sid = sid or f's-{stamp}-{uuid.uuid4().hex[:4]}'
    if not SID_RX.match(sid):
        raise BoardError(f'bad session id {sid!r}')
    d = sessions_dir() / sid
    if (d / 'session.json').exists():
        raise BoardError(f'session {sid} exists', 409)
    for sub in ('turns', 'blobs', 'inbox'):
        (d / sub).mkdir(parents=True, exist_ok=True)
    dfl = load_defaults()
    sess = {'id': sid, 'title': title or sid, 'cwd': cwd, 'roots': roots, 'lead': None, 'created': now_iso(),
            'status': 'active', 'archived_at': None, 'targets': [],
            **{k: deep_copy(dfl[k]) for k in SESSION_COPIED if k in dfl},
            'baseline': {'state': 'scanning', 'files': 0, 'bytes': 0, 'stored_bytes': 0,
                         'pid': os.getpid(), 'pid_ctime': process_create_time(os.getpid())}}
    sess.setdefault('trust', [HUMAN])
    write_json_atomic(d / 'session.json', sess)
    write_json_atomic(d / 'seats.json', {'seats': []})
    write_json_atomic(d / 'busy.json', {'turns': []})
    (d / 'log.jsonl').touch()
    save_state(sid)
    if background:
        _bg(scan_baseline, sid)
    else:
        scan_baseline(sid, inline=inline)
    return load_session(sid)


def list_sessions() -> list:
    """Cheap: session.json + state.json per session, never the turn files."""
    out = []
    base = sessions_dir()
    if not base.is_dir():
        return out
    for d in base.iterdir():
        if d.name.startswith('.') or not d.is_dir():  # .deleting-* while a delete is in flight
            continue
        s = read_json(d / 'session.json')
        if not isinstance(s, dict):
            continue
        st = read_json(d / 'state.json', {}) or {}
        v = {k: s.get(k) for k in ('id', 'title', 'cwd', 'roots', 'lead', 'created')}
        v.update(status=s.get('status') or 'active', archived_at=s.get('archived_at'), last_ts=st.get('last_ts'),
                 seats=len(st.get('seats') or []),
                 running=sum(1 for t in st.get('turns') or [] if t.get('status') in ('running', 'queued')),
                 open_asks=sum(1 for a in st.get('asks') or [] if a.get('state') == 'open'),
                 steps=(st['steps_head'] + 1) if isinstance(st.get('steps_head'), int) else 0)
        out.append(v)
    out.sort(key=lambda s: str(s.get('created') or ''), reverse=True)
    return out


def patch_session(sid, patch: dict) -> dict:
    check_active(sid)
    old_roots = []

    def fn(sess):
        old_roots.extend(sess.get('roots') or [])
        clean = {k: v for k, v in (patch or {}).items() if k not in SESSION_FACTS}
        if clean.get('roots') is not None:
            clean['roots'] = [norm_path(r) for r in clean['roots']]
        if clean.get('cwd'):
            clean['cwd'] = norm_path(clean['cwd'])
        if clean.get('lead') and sess.get('lead') and clean['lead'] != sess['lead']:
            src = next((s for s in load_seats(sdir(sid)) if s['id'] == sess['lead']), {})
            source_cwd = src.get('worktree_dir') or src.get('cwd') or sess.get('cwd')
            sess['lead_handoff'] = {**new_handoff(sid, sess['lead'], source_cwd), 'to': clean['lead']}
        elif 'lead' in clean and clean['lead'] != sess.get('lead'):
            sess.pop('lead_handoff', None)
        sess.update(_merge_over(sess, clean))
        sess.update({k: None for k, v in clean.items() if v is None})  # top level: null means "set to null"
    sess = update_session(sid, fn)
    added = [r for r in sess.get('roots') or [] if path_key(r) not in {path_key(o) for o in old_roots}]
    if added:  # a new root gets its own stat-only baseline step
        scan_baseline(sid, roots=added, label='add root')
    save_state(sid)
    return load_session(sid)


def archive_session(sid, stop_=False) -> dict:
    """The busy check and the status write happen under the session lock — the same lock every new turn is created
    under (_new_turn refuses once the status says archived), so no turn can appear in an archived session: not a
    concurrent start, not a queue continuation, not a relay."""
    d = sdir(sid)
    deadline = time.monotonic() + 60
    while True:
        with file_lock(d / '.session.lock'):
            busy = _busy_turns(d)
            if not busy:
                sess = load_session(sid)
                sess.update(status='archived', archived_at=now_iso())
                write_json_atomic(d / 'session.json', sess)
                break
        ids = [t['id'] for t in busy]
        if not stop_:
            raise BoardError('session has running or queued turns', 409, running=ids)
        if time.monotonic() > deadline:
            raise BoardError('turns did not stop in time; try again', 409, running=ids)
        for t in busy:
            stop(sid, tid=t['id'])
    save_state(sid)
    return sess


def unarchive_session(sid) -> dict:
    sess = update_session(sid, lambda s: s.update(status='active', archived_at=None))
    save_state(sid)
    return sess


def delete_session(sid, confirm) -> dict:
    d = sdir(sid)
    if str(confirm or '') != str(sid):
        raise BoardError('confirm must equal the session id', 400)
    sess = load_session(sid)
    killed = []
    for t in _busy_turns(d):
        # kill first: a stop flag seen first would let the runner close and exit on its own, racing our kill
        for pk, ck in (('runner_pid', 'runner_ctime'), ('pid', 'pid_ctime')):  # exact PID + creation time only
            if t.get(pk) and kill_tree(t[pk], t.get(ck)):
                killed.append(int(t[pk]))
        with contextlib.suppress(OSError):
            (d / 'turns' / t['id'] / 'stop').touch()
    ws_release_session(sid)
    seats = load_seats(d)
    for s in seats:
        _drop_seat_worktree(sid, d, s)
    tomb = {'id': sid, 'title': sess.get('title'), 'cwd': sess.get('cwd'), 'created': sess.get('created'),
            'deleted': now_iso(),
            'seats': [{'id': s.get('id'), 'harness': s.get('harness'),
                       'handles': [x for x in [(s.get('lease') or {}).get('handle')] +
                                   [p.get('handle') for p in s.get('past_leases') or []] if x]} for s in seats]}
    hub().mkdir(parents=True, exist_ok=True)
    with file_lock(hub() / '.trash.lock'):
        append_jsonl(hub() / 'trash.jsonl', tomb)
    gone = d.with_name(f'.deleting-{sid}-{uuid.uuid4().hex[:6]}')
    for _ in range(100):  # dying processes may hold handles for a moment (Windows)
        try:
            os.replace(d, gone)
            break
        except OSError:
            time.sleep(0.1)
    else:
        raise BoardError('session directory is busy; try again', 503)
    for _ in range(100):
        shutil.rmtree(gone, ignore_errors=True)
        if not gone.exists():
            break
        time.sleep(0.1)
    with _ECACHE_LOCK:
        _ECACHE.pop(str(d / 'log.jsonl'), None)
    _RECOVER_AT.pop(sid, None)
    return {'deleted': sid, 'killed': killed, 'tombstone': tomb}


# ----------------------------------------------------------------------------------------------------------------------
# the log: append-only entries, reduced to pins / asks / worklog / proposals / notes

