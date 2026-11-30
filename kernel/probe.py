# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
@functools.lru_cache(maxsize=64)
def _ignore_rx(pats: tuple):
    """gitignore-flavoured patterns -> (name regex, path regex).  No '/' = matches any path component."""
    names, paths = [], []
    for p in pats:
        p = str(p).replace('\\', '/').strip()
        if not p or p.startswith('#'):
            continue
        p = p.strip('/')
        if '/' in p:
            g = p.replace('**/', '*').replace('/**', '/*')
            paths += [fnmatch.translate(g), fnmatch.translate(g + '/*')]
        elif p:
            names.append(fnmatch.translate(p))
    flags = re.I if IS_WIN else 0  # fnmatch.fnmatch is case-insensitive where the filesystem is
    return (re.compile('|'.join(names), flags) if names else None,
            re.compile('|'.join(paths), flags) if paths else None)


def _ignored(rel: str, pats) -> bool:
    name_rx, path_rx = _ignore_rx(tuple(str(p) for p in pats or []))
    return bool((name_rx and any(name_rx.match(x) for x in rel.split('/'))) or (path_rx and path_rx.match(rel)))


def scan_shallow(root, depth):
    """(path, size, mtime_ns) of files at most `depth` levels under root (1 = root's own files); 0 = everything."""
    if not depth:
        yield from scan_stats(root, ())
        return
    stack = [(norm_path(root), 1)]
    while stack:
        here, lvl = stack.pop()
        try:
            it = os.scandir(here)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if lvl < depth:
                            stack.append((norm_path(e.path), lvl + 1))
                    elif e.is_file(follow_symlinks=False):
                        st_ = e.stat()
                        yield norm_path(e.path), st_.st_size, st_.st_mtime_ns
                except OSError:
                    continue


def scan_stats(root, ignore, skip_dirs=()):
    """Yield (path, size, mtime_ns) for files under root.  os.scandir: on Windows the sizes and times come with the
    directory listing, so no per-file stat call.  Symlinked directories are not followed (as os.walk)."""
    root = norm_path(root)
    skip = {_nkey(norm_path(os.path.realpath(str(x)))) for x in skip_dirs}
    name_rx, path_rx = _ignore_rx(tuple(str(p) for p in ignore or []))
    stack = [(root, '')]
    while stack:
        d, rel_dir = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                rel = rel_dir + e.name
                if (name_rx and name_rx.match(e.name)) or (path_rx and path_rx.match(rel)):
                    continue
                path = e.path.replace('\\', '/')
                try:
                    if e.is_dir():
                        if not e.is_symlink() and _nkey(path) not in skip:
                            stack.append((path, rel + '/'))
                        continue
                    st = e.stat()
                except OSError:
                    continue
                yield path, st.st_size, st.st_mtime_ns


def scan_files(root, ignore, skip_dirs=()):
    for path, _, _ in scan_stats(root, ignore, skip_dirs):
        yield path
def blob_path(d: Path, sha: str) -> Path:
    return d / 'blobs' / sha[:2] / sha


def store_blob(d: Path, data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    bp = blob_path(d, sha)
    if not bp.exists():
        bp.parent.mkdir(parents=True, exist_ok=True)
        tmp = bp.with_name(f'{bp.name}.{os.getpid()}.{threading.get_ident()}.tmp')
        tmp.write_bytes(data)
        os.replace(tmp, bp)
    return sha


def load_steps(d: Path) -> list:
    """steps.jsonl with fills.jsonl applied: a fill {n,path,sha} supplies content stored after the fact for a record
    that had none (a baseline file stored on first resolve, or a pre-change version recovered from git)."""
    steps = read_jsonl(d / 'steps.jsonl')
    fills = read_jsonl(d / 'fills.jsonl')
    if fills:
        fx = {(f.get('n'), f.get('path')): f.get('sha') for f in fills}
        for s in steps:
            for f in s.get('files') or []:
                sha = fx.get((s['n'], f['path']))
                if sha and not f.get('sha'):
                    f['sha'] = sha
                    f.pop('stored', None)
    return steps


def add_fill(d: Path, n, path, sha) -> None:
    with file_lock(d / '.fills.lock'):
        append_jsonl(d / 'fills.jsonl', {'n': n, 'path': path, 'sha': sha, 'ts': now_iso()})


def _nkey(p) -> str:
    return os.path.normcase(str(p)).replace('\\', '/').rstrip('/')


def under_norm(path, base) -> bool:
    """Prefix test for paths already in norm_path form (no filesystem calls: probes test thousands of paths)."""
    a, b = _nkey(path), _nkey(base)
    return a == b or a.startswith(b + '/')


def baseline_running(sess) -> bool:
    return (sess.get('baseline') or {}).get('state') == 'scanning'


def _baseline_update(sid, **kw) -> None:
    update_session(sid, lambda s: s.__setitem__('baseline', {**(s.get('baseline') or {}), **kw}))


def scan_baseline(sid, roots=None, label='baseline', inline='sync'):
    """Baseline in two phases (§8.7).  Phase 1 is stat only: manifest [size, mtime_ns, null] + step 0, then
    baseline.state = ready.  Phase 2 (inline_baseline) stores the content of files <= probe.inline_bytes, most
    recently modified first, up to probe.inline_budget_bytes, as fills on step 0; big files are never read.
    inline: 'sync' (in this call) | 'thread' (background thread) | 'detach' (separate process, for the CLI)."""
    d = sdir(sid)
    sess = load_session(sid)
    initial = roots is None
    cfg = sess.get('probe') or {}
    scan_roots = [norm_path(r) for r in (roots or sess.get('roots') or [])]
    me = {'pid': os.getpid(), 'pid_ctime': process_create_time(os.getpid())}
    if initial:
        _baseline_update(sid, state='scanning', error=None, **me)
    try:
        found = {}
        for root in scan_roots:
            if not os.path.isdir(root):
                continue
            for path, size, mtime in scan_stats(root, cfg.get('ignore'), skip_dirs=[hub()]):
                if path not in found:
                    found[path] = [size, mtime, None]
        with file_lock(d / '.probe.lock'):
            old = (read_json(d / 'probe.json', {}) or {}).get('files') or {}
            new = {p: r for p, r in old.items() if not any(under_norm(p, x) for x in scan_roots)}
            new.update(found)
            write_json_atomic(d / 'probe.json', {'ts': now_iso(), 'files': new})
            files = [{'path': p, 'change': 'A', 'sha': None, 'size': r[0], 'mtime_ns': r[1], 'stored': False}
                     for p, r in sorted(found.items())]
            steps = read_jsonl(d / 'steps.jsonl')
            step = {'n': (steps[-1]['n'] + 1) if steps else 0, 'ts': now_iso(), 'turn': None, 'seat': None,
                    'cause': 'manual', 'label': label, 'baseline': True, 'roots': scan_roots, 'files': files}
            append_jsonl(d / 'steps.jsonl', step)
        total = sum(r[0] for r in found.values())
        b = load_session(sid).get('baseline') or {}
        if initial:
            _baseline_update(sid, state='ready', files=len(found), bytes=total, stored_bytes=0, inline='pending',
                             inline_step=step['n'], **me)  # pid stays: a dead owner lets recover() resume
        else:
            _baseline_update(sid, files=int(b.get('files') or 0) + len(found),
                             bytes=int(b.get('bytes') or 0) + total)
        save_state(sid)
    except Exception as ex:  # a background scan must leave a readable state, never a silent 'scanning'
        if not initial:
            raise
        with contextlib.suppress(Exception):
            _baseline_update(sid, state='error', error=repr(ex), pid=None, pid_ctime=None)
        return None
    if inline == 'sync':
        inline_baseline(sid, step['n'], found)
    elif inline == 'thread':
        _bg(inline_baseline, sid, step['n'], found)
    elif inline == 'detach':
        p = spawn_detached(['_inline', sid, str(step['n'])], d / 'inline.log')
        _baseline_update(sid, inline='running', inline_step=step['n'], pid=p.pid,
                         pid_ctime=process_create_time(p.pid))
    return step


def _bg(fn, *args) -> None:
    """Run fn on a daemon thread; a session deleted meanwhile just ends it."""
    def run():
        with contextlib.suppress(BoardError, OSError):
            fn(*args)
    threading.Thread(target=run, daemon=True).start()


def inline_baseline(sid, n, found=None) -> int:
    """Phase 2 of the baseline: store small files' content as fills on baseline step n.  A file is stored only if
    its size and mtime still equal what the baseline recorded (before and after the read)."""
    d = sdir(sid)
    cfg = load_session(sid).get('probe') or {}
    inline = int(cfg.get('inline_bytes') or 0)
    budget = cfg.get('inline_budget_bytes')
    budget = None if budget is None else int(budget)
    all_steps = read_jsonl(d / 'steps.jsonl')
    step = next((s for s in all_steps if s.get('n') == n), None)
    if not step:
        return 0
    if found is None:
        # Resumed / detached: candidates come from what the baseline step itself recorded (size + mtime_ns at that
        # moment), never from the live manifest — a later probe may already have moved that on to a newer version.
        # A record from before mtime_ns was kept is only trusted while no later step has touched the path.
        man = (read_json(d / 'probe.json', {}) or {}).get('files') or {}
        later = {f['path'] for s2 in all_steps if s2.get('n', -1) > n for f in s2.get('files') or []}
        found = {}
        for f in step.get('files') or []:
            if f.get('mtime_ns') is not None:
                found[f['path']] = [f.get('size'), f['mtime_ns'], None]
            elif f['path'] not in later and (man.get(f['path']) or [None])[0] == f.get('size'):
                found[f['path']] = man[f['path']]
    _baseline_update(sid, inline='running', inline_step=n, pid=os.getpid(),
                     pid_ctime=process_create_time(os.getpid()))
    cands = sorted((p for p, r in found.items() if r and r[0] <= inline), key=lambda p: -found[p][1])
    stored, batch = 0, []

    def flush():
        if not batch:
            return
        with file_lock(d / '.fills.lock'):
            with open(d / 'fills.jsonl', 'ab') as f:
                f.write(b''.join((json.dumps(x, ensure_ascii=False) + '\n').encode('utf-8') for x in batch))
        with file_lock(d / '.probe.lock'):
            doc = read_json(d / 'probe.json', {}) or {}
            files = doc.get('files') or {}
            for x in batch:
                cur, base = files.get(x['path']), found[x['path']]
                if cur and cur[:2] == base[:2] and not cur[2]:
                    files[x['path']] = [cur[0], cur[1], x['sha']]
            write_json_atomic(d / 'probe.json', doc)
        batch.clear()

    for path in cands:
        size, mtime = found[path][0], found[path][1]
        if budget is not None and stored + size > budget:
            continue
        try:
            if (os.stat(path).st_size, os.stat(path).st_mtime_ns) != (size, mtime):
                continue
            with open(path, 'rb') as f:
                data = f.read(size + 1)
            st2 = os.stat(path)
        except OSError:
            continue
        if len(data) != size or (st2.st_size, st2.st_mtime_ns) != (size, mtime):
            continue
        batch.append({'n': n, 'path': path, 'sha': store_blob(d, data), 'ts': now_iso()})
        stored += size
        if len(batch) >= 500:
            flush()
    flush()
    b = load_session(sid).get('baseline') or {}
    _baseline_update(sid, inline='done', stored_bytes=int(b.get('stored_bytes') or 0) + stored, pid=None,
                     pid_ctime=None)
    with contextlib.suppress(Exception):
        save_state(sid)
    return stored
def _reserved_scopes(d: Path, skip_turn=None) -> list:
    """Probe scopes of the other turns running right now: their changes are theirs to record."""
    out = []
    for s in load_seats(d):
        rt = s.get('running_turn')
        if rt and rt != skip_turn:
            t = read_json(d / 'turns' / rt / 'turn.json') or {}
            if t.get('status') == 'running':
                out += t.get('probe_scope') or []
    return out


def probe(sid, cause='manual', label='', turn=None, seat=None, force=False, own=None):
    """Diff the file manifest of session roots (+ turn out/ dirs) against the last probe; store changed content
    (<= probe.max_file_bytes); append a step if anything changed (or force).  Returns that step or None.
    own (turn probes): only changes under these paths are the turn's; the rest go to a separate step with
    cause 'external'.  Changes under another running turn's scope are left for that turn's own probe."""
    d = sdir(sid)
    sess = load_session(sid)
    if baseline_running(sess):
        return None
    cfg = sess.get('probe') or {}
    max_bytes = int(cfg.get('max_file_bytes') or 0)
    scan_roots = [norm_path(r) for r in sess.get('roots') or []]
    scan_roots += [norm_path(p) for p in sorted((d / 'turns').glob('t-*/out'))]
    reserved = _reserved_scopes(d, turn)
    with file_lock(d / '.probe.lock'):
        old = (read_json(d / 'probe.json', {}) or {}).get('files') or {}
        new, changes = {}, []
        for path, rec in old.items():  # keep records of roots not scanned this time
            if not any(under_norm(path, r) for r in scan_roots):
                new[path] = rec
        seen = set()
        for root in scan_roots:
            if not os.path.isdir(root):
                continue
            for path, size, mtime in scan_stats(root, cfg.get('ignore'), skip_dirs=[hub()]):
                if path in seen:
                    continue
                seen.add(path)
                o = old.get(path)
                if o and o[0] == size and o[1] == mtime:
                    new[path] = o
                    continue
                try:
                    stt = os.stat(path)
                except OSError:
                    continue
                data, sha = None, None
                if not max_bytes or stt.st_size <= max_bytes:
                    try:
                        with open(path, 'rb') as f:
                            data = f.read()
                    except OSError:
                        continue
                    sha = store_blob(d, data)
                new[path] = [stt.st_size, stt.st_mtime_ns, sha]
                if o and sha is not None and o[2] == sha:
                    continue
                rec = {'path': path, 'change': 'M' if o else 'A', 'sha': sha, 'size': stt.st_size}
                if sha is None:
                    rec['stored'] = False
                changes.append(rec)
        for path in old:
            if path not in new and path not in seen:
                changes.append({'path': path, 'change': 'D', 'sha': None, 'size': 0})
        mine, ext = [], []
        for c in changes:
            p = c['path']
            if own is not None and any(under_norm(p, o) for o in own):
                mine.append(c)
            elif any(under_norm(p, r) for r in reserved):
                if p in old:
                    new[p] = old[p]
                else:
                    new.pop(p, None)
            elif own is not None:
                ext.append(c)
            else:
                mine.append(c)
        if new != old:  # a quiet probe writes nothing
            write_json_atomic(d / 'probe.json', {'ts': now_iso(), 'files': new})
        if not mine and not ext and not force:
            return None
        head = steps_head(d)
        n = 0 if head is None else head + 1
        if ext:
            append_jsonl(d / 'steps.jsonl', {'n': n, 'ts': now_iso(), 'turn': None, 'seat': None, 'cause': 'external',
                                             'label': 'external', 'files': sorted(ext, key=lambda c: c['path'])})
            n += 1
        if not mine and not force:
            return None
        step = {'n': n, 'ts': now_iso(), 'turn': turn, 'seat': seat, 'cause': cause, 'label': label or '',
                'files': sorted(mine, key=lambda c: c['path'])}
        append_jsonl(d / 'steps.jsonl', step)
    return step


def recover_prev_from_git(d: Path, git_before, turn_steps) -> int:
    """For files a turn changed whose previous version was never stored (large / over budget at baseline), take that
    version from the pre-turn git tree (`git cat-file --filters`, so bytes match the working copy) and fill it in.
    Only accepted when the size matches the recorded size.  Returns how many versions were recovered."""
    if not git_before or not turn_steps:
        return 0
    steps = load_steps(d)
    first = min(turn_steps)
    changed = {f['path'] for s in steps if s['n'] in turn_steps for f in s.get('files') or []}
    got = 0
    for path in sorted(changed):
        prev = None
        for s in steps:
            if s['n'] >= first:
                break
            for f in s.get('files') or []:
                if f['path'] == path:
                    prev = (s['n'], f)
        if not prev or prev[1].get('sha') or prev[1].get('change') == 'D':
            continue
        for top, tree in git_before:
            if not under_norm(path, norm_path(top)):
                continue
            rel = os.path.relpath(path, top).replace('\\', '/')
            r = run_git(['cat-file', '--filters', f'{tree}:{rel}'], top)
            if r.returncode == 0 and len(r.stdout) == int(prev[1].get('size') or -1):
                add_fill(d, prev[0], path, store_blob(d, r.stdout))
                got += 1
            break
    return got


