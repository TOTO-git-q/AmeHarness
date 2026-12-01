# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def _ws_dir() -> Path:
    return hub() / 'locks'


def ws_key(cwd) -> str:
    return _nkey(norm_path(os.path.realpath(str(cwd))))


def _workspace_key(cwd) -> str:
    return ws_key(git_toplevel(cwd) or cwd)


def _ws_file(key) -> Path:
    return _ws_dir() / (hashlib.sha1(key.encode('utf-8')).hexdigest()[:20] + '.json')


def _same(a, b) -> bool:
    return bool(a and b) and a.get('session') == b.get('session') and a.get('turn') == b.get('turn')


def workspace_dirs(cwd, seat):
    return list(dict.fromkeys(norm_path(p) for p in [cwd, *(seat.get('add_dirs') or [])] if p))


def workspace_lock_scope(cwd, dirs=()):
    # The primary checkout shares Git metadata even when a turn starts in a subdirectory.
    primary = [_workspace_key(cwd)] if cwd else []
    return sorted(set(primary + [ws_key(p) for p in dirs]))


def _ws_scope(doc, row):
    if row.get('scope'):
        return row['scope']
    cwd = row.get('cwd') or doc.get('cwd')
    return [_workspace_key(cwd)] if cwd else []  # saved legacy locks


def _ws_overlap(a, b):
    return any(under_norm(left, right) or under_norm(right, left) for left in a for right in b)


def _ws_live(row):
    return bool(row and pid_alive(row.get('pid'), row.get('pid_ctime')))


def _ws_docs():
    return {p: read_json(p, {}) or {} for p in _ws_all()}


def _ws_blocker(docs, scope, identity=None):
    for doc in docs.values():
        holder = doc.get('holder')
        if (_ws_live(holder) and (identity is None or _same(holder, identity))
                and _ws_overlap(scope, _ws_scope(doc, holder))):
            return holder
    return None


def ws_holder(scope, identity):
    if not _ws_dir().is_dir():
        return None
    with file_lock(_ws_dir() / '.guard.lock'):
        return _ws_blocker(_ws_docs(), scope, identity)


def _ws_queue_order(w):
    return w.get('queued_ns', 0), w.get('session') or '', w.get('turn') or ''


def workspace_waiting_on(row):
    return {k: v for k, v in row.items() if k not in ('scope', 'queued_ns')}


def ws_try(key, me: dict, scope=None):
    """Acquire every overlapping write scope together, or queue without holding any of them."""
    f = _ws_file(key)
    scope = scope or [key]
    with file_lock(_ws_dir() / '.guard.lock'):
        docs = _ws_docs()
        doc = docs.get(f) or {}
        holder = doc.get('holder')
        if not _ws_live(holder):
            holder = None
        if _same(holder, me):
            return True, None
        waiters = [w for w in doc.get('waiters') or [] if _ws_live(w)]
        prior = next((w for w in waiters if _same(w, me)), None)
        queued_ns = prior.get('queued_ns', 0) if prior else time.time_ns()
        me = {**me, 'scope': scope, 'queued_ns': queued_ns}
        waiters = [w for w in waiters if not _same(w, me)]
        blocker = holder or _ws_blocker(docs, scope)
        if blocker is None:
            earlier = (w for other in docs.values() for w in other.get('waiters') or []
                       if not _same(w, me) and _ws_queue_order(w) < _ws_queue_order(me)
                       and _ws_live(w) and _ws_overlap(scope, _ws_scope(other, w)))
            blocker = min(earlier, key=_ws_queue_order, default=None)
        if blocker is None:
            write_json_atomic(f, {'cwd': me.get('cwd'), 'holder': me, 'waiters': waiters})
            return True, None
        write_json_atomic(f, {'cwd': me.get('cwd'), 'holder': holder, 'waiters': [*waiters, me]})
        return False, blocker


def _ws_edit(pred_files, fn) -> None:
    if not _ws_dir().is_dir():
        return
    with file_lock(_ws_dir() / '.guard.lock'):
        for f in pred_files():
            doc = read_json(f, {}) or {}
            fn(doc)
            if not doc.get('holder') and not doc.get('waiters'):
                with contextlib.suppress(OSError):
                    os.remove(f)
            else:
                write_json_atomic(f, doc)


def ws_release(key, sid, tid) -> None:
    me = {'session': sid, 'turn': tid}

    def fn(doc):
        if _same(doc.get('holder'), me):
            doc['holder'] = None
        doc['waiters'] = [w for w in doc.get('waiters') or [] if not _same(w, me)]
    _ws_edit(lambda: [f for f in [_ws_file(key)] if f.exists()], fn)


def _ws_all():
    return sorted(_ws_dir().glob('*.json'))


def ws_release_turn(sid, tid) -> None:
    me = {'session': sid, 'turn': tid}

    def fn(doc):
        if _same(doc.get('holder'), me):
            doc['holder'] = None
        doc['waiters'] = [w for w in doc.get('waiters') or [] if not _same(w, me)]
    _ws_edit(_ws_all, fn)


def ws_release_session(sid) -> None:
    def fn(doc):
        if (doc.get('holder') or {}).get('session') == sid:
            doc['holder'] = None
        doc['waiters'] = [w for w in doc.get('waiters') or [] if w.get('session') != sid]
    _ws_edit(_ws_all, fn)


def wait_ws_lock(sid, td: Path, tid, seat_id, cwd, live, dirs=()):
    """Block (polling) until this turn holds all its write scopes.  While waiting the turn is 'queued' with
    waiting_on; a stop request cancels.  Returns the lock key, or None when stopped."""
    key = _workspace_key(cwd)
    scope = workspace_lock_scope(cwd, dirs)
    me = {'session': sid, 'turn': tid, 'seat': seat_id, 'pid': os.getpid(),
          'pid_ctime': process_create_time(os.getpid()), 'cwd': norm_path(cwd), 'ts': now_iso()}
    poll = float(dflt('turn', 'lock_poll_sec', 0.5))
    waiting = None
    while not (td / 'stop').exists():
        ok, other = ws_try(key, me, scope)
        if ok:
            if waiting is not None:
                update_turn(td, status='running', waiting_on=None)
                save_state(sid)
            return key
        blocked = _ws_scope({}, other)
        waiting_dir = cwd
        if not _ws_overlap([key], blocked):
            waiting_dir = next((p for p in dirs if _ws_overlap([ws_key(p)], blocked)), cwd)
        w = {'cwd': norm_path(waiting_dir), 'session': other.get('session'), 'turn': other.get('turn'),
             'seat': other.get('seat')}
        if w != waiting:
            update_turn(td, status='queued', waiting_on=w)
            if waiting is None:
                live('wait', '', {'waiting_on': w})
            waiting = w
            save_state(sid)
        time.sleep(poll)
    ws_release(key, sid, tid)
    return None


# ---- isolated git worktrees (§8.8)

def worktree_branch(sid, seat_id) -> str:
    return f'hb/{sid}/{seat_id}'


def remove_worktree(wt, branch=None, repo=None) -> None:
    """Remove a worktree this system created: its git registration, its directory and — when `branch` is given —
    the temporary branch it was made on, so nothing is left behind in the user's repository.  `repo` (any path
    inside the main repository) finds the repository when the worktree directory is already gone."""
    main = None
    if wt and os.path.isdir(wt):
        r = run_git(['rev-parse', '--path-format=absolute', '--git-common-dir'], wt)
        common = r.stdout.decode('utf-8', 'replace').strip() if r.returncode == 0 else ''
        main = os.path.dirname(common.rstrip('/\\')) if common else None
    if not (main and os.path.isdir(main)):
        main = git_toplevel(repo) if repo else None
    if main and wt and os.path.isdir(wt):
        run_git(['worktree', 'remove', '--force', str(wt)], main)
    if wt:
        shutil.rmtree(wt, ignore_errors=True)
    if main:
        run_git(['worktree', 'prune'], main)
        if branch:
            run_git(['branch', '-D', branch], main)


def _drop_seat_worktree(sid, d: Path, seat: dict):
    """Remove the seat's worktree and temporary branch — only when the recorded directory really lies inside this
    session's own directory (a path carried over from another data root is not ours to remove).  Returns the
    removed path or None."""
    wt = seat.get('worktree_dir')
    if not wt or not under(wt, d / 'worktrees'):
        return None
    remove_worktree(wt, branch=worktree_branch(sid, seat.get('id')), repo=seat.get('worktree_repo') or seat.get('cwd'))
    return norm_path(wt)


def effective_cwd(sid, seat) -> tuple:
    """(cwd for this turn, signals).  worktree:true + git repo -> HUB/sessions/<sid>/worktrees/<seat>/ (created on
    first use on branch hb/<sid>/<seat>, added to session.roots); otherwise the seat's cwd.  A recorded worktree
    that is not inside this session's own directory is never reused."""
    cwd = norm_path(seat.get('cwd') or load_session(sid).get('cwd') or os.getcwd())
    if not seat.get('worktree'):
        return cwd, []
    top = git_toplevel(cwd)
    if not top:
        return cwd, ['worktree_unavailable']
    rel = os.path.relpath(cwd, top)
    wt = seat.get('worktree_dir')
    if wt and seat.get('worktree_repo') and path_key(seat['worktree_repo']) != path_key(top):
        raise BoardError('worktree_unavailable', 409)
    if not (wt and os.path.isdir(wt) and under(wt, sdir(sid) / 'worktrees')):
        wt = norm_path(sdir(sid) / 'worktrees' / seat['id'])
        branch = worktree_branch(sid, seat['id'])
        head = run_git(['rev-parse', 'HEAD'], top)
        if head.returncode != 0:
            return cwd, ['worktree_unavailable']
        base = head.stdout.decode('ascii').strip()
        exists = run_git(['rev-parse', '--verify', '--quiet', f'refs/heads/{branch}'], top).returncode == 0
        r = run_git(['worktree', 'add', wt, branch] if exists else ['worktree', 'add', '-b', branch, wt, base], top)
        if r.returncode != 0 or not os.path.isdir(wt):
            with open(sdir(sid) / 'worktrees.log', 'ab') as f:
                f.write(r.stderr or b'')
            return cwd, ['worktree_unavailable']
        facts = {'worktree_dir': wt, 'worktree_base': (seat.get('worktree_base') or base) if exists else base,
                 'worktree_repo': norm_path(top), 'last_merged_tree': seat.get('last_merged_tree') if exists else None}
        with seat_txn(sid, seat['id']) as (_, s):
            s.update(facts)
        seat.update(facts)
        if not any(under_norm(wt, x) for x in load_session(sid).get('roots') or []):
            update_session(sid, lambda s: s.__setitem__('roots', list(s.get('roots') or []) + [wt]))
            scan_baseline(sid, roots=[wt], label='add root', inline='none')  # git holds its old versions
    return norm_path(os.path.join(wt, rel)) if rel != '.' else wt, []


def _worktree_git(args, cwd, *, env=None, input=None) -> bytes:
    r = run_git(args, cwd, env, input=input)
    if r.returncode:
        raise BoardError(r.stderr.decode('utf-8', 'replace').strip() or f'exit_code={r.returncode}', 409)
    return r.stdout


def _worktree_present(sid, seat) -> bool:
    wt = seat.get('worktree_dir')
    return bool(wt and os.path.isdir(wt) and under(wt, sdir(sid) / 'worktrees'))


def _worktree_base(seat, wt, repo):
    if seat.get('worktree_base'):
        return seat['worktree_base']
    if repo:
        # Older seats predate recorded bases. Use the shared ancestor of the two checkouts.
        head = _worktree_git(['rev-parse', 'HEAD'], repo).decode('ascii').strip()
        return _worktree_git(['merge-base', head, 'HEAD'], wt).decode('ascii').strip()
    return 'HEAD'


def _worktree_tree(wt) -> str:
    with tempfile.TemporaryDirectory(prefix='hb_idx_', dir=wt) as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / 'index'))
        _worktree_git(['read-tree', 'HEAD'], wt, env=env)
        _worktree_git(['add', '-A', '--', '.', f':(top,exclude,literal){Path(tmp).name}'], wt, env=env)
        return _worktree_git(['write-tree'], wt, env=env).decode('ascii').strip()


def _worktree_diff(wt, base, tree, *args) -> bytes:
    return _worktree_git(['diff', '--no-renames', '--no-ext-diff', '--no-textconv', *args, base, tree, '--'], wt)


def _worktree_status(sid, seat) -> dict:
    enabled, wt = bool(seat.get('worktree')), seat.get('worktree_dir')
    st = {'enabled': enabled, 'dir': wt, 'branch': worktree_branch(sid, seat['id']) if wt else None,
          'base': seat.get('worktree_base'), 'repo': seat.get('worktree_repo'), 'dirty': False, 'uncommitted': [],
          'ahead': 0, 'diff_stat': '', 'patch': '', 'merged': False}
    if not enabled or not _worktree_present(sid, seat):
        return st
    repo = st['repo'] or git_toplevel(seat.get('cwd'))
    base = _worktree_base(seat, wt, repo)
    changes = _worktree_git(['status', '--porcelain=v1', '-z', '--untracked-files=all', '--no-renames'], wt)
    tree = _worktree_tree(wt)
    st.update(dirty=bool(changes), uncommitted=[p[3:] for p in changes.decode('utf-8', 'replace').split('\0') if p],
              ahead=int(_worktree_git(['rev-list', '--count', f'{base}..HEAD'], wt)),
              diff_stat=_worktree_diff(wt, base, tree, '--stat').decode('utf-8', 'replace').strip(),
              patch=_worktree_diff(wt, base, tree, '--binary')[:65536].decode('utf-8', 'replace'),
              merged=tree == seat.get('last_merged_tree'))
    return st


def worktree_status(sid, seat_id) -> dict:
    with file_lock(sdir(sid) / '.seats.lock'):
        return _worktree_status(sid, get_seat(sid, seat_id))


def worktree_merge(sid, seat_id, message=None) -> dict:
    check_active(sid)
    d = sdir(sid)
    key = None
    merge_id = f'merge-{uuid.uuid4().hex}'
    try:
        with seat_txn(sid, seat_id) as (_, seat):
            if _seat_busy(d, seat):
                raise BoardError('seat is busy; stop its turn first', 409, running=[seat['running_turn']])
            if not _worktree_present(sid, seat):
                raise BoardError('worktree_unavailable', 409)
            wt = seat['worktree_dir']
            repo = seat.get('worktree_repo') or git_toplevel(seat.get('cwd'))
            if not repo or not os.path.isdir(repo) or path_key(repo) == path_key(wt):
                raise BoardError('worktree_unavailable', 409)
            key = ws_key(repo)
            me = {'session': sid, 'turn': merge_id, 'seat': seat_id, 'pid': os.getpid(),
                  'pid_ctime': process_create_time(os.getpid()), 'cwd': norm_path(repo), 'ts': now_iso()}
            ok, other = ws_try(key, me, workspace_lock_scope(repo, [wt]))
            if not ok:
                raise BoardError('main repo is busy', 409, waiting_on=workspace_waiting_on(other))
            base = seat.get('last_merged_tree') or _worktree_base(seat, wt, repo)
            tree = _worktree_tree(wt)
            patch = _worktree_diff(wt, base, tree, '--binary')
            if not patch:
                return {'merged': False, 'reason': 'no changes', 'files_changed': 0, 'diff_stat': ''}
            stat = _worktree_diff(wt, base, tree, '--stat').decode('utf-8', 'replace').strip()
            paths = _worktree_diff(wt, base, tree, '--name-only', '-z')
            apply = ['apply', '--whitespace=nowarn']
            try:
                _worktree_git([*apply, '--check', '-'], repo, input=patch)
            except BoardError:
                apply = ['-c', 'core.autocrlf=false', *apply]
                _worktree_git([*apply, '--check', '-'], repo, input=patch)
            _worktree_git([*apply, '-'], repo, input=patch)
            seat['last_merged_tree'] = tree
        probe(sid, cause='external', label='merge worktree')
        save_state(sid)
        return {'merged': True, 'files_changed': paths.count(b'\0'), 'diff_stat': stat}
    finally:
        if key is not None:
            ws_release(key, sid, merge_id)


