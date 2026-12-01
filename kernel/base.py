# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
IS_WIN = os.name == 'nt'
if IS_WIN:
    import ctypes
    import msvcrt
    from ctypes import wintypes
else:  # pragma: no cover
    import fcntl
    import signal

ROOT = Path(__file__).resolve().parent
HUMAN = 'you'  # contract: the human's identity is fixed


class BoardError(Exception):
    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra  # extra JSON fields for the error body (e.g. running:[tid…])


# ----------------------------------------------------------------------------------------------------------------------
# small utilities

def hub_config_path() -> Path:
    config = os.environ.get('HARNESS_HUB_LOCATION')
    return Path(config) if config else ROOT / 'hub_location.json'


def default_hub() -> Path:
    return Path.home() / _KIT_KERNEL['default_hub']


def _volume_present(p) -> bool:
    """The drive / filesystem root `p` lives on exists on this machine (a config written elsewhere may name a
    volume this machine does not have)."""
    anchor = Path(os.path.abspath(str(p))).anchor
    return bool(anchor) and os.path.exists(anchor)


_HUB_PIN = threading.local()


def hub() -> Path:
    """Data root.  Order: the path pinned for the calling thread (hub_pinned) > HARNESS_HUB_DIR > hub_location.json
    (only when its volume exists here) > the contract default."""
    pinned = getattr(_HUB_PIN, 'path', None)
    if pinned is not None:
        return pinned
    env_val = os.environ.get('HARNESS_HUB_DIR')
    if env_val:
        return Path(env_val)
    cfg = read_json(hub_config_path(), {}) or {}
    if isinstance(cfg, dict) and cfg.get('hub_dir') and _volume_present(cfg['hub_dir']):
        return Path(str(cfg['hub_dir']))
    return default_hub()


@contextlib.contextmanager
def hub_pinned(path=None):
    """Fix hub() for the calling thread for the duration of one operation (an HTTP request, an inbox sweep, an
    event stream): a hub switch in between can never split that operation across two data roots."""
    prev = getattr(_HUB_PIN, 'path', None)
    _HUB_PIN.path = Path(path) if path is not None else (prev if prev is not None else hub())
    try:
        yield _HUB_PIN.path
    finally:
        _HUB_PIN.path = prev


class _Gate:
    """In-process gate around the data root: mutating operations hold it shared, a hub switch holds it exclusive
    (it waits for the shared holders to leave and keeps new ones out meanwhile)."""

    def __init__(self):
        self.cv = threading.Condition()
        self.users = 0
        self.switching = False

    @contextlib.contextmanager
    def shared(self, timeout: float = 60):
        with self.cv:
            if not self.cv.wait_for(lambda: not self.switching, timeout):
                raise BoardError('hub directory is being switched; try again', 503)
            self.users += 1
        try:
            yield
        finally:
            with self.cv:
                self.users -= 1
                self.cv.notify_all()

    @contextlib.contextmanager
    def exclusive(self, timeout: float = 30):
        with self.cv:
            if self.switching:
                raise BoardError('a hub switch is already in progress', 409)
            self.switching = True
            if not self.cv.wait_for(lambda: self.users == 0, timeout):
                self.switching = False
                self.cv.notify_all()
                raise BoardError('requests still in flight; try again', 503)
        try:
            yield
        finally:
            with self.cv:
                self.switching = False
                self.cv.notify_all()


HUB_GATE = _Gate()


def _disk_stats(p: Path) -> tuple:
    probe_p = Path(p)
    while not probe_p.exists() and probe_p.parent != probe_p:
        probe_p = probe_p.parent
    try:
        u = shutil.disk_usage(str(probe_p))
        return int(u.free), int(u.total)
    except OSError:
        return None, None


def hub_info() -> dict:
    env_val = os.environ.get('HARNESS_HUB_DIR')
    cfg = read_json(hub_config_path(), {}) or {}
    h = hub()
    configured = str(cfg['hub_dir']) if isinstance(cfg, dict) and cfg.get('hub_dir') else None
    usable = bool(configured) and _volume_present(configured)
    src = 'env' if env_val else ('config' if usable else 'default')
    free, total = _disk_stats(h)
    drives = []
    roots = list(os.listdrives()) if hasattr(os, 'listdrives') else ['/']
    for r in roots:
        rf, rt = _disk_stats(Path(r))
        if rt:
            drives.append({'root': norm_path(r).rstrip('/') + '/', 'free_bytes': rf, 'total_bytes': rt})
    return {'hub': norm_path(h), 'source': src, 'locked_by_env': bool(env_val),
            'configured': norm_path(configured) if configured else None,
            'config_unavailable': bool(configured) and not usable,  # its volume is missing here: default in use
            'free_bytes': free, 'total_bytes': total, 'drives': drives}


# session files that may carry absolute paths into the session's own directory (uploads, turn out/, worktrees)
_RELOCATE_FILES = ('session.json', 'seats.json', 'state.json', 'log.jsonl', 'steps.jsonl', 'fills.jsonl',
                   'probe.json')


def _relocate_session(target: Path, old_dir: Path) -> None:
    """A session directory was copied from old_dir to target: re-point what it owns.  Absolute references into the
    old session directory become references into the copy; a worktree is not copied (its git registration belongs
    to the original), so worktree_dir is cleared and the copy makes its own on first use."""
    old_p, new_p = norm_path(old_dir).encode('utf-8'), norm_path(target).encode('utf-8')
    names = [target / n for n in _RELOCATE_FILES] + sorted((target / 'turns').glob('t-*/turn.json'))
    for f in names:
        try:
            raw = f.read_bytes()
        except OSError:
            continue
        if old_p in raw:
            f.write_bytes(raw.replace(old_p, new_p))
    doc = read_json(target / 'seats.json', {}) or {}
    changed = False
    for seat in doc.get('seats') or []:
        if seat.get('worktree_dir') and not os.path.isdir(seat['worktree_dir']):
            seat['worktree_dir'] = None
            changed = True
    if changed:
        write_json_atomic(target / 'seats.json', doc)
    sess = read_json(target / 'session.json', {}) or {}
    wt_base = norm_path(target / 'worktrees')
    roots = [r for r in sess.get('roots') or [] if not (under_norm(r, wt_base) and not os.path.isdir(r))]
    if roots != (sess.get('roots') or []):
        sess['roots'] = roots
        write_json_atomic(target / 'session.json', sess)


def _hub_busy(root: Path) -> list:
    """Session ids under `root` with a turn, settlement, or baseline scan in flight."""
    out = []
    base = root / 'sessions'
    for d in (sorted(base.iterdir()) if base.is_dir() else []):
        if d.name.startswith('.') or not (d / 'session.json').is_file():
            continue
        b = (read_json(d / 'session.json', {}) or {}).get('baseline') or {}
        scanning = bool(b.get('pid')) and pid_alive(b['pid'], b.get('pid_ctime')) and (
            b.get('state') == 'scanning' or b.get('inline') in ('pending', 'running'))
        if _inflight_turns(d) or scanning:
            out.append(d.name)
    return out


def set_hub_dir(new_dir, migrate: bool = False) -> dict:
    if os.environ.get('HARNESS_HUB_DIR'):
        raise BoardError('HARNESS_HUB_DIR env is set (demo/test mode); launch normal mode to switch drive', 409)
    raw = str(new_dir or '').strip()
    if not raw:
        raise BoardError('hub_dir is required', 400)
    dst = Path(os.path.abspath(os.path.expanduser(os.path.expandvars(raw))))
    with HUB_GATE.exclusive():  # no mutating request runs while the data root moves
        old = hub()
        busy = _hub_busy(old)
        if busy:
            raise BoardError('stop running turns before switching hub directory', 409, running=busy)
        try:
            (dst / 'sessions').mkdir(parents=True, exist_ok=True)
        except OSError as ex:
            raise BoardError(f'cannot create directory {norm_path(dst)}: {ex}', 400)
        migrated = []
        if migrate and old.is_dir() and path_key(old) != path_key(dst):
            old_s = old / 'sessions'
            if old_s.is_dir():
                for sd in sorted(old_s.iterdir()):
                    if sd.name.startswith('.') or not sd.is_dir():
                        continue
                    target = dst / 'sessions' / sd.name
                    if not target.exists():
                        shutil.copytree(sd, target, ignore=lambda src, names, top=str(sd): [
                            n for n in names if n.endswith('.lock') or (
                                n == 'worktrees' and os.path.normcase(src) == os.path.normcase(top))])
                        _relocate_session(target, sd)
                        migrated.append(sd.name)
            for fname in ('defaults.json', 'adapters.json', 'trash.jsonl'):
                if (old / fname).is_file() and not (dst / fname).exists():
                    shutil.copy2(old / fname, dst / fname)
            if (old / 'lenses').is_dir():
                for ld in (old / 'lenses').iterdir():
                    if ld.is_dir() and not (dst / 'lenses' / ld.name).exists():
                        (dst / 'lenses').mkdir(parents=True, exist_ok=True)
                        shutil.copytree(ld, dst / 'lenses' / ld.name)
        write_json_atomic(hub_config_path(), {'hub_dir': norm_path(dst), 'updated': now_iso()})
        with _ECACHE_LOCK:
            _ECACHE.clear()
        _RECOVER_AT.clear()
        with hub_pinned(dst):  # the caller's own pin (if any) still names the old root
            info = hub_info()
    return {**info, 'previous': norm_path(old), 'migrated': migrated}


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec='seconds')


def parse_iso(s):
    try:
        return _dt.datetime.fromisoformat(str(s)).timestamp()
    except (TypeError, ValueError):
        return None


def clip(text, limit) -> str:
    """Display-only shortening (live events, step labels, excerpts).  limit 0/None = no limit."""
    s = '' if text is None else str(text)
    limit = int(limit or 0)
    return s if limit <= 0 or len(s) <= limit else s[: max(0, limit - 1)] + '…'


def norm_path(p) -> str:
    s = os.path.abspath(str(p)).replace('\\', '/')
    if len(s) > 1 and s[1] == ':':
        s = s[0].upper() + s[1:]
    return s


def path_key(p) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def under(path, base) -> bool:
    a, b = path_key(path), path_key(base)
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:  # different drives
        return False


def read_json(path, default=None, patience: float = 5.0, strict: bool = False):
    """Read a JSON file that other threads/processes replace atomically (write_text_atomic).
    Windows: while a replace is in flight the target can refuse to open (PermissionError: sharing violation /
    delete pending) for a moment — retried until `patience` runs out (writers give up after ~4 s).  Unparsable
    content is retried briefly too (atomic writers never leave it; a foreign non-atomic writer might).  Only a
    file that is really absent, or still unreadable after the wait, yields `default`.
    strict=True (read-modify-write transactions): only a really absent file yields `default`; a file that exists
    but stays unreadable or unparsable raises, so the caller never rewrites it from an empty shell."""
    deadline = time.monotonic() + patience
    bad = 0
    while True:
        try:
            with open(path, 'rb') as f:
                raw = f.read()
        except FileNotFoundError:
            return default
        except OSError as ex:  # sharing violation / delete pending during a replace
            if time.monotonic() > deadline or os.path.isdir(path):
                if strict:
                    raise BoardError(f'cannot read {Path(path).name}: {ex}', 503)
                return default
            time.sleep(0.01)
            continue
        try:
            return json.loads(raw.decode('utf-8-sig'))
        except (ValueError, UnicodeDecodeError):
            bad += 1
            if bad > 10 or time.monotonic() > deadline:
                if strict:
                    raise BoardError(f'{Path(path).name} is damaged (not valid JSON); left untouched', 500)
                return default
            time.sleep(0.02)


def write_text_atomic(path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    tmp.write_bytes(text.encode('utf-8'))
    for _ in range(200):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # a reader holds the target open (Windows)
            time.sleep(0.02)
    os.replace(tmp, path)


def write_json_atomic(path, obj) -> None:
    write_text_atomic(path, json.dumps(obj, ensure_ascii=False, indent=1) + '\n')


def append_jsonl(path, obj) -> None:
    with open(path, 'ab') as f:
        f.write((json.dumps(obj, ensure_ascii=False) + '\n').encode('utf-8'))


def read_jsonl(path) -> list:
    rows, _ = read_jsonl_from(path, 0)
    return rows


def read_jsonl_from(path, offset: int):
    """Complete lines from byte offset on; returns (rows, new_offset). A half-written last line is left for later."""
    try:
        with open(path, 'rb') as f:
            f.seek(offset)
            data = f.read()
    except FileNotFoundError:
        return [], offset
    end = data.rfind(b'\n')
    if end < 0:
        return [], offset
    rows = []
    for line in data[:end + 1].splitlines():
        if line.strip():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows, offset + end + 1


def est_tokens(s: str) -> int:
    ascii_n = sum(1 for c in s if ord(c) < 128)
    return int(ascii_n / 4 + (len(s) - ascii_n) * 0.9) + (1 if s else 0)


def deep_copy(o):
    return json.loads(json.dumps(o))


# ----------------------------------------------------------------------------------------------------------------------
# policy data: kit/defaults.json (+ HUB/defaults.json) and kit texts (HUB/<name> overrides kit/<name>)

def _merge_over(base: dict, over: dict) -> dict:
    """Deep merge: objects merge key by key (recursively), null deletes a key, anything else replaces."""
    out = dict(base)
    for k, v in (over or {}).items():
        if k.startswith('_'):
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_over(out[k], v)
        elif v is None:
            out.pop(k, None)
        else:
            out[k] = v
    return out


def load_defaults() -> dict:
    """Policy defaults.  Without any file the kernel runs on empty shells (no markers, no ignores, no limits)."""
    base = read_json(ROOT / 'kit' / 'defaults.json', {}) or {}
    out = _merge_over({k: v for k, v in base.items() if not k.startswith('_')}, read_json(hub() / 'defaults.json', {}))
    return deep_copy(out)


def dflt(section, key=None, fallback=None):
    sec = load_defaults().get(section)
    if key is None:
        return sec if sec is not None else fallback
    v = (sec or {}).get(key) if isinstance(sec, dict) else None
    return fallback if v is None else v


def kit_text(name) -> str:
    for p in (hub() / name, ROOT / 'kit' / name):
        try:
            return p.read_text(encoding='utf-8-sig')
        except OSError:
            continue
    return ''


_SECTION_RX = re.compile(r'\{\{#(\w+)\}\}(.*?)\{\{/\1\}\}', re.S)
_VAR_RX = re.compile(r'\{\{(\w+)\}\}')


def render_template(tpl: str, vars_: dict, order) -> str:
    """{{x}} substitution; {{#x}}…{{/x}} is dropped when x is empty.  No template: non-empty parts joined by a
    blank line, in `order`."""
    def val(k):
        return str(vars_.get(k) or '').strip('\n')

    if not (tpl or '').strip():
        return '\n\n'.join(val(k).strip() for k in order if val(k).strip())
    # Layout clean-up touches only the template skeleton, never the substituted board content.
    s = _SECTION_RX.sub(lambda m: m.group(2) if val(m.group(1)).strip() else '', tpl.replace('\r\n', '\n'))
    s = re.sub(r'(?m)^[ \t]*\{\{(\w+)\}\}[ \t]*$\n?', lambda m: m.group(0) if val(m.group(1)).strip() else '', s)
    s = re.sub(r'\n{3,}', '\n\n', re.sub(r'(?m)[ \t]+$', '', s)).strip()
    return _VAR_RX.sub(lambda m: val(m.group(1)), s).strip()


# ----------------------------------------------------------------------------------------------------------------------
# cross-process file lock (re-entrant within a process, thread-safe)

class _LockState:
    def __init__(self):
        self.rlock = threading.RLock()
        self.depth = 0
        self.fh = None


_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()


def _os_lock(path: Path, timeout: float):
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, 'a+b')
    deadline = time.monotonic() + timeout
    while True:
        try:
            if IS_WIN:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            if time.monotonic() > deadline:
                fh.close()
                raise BoardError(f'timed out waiting for lock {path}', 503)
            time.sleep(0.01)


def _os_unlock(fh) -> None:
    try:
        if IS_WIN:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


@contextlib.contextmanager
def file_lock(path, timeout: float = 60):
    path = Path(path)
    key = os.path.normcase(os.path.abspath(path))
    with _LOCKS_GUARD:
        st = _LOCKS.setdefault(key, _LockState())
    if not st.rlock.acquire(timeout=timeout):
        raise BoardError(f'timed out waiting for lock {path}', 503)
    try:
        if st.depth == 0:
            st.fh = _os_lock(path, timeout)
        st.depth += 1
        try:
            yield
        finally:
            st.depth -= 1
            if st.depth == 0:
                fh, st.fh = st.fh, None
                _os_unlock(fh)
    finally:
        st.rlock.release()


# ----------------------------------------------------------------------------------------------------------------------
# processes: exact PID liveness (with creation time) and exact PID tree kill — never by image name

if IS_WIN:
    _K32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _K32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _K32.OpenProcess.restype = wintypes.HANDLE
    _K32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _K32.GetExitCodeProcess.restype = wintypes.BOOL
    _K32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _K32.GetProcessTimes.restype = wintypes.BOOL
    _K32.CloseHandle.argtypes = [wintypes.HANDLE]
    _K32.CloseHandle.restype = wintypes.BOOL


def process_create_time(pid):
    """Creation time of a live process; None if no such live process; -1 if alive but not queryable."""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if IS_WIN:
        handle = _K32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return -1 if ctypes.get_last_error() == 5 else None
        try:
            code = wintypes.DWORD()
            if not _K32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return -1
            if code.value != 259:  # STILL_ACTIVE
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            if not _K32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                return -1
            return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            _K32.CloseHandle(handle)
    try:  # pragma: no cover
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return -1
    try:  # pragma: no cover
        with open(f'/proc/{pid}/stat') as f:
            fields = f.read().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':  # exited, not yet reaped by its parent: not alive (Linux, 2026-12-01)
            return None
        return int(fields[19])
    except Exception:
        return -1


def pid_alive(pid, create_time=None) -> bool:
    """Conservative liveness for bookkeeping (locks, runners): when either creation time is unknown the answer is
    'alive' — a wrong 'alive' only delays a reclaim.  Never use it to decide a kill (see pid_is)."""
    ct = process_create_time(pid)
    if ct is None:
        return False
    if create_time in (None, 0, -1) or ct == -1:
        return True
    return int(ct) == int(create_time)


def pid_is(pid, create_time) -> bool:
    """Strict identity: a live process with this PID whose creation time is known and equals `create_time`."""
    if create_time in (None, 0, -1):
        return False
    ct = process_create_time(pid)
    try:
        return ct not in (None, -1) and int(ct) == int(create_time)
    except (TypeError, ValueError):
        return False


def kill_tree(pid, create_time=None) -> bool:
    """End the process tree of exactly this process.  Without a verifiable identity (creation time missing on
    either side, or different) nothing is killed: a recycled PID must never take a stranger down."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid() or not pid_is(pid, create_time):
        return False
    if IS_WIN:
        r = subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'], capture_output=True)
        return r.returncode == 0
    try:  # pragma: no cover
        # never the group we are in ourselves (a test's sleeper shares pytest's group, 2026-12-01)
        if os.getpgid(pid) != os.getpgid(0):
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
        return True
    except OSError:
        return False


# ----------------------------------------------------------------------------------------------------------------------
# git (temporary-index tree snapshots; the real index is never written)

def run_git(args, cwd, env=None, *, timeout=60, input=None):
    argv = ['git', *args]
    try:
        return subprocess.run(argv, cwd=str(cwd), env=env, input=input, capture_output=True,
                              creationflags=_NO_WINDOW, timeout=timeout)
    except FileNotFoundError:
        # no git on this machine: every caller already treats a failed git call as "not a git folder", which
        # falls back to plain file snapshots
        return subprocess.CompletedProcess(argv, 127, b'', b'git: command not found\n')
    except subprocess.TimeoutExpired as ex:
        return subprocess.CompletedProcess(argv, 124, ex.stdout or b'',
                                           (ex.stderr or b'') + f'\n{ex}\n'.encode('utf-8'))


def git_toplevel(path):
    if not path or not Path(path).is_dir():
        return None
    r = run_git(['rev-parse', '--show-toplevel'], path)
    top = r.stdout.decode('utf-8', 'replace').strip() if r.returncode == 0 else ''
    return top or None


def git_snapshot(root, *, paths=None, exact=False):
    top = root if paths is not None else git_toplevel(root)
    if not top:
        return None
    rels = [os.path.relpath(p, top).replace('\\', '/') for p in (paths or [root])]
    add = ['add', '-A', '--', *['.' if p == '.' else f':(literal){p}' for p in rels]]
    real_index = run_git(['rev-parse', '--path-format=absolute', '--git-path', 'index'], top).stdout.decode().strip()
    tmpdir = tempfile.mkdtemp(prefix='hb_idx_')
    try:
        tmp_index = os.path.join(tmpdir, 'index')
        if real_index and os.path.isfile(real_index):
            with contextlib.suppress(OSError):
                shutil.copy2(real_index, tmp_index)  # only as a stat cache; keep mtime for racy-git
        env = dict(os.environ, GIT_INDEX_FILE=tmp_index)
        if exact and os.path.isfile(tmp_index):
            # A tree preserves the staged file set and modes without carrying the index stat cache.
            staged = run_git(['write-tree'], top, env)
            os.remove(tmp_index)
            if staged.returncode == 0:
                run_git(['read-tree', staged.stdout.decode('ascii').strip()], top, env)
        if run_git(add, top, env).returncode != 0:
            with contextlib.suppress(OSError):
                os.remove(tmp_index)
            if run_git(add, top, env).returncode != 0:
                return None
        r = run_git(['write-tree'], top, env)
        return (top, r.stdout.decode().strip()) if r.returncode == 0 else None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def git_diff_patch(top, a, b, *, paths=()) -> bytes:
    pathspecs = [':(literal)' + os.path.relpath(p, top).replace(os.sep, '/') for p in paths]
    r = run_git(['diff', '--binary', '--no-renames', '--no-ext-diff', '--no-textconv', a, b, '--', *pathspecs], top)
    return r.stdout if r.returncode == 0 else b''


_NO_WINDOW = 0x08000000 if IS_WIN else 0


# ----------------------------------------------------------------------------------------------------------------------
# sessions (lifecycle: active | archived; permanent delete leaves a tombstone in HUB/trash.jsonl)

