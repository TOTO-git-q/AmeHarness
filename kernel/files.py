# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def _lazy_store(sid, d: Path, p: str) -> None:
    """resolve() on a small file whose current version has no stored content: store it now (§8.7)."""
    sess = load_session(sid)
    inline = int((sess.get('probe') or {}).get('inline_bytes') or 0)
    doc = read_json(d / 'probe.json', {}) or {}
    man = (doc.get('files') or {}).get(p)
    if not man or man[2] or man[0] > inline:
        return
    hist = versions(load_steps(d), p)
    if not hist or hist[-1][1].get('sha') or hist[-1][1].get('change') == 'D':
        return
    snapshot = _file_snapshot(p, inline)
    if not snapshot:
        return
    stt, digest, data = snapshot
    expected = (doc.get('hashes') or {}).get(p)
    if data is None or [stt.st_size, stt.st_mtime_ns] != man[:2] or (expected and digest != expected):
        return
    with file_lock(d / '.probe.lock'):
        doc = read_json(d / 'probe.json', {}) or {}
        cur = (doc.get('files') or {}).get(p)
        if cur == man and (doc.get('hashes') or {}).get(p) == expected:
            sha = store_blob(d, data)
            doc['files'][p] = [cur[0], cur[1], sha]
            (doc.get('hashes') or {}).pop(p, None)
            write_json_atomic(d / 'probe.json', doc)
            add_fill(d, hist[-1][0], p, sha)


def tree_at(steps, n) -> dict:
    """path -> (step n, file record) as of step n (records with change D included)."""
    out = {}
    for s in steps:
        if s['n'] > n:
            break
        for f in s.get('files') or []:
            out[f['path']] = (s['n'], f)
    return out


def allowed_path(sid, path) -> str:
    d = sdir(sid)
    p = norm_path(path)
    bases = list(load_session(sid).get('roots') or []) + [str(d)]
    if not any(under(p, b) for b in bases):
        raise BoardError('path outside session roots', 403)
    return p


def fs_url(sid, step, path) -> str:
    return f'/fs/{quote(sid)}/{step}/' + quote(norm_path(path), safe='/:')


def versions(steps, path) -> list:
    return [(s['n'], f) for s in steps for f in s.get('files') or [] if f['path'] == path]


def resolve(sid, path, step='live') -> dict:
    """Which bytes /fs/<sid>/<step>/<path> serves, plus the previous distinct version (for diff highlighting)."""
    d = sdir(sid)
    p = allowed_path(sid, path)
    steps = load_steps(d)
    live = step in (None, '', 'live')
    if live:
        with contextlib.suppress(OSError):
            _lazy_store(sid, d, p)
            steps = load_steps(d)
    hist = versions(steps, p)
    if live:
        exists = os.path.isfile(p)
        doc = read_json(d / 'probe.json', {}) or {}
        man = (doc.get('files') or {}).get(p)
        cur = hist[-1] if hist else None
        same = False
        if exists and cur and cur[1].get('change') != 'D' and man:
            st_ = os.stat(p)
            same = man[0] == st_.st_size and man[1] == st_.st_mtime_ns and man[2] == cur[1].get('sha')
            expected = man[2] or (doc.get('hashes') or {}).get(p)
            if same and expected:
                observed = _file_snapshot(p)
                same = bool(observed and observed[1] == expected)
        if same:
            ver, cur_sha = cur[0], cur[1].get('sha')
            older = [h for h in hist if h[0] < ver]
        else:
            ver, cur_sha = None, None
            older = hist
        size = os.path.getsize(p) if exists else None
    else:
        n = int(step)
        upto = [h for h in hist if h[0] <= n]
        cur = upto[-1] if upto else None
        exists = (cur[1].get('change') != 'D') if cur else (_immutable(d, p) and os.path.isfile(p))
        ver = cur[0] if cur else None
        cur_sha = cur[1].get('sha') if cur else None
        size = cur[1].get('size') if cur else (os.path.getsize(p) if exists else None)
        older = [h for h in upto if h[0] < (ver if ver is not None else n + 1)]
    kind, _ = version_source(sid, step, p)
    stored = kind in ('live', 'blob', 'disk')  # /fs at `url` will serve the true bytes of that step
    prev = None
    for n_, f in reversed(older):
        if f.get('change') != 'D' and (cur_sha is None or f.get('sha') != cur_sha):
            if f.get('sha') and blob_path(d, f['sha']).is_file():  # never point at a version we cannot serve
                prev = {'url': fs_url(sid, n_, p), 'step': n_}
            break
    return {'path': p, 'step': 'live' if live else int(step), 'version_step': ver, 'exists': bool(exists),
            'stored': stored, 'size': size, 'sha': cur_sha, 'url': fs_url(sid, 'live' if live else int(step), p),
            'prev': prev}


def _disk_is_version(d: Path, p: str, hist: list, ver) -> bool:
    """True only when the file on disk provably holds version `ver` (a (n, record) from versions()): it is the
    path's latest record, the probe manifest's [size, mtime_ns] equals the disk's and the record's size, and — when
    a sha is known — the disk content hashes to it."""
    if not ver or not hist or hist[-1][0] != ver[0] or ver[1].get('change') == 'D':
        return False
    doc = read_json(d / 'probe.json', {}) or {}
    man = (doc.get('files') or {}).get(p)
    try:
        st_ = os.stat(p)
    except OSError:
        return False
    if not man or [man[0], man[1]] != [st_.st_size, st_.st_mtime_ns]:
        return False
    if ver[1].get('size') is not None and int(ver[1]['size']) != st_.st_size:
        return False
    sha = ver[1].get('sha') or man[2] or (doc.get('hashes') or {}).get(p)
    if not sha:
        return True
    snapshot = _file_snapshot(p)
    return bool(snapshot and snapshot[1] == sha)


def _immutable(d: Path, p: str) -> bool:
    """Uploads are content-addressed: the same path always holds the same bytes, at any step."""
    return under_norm(p, norm_path(d / 'uploads'))


def version_source(sid, step, path) -> tuple:
    """(kind, file) for /fs/<sid>/<step>/<path>: kind 'live' | 'blob' | 'disk' (disk proven to equal that step's
    version) | 'deleted' | 'none' (that version's bytes were never stored and the disk no longer holds them)."""
    d = sdir(sid)
    p = allowed_path(sid, path)
    if step in (None, '', 'live'):
        return ('live', p) if os.path.isfile(p) else ('none', None)
    try:
        n = int(step)
    except (TypeError, ValueError):
        raise BoardError('bad step', 400)
    hist = versions(load_steps(d), p)
    upto = [h for h in hist if h[0] <= n]
    if not upto:
        return ('disk', p) if _immutable(d, p) and os.path.isfile(p) else ('none', None)
    ver = upto[-1]
    if ver[1].get('change') == 'D':
        return 'deleted', None
    if ver[1].get('sha') and blob_path(d, ver[1]['sha']).is_file():
        return 'blob', str(blob_path(d, ver[1]['sha']))
    if _disk_is_version(d, p, hist, ver):
        return 'disk', p
    return 'none', None


def fs_locate(sid, step, path) -> str:
    """Absolute filesystem path of the bytes to serve.  A historical step never falls back to whatever the disk
    holds now: unprovable -> 404 'not stored' (wrong bytes are worse than none)."""
    kind, f = version_source(sid, step, path)
    if kind == 'deleted':
        raise BoardError('deleted at that step', 404)
    if kind == 'none':
        raise BoardError('not found' if step in (None, '', 'live') else 'not stored', 404)
    return f


def rail_filter(d: Path):
    """What the file rail shows (defaults.json `rail`): not a scratch file (`rail.ignore`, gitignore-flavoured, matched
    on every path component), and from a turn's own out/ folder only what sits within `rail.out_depth` levels (the
    report it wrote, not the test temp, caches and code copies it worked in).  Returns path -> bool."""
    pats = tuple(str(p) for p in dflt('rail', 'ignore', []) or [])
    depth = int(dflt('rail', 'out_depth', 0) or 0)
    turns_root = norm_path(d / 'turns') + '/'
    rx = _ignore_rx(pats)
    # patterns apply inside the folders the board watches (as probe.ignore does), never to the folders above them
    sess = load_session(d.name) if (d / 'session.json').exists() else {}
    roots = {norm_path(x) for x in [sess.get('cwd')] + [r for s in load_seats(d)
                                                        for r in [s.get('cwd'), *(s.get('add_dirs') or [])]] if x}
    roots = sorted((r.rstrip('/') + '/' for r in roots), key=len, reverse=True)
    visible = [*(sess.get('roots') or []), norm_path(d)]

    def ok(path: str) -> bool:
        p = str(path).replace('\\', '/')
        if sess and not any(under_norm(p, root) for root in visible):
            return False
        if p.startswith(turns_root) and '/out/' in p[len(turns_root):]:
            inner = p[len(turns_root):].split('/out/', 1)[1]
            if depth and inner.count('/') >= depth:
                return False
            p = inner
        else:
            root = next((r for r in roots if pathkey_eq_prefix(p, r)), None)
            p = p[len(root):] if root else p.rsplit('/', 1)[-1]
        name_rx, path_rx = rx
        return not ((name_rx and any(name_rx.match(x) for x in p.split('/'))) or (path_rx and path_rx.match(p)))
    return ok


def pathkey_eq_prefix(path: str, prefix: str) -> bool:
    return path.lower().startswith(prefix.lower()) if IS_WIN else path.startswith(prefix)


def task_title(text) -> str:
    """The first line of what asked for the work, as plain words (markdown links, emphasis and list marks dropped)."""
    for line_ in str(text or '').splitlines():
        line_ = re.sub(r'!?\[([^\]]*)\]\([^)]*\)', r'\1', line_)
        line_ = re.sub(r'\*\*|__|`|(?<![\w*])\*(?=\S)|(?<=\S)\*(?![\w*])', '', line_)  # emphasis, not snake_case
        line_ = re.sub(r'^\s*(?:#+|[-*+]|\d+[.)])\s*', '', line_).strip()
        if line_:
            return clip(line_, int(dflt('rail', 'title_chars', 0) or 0))
    return ''


def targets(sid, all_=False, q=None, limit=None) -> dict:
    """{targets, total}.  Default: files changed by non-baseline steps (most recent change first) + turn out/
    products + session.targets URLs — never the whole baseline.  all_: every known file (steps ∪ manifest),
    filtered by substring q (case-insensitive, on the path), first `limit` (default targets.page); total = file
    matches before the limit (URLs not counted)."""
    d = sdir(sid)
    sess = load_session(sid)
    files = {}

    def rec(p):
        return files.setdefault(p, {'kind': 'file', 'path': p, 'steps': [], 'last_step': None, 'change': None,
                                    'size': None})
    for s in load_steps(d):
        base = bool(s.get('baseline'))
        for f in s.get('files') or []:
            if base and not all_ and f['path'] not in files:
                continue
            t = rec(f['path'])
            t['steps'].append(s['n'])
            t.update(last_step=s['n'], change=f.get('change'), size=f.get('size'))
            if s.get('provenance'):
                t['provenance'] = s['provenance']
            else:
                t.pop('provenance', None)
    outs = norm_path(d / 'turns')
    for od in sorted((d / 'turns').glob('t-*/out')):  # products not probed yet (or written outside a probe)
        for p, size, _ in scan_shallow(od, int(dflt('rail', 'out_depth', 0) or 0)):
            t = rec(p)
            t['turn'] = p[len(outs) + 1:].split('/', 1)[0]
            if t['size'] is None:
                t['size'] = size
    if all_:
        for p, r in ((read_json(d / 'probe.json', {}) or {}).get('files') or {}).items():
            if p not in files:
                rec(p).update(size=r[0] if r else None)
    shown = rail_filter(d)  # scratch (test temp, caches, a turn's working copies) is never offered as a file
    out = [t for t in files.values() if shown(t['path'])]
    if q:
        ql = str(q).lower()
        out = [t for t in out if ql in t['path'].lower()]
    out.sort(key=lambda t: (-(t['last_step'] if t['last_step'] is not None else -1), t['path']))
    total = len(out)
    lim = int(limit) if limit not in (None, '') else (int(dflt('targets', 'page', 0)) if all_ else 0)
    if lim > 0:
        out = out[:lim]
    for t in out:  # stat only what is returned
        p = t['path']
        t['name'] = p.rsplit('/', 1)[-1]
        t['ext'] = os.path.splitext(t['name'])[1].lower()
        try:
            st_ = os.stat(p)
            t['exists'], t['mtime'] = True, st_.st_mtime
        except OSError:
            t['exists'], t['mtime'] = False, None
        t['url'] = fs_url(sid, 'live', p)
    if not all_:
        for u in sess.get('targets') or []:
            out.append({'kind': 'url', 'url': u} if isinstance(u, str) else {'kind': 'url', **u})
    return {'targets': out, 'total': total}


def manual_step(sid, label='') -> dict:
    check_active(sid)
    return probe(sid, cause='manual', label=label or '', force=True)


def restore(sid, n, paths=None) -> dict:
    """Restore recorded versions with the session and workspace write locks held."""
    d = sdir(sid)
    with file_lock(d / '.session.lock'):
        check_active(sid)
        if _inflight_turns(d):
            raise BoardError('stop running turns before restoring files', 409)
        return _restore(sid, d, n, paths)


def _restore(sid, d, n, paths):
    n = int(n)
    steps = load_steps(d)
    if not any(s['n'] == n for s in steps):
        raise BoardError(f'no step {n}', 404)
    explicit = paths is not None
    wanted = [allowed_path(sid, p) for p in paths] if explicit else None  # 403 here, before anything is written
    if explicit and not wanted:
        return {'step': None, 'restored': [], 'deleted': [], 'skipped': []}
    bases = [norm_path(r) for r in load_session(sid).get('roots') or []] + [norm_path(d)]
    roots = sorted({_workspace_key(root) for root in bases})
    key = roots[0]
    pid = os.getpid()
    restore_id = f'restore-{uuid.uuid4().hex}'
    me = {'session': sid, 'turn': restore_id, 'cwd': bases[0], 'pid': pid,
          'pid_ctime': process_create_time(pid), 'ts': now_iso()}
    try:
        ok, other = ws_try(key, me, roots)
        if not ok:
            raise BoardError('stop running turns before restoring files', 409, waiting_on=workspace_waiting_on(other))
        return _restore_files(sid, d, n, steps, bases, wanted)
    finally:
        ws_release(key, sid, restore_id)


def _restore_files(sid, d, n, steps, bases, wanted):
    explicit = wanted is not None
    then, now = tree_at(steps, n), tree_at(steps, steps[-1]['n'])
    later = [s for s in steps if s['n'] > n]
    baselines = [s for s in later if s.get('baseline')]
    later_roots = {r for s in baselines for r in s.get('roots') or []}
    later_baselines = {f['path'] for s in baselines for f in s.get('files') or []}
    recorded = {f['path'] for s in later if (s.get('cause'), s.get('label')) != ('external', 'before restore')
                for f in s.get('files') or []}
    probe(sid, cause='external', label='before restore')
    restored, deleted, skipped = [], [], []
    for p in (wanted if explicit else sorted(set(then) | set(now))):
        rec = then.get(p)
        if not explicit and (under_norm(p, d) or under(p, d)):
            skipped.append(p)
            continue
        if rec is None and (p not in recorded or p in later_baselines or any(under_norm(p, r) for r in later_roots)):
            skipped.append(p)
            continue
        gone = rec is None or rec[1].get('change') == 'D'
        bp = None if gone else (blob_path(d, rec[1]['sha']) if rec[1].get('sha') else None)
        if not gone and (not bp or not bp.is_file()):
            skipped.append(p)
            continue
        if gone and not os.path.isfile(p):
            continue
        # re-checked at the moment of the write, resolving links: a historical path under a root that has since
        # been removed from the session belongs to someone else now
        if not any(under_norm(p, x) for x in bases) or not any(under(p, x) for x in bases):
            skipped.append(p)
            continue
        if gone:
            os.remove(p)
            deleted.append(p)
            continue
        data = bp.read_bytes()
        try:
            if Path(p).read_bytes() == data:
                continue
        except OSError:
            pass
        target = Path(p).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f'.hb-restore-{uuid.uuid4().hex}.tmp')
        f = tmp.open('xb')
        try:
            with f:
                f.write(data)
            if target.is_file():
                shutil.copymode(target, tmp)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        restored.append(p)
    step = probe(sid, cause='restore', label=f'restore → {n}', force=True)
    return {'step': step, 'restored': restored, 'deleted': deleted, 'skipped': skipped}


# ----------------------------------------------------------------------------------------------------------------------
# state

def lens_bases(sid=None) -> list:
    """Lens sources, later ones override earlier ones by id (§8.10)."""
    out = [('builtin', ROOT / 'lenses'), ('hub', hub() / 'lenses')]
    if sid:
        sdir(sid)
        out.append(('session', sessions_dir() / sid / 'lenses'))
    return out


def lenses_scan(sid=None) -> tuple:
    found, sig = {}, []
    for origin, base in lens_bases(sid):
        if not base.is_dir():
            continue
        for ld in sorted(base.iterdir()):
            if not ld.is_dir() or ld.name.startswith(('_', '.')) or not (ld / 'lens.json').is_file():
                continue
            own = []
            for f in ld.rglob('*'):
                with contextlib.suppress(OSError):
                    if f.is_file():
                        stt = f.stat()
                        own.append((origin, str(f.relative_to(base)), stt.st_mtime_ns, stt.st_size))
            sig += own
            meta = read_json(ld / 'lens.json')
            if not isinstance(meta, dict):
                meta = {'id': ld.name, 'error': 'bad lens.json'}
            url = f'/lenses/~{sid}/{ld.name}/' if origin == 'session' else f'/lenses/{ld.name}/'
            # rev: revision of this lens's own files — a host that mounted it reloads when it changes
            found[ld.name] = {**meta, 'id': meta.get('id') or ld.name, 'base': url, 'origin': origin,
                              'rev': hashlib.sha1(json.dumps(sorted(own)).encode()).hexdigest()[:12]}
    rev = hashlib.sha1(json.dumps(sorted(sig)).encode()).hexdigest()[:12]
    return rev, sorted(found.values(), key=lambda m: (-(m.get('priority') or 0), str(m.get('id'))))


def lens_locate(rest: str) -> str:
    """URL tail after /lenses/ -> file.  `~<sid>/…` looks in the session's lenses first, then falls back to HUB and
    built-in (so ../_sdk/ and ../_vendor/ resolve from a session-private lens)."""
    rest = (rest or '').lstrip('/')
    sid = None
    if rest.startswith('~'):
        sid, _, rest = rest[1:].partition('/')
    if not rest or rest.endswith('/'):
        rest += 'index.html'
    bases = [b for _, b in reversed(lens_bases(sid))]
    for base in bases:
        p = (base / rest).resolve()
        if base.is_dir() and under(p, base) and p.is_file():
            return str(p)
    raise BoardError('not found', 404)


def lens_file(lens_id, rel, sid=None) -> str:
    if not re.match(r'^[A-Za-z0-9_.-]+$', lens_id or '') or lens_id in ('.', '..'):
        raise BoardError('bad lens id', 400)
    return lens_locate((f'~{sid}/' if sid else '') + f'{lens_id}/{rel or ""}')


