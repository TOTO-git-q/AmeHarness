#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""board.py — harness-board kernel + CLI.  Contract: ARCHITECTURE.md (§1–§4, §7, §8).

Mechanism only: append-only log, cross-process locks, seats/leases/queues, turns, harness adapters (data-driven,
kit/adapters.json), stream dialect parsers, file probes, content-addressed snapshots, workspace write locks.
Roles, wording, formats and thresholds live in kit/ (defaults.json, prompt.*.md, convention.md) and
session.json / seats.json, never here.
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import datetime as _dt
import fnmatch
import functools
import glob
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat as _stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import uuid
from pathlib import Path
import mimetypes
from urllib.parse import quote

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
    """Session ids under `root` with a running / queued turn or a baseline scan in flight (read strictly from the
    busy index and the turn files, never from a state digest)."""
    out = []
    base = root / 'sessions'
    for d in (sorted(base.iterdir()) if base.is_dir() else []):
        if d.name.startswith('.') or not (d / 'session.json').is_file():
            continue
        b = (read_json(d / 'session.json', {}) or {}).get('baseline') or {}
        scanning = bool(b.get('pid')) and pid_alive(b['pid'], b.get('pid_ctime')) and (
            b.get('state') == 'scanning' or b.get('inline') in ('pending', 'running'))
        if _busy_turns(d) or scanning:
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


def git_snapshot(root, *, paths=None):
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
        if run_git(add, top, env).returncode != 0:
            with contextlib.suppress(OSError):
                os.remove(tmp_index)
            if run_git(add, top, env).returncode != 0:
                return None
        r = run_git(['write-tree'], top, env)
        return (top, r.stdout.decode().strip()) if r.returncode == 0 else None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def git_diff_patch(top, a, b) -> bytes:
    r = run_git(['diff', '--binary', '--no-renames', a, b], top)
    return r.stdout if r.returncode == 0 else b''


_NO_WINDOW = 0x08000000 if IS_WIN else 0


# ----------------------------------------------------------------------------------------------------------------------
# sessions (lifecycle: active | archived; permanent delete leaves a tombstone in HUB/trash.jsonl)

SID_RX = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$')
SEAT_RX = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$')
SESSION_FACTS = ('id', 'created', 'status', 'archived_at', 'baseline')  # not writable through PATCH /session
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

_ECACHE: dict = {}
_ECACHE_LOCK = threading.Lock()


def _file_ident(st) -> tuple:
    """What tells one file from another that later took its name (a session deleted and re-created with the same id
    by another process): volume + file id, plus the creation time where the platform records one."""
    born = getattr(st, 'st_birthtime_ns', None)
    if born is None and IS_WIN:
        born = st.st_ctime_ns
    return (st.st_dev, st.st_ino, born)


def load_entries(sid_or_dir) -> list:
    d = sid_or_dir if isinstance(sid_or_dir, Path) else sdir(sid_or_dir)
    path = d / 'log.jsonl'
    key = str(path)
    with _ECACHE_LOCK:
        ident, off, rows = _ECACHE.get(key, (None, 0, []))
        try:
            st = path.stat()
        except FileNotFoundError:
            _ECACHE.pop(key, None)
            return []
        now_ident = _file_ident(st)
        if now_ident != ident or st.st_size < off:  # another file under the same name, or truncated: start over
            off, rows = 0, []
        if st.st_size > off:
            new, off = read_jsonl_from(path, off)
            rows = rows + new
        _ECACHE[key] = (now_ident, off, rows)
        return rows


def _norm_to(to):
    if to is None:
        return []
    if isinstance(to, str):
        return [t.strip() for t in to.split(',') if t.strip()]
    return [str(t) for t in to]


def append_entry(sid, e: dict) -> dict:
    d = sdir(sid)
    with file_lock(d / '.log.lock'):
        rows = load_entries(d)
        seq = (rows[-1].get('seq', 0) if rows else 0) + 1
        re_ = e.get('re')
        entry = {'seq': seq, 'ts': now_iso(), 'from': str(e.get('from') or HUMAN), 'to': _norm_to(e.get('to')),
                 're': int(re_) if re_ not in (None, '') else None, 'kind': str(e.get('kind') or 'msg'),
                 'text': '' if e.get('text') is None else str(e.get('text')),
                 'refs': e.get('refs') or [], 'data': e.get('data') or {}}
        for k, v in e.items():  # unknown fields are stored and forwarded as-is
            if k not in entry:
                entry[k] = v
        append_jsonl(d / 'log.jsonl', entry)
        load_entries(d)
        save_state(sid)
    return entry


# kind -> op -> (states it applies to, resulting state).  Unknown kinds/ops are stored and ignored.
TRANSITIONS = {
    'pin': {'accept': (('proposed',), 'active'), 'unpin': (('active', 'proposed'), 'removed'),
            'dismiss': (('active', 'proposed'), 'removed'), 'veto': (('proposed',), 'removed')},
    'ask': {'resolve': (('open',), 'resolved'), 'done': (('open',), 'resolved'), 'dismiss': (('open',), 'resolved')},
    'worklog': {'pin': (('open', 'vetoed', 'acked'), 'pinned'), 'veto': (('open', 'pinned', 'acked'), 'vetoed'),
                'ack': (('open',), 'acked')},
    'note': {'resolve': (('open',), 'resolved'), 'done': (('open',), 'resolved'), 'dismiss': (('open',), 'dismissed')},
}
PROPOSE_OPS = {'done': 'done', 'dismiss': 'dismissed', 'veto': 'dismissed'}


def has_propose(e) -> bool:
    return isinstance(e.get('data'), dict) and isinstance(e['data'].get('propose'), dict)


def reduce_entries(rows, trust) -> tuple:
    """seq -> state for stateful kinds, seq -> state for proposals."""
    st, pst, by = {}, {}, {}
    trust = set(trust or [HUMAN])
    for e in rows:
        s, k = e.get('seq'), e.get('kind')
        by[s] = e
        if k == 'pin':
            st[s] = 'active' if e.get('from') in trust else 'proposed'
        elif k in TRANSITIONS:
            st[s] = 'open'
        if has_propose(e):
            pst[s] = 'open'
        tgt = by.get(e.get('re'))
        if tgt is None:
            continue
        r = tgt['seq']
        if k == 'mark':
            op = (e.get('data') or {}).get('op')
            if r in pst and pst[r] == 'open' and op in PROPOSE_OPS:
                pst[r] = PROPOSE_OPS[op]
            rule = TRANSITIONS.get(tgt.get('kind'), {}).get(op)
            if rule and st.get(r) in rule[0]:
                st[r] = rule[1]
        elif tgt.get('kind') == 'ask' and st.get(r) == 'open':
            asked = tgt.get('to') or []
            if e.get('from') != tgt.get('from') and (e.get('from') in asked or '*' in asked or not asked):
                st[r] = 'resolved'
    return st, pst


def with_state(e, st, pst) -> dict:
    v = dict(e)
    s = e.get('seq')
    v['state'] = st.get(s, pst.get(s))
    if s in pst:
        v['propose_state'] = pst[s]
    return v


# ----------------------------------------------------------------------------------------------------------------------
# adapters (kit/adapters.json, overridden/extended per harness name by HUB/adapters.json)

def load_adapters() -> dict:
    base = read_json(ROOT / 'kit' / 'adapters.json', {}) or {}
    over = read_json(hub() / 'adapters.json', {}) or {}
    out = {k: dict(v) for k, v in base.items() if not k.startswith('_') and isinstance(v, dict)}
    for k, v in over.items():
        if k.startswith('_') or not isinstance(v, dict):
            continue
        merged = {**out.get(k, {}), **v}
        out[k] = {mk: mv for mk, mv in merged.items() if mv is not None}
    return out


_MODEL_DISCOVER_TTL = 60.0
_MODEL_DISCOVER_CACHE: dict = {}


def _dot_get(obj, path: str):
    cur = obj
    for part in str(path or '').split('.'):
        if not part:
            continue
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _extract_catalog_items(raw_items, spec: dict) -> list:
    if not isinstance(raw_items, list):
        return []
    exclude = spec.get('exclude') or {}
    fields = spec.get('fields') or {}
    id_key = fields.get('id', 'id')
    eff_item_key = fields.get('efforts_item_key')
    out, seen = [], set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        if any((_dot_get(raw, ek) in ev if isinstance(ev, list) else _dot_get(raw, ek) == ev)
               for ek, ev in exclude.items()):
            continue
        mid = _dot_get(raw, id_key)
        if not mid:
            continue
        mid = str(mid).strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        item: dict = {'id': mid}
        for target_key in ('label', 'desc', 'default_effort'):
            src_key = fields.get(target_key)
            if src_key:
                val = _dot_get(raw, src_key)
                if val not in (None, ''):
                    item[target_key] = str(val).strip()
        if fields.get('ctx_window'):
            ctx = _dot_get(raw, fields['ctx_window'])
            if isinstance(ctx, (int, float)) and ctx > 0:
                item['ctx_window'] = int(ctx)
        if 'efforts' in fields:
            eff_raw = _dot_get(raw, fields['efforts']) if fields['efforts'] else None
            effs = []
            if isinstance(eff_raw, list):
                for x in eff_raw:
                    v = _dot_get(x, eff_item_key) if (eff_item_key and isinstance(x, dict)) else x
                    if v not in (None, ''):
                        s = str(v).strip()
                        if s and s not in effs:
                            effs.append(s)
            item['efforts'] = effs
        out.append(item)
    return out


def _run_discover_cli(name: str, ad: dict, spec: dict) -> str:
    argv = resolve_exe(name, ad) + [str(x) for x in (spec.get('args') or [])]
    env = os.environ.copy()
    for k in ad.get('clear_env') or []:
        env.pop(k, None)
    kw = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if IS_WIN else {}
    res = subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', errors='replace',
                         timeout=float(spec.get('timeout_sec') or 10), env=env, **kw)
    return res.stdout if res.returncode == 0 else ''


def _group_by_effort_suffix(items: list, spec: dict) -> list:
    pat = spec.get('effort_suffix_regex')
    if not pat:
        return items
    eff_re = re.compile(str(pat), re.I)
    lbl_pat = spec.get('label_suffix_regex')
    lbl_re = re.compile(str(lbl_pat), re.I) if lbl_pat else None
    out, groups = [], {}
    for item in items:
        mid = item['id']
        m = eff_re.search(mid)
        if not m:
            standalone = dict(item)
            standalone['efforts'] = []
            out.append(standalone)
            continue
        tier = m.group(1).lower()
        base_id = mid[:m.start()]
        raw_lbl = item.get('label') or ''
        base_lbl = lbl_re.sub('', raw_lbl).strip() if (raw_lbl and lbl_re) else (raw_lbl or base_id)
        grp = groups.get(base_id)
        if grp is None:
            grp = {'id': mid, 'base_id': base_id, 'label': base_lbl, 'efforts': [],
                   'effort_models': {}, 'default_effort': tier}
            for k in ('desc', 'ctx_window'):
                if item.get(k):
                    grp[k] = item[k]
            groups[base_id] = grp
            out.append(grp)
        grp['effort_models'][tier] = mid
        if tier not in grp['efforts']:
            grp['efforts'].append(tier)
    rank = {tier: i for i, tier in enumerate(spec.get('tier_order') or [])}
    for grp in groups.values():
        grp['efforts'].sort(key=lambda tier: (rank.get(tier, len(rank)), tier))
    return out


def discover_models(name: str, ad: dict, refresh: bool = False) -> list:
    spec = ad.get('model_discovery')
    if not isinstance(spec, dict):
        return []
    cache_key = (name, json.dumps({'exe': ad.get('exe'), 'spec': spec}, sort_keys=True),
                 tuple(sorted(ad.get('clear_env') or [])))
    now = time.monotonic()
    hit = _MODEL_DISCOVER_CACHE.get(cache_key)
    if not refresh and hit and now - hit[0] < _MODEL_DISCOVER_TTL:
        return [dict(m) for m in hit[1]]
    kind = str(spec.get('kind') or '').strip()
    items: list = []
    try:
        if kind == 'json-file':
            candidates = []
            for pat in spec.get('paths') or []:
                expanded = os.path.expandvars(os.path.expanduser(str(pat)))
                for match in glob.glob(expanded):
                    p = Path(match)
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    if _stat.S_ISREG(st.st_mode):
                        candidates.append((st.st_mtime, p))
            candidates.sort(key=lambda candidate: candidate[0], reverse=True)
            for _, p in candidates:
                try:
                    data = read_json(p)
                    raw_items = _dot_get(data, spec['items_path']) if spec.get('items_path') else data
                    items = _extract_catalog_items(raw_items, spec)
                except (OSError, ValueError, BoardError):
                    continue
                if items:
                    break
        elif kind == 'cli-json':
            raw = _run_discover_cli(name, ad, spec)
            data = json.loads(raw) if raw.strip() else None
            if data is not None:
                raw_items = _dot_get(data, spec['items_path']) if spec.get('items_path') else data
                items = _extract_catalog_items(raw_items, spec)
        elif kind in ('cli-tsv', 'cli-lines'):
            raw = _run_discover_cli(name, ad, spec)
            skip_re = re.compile(spec['skip_regex']) if spec.get('skip_regex') else None
            seen = set()
            for line in raw.splitlines():
                s = line.strip()
                if not s or (skip_re and skip_re.search(s)):
                    continue
                if kind == 'cli-tsv' and '\t' in s:
                    parts = line.split('\t', 2)
                    mid = parts[0].strip()
                    lbl = parts[1].strip() if len(parts) > 1 else ''
                    desc = parts[2].strip() if len(parts) > 2 else ''
                else:
                    mid, lbl, desc = s.split()[0] if kind == 'cli-tsv' else s, '', ''
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                entry: dict = {'id': mid}
                if lbl:
                    entry['label'] = lbl
                if desc:
                    entry['desc'] = desc
                items.append(entry)
        if items and spec.get('effort_suffix_regex'):
            items = _group_by_effort_suffix(items, spec)
    except Exception:
        items = []
    if not items:
        cached = _MODEL_DISCOVER_CACHE.get(cache_key)
        if cached:
            return [dict(m) for m in cached[1]]
    _MODEL_DISCOVER_CACHE[cache_key] = (now, items)
    return [dict(m) for m in items]


def adapters_public(refresh: bool = False) -> dict:
    """What a UI may know about each harness: enough to label seats and offer (never enforce) input hints."""
    fields = ('vendor', 'label', 'parser', 'handle', 'cache_ttl_sec', 'models', 'model_catalog', 'efforts',
              'ctx_window', 'default_access', 'access_meta')
    out = {}
    for k, v in load_adapters().items():
        entry = {**{f: v.get(f) for f in fields if v.get(f) is not None}, 'access': sorted((v.get('access') or {}))}
        # whether this machine has the CLI at all (the picker greys out the missing ones); its path stays private
        try:
            entry['available'] = bool(resolve_exe(k, v))
        except BoardError:
            entry['available'] = False
        if isinstance(v.get('model_discovery'), dict):
            found = discover_models(k, v, refresh=refresh)
            if found:
                entry['model_catalog'] = found
                entry['models'] = [m['id'] for m in found]
                if 'efforts' not in entry:
                    seen_eff = []
                    for m in found:
                        for ef in m.get('efforts') or []:
                            if ef not in seen_eff:
                                seen_eff.append(ef)
                    entry['efforts'] = seen_eff
        out[k] = entry
    return out


def access_spec(ad, seat) -> dict:
    return (ad.get('access') or {}).get(seat.get('access') or '') or {}


def needs_ws_lock(ad, seat) -> bool:
    return access_spec(ad, seat).get('lock') != 'shared'


def get_adapter(name) -> dict:
    ad = load_adapters().get(name)
    if not ad:
        raise BoardError(f'no adapter for harness {name!r} (kit/adapters.json or HUB/adapters.json)')
    return ad


def resolve_exe(name, ad) -> list:
    """{python} = the interpreter running this kernel, {root} = the folder it was installed in: what an adapter whose
    "CLI" is a driver shipped with Harness (drivers/) needs, also on a machine with no Python of its own."""
    own = {'python': sys.executable, 'root': str(ROOT)}
    for cand in ad.get('exe') or []:
        argv = [os.path.expandvars(os.path.expanduser(_PH.sub(lambda m: own.get(m.group(1), m.group(0)), x)))
                for x in ([cand] if isinstance(cand, str) else cand)]
        if not argv:
            continue
        first = argv[0] if os.path.isfile(argv[0]) else shutil.which(argv[0])
        if not first:
            continue
        if any(('/' in x or '\\' in x) and not os.path.exists(x) for x in argv[1:]):
            continue
        return [first] + argv[1:]
    raise BoardError(f'executable for harness {name!r} not found (adapter "exe")', 500)


_PH = re.compile(r'\{(\w+)\}')


def expand_args(tpl, vars_: dict) -> list:
    """Template items are strings or groups (lists); a bare string is a group of one.  A group that references a
    list-valued variable repeats once per element (an empty list drops it): that is how {add_dir} {image}
    {image_dir} work, and why a bare "{access_args}" / "{extra_args}" splices its list.  A group whose scalar
    placeholder is empty is dropped.  Unknown names stay literal.  access_args/extra_args not placed by the
    template are appended at the end."""
    def fill(s, v):
        return _PH.sub(lambda m: str(v[m.group(1)]) if m.group(1) in v and v[m.group(1)] is not None
                       else m.group(0), s)

    out = []
    for item in tpl or []:
        group = [str(x) for x in (item if isinstance(item, list) else [item])]
        names = [n for x in group for n in _PH.findall(x) if n in vars_]
        lists = list(dict.fromkeys(n for n in names if isinstance(vars_[n], (list, tuple))))
        scalars = [n for n in names if n not in lists]
        if any(vars_[n] in (None, '') for n in scalars):
            continue
        if not lists:
            out += [fill(x, vars_) for x in group]
            continue
        for i in range(min(len(vars_[n]) for n in lists)):  # several list names in one group advance together
            v = {**vars_, **{n: vars_[n][i] for n in lists}}
            out += [fill(x, v) for x in group]
    for splice in ('access_args', 'extra_args'):  # not placed by the template: append
        if not any('{' + splice + '}' in json.dumps(i) for i in tpl or []):
            out += [str(x) for x in vars_.get(splice) or []]
    return out


def session_log_path(ad, handle):
    """The CLI's own record of a conversation (adapter `session_log.glob`, `{handle}` filled in), newest match."""
    spec = (ad or {}).get('session_log') or {}
    if not spec or not handle:
        return None
    for pat in spec.get('glob') or []:
        pat = os.path.expanduser(os.path.expandvars(str(pat).replace('{handle}', str(handle))))
        hits = glob.glob(pat, recursive=True)
        if hits:
            return max(hits, key=lambda p: os.path.getmtime(p))
    return None


def _dig(obj, path):
    for k in path or []:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(k)
    return obj


def read_session_log(ad, path, offset=0) -> dict:
    """What that record says from byte `offset` on: the last context size and window it reports, and whether the
    CLI compacted the conversation (`session_log.ctx` / `.window` are key paths, `.compacted` key path -> value)."""
    spec = (ad or {}).get('session_log') or {}
    out = {'ctx': None, 'window': None, 'compacted': False}
    try:
        rows, _ = read_jsonl_from(path, offset)
    except OSError:
        return out
    marks = list((spec.get('compacted') or {}).items())
    for r in rows:
        v, w = _dig(r, spec.get('ctx')), _dig(r, spec.get('window'))
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out['ctx'] = int(v)
        if isinstance(w, (int, float)) and not isinstance(w, bool):
            out['window'] = int(w)
        if marks and all(_dig(r, k.split('.')) == val for k, val in marks):
            out['compacted'] = True
    return out


def resume_switches_handle(ad) -> bool:
    return '{new_handle}' in json.dumps(ad.get('resume') or [])


def stdin_payload(ad, prompt: str) -> bytes:
    wrap = ad.get('stdin_json')
    if wrap is None:
        return prompt.encode('utf-8')

    def sub(o):
        if isinstance(o, str):
            return prompt if o == '{prompt}' else o
        if isinstance(o, list):
            return [sub(x) for x in o]
        if isinstance(o, dict):
            return {k: sub(v) for k, v in o.items()}
        return o
    return (json.dumps(sub(wrap), ensure_ascii=False) + '\n').encode('utf-8')


# ----------------------------------------------------------------------------------------------------------------------
# stream dialect parsers -> normalized events (ev, text, data).
# Kernel-internal evs: handle, final, error, compact.  Public evs: thinking text tool tool_end file usage.
# A parser is constructed with the adapter (dict) so dialect details that are policy (file_tools) stay data.


def _u(input_=0, cache_read=0, cache_write=0, output=0, scope='turn', **extra):
    d = {'input': int(input_ or 0), 'cache_read': int(cache_read or 0), 'cache_write': int(cache_write or 0),
         'output': int(output or 0), 'scope': scope}
    d.update(extra)
    return d


class TextParser:
    json_lines = False

    def __init__(self, ad=None):
        self.lines = []

    def feed_line(self, line):
        self.lines.append(line)
        return [('text', line, {'line': True})]

    def finish(self):
        return [('final', '\n'.join(self.lines).strip('\n'), {})]


class _JsonParser:
    json_lines = True

    def feed_line(self, line):
        if not line.strip():
            return []
        try:
            ev = json.loads(line)
        except ValueError:
            return [('text', line, {'raw': True})]
        return self.feed(ev) if isinstance(ev, dict) else []

    def finish(self):
        return []


class MessageStream(_JsonParser):
    def __init__(self, ad=None):
        self.tools = {}
        self.file_tools = set((ad or {}).get('file_tools') or [])
        self._streamed = {}   # (stream index, kind) -> text streamed so far for that block of the current message

    def _take_streamed(self, kind, text):
        """True when this block of an assistant payload was already shown as deltas. Matched by kind and text, not
        by index: the CLI sends each finished block as its own payload numbered from 0, while the stream numbers the
        blocks within the whole message (a thinking block first puts the text at 1), so index matching repeated the
        whole reply in the live view."""
        for k in [k for k in self._streamed if k[1] == kind]:
            if self._streamed[k].strip() == (text or '').strip():
                del self._streamed[k]
                return True
        return False

    def feed(self, ev):
        t, out = ev.get('type'), []
        if t == 'system':
            if ev.get('subtype') == 'init' and ev.get('session_id'):
                out.append(('handle', ev['session_id'], {}))
            elif ev.get('subtype') == 'compact_boundary':
                out.append(('compact', '', ev.get('compact_metadata') or {}))
        elif t == 'stream_event':
            body = ev.get('event') or {}
            event = body.get('type')
            block, kind = {}, None
            if event == 'message_start':
                self._streamed.clear()
            elif event == 'content_block_start':
                block = body.get('content_block') or {}
                kind = block.get('type')
            elif event == 'content_block_delta':
                delta = body.get('delta') or {}
                if delta.get('type') in ('text_delta', 'thinking_delta'):
                    block, kind = delta, delta['type'].removesuffix('_delta')
            # A block stop leaves the streamed text recorded until the assistant payload for it arrives.
            if kind in ('text', 'thinking') and block.get(kind):
                out.append((kind, block[kind], {'delta': True}))
                key = (body.get('index'), kind)
                self._streamed[key] = self._streamed.get(key, '') + block[kind]
        elif t == 'assistant':
            msg = ev.get('message') or {}
            for b in msg.get('content') or []:
                bt = b.get('type')
                if bt in ('text', 'thinking'):
                    if not self._take_streamed(bt, b.get(bt, '')):
                        out.append((bt, b.get(bt, ''), {}))
                elif bt == 'tool_use':
                    name, inp = b.get('name', ''), b.get('input') or {}
                    target = inp.get('file_path') or inp.get('notebook_path') or ''
                    detail = target or inp.get('command') or inp.get('pattern') or inp.get('path') or ''
                    self.tools[b.get('id')] = (name, target)
                    out.append(('tool', f'{name} {detail}'.strip(), {'tool': name, 'id': b.get('id')}))
            self._streamed.clear()
            u = msg.get('usage')
            if isinstance(u, dict):
                out.append(('usage', '', self._usage(u, 'call')))
        elif t == 'user':
            content = (ev.get('message') or {}).get('content')
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get('type') == 'tool_result':
                    name, target = self.tools.get(b.get('tool_use_id'), ('', ''))
                    err = bool(b.get('is_error'))
                    out.append(('tool_end', name + (' error' if err else ' ok'),
                                {'tool': name, 'id': b.get('tool_use_id'), 'is_error': err}))
                    if name in self.file_tools and target and not err:
                        out.append(('file', target, {'tool': name}))
        elif t == 'result':
            self._streamed.clear()
            if ev.get('subtype') == 'success':
                out.append(('final', ev.get('result') or '', {}))
            if ev.get('is_error') or ev.get('subtype') != 'success':
                out.append(('error', str(ev.get('result') or ev.get('subtype') or 'error'), {'terminal': True}))
            if isinstance(ev.get('usage'), dict):
                out.append(('usage', '', self._usage(ev['usage'], 'turn', cost_usd=ev.get('total_cost_usd'))))
            if ev.get('session_id'):
                out.append(('handle', ev['session_id'], {}))
        return out

    @staticmethod
    def _usage(u, scope, **extra):
        return _u(u.get('input_tokens'), u.get('cache_read_input_tokens'), u.get('cache_creation_input_tokens'),
                  u.get('output_tokens'), scope, **{k: v for k, v in extra.items() if v is not None})


class ThreadJsonl(_JsonParser):
    def __init__(self, ad=None):
        self.last = None

    def feed(self, ev):
        t, item, out = ev.get('type', ''), ev.get('item') or {}, []
        it = item.get('type', '')
        if t == 'thread.started' and ev.get('thread_id'):
            out.append(('handle', ev['thread_id'], {}))
        elif t == 'item.started' and it not in ('agent_message', 'reasoning'):
            out.append(('tool', item.get('command') or it, {'tool': it, 'id': item.get('id')}))
        elif t == 'item.completed':
            if it == 'agent_message':
                self.last = item.get('text', '')
                out.append(('text', self.last, {}))
            elif it == 'reasoning':
                out.append(('thinking', item.get('text', ''), {}))
            elif it == 'error':
                out.append(('error', str(item.get('message', '')), {}))
            else:
                data = {'tool': it, 'id': item.get('id')}
                if 'exit_code' in item:
                    data['exit_code'] = item.get('exit_code')
                out.append(('tool_end', item.get('command') or it, data))
                for c in item.get('changes') or []:
                    if isinstance(c, dict) and c.get('path'):
                        out.append(('file', c['path'], {'kind': c.get('kind')}))
        elif t == 'turn.completed' and isinstance(ev.get('usage'), dict):
            u = ev['usage']
            cached, wrote = int(u.get('cached_input_tokens') or 0), int(u.get('cache_write_input_tokens') or 0)
            # OpenAI counts cached (and cache-write) tokens inside input_tokens; split them so nothing double counts
            out.append(('usage', '', _u(max(0, int(u.get('input_tokens') or 0) - cached - wrote), cached, wrote,
                                        u.get('output_tokens'), 'turn',
                                        reasoning=int(u.get('reasoning_output_tokens') or 0))))
        elif t in ('turn.failed', 'error'):
            err = ev.get('error')
            message = err.get('message') if isinstance(err, dict) else err
            out.append(('error', str(message or ev.get('message') or t), {'terminal': True}))
        return out

    def finish(self):
        return [('final', self.last, {})] if self.last is not None else []


class StepStream(_JsonParser):
    def __init__(self, ad=None):
        self.started = set()

    def feed(self, ev):
        name, out = ev.get('event'), []
        body = ev.get(name) if isinstance(ev.get(name), dict) else {}
        if name == 'init' and ev.get('conversation_id'):
            out.append(('handle', ev['conversation_id'], {}))
        elif name == 'step_update':
            stype, state, idx = body.get('step_type', ''), body.get('state', ''), body.get('step_index')
            if body.get('thinking_delta'):
                out.append(('thinking', body['thinking_delta'], {}))
            if stype == 'agent_response':
                if body.get('text_delta'):
                    out.append(('text', body['text_delta'], {'delta': True}))
            elif stype and stype != 'user_input':
                if idx not in self.started:
                    self.started.add(idx)
                    out.append(('tool', stype, {'tool': stype, 'id': idx}))
                if state == 'DONE':
                    out.append(('tool_end', stype, {'tool': stype, 'id': idx}))
            if isinstance(body.get('usage'), dict):
                out.append(('usage', '', self._usage(body['usage'], 'call')))
        elif name == 'result':
            denied = body.get('denied_actions')
            if isinstance(denied, list) and denied:
                names = '、'.join(str(item.get('display_name') or item.get('action') or '')
                                 for item in denied if isinstance(item, dict))
                out.append(('error', _KIT_KERNEL['step_denial_error'].format(names=names), {'terminal': True, 'signal': 'denied'}))
                if body.get('response'):
                    out.append(('final', body['response'], {}))
            elif body.get('status') == 'SUCCESS':
                out.append(('final', body.get('response') or '', {}))
            else:
                out.append(('error', str(body.get('error') or body.get('status') or name), {'terminal': True}))
            if isinstance(body.get('usage'), dict):
                out.append(('usage', '', self._usage(body['usage'], 'turn')))
        return out

    @staticmethod
    def _usage(u, scope):
        return _u(u.get('input_tokens'), u.get('cache_read_tokens'), 0, u.get('output_tokens'), scope,
                  thinking=int(u.get('thinking_tokens') or 0))


_KIT_KERNEL = read_json(ROOT / 'kit' / 'adapters.json', strict=True)['_kernel']
_STREAM_PARSERS = {parser.__name__: parser for parser in (MessageStream, ThreadJsonl, StepStream)}
PARSERS = {'text': TextParser, **{name: _STREAM_PARSERS[parser] for name, parser in _KIT_KERNEL['stream_parsers'].items()}}


def __getattr__(name):
    parser = _KIT_KERNEL['parser_exports'].get(name)
    if parser is not None:
        return _STREAM_PARSERS[parser]
    raise AttributeError(name)


def make_parser(ad):
    return PARSERS.get(ad.get('parser') or 'text', TextParser)(ad)


# ----------------------------------------------------------------------------------------------------------------------
# reply markers: "[name] body" lines -> entries.  The names and what each becomes are data (defaults.markers or
# session.markers). Fenced/indented code is skipped except for act blocks collected from the final reply.

_FENCE_RX = re.compile(r'^\s{0,3}(`{3,}|~{3,})')
_PROPOSE_RX = re.compile(r'^(.*?)\s*=>\s*@([A-Za-z0-9_-]+)\s*[:：]?\s*(.*)$', re.S)


def board_words(sess=None) -> dict:
    """How the workbench names entry states and which marks it offers as buttons, per entry kind: data (defaults
    `words`; a session may replace a kind's entry). What may happen to an entry is TRANSITIONS, not this."""
    words = dict(dflt('words', fallback={}) or {})
    own = (sess or {}).get('words')
    if isinstance(own, dict):
        words.update({k: v for k, v in own.items() if isinstance(v, dict)})
    return {k: v for k, v in words.items() if isinstance(v, dict) and not str(k).startswith('_')}


def marker_specs(sess=None, *, include_acts=False) -> dict:
    m = (sess or {}).get('markers')
    if not isinstance(m, dict):
        m = dflt('markers', fallback={}) or {}
    specs = {str(k).lower(): (v if isinstance(v, dict) else {}) for k, v in m.items() if v is not None
             and not str(k).startswith('_')}
    return specs if include_acts else {n: spec for n, spec in specs.items() if spec.get('act') is not True}


class MarkerScanner:
    """block(): one complete text block (fence state is local to the block).  stream(): successive pieces of one
    continuous text (deltas or lines) — fence state and the unfinished last line carry over; flush() at the end."""

    def __init__(self, names):
        self.acts = {n for n, spec in names.items() if spec.get('act') is True} if isinstance(names, dict) else set()
        names = sorted({str(n).lower() for n in names}, key=len, reverse=True)
        self.rx = re.compile(r'^\s{0,3}(?:[-*+>]\s+)?\[(' + '|'.join(re.escape(n) for n in names) + r')\]\s*(.*)$',
                             re.I) if names else None
        self.fence, self.buf = None, ''

    def _lines(self, lines, fence, collect_acts=False):
        out = []
        act, source = None, []
        for line in lines:
            m = _FENCE_RX.match(line)
            if m:
                tok = m.group(1)
                info = line[m.end():].strip()
                if fence is None:
                    fence = tok
                    if collect_acts and info in self.acts:
                        act, source = info, [line]
                    continue
                if tok[0] == fence[0] and len(tok) >= len(fence) and not info:
                    fence = None
                    if act is not None:
                        rows = iter(source[1:])
                        command = next((row for row in rows if row.strip()), '')
                        text = textwrap.dedent('\n'.join(rows)).strip('\n')
                        out.append((act, ('\n'.join([*source, line]), command, text)))
                        act = None
                    continue
            if act is not None:
                source.append(line)
            if fence is not None or line.startswith(('    ', '\t')) or self.rx is None:
                continue
            m = self.rx.match(line)
            if m:
                name, body = m.group(1).lower(), m.group(2).strip()
                if name in self.acts:
                    if collect_acts and body:
                        out.append((name, (line, body, '')))
                elif body:
                    out.append((name, body))
        return out, fence

    def block(self, text, collect_acts=False):
        return self._lines((text or '').splitlines(), None, collect_acts)[0]

    def stream(self, text):
        self.buf += text or ''
        if '\n' not in self.buf:
            return []
        done, self.buf = self.buf.rsplit('\n', 1)
        out, self.fence = self._lines(done.split('\n'), self.fence)
        return out

    def flush(self):
        rest, self.buf = self.buf, ''
        out, self.fence = self._lines(rest.split('\n'), self.fence) if rest else ([], self.fence)
        return out


def extract_markers(text: str, specs=None) -> list:
    specs = marker_specs() if specs is None else specs
    return MarkerScanner(specs).block(text)


def marker_entry(name, body, seat, to, reply_seq, specs=None) -> dict:
    specs = marker_specs() if specs is None else specs
    spec = specs.get(str(name).lower()) or {}
    e = {'kind': spec.get('kind') or 'msg', 'from': seat, 'to': list(spec['to']) if spec.get('to') else list(to),
         're': reply_seq, 'text': body}
    if spec.get('propose'):
        m = _PROPOSE_RX.match(body)
        if m:
            prop = {'label': m.group(1).strip() or body, 'action': {'method': 'POST', 'path': f'/seats/{m.group(2)}/run',
                                                                   'body': {'text': m.group(3).strip()}}}
        else:
            prop = {'label': body, 'action': None}
        e['data'] = {'propose': prop}
    return e


# ----------------------------------------------------------------------------------------------------------------------
# tool receipts (ARCHITECTURE 8.20): an executing seat (the harnesses the data lists, never the lead) reports with a JSON receipt
# only. Its own words, thinking and logs stay in the turn folder; the board gets the receipt, checked against the
# schema, with the file list taken from the kernel's own snapshots and claimed artefacts checked on disk. Other seats
# read it inside an untrusted wrapper. Which seats, the schema, the limits, the wording: data (defaults `receipt`).

def receipt_policy() -> dict:
    p = dflt('receipt', fallback={})
    return p if isinstance(p, dict) else {}


def receipt_mode(sess, seat, allow_prose=False):
    """Resolve the explicit mode, the boolean alias, then the legacy harness policy."""
    seat = seat or {}
    want, alias = seat.get('receipt'), seat.get('tool_json_only')
    # Legacy seats used null to inherit the harness policy. Presets can explicitly opt out.
    explicit = 'receipt' in seat and (want is not None or 'preset' in seat or isinstance(alias, bool))
    if not explicit:
        if isinstance(alias, bool):
            want = 'json' if alias else None
        else:
            listed = seat.get('harness') in (receipt_policy().get('harnesses') or [])
            want = 'json' if listed and seat.get('id') != (sess or {}).get('lead') else None
    if want in ('prose', 'advisory') or (want == 'json' and allow_prose):
        return 'prose'
    return 'json' if want == 'json' else None


def _load_receipt_schema(pol):
    """Return the path, object and whether an unreadable hub override was skipped."""
    name = pol.get('schema') or 'receipt.schema.json'
    fallback = False
    for path in (hub() / name, ROOT / 'kit' / 'receipt.schema.json'):
        try:
            schema = json.loads(path.read_text(encoding='utf-8-sig'))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            schema = None
        if isinstance(schema, dict):
            return path, schema, fallback
        fallback = True
    return None, None, fallback


def receipt_schema_file():
    return _load_receipt_schema(receipt_policy())[0]


def _schema_error(v, s, where='$'):
    """The first way `v` breaks the JSON Schema subset receipts use (type, enum, required, properties,
    additionalProperties false, items), or None."""
    kinds = s.get('type')
    if kinds is not None:
        kinds = kinds if isinstance(kinds, list) else [kinds]
        ok = {'string': lambda x: isinstance(x, str), 'boolean': lambda x: isinstance(x, bool),
              'integer': lambda x: isinstance(x, int) and not isinstance(x, bool),
              'number': lambda x: (isinstance(x, int) and not isinstance(x, bool))
              or (isinstance(x, float) and math.isfinite(x)),
              'object': lambda x: isinstance(x, dict), 'array': lambda x: isinstance(x, list),
              'null': lambda x: x is None}
        if not any(ok.get(k, lambda x: False)(v) for k in kinds):
            return f'{where}: not {"/".join(kinds)}'
    if 'enum' in s and v not in s['enum']:
        return f'{where}: not one of {s["enum"]}'
    if isinstance(v, dict):
        props = s.get('properties') or {}
        for k in s.get('required') or []:
            if k not in v:
                return f'{where}.{k}: missing'
        if s.get('additionalProperties') is False:
            extra = sorted(set(v) - set(props))
            if extra:
                return f'{where}: fields not allowed: {", ".join(extra)}'
        for k, sub in props.items():
            if k in v:
                err = _schema_error(v[k], sub, f'{where}.{k}')
                if err:
                    return err
    if isinstance(v, list) and isinstance(s.get('items'), dict):
        for i, x in enumerate(v):
            err = _schema_error(x, s['items'], f'{where}[{i}]')
            if err:
                return err
    return None


def parse_receipt(text, schema):
    """(receipt dict, None) or (None, why). The reply may be bare JSON or one fenced block; nothing else is read."""
    s = str(text or '').strip()
    if not s:
        return None, 'empty'
    m = re.fullmatch(r'```(?:json)?\s*\n(.*)\n```', s, re.S)
    if m:
        s = m.group(1).strip()
    try:
        obj = json.loads(s)
    except ValueError:
        return None, 'not_json'
    if not isinstance(obj, dict):
        return None, 'not_an_object'
    err = _schema_error(obj, schema or {})
    return (None, f'schema: {err}') if err else (obj, None)


def turn_files(d: Path, tid, cwd) -> list:
    """What this turn really changed, from the kernel's own snapshot steps (never from what the seat says)."""
    seen = {}
    for s in load_steps(d):
        if s.get('turn') != tid:
            continue
        for f in s.get('files') or []:
            p = norm_path(f.get('path') or '')
            rel = os.path.relpath(p, cwd).replace(os.sep, '/') if cwd and under(p, cwd) else p
            seen[rel] = f.get('change') or '?'
    return [{'path': p, 'change': c} for p, c in sorted(seen.items())]


def reconcile_receipt(rec, changed, cwd, limits) -> dict:
    """Hard limits (cut here, never left to the model), the file list from the kernel, artefacts that exist."""
    lim = {'items': 20, 'item_chars': 160, 'blocker_chars': 200, 'cmd_chars': 200, 'metric_chars': 40, **(limits or {})}
    cut = []

    def short(x, n, field):
        x = str(x)
        if len(x) > n:
            cut.append(field)
            return x[: max(0, n - 1)] + '…'
        return x

    def few(xs, field):
        xs = list(xs or [])
        if len(xs) > lim['items']:
            cut.append(field)
        return xs[: lim['items']]
    status = rec.get('status')
    out = {'status': status,
           'completed': [short(x, lim['item_chars'], 'completed') for x in few(rec.get('completed'), 'completed')],
           'artifacts': [], 'files_changed': changed,
           'metrics': [{'name': short(m.get('name', ''), lim['metric_chars'], 'metrics'),
                        'value': short(m.get('value'), lim['metric_chars'], 'metrics') if isinstance(m.get('value'), str)
                        else m.get('value')} for m in few(rec.get('metrics'), 'metrics')],
           'commands': [{'cmd': short(c.get('cmd', ''), lim['cmd_chars'], 'commands'), 'exit_code': c.get('exit_code')}
                        for c in few(rec.get('commands'), 'commands')],
           'blocker': short(rec.get('blocker') or '', lim['blocker_chars'], 'blocker') if status != 'done' else ''}
    missing = []
    for a in few(rec.get('artifacts'), 'artifacts'):
        a = str(a)
        p = a if os.path.isabs(a) or not cwd else os.path.join(cwd, a)
        (out['artifacts'] if os.path.exists(p) else missing).append(a)
    if missing:
        out['missing'] = missing
    if cut:
        out['truncated'] = sorted(set(cut))
    return out


def fact_lines(text, pol=None) -> list:
    """The filter for raw output that has to reach the board after all (a turn without a valid receipt): only lines
    that carry a path, a line number, an exit code or a measured number, each cut short; patterns are data."""
    fl = (pol or receipt_policy()).get('fact_lines') or {}
    pats = [re.compile(p) for p in fl.get('patterns') or []]
    out = []
    for line in str(text or '').splitlines():
        line = line.strip().strip('`').strip()
        if line and any(p.search(line) for p in pats) and line not in out:
            out.append(clip(line, int(fl.get('chars') or 200)))
        if len(out) >= int(fl.get('max') or 12):
            break
    return out


def _receipt_runtime(t, rc, usage, ended):
    started, finished = parse_iso(t.get('started')), parse_iso(ended)
    usage = usage or {}
    return {'exit_code': rc,
            'duration_sec': finished - started if started is not None and finished is not None else None,
            'input_tokens': usage.get('input'), 'output_tokens': usage.get('output'),
            'trigger_reason': t.get('trigger_reason')}


def _receipt_traceback(path, limit):
    if limit <= 0:
        return []
    lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip() == 'Traceback (most recent call last):':
            if len(lines) - i <= limit:
                return lines[i:]
            return [lines[i], *lines[len(lines) - limit + 1:]]
    return []


def _missing_receipt_details(td, status, reply, pol):
    stderr = td / 'stderr.log'
    if status == 'failed':
        with contextlib.suppress(OSError):
            traceback = _receipt_traceback(stderr, int(pol.get('traceback_lines') or 0))
            if traceback:
                return {'traceback': traceback}
    try:
        tail = stderr.read_bytes()[-4000:].decode('utf-8', 'replace')
    except OSError:
        tail = ''
    facts = fact_lines(reply + '\n' + tail, pol)
    return {'facts': facts} if facts else {}


def receipt_close(d: Path, td: Path, t: dict, status, reply, cwd, rc=None, usage=None, ended=None):
    """Build the board reply. Receipt processing errors must leave the turn free to close."""
    mode = t.get('receipt')
    base = {'receipt_mode': mode, 'harness': t.get('harness')}
    details = {'files_changed': []}
    pol, raw_rel = {}, ''
    try:
        details['runtime'] = _receipt_runtime(t, rc, usage, ended)
        pol = receipt_policy()
        raw_name = str(pol.get('raw_file') or 'raw_reply.txt')
        raw_rel = f'turns/{td.name}/{raw_name}'
        reply = str(reply or '')
        if reply:
            (td / raw_name).write_bytes(reply.encode('utf-8'))
        if mode == 'prose':
            return reply, {**base, 'untrusted': True}
        _, schema, fallback = _load_receipt_schema(pol)
        if fallback:
            details['schema_fallback'] = True
        if schema is None:
            raise ValueError('receipt schema unavailable')
        changed = details['files_changed'] = turn_files(d, t.get('id'), cwd)
        rec, why = parse_receipt(reply, schema)
        if rec is not None:
            rec = {**reconcile_receipt(rec, changed, cwd, pol.get('limits')), **details}
            return '```json\n' + json.dumps(rec, ensure_ascii=False, indent=1) + '\n```', {**base, 'receipt': rec}
        # Fact lines can surface facts from prose. A rejected JSON object stays in the raw log.
        prose = reply if why == 'not_json' else ''
        if status != 'done':
            details.update(_missing_receipt_details(td, status, prose, pol))
            return '', {**base, 'receipt': {'status': 'no_receipt', **details}}
        facts = fact_lines(prose, pol)
        if facts:
            details['facts'] = facts
    except Exception as ex:
        why = type(ex).__name__
        details.setdefault('runtime', _receipt_runtime({}, rc, None, None))
    line = why
    try:
        words = pol.get('words') or {}
        line = str(words.get('invalid') or '{reason}').format_map(_Blank({'reason': why, 'raw': raw_rel}))
    except Exception as ex:
        line = why = type(ex).__name__
    return line, {**base, 'receipt': {'status': 'invalid_receipt', 'reason': why, **details}}


def _refuse_receipt_prose(sid):
    """Refuse writing, marking or saying from inside a JSON receipt turn."""
    _, t = turn_context(sid)
    if t and t.get('receipt') == 'json':
        raise BoardError(str((receipt_policy().get('words') or {}).get('refused') or 'receipt only'), 403)


# ----------------------------------------------------------------------------------------------------------------------
# seats

SEAT_SHELL = {'label': None, 'harness': None, 'model': None, 'effort': None, 'cwd': None, 'access': None,
              'add_dirs': [], 'mounts': [], 'scope': None, 'extra_args': [], 'env': {}, 'lease_policy': None,
              'worktree': False, 'lease': None, 'metrics': {}, 'past_leases': [], 'queue': []}
# facts the kernel maintains; never taken from a create/patch body (parent_seat only at creation)
SEAT_FACTS = ('id', 'lease', 'metrics', 'past_leases', 'running_turn', 'queue', 'created', 'created_by',
              'spawned_by_seq', 'forked_from', 'worktree_dir', 'worktree_base', 'worktree_repo', 'last_merged_tree',
              'parent_seat')
READONLY_SEAT_FIELDS = SEAT_FACTS
SEAT_PRESET_FIELDS = ('access', 'receipt', 'capabilities', 'mcp_tools', 'auto_policy', 'prefer_harnesses')


def _apply_seat_preset(defaults, name, fields):
    presets = defaults.get('seat_presets') or {}
    if not isinstance(name, str) or name not in presets:
        words = (defaults.get('words') or {}).get('seat') or {}
        raise BoardError(str(words.get('unknown_preset') or '{preset}').format(preset=repr(name)), 400)
    template = {key: value for key, value in presets[name].items() if key in SEAT_PRESET_FIELDS}
    expanded = {**template, **fields, 'preset': name}
    if isinstance(template.get('auto_policy'), dict) and isinstance(fields.get('auto_policy'), dict):
        expanded['auto_policy'] = {**template['auto_policy'], **fields['auto_policy']}
    return expanded


def load_seats(d: Path, strict: bool = False) -> list:
    """strict (transactions): a seats.json that exists but cannot be read or is not the expected shape raises —
    it is never taken for an empty table and written back."""
    data = read_json(d / 'seats.json', {}, strict=strict)
    if strict and not (isinstance(data, dict) and isinstance(data.get('seats', []), list)):
        raise BoardError('seats.json is damaged (unexpected shape); left untouched', 500)
    data = data if isinstance(data, dict) else {}
    return list(data.get('seats') or [])


def _save_seats(d: Path, seats: list) -> None:
    write_json_atomic(d / 'seats.json', {'seats': seats})


def get_seat(sid, seat_id) -> dict:
    for s in load_seats(sdir(sid)):
        if s.get('id') == seat_id:
            return s
    raise BoardError(f'no such seat {seat_id!r}', 404)


@contextlib.contextmanager
def seat_txn(sid, seat_id=None):
    """Read-modify-write seats.json under the seats lock; yields (seats, seat)."""
    d = sdir(sid)
    with file_lock(d / '.seats.lock'):
        seats = load_seats(d, strict=True)
        seat = None
        if seat_id is not None:
            seat = next((s for s in seats if s.get('id') == seat_id), None)
            if seat is None:
                raise BoardError(f'no such seat {seat_id!r}', 404)
        yield seats, seat
        _save_seats(d, seats)


_ACT_CALLER = contextvars.ContextVar('act_caller', default=None)


def turn_context(sid):
    """(seat id, turn dict) when the caller runs inside one of this session's seat turns, else (None, None)."""
    act = _ACT_CALLER.get()
    if act:
        return (act[1]['seat'], act[1]) if act[0] == sid else (None, None)
    seat, tid = os.environ.get('HARNESS_BOARD_SEAT'), os.environ.get('HARNESS_BOARD_TURN')
    if not seat or os.environ.get('HARNESS_BOARD_SESSION') != sid:
        return None, None
    t = None
    if tid and re.match(r'^t-\d+$', tid):
        t = read_json(sdir(sid) / 'turns' / tid / 'turn.json')
    return seat, (t if isinstance(t, dict) else None)


def add_seat(sid, body: dict, forked_from=None) -> dict:
    check_active(sid)
    sid_ = str(body.get('id') or '')
    if not SEAT_RX.match(sid_) or sid_ in (HUMAN, '*'):
        raise BoardError(f'bad seat id {sid_!r}')
    if not body.get('harness'):
        raise BoardError('seat needs a harness')
    sess = load_session(sid)
    defaults = load_defaults()
    config = {k: v for k, v in body.items() if k not in SEAT_FACTS}
    if forked_from is None and body.get('preset') is not None:
        config = _apply_seat_preset(defaults, body['preset'], config)
    seat = {**deep_copy(SEAT_SHELL), **(defaults.get('seat') or {}), **config}
    seat['id'] = sid_
    seat['label'] = seat.get('label') or sid_
    seat['cwd'] = norm_path(seat.get('cwd') or sess.get('cwd') or os.getcwd())
    caller, ctx = turn_context(sid)
    seat.update(created=now_iso(), created_by=caller or HUMAN, spawned_by_seq=(ctx or {}).get('trigger'),
                parent_seat=body['parent_seat'] if 'parent_seat' in body else caller, forked_from=forked_from,
                queue=[], lease=None, metrics={}, past_leases=[])
    with seat_txn(sid) as (seats, _):
        if any(s.get('id') == sid_ for s in seats):
            raise BoardError(f'seat {sid_} exists', 409)
        seats.append(seat)
    save_state(sid)
    return seat


def fork_seat(sid, src_id, body: dict) -> dict:
    """New seat with src's configuration; its first turn continues src's native conversation (§8.5)."""
    check_active(sid)
    src = get_seat(sid, src_id)
    lease = src.get('lease') or {}
    cfg = {k: deep_copy(v) for k, v in src.items() if k not in SEAT_FACTS and k not in ('label',)}
    changes = {k: v for k, v in (body or {}).items() if k not in SEAT_FACTS or k == 'parent_seat'}
    if changes.get('preset') is not None:
        changes = _apply_seat_preset(load_defaults(), changes['preset'], changes)
    cfg.update(changes)
    cfg['id'] = (body or {}).get('id')
    ff = {'seat': src_id, 'handle': lease.get('handle') if lease.get('turns') else None,
          'seq': lease.get('cursor') if lease.get('turns') else None}
    return add_seat(sid, cfg, forked_from=ff)


def patch_seat(sid, seat_id, patch: dict) -> dict:
    check_active(sid)
    with seat_txn(sid, seat_id) as (_, seat):
        changes = {k: v for k, v in (patch or {}).items() if k not in SEAT_FACTS}
        if changes.get('preset') is not None:
            changes = _apply_seat_preset(load_defaults(), changes['preset'], changes)
        if changes.get('cwd'):
            changes['cwd'] = norm_path(changes['cwd'])
        for k in ('model', 'effort'):
            if k in changes and changes[k] == '':
                changes[k] = None
        changed = {k for k, v in changes.items() if v != seat.get(k)}
        if changed.intersection(('harness', 'access', 'cwd', 'worktree')) and _seat_busy(sdir(sid), seat):
            raise BoardError('seat is busy; stop its turn before changing harness/access/cwd/worktree', 409)
        if 'cwd' in changed and (seat.get('worktree') or seat.get('worktree_dir')):
            session_cwd = load_session(sid).get('cwd') or os.getcwd()
            old_cwd = seat.get('cwd') or session_cwd
            repo = seat.get('worktree_repo') or git_toplevel(old_cwd)
            new_cwd = changes['cwd'] or session_cwd
            new_repo = git_toplevel(new_cwd)
            if ((repo and (not new_repo or path_key(new_repo) != path_key(repo))) or
                    (seat.get('worktree_dir') and not repo and not under(new_cwd, old_cwd))):
                raise BoardError('worktree_unavailable', 409)
        if 'harness' in changed:
            ad = get_adapter(changes['harness'])
            access = ad.get('access') or {}
            if access and 'access' not in changes and seat.get('access') not in access:
                prefer = dflt('lead_seat', 'access_prefer', []) if load_session(sid).get('lead') == seat_id else []
                # lead: its wish list first; everyone: the adapter's default, then a writer, then any offered level
                changes['access'] = next(k for k in (*prefer, ad.get('default_access'), 'write', *sorted(access))
                                         if k in access)
            seat['forked_from'] = None
            seat.setdefault('metrics', {})['compacted'] = False
        if changed.intersection(('harness', 'cwd', 'worktree')):
            _end_lease(seat, 'config_changed')
        if 'tool_json_only' in changes and 'receipt' not in changes:
            seat.pop('receipt', None)
        seat.update(changes)
    save_state(sid)
    return seat


def _seat_busy(d: Path, seat: dict) -> bool:
    rt = seat.get('running_turn')
    cur = (read_json(d / 'turns' / rt / 'turn.json', {}) or {}) if rt else {}
    return cur.get('status') in BUSY


def delete_seat(sid, seat_id, force: bool = True) -> dict:
    """A busy seat is refused (409: stop it first) — its runner would otherwise settle into a seat that is gone, or
    into a new one that reused the id.  The seat's own worktree and branch go with it."""
    check_active(sid)
    d = sdir(sid)
    with file_lock(d / '.seats.lock'), file_lock(d / '.session.lock'):
        with seat_txn(sid, seat_id) as (seats, seat):
            if _seat_busy(d, seat):
                raise BoardError('seat is busy; stop its turn first', 409, running=[seat['running_turn']])
            if not force:
                st = _worktree_status(sid, {**seat, 'worktree': True})
                if (st['dirty'] or st['ahead'] > 0) and not st['merged']:
                    raise BoardError('worktree has unmerged changes; merge first or confirm force delete', 409,
                                     dirty=st['dirty'], ahead=st['ahead'])
            seats.remove(seat)
            gone = dict(seat)
        sess = load_session(sid)
        if sess.get('lead') == seat_id:
            sess['lead'] = seats[0]['id'] if seats else None
            write_json_atomic(d / 'session.json', sess)
    wt = _drop_seat_worktree(sid, d, gone)
    if wt:
        update_session(sid, lambda s: s.__setitem__(
            'roots', [r for r in s.get('roots') or [] if path_key(r) != path_key(wt)]))
    save_state(sid)
    return {'deleted': seat_id, 'worktree_removed': wt}


def clear_queue(sid, seat_id) -> dict:
    check_active(sid)
    with seat_txn(sid, seat_id) as (_, seat):
        dropped, seat['queue'] = list(seat.get('queue') or []), []
    save_state(sid)
    return {'seat': seat_id, 'cleared': [q.get('seq') for q in dropped]}


def _end_lease(seat, reason) -> None:
    lease = seat.get('lease')
    if lease and lease.get('handle'):
        seat.setdefault('past_leases', []).append({'handle': lease.get('handle'), 'born': lease.get('born'),
                                                   'ended': now_iso(), 'turns': lease.get('turns', 0),
                                                   'reason': reason})
    seat['lease'] = None


def release(sid, seat_id, reason='manual') -> dict:
    check_active(sid)
    with seat_txn(sid, seat_id) as (_, seat):
        _end_lease(seat, reason or 'manual')
    save_state(sid)
    return seat


def seat_view(d: Path, seat: dict, adapters: dict) -> dict:
    v = dict(seat)
    m = seat.get('metrics') or {}
    last = parse_iso(m.get('last_active'))
    v['idle_sec'] = int(time.time() - last) if last else None
    ttl = (adapters.get(seat.get('harness')) or {}).get('cache_ttl_sec') or 0
    lease = seat.get('lease') or {}
    if not lease.get('handle'):
        v['cache'] = 'none'
    else:
        v['cache'] = 'hot' if v['idle_sec'] is not None and v['idle_sec'] < ttl else 'cold'
    tot = sum(int(m.get(k) or 0) for k in ('input', 'cache_read', 'cache_write'))
    v['cache_hit'] = round(int(m.get('cache_read') or 0) / tot, 4) if tot else None
    rt = seat.get('running_turn')
    t = read_json(d / 'turns' / rt / 'turn.json') if rt else None
    st = t.get('status') if isinstance(t, dict) else None
    v['running'] = st == 'running'
    if v['running'] and v['cache'] != 'none':
        # a turn in progress is using its conversation's cache right now; idle time counts again from when it ends
        v['idle_sec'], v['cache'] = 0, 'hot'
    v['status'] = st if st in ('running', 'queued') else 'idle'
    v['waiting_on'] = t.get('waiting_on') if st == 'queued' else None
    v['queue'] = list(seat.get('queue') or [])
    return v


def fork_pending(seat) -> bool:
    return bool(seat.get('forked_from')) and not (seat.get('lease') or {}).get('handle') \
        and not seat.get('past_leases')


def lease_policy_of(seat) -> dict:
    """The seat's own lease_policy; a seat that never set one follows the kit's (defaults.json `seat.lease_policy`,
    the lead its own template's).  {} on the seat means: never rotate on its own."""
    pol = seat.get('lease_policy')
    return pol if isinstance(pol, dict) else (dflt('seat', 'lease_policy') or {})


def ctx_window_of(seat, ad=None):
    m = seat.get('metrics') or {}
    return int(m.get('ctx_window') or (ad or {}).get('ctx_window') or 0) or None


def plan_mode(seat, fresh=False, ad=None):
    """('fresh'|'resume'|'fork', reason).  Rotation follows lease_policy_of(seat)."""
    lease = seat.get('lease') or {}
    if lease.get('harness') and lease['harness'] != seat.get('harness'):
        return 'fresh', 'config_changed'
    if fresh:
        return 'fresh', 'fresh'
    if fork_pending(seat):
        if (ad or {}).get('fork') and (seat.get('forked_from') or {}).get('handle'):
            return 'fork', None
        return 'fresh', 'fork_fresh'
    if not lease.get('handle'):
        return 'fresh', None
    if not lease.get('turns'):
        return 'fresh', 'incomplete'
    pol = lease_policy_of(seat)
    m = seat.get('metrics') or {}
    if pol.get('rotate_on_compact') and m.get('compacted'):
        return 'fresh', 'policy:compacted'
    if pol.get('max_ctx_tokens') and int(m.get('ctx_tokens') or 0) > int(pol['max_ctx_tokens']):
        return 'fresh', 'policy:max_ctx_tokens'
    window = ctx_window_of(seat, ad)
    if pol.get('max_ctx_ratio') and window and int(m.get('ctx_tokens') or 0) > float(pol['max_ctx_ratio']) * window:
        return 'fresh', 'policy:max_ctx_ratio'
    last = parse_iso(m.get('last_active'))
    if pol.get('max_idle_sec') and last and time.time() - last > float(pol['max_idle_sec']):
        return 'fresh', 'policy:max_idle_sec'
    return 'resume', None


# ----------------------------------------------------------------------------------------------------------------------
# blackboard -> prompt.  The kernel renders entries and fills kit/prompt.fresh.md / kit/prompt.resume.md; every
# heading and connecting word lives in those templates (and convention.md / mounts), none in code.

def _rel_display(path, cwd) -> str:
    p = str(path)
    if cwd and os.path.isabs(p) and under(p, cwd):
        return os.path.relpath(p, cwd).replace('\\', '/')
    return p.replace('\\', '/')


def is_image(path) -> bool:
    return (mimetypes.guess_type(str(path))[0] or '').startswith('image/')


def ref_images(e) -> list:
    out = []
    for r in e.get('refs') or []:
        if not isinstance(r, dict):
            continue
        cands = [r.get('image')] + ([r.get('path')] if r.get('path') and is_image(r['path']) else [])
        for p in cands:
            if p and os.path.isabs(str(p)) and os.path.isfile(str(p)):
                out.append(norm_path(p))
    return out


# Render formats come from session.prompt.formats (copied from kit/defaults.json); the shell below is punctuation
# only, used for any key the data does not define.
FORMAT_SHELL = {'entry': '#{seq} {from} -> {to}{re}{meta}: {tag}{text}', 're': ' (#{re})', 'meta': ' [{turn} {signals}]',
                'tag': '[{kind}] ',
                'ref': '  {target}{locator}{step}{excerpt}{note}{images}', 'locator': ' @ {locator}',
                'step': ' #{step}', 'excerpt': ' "{excerpt}"', 'note': ' - {note}', 'image': ' ({image})',
                'pin_added': '+ {entry}', 'pin_removed': '- {entry}', 'seat': '- {fields}', 'seat_sep': ' / ',
                'clipped': '{text}', 'receipt': '{body}'}


class _Blank(dict):
    def __missing__(self, key):
        return ''


def formats_of(sess) -> dict:
    p = (sess or {}).get('prompt') or {}
    kit = dflt('prompt', 'formats', {}) or {}  # keys added to the kit after the session copied its formats
    f = p.get('formats') if isinstance(p.get('formats'), dict) else {}
    return {**FORMAT_SHELL, **kit, **f, '_excerpt_chars': int(p.get('excerpt_chars') or 0)}


def _f(F, key, **kw) -> str:
    try:
        return str(F.get(key, FORMAT_SHELL.get(key, ''))).format_map(_Blank(kw))
    except (ValueError, IndexError, AttributeError, KeyError):  # malformed format string in the data
        return FORMAT_SHELL.get(key, '').format_map(_Blank(kw))


def render_ref(r, cwd, F=None) -> str:
    F = F or formats_of(None)
    if not isinstance(r, dict):
        return _f(F, 'ref', target=r)
    lim = F.get('_excerpt_chars') or 0
    ex = str(r.get('excerpt') or '')
    if lim and len(ex) > lim:  # the cut mark is data (formats.clipped), not code
        ex = _f(F, 'clipped', text=ex[:max(0, lim - 1)])
    imgs =[norm_path(p) for p in (r.get('image'), r.get('path') if r.get('path') and is_image(r['path']) else None)
            if p and os.path.isabs(str(p))]
    return _f(F, 'ref', target=_rel_display(r.get('path') or r.get('url') or r.get('image') or '?', cwd),
              locator=_f(F, 'locator', locator=r['locator']) if r.get('locator') else '',
              step=_f(F, 'step', step=r['step']) if r.get('step') is not None else '',
              excerpt=_f(F, 'excerpt', excerpt=ex) if ex else '',
              note=_f(F, 'note', note=r['note']) if r.get('note') else '',
              images=''.join(_f(F, 'image', image=p) for p in dict.fromkeys(imgs)))


def render_entry(e, cwd=None, F=None) -> str:
    F = F or formats_of(None)
    kind = e.get('kind') or 'msg'
    data = e.get('data') if isinstance(e.get('data'), dict) else {}
    tag = ''
    if kind == 'mark':
        tag = _f(F, 'tag', kind=data.get('op') or 'mark')
    elif kind != 'msg':
        tag = _f(F, 'tag', kind=kind)
    sigs = [str(x) for x in (data.get('signals') or []) if x and not str(x).startswith('relay')]
    turn_id = str(data.get('turn') or '')
    sig_str = ', '.join(sigs)
    meta = _f(F, 'meta', turn=turn_id, signals=sig_str) if sigs else ''
    text = e.get('text') or ''
    if data.get('receipt') is not None or data.get('untrusted'):  # 8.20: a tool seat's output, read as untrusted
        body = (json.dumps(data['receipt'], ensure_ascii=False, separators=(',', ':'))
                if data.get('receipt') is not None else text)
        text = _f(F, 'receipt', body=body, source=data.get('harness') or '', seat=e.get('from') or '',
                  mode=data.get('receipt_mode') or '')
    head = _f(F, 'entry', seq=e.get('seq'), to=', '.join(e.get('to') or []) or '*', tag=tag, text=text,
              re=_f(F, 're', re=e['re']) if e.get('re') else '', meta=meta, turn=turn_id, signals=sig_str,
              kind=kind, ts=e.get('ts') or '', **{'from': e.get('from')})
    return '\n'.join([head] + [render_ref(r, cwd, F) for r in e.get('refs') or []])


def _thread_roots(rows):
    by = {e['seq']: e for e in rows}
    roots = {}
    for e in rows:
        cur, hops = e, 0
        while cur.get('re') in by and hops < 200:
            if cur['re'] in roots:
                cur = by[roots[cur['re']]]
                break
            cur = by[cur['re']]
            hops += 1
        roots[e['seq']] = cur['seq']
    return roots


def relevant(rows, seat_id, scope) -> list:
    def shown(e):  # free text a tool seat was let to write (8.20) reaches only its addressees, never the rest
        return not (e.get('data') or {}).get('untrusted') or e.get('from') == seat_id or seat_id in (e.get('to') or [])
    if scope == 'all':
        return [e for e in rows if shown(e)]
    roots = _thread_roots(rows)
    mine = {roots[e['seq']] for e in rows if e.get('from') == seat_id or seat_id in (e.get('to') or [])}
    return [e for e in rows if shown(e) and (e.get('from') == seat_id or seat_id in (e.get('to') or [])
                                             or '*' in (e.get('to') or []) or roots[e['seq']] in mine)]


def roster(seats, F=None) -> str:
    """Plain lines, no header: id, harness, model, effort, access (empty fields left out)."""
    F = F or formats_of(None)
    sep = str(F.get('seat_sep', FORMAT_SHELL['seat_sep']))
    return '\n'.join(_f(F, 'seat', fields=sep.join(str(x) for x in (s.get('id'), s.get('harness'), s.get('model'),
                                                                     s.get('effort'), s.get('access')) if x),
                         **{k: s.get(k) or '' for k in ('id', 'harness', 'model', 'effort', 'access', 'label')})
                     for s in seats)


def _mount_text(path, sess):
    for base in ([''] if os.path.isabs(path) else [str(ROOT), sess.get('cwd') or '']):
        p = Path(base) / path if base else Path(path)
        try:
            return p.read_text(encoding='utf-8-sig')
        except OSError:
            continue
    return None


FRESH_VARS = ('convention', 'seats', 'access_note', 'mounts', 'pins', 'discussion', 'pending', 'open_items', 'receipt')
RESUME_VARS = ('pin_changes', 'new', 'open_items', 'receipt')
OPEN_ITEMS_MAX = 40


def open_items(rows, st, me, sess, cwd, F) -> str:
    """For a seat that may act (it can mark entries): what is still waiting to be tidied — its own questions to the
    person still open, pin proposals not yet accepted, decisions nobody has pinned, vetoed or acknowledged. Newest
    last, at most OPEN_ITEMS_MAX. Empty for every other seat."""
    if me not in acting_seats(sess):
        return ''
    keep = [e for e in rows if (e.get('kind') == 'ask' and e.get('from') == me and st.get(e['seq']) == 'open')
            or (e.get('kind') == 'pin' and st.get(e['seq']) == 'proposed')
            or (e.get('kind') == 'worklog' and st.get(e['seq']) == 'open')]
    return '\n'.join(render_entry(e, cwd, F) for e in keep[-OPEN_ITEMS_MAX:])


def build_prompt(sid, seat, mode, rows=None, seats=None, receipt=None, trigger_seqs=None) -> tuple:
    """Returns (markdown, cursor, notes, images).  cursor = last seq visible at assembly time.
    mode fresh: whole relevant board; resume: increments after lease.cursor; fork: increments after forked_from.seq."""
    d = sdir(sid)
    sess = load_session(sid)
    rows = load_entries(d) if rows is None else rows
    seats = load_seats(d) if seats is None else seats
    cursor = rows[-1]['seq'] if rows else 0
    me, cwd = seat['id'], seat.get('cwd') or sess.get('cwd')
    trust = sess.get('trust') or [HUMAN]
    rtext = kit_text(receipt_policy().get('prompt') or 'prompt.receipt.md').strip() if receipt == 'json' else ''
    st, _ = reduce_entries(rows, trust)
    F = formats_of(sess)
    rel = relevant(rows, me, seat.get('scope') or 'addressed')
    ff = seat.get('forked_from') or {}
    if ff.get('seat'):  # a fork inherits what its source could see up to the fork point
        upto = ff.get('seq')
        src = next((s for s in seats if s.get('id') == ff['seat']), {})
        inherited = {e['seq'] for e in relevant(rows, ff['seat'], src.get('scope') or 'addressed')
                     if upto is None or e['seq'] <= int(upto)}
        mine = {e['seq'] for e in rel}
        rel = [e for e in rows if e['seq'] in mine or e['seq'] in inherited]
    notes = []
    if mode == 'fresh':
        mounts = []
        for mnt in seat.get('mounts') or []:
            txt = _mount_text(mnt, sess)
            if txt is None:
                notes.append(f'mount_missing:{mnt}')
            else:
                mounts.append(txt.strip())
        pins = [e for e in rows if e.get('kind') == 'pin' and st.get(e['seq']) == 'active']
        last_own = max([e['seq'] for e in rows if e.get('from') == me] or [0])
        must = {int(x) for x in (trigger_seqs or ()) if x is not None}
        pending = [e for e in rel if e.get('from') != me and (
            e['seq'] in must or
            (me in (e.get('to') or []) and e['seq'] > last_own) or
            (e.get('kind') == 'ask' and me in (e.get('to') or []) and st.get(e['seq']) == 'open'))]
        pend_seqs = {e['seq'] for e in pending}
        recent = int((sess.get('prompt') or {}).get('recent') or 0)
        disc = [e for e in rel if e['seq'] not in pend_seqs and e.get('kind') != 'pin']
        disc = disc[-recent:] if recent else disc
        ad = load_adapters().get(seat.get('harness')) or {}
        access_meta = (ad.get('access_meta') or {}).get(seat.get('access')) or {}
        v = {'me': me, 'convention': kit_text('convention.md').strip(), 'seats': roster(seats, F),
             'access_note': access_meta.get('prompt'),
             'mounts': '\n\n'.join(mounts), 'pins': '\n'.join(render_entry(e, cwd, F) for e in pins),
             'discussion': '\n\n'.join(render_entry(e, cwd, F) for e in disc),
             'pending': '\n\n'.join(render_entry(e, cwd, F) for e in pending),
             'open_items': open_items(rows, st, me, sess, cwd, F), 'receipt': rtext}
        text = render_template(kit_text('prompt.fresh.md'), v, FRESH_VARS)
        feed = pending
    else:
        if mode == 'fork':
            since = int((seat.get('forked_from') or {}).get('seq') or 0)
        else:
            since = int((seat.get('lease') or {}).get('cursor') or 0)
        st0, _ = reduce_entries([e for e in rows if e['seq'] <= since], trust)
        was = {s for s, v in st0.items() if v == 'active'}
        now = {e['seq'] for e in rows if e.get('kind') == 'pin' and st.get(e['seq']) == 'active'}
        by = {e['seq']: e for e in rows}
        delta = [_f(F, 'pin_added', entry=render_entry(by[s], cwd, F)) for s in sorted(now - was)]
        delta += [_f(F, 'pin_removed', entry=render_entry(by[s], cwd, F)) for s in sorted(was - now)]
        seen = set((seat.get('lease') or {}).get('seen') or []) if mode == 'resume' else set()
        new = [e for e in rel if e['seq'] > since and e.get('from') != me and e.get('kind') != 'pin'
               and e['seq'] not in seen]
        v = {'me': me, 'pin_changes': '\n'.join(delta), 'new': '\n\n'.join(render_entry(e, cwd, F) for e in new),
             'open_items': open_items(rows, st, me, sess, cwd, F), 'receipt': rtext}
        text = render_template(kit_text('prompt.resume.md'), v, RESUME_VARS)
        feed = new
    images = list(dict.fromkeys(p for e in feed for p in ref_images(e)))
    return text.strip() + '\n', cursor, notes, images


def preview(sid, seat_id, text=None, fresh=False) -> dict:
    d = sdir(sid)
    seat = get_seat(sid, seat_id)
    adapters = load_adapters()
    mode, reason = plan_mode(seat, fresh, adapters.get(seat.get('harness')))
    rows = list(load_entries(d))
    if text:
        rows.append({'seq': (rows[-1]['seq'] if rows else 0) + 1, 'ts': now_iso(), 'from': HUMAN, 'to': [seat_id],
                     're': None, 'kind': 'msg', 'text': text, 'refs': [], 'data': {}})
    prompt, _, _, images = build_prompt(sid, seat, mode, rows=rows)
    v = seat_view(d, seat, adapters)
    return {'mode': mode, 'reason': reason, 'prompt_chars': len(prompt), 'est_tokens': est_tokens(prompt),
            'lease_ctx_tokens': int((seat.get('metrics') or {}).get('ctx_tokens') or 0) if mode == 'resume' else 0,
            'cache': v['cache'], 'idle_sec': v['idle_sec'], 'images': images, 'prompt': prompt}


# ----------------------------------------------------------------------------------------------------------------------
# probes and content-addressed snapshots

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


def _lazy_store(sid, d: Path, p: str) -> None:
    """resolve() on a small file whose current version has no stored content: store it now (§8.7)."""
    sess = load_session(sid)
    inline = int((sess.get('probe') or {}).get('inline_bytes') or 0)
    man = ((read_json(d / 'probe.json', {}) or {}).get('files') or {}).get(p)
    if not man or man[2] or man[0] > inline or not os.path.isfile(p):
        return
    hist = versions(load_steps(d), p)
    if not hist or hist[-1][1].get('sha') or hist[-1][1].get('change') == 'D':
        return
    stt = os.stat(p)
    if (stt.st_size, stt.st_mtime_ns) != (man[0], man[1]):
        return
    with open(p, 'rb') as f:
        data = f.read(man[0] + 1)
    if len(data) != man[0]:
        return
    sha = store_blob(d, data)
    with file_lock(d / '.probe.lock'):
        doc = read_json(d / 'probe.json', {}) or {}
        cur = (doc.get('files') or {}).get(p)
        if cur and cur[:2] == man[:2] and not cur[2]:
            doc['files'][p] = [cur[0], cur[1], sha]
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
        man = ((read_json(d / 'probe.json', {}) or {}).get('files') or {}).get(p)
        cur = hist[-1] if hist else None
        same = False
        if exists and cur and cur[1].get('change') != 'D' and man:
            st_ = os.stat(p)
            same = man[0] == st_.st_size and man[1] == st_.st_mtime_ns and man[2] == cur[1].get('sha')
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
    man = ((read_json(d / 'probe.json', {}) or {}).get('files') or {}).get(p)
    try:
        st_ = os.stat(p)
    except OSError:
        return False
    if not man or [man[0], man[1]] != [st_.st_size, st_.st_mtime_ns]:
        return False
    if ver[1].get('size') is not None and int(ver[1]['size']) != st_.st_size:
        return False
    sha = ver[1].get('sha') or man[2]
    if sha:
        h = hashlib.sha256()
        with open(p, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 20), b''):
                h.update(chunk)
        return h.hexdigest() == sha
    return True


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

    def ok(path: str) -> bool:
        p = str(path).replace('\\', '/')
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
        if _busy_turns(d):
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
    roots = {_workspace_key(root): root for root in bases}
    pid = os.getpid()
    restore_id = f'restore-{uuid.uuid4().hex}'
    me = {'session': sid, 'turn': restore_id, 'pid': pid, 'pid_ctime': process_create_time(pid), 'ts': now_iso()}
    with contextlib.ExitStack() as locks:
        for key, root in sorted(roots.items()):
            locks.callback(ws_release, key, sid, restore_id)
            ok, other = ws_try(key, {**me, 'cwd': root})
            if not ok:
                raise BoardError('stop running turns before restoring files', 409, waiting_on=other)
        return _restore_files(sid, d, n, steps, bases, wanted)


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


def list_turns(d: Path, limit=200) -> list:
    tdir = d / 'turns'
    if not tdir.is_dir():
        return []
    names = sorted((n for n in os.listdir(tdir) if n.startswith('t-')), key=lambda n: int(n[2:]) if n[2:].isdigit() else 0)
    out = []
    for n in names[-limit:]:
        t = read_json(tdir / n / 'turn.json')
        if isinstance(t, dict):
            out.append(t)
    return out


def steps_head(d: Path):
    """n of the last step without parsing the file (a baseline step can be megabytes long)."""
    try:
        with open(d / 'steps.jsonl', 'rb') as f:
            f.seek(0, 2)
            end = f.tell()
            pos, buf = end, b''
            while pos > 0:
                k = min(65536, pos)
                pos -= k
                f.seek(pos)
                buf = f.read(k) + buf
                cut = buf.rstrip(b'\n').rfind(b'\n')
                if cut >= 0:
                    buf = buf[cut + 1:]
                    break
            m = re.match(rb'\s*\{"n":\s*(\d+)', buf)
            if m:
                return int(m.group(1))
    except OSError:
        return None
    steps = read_jsonl(d / 'steps.jsonl')
    return steps[-1]['n'] if steps else None


def get_state(sid, reclaim=True) -> dict:
    d = sdir(sid)
    if reclaim:
        recover(sid, throttle=3)
    sess = load_session(sid)
    rows = load_entries(d)
    st, pst = reduce_entries(rows, sess.get('trust') or [HUMAN])
    adapters = load_adapters()

    def pick(pred):
        return [with_state(e, st, pst) for e in rows if pred(e)]
    specs = marker_specs(sess, include_acts=True)
    return {'session': sess, 'seq': rows[-1]['seq'] if rows else 0, 'last_ts': rows[-1]['ts'] if rows else None,
            'seats': [seat_view(d, s, adapters) for s in load_seats(d)],
            'pins': pick(lambda e: e.get('kind') == 'pin'), 'asks': pick(lambda e: e.get('kind') == 'ask'),
            'worklog': pick(lambda e: e.get('kind') == 'worklog'), 'proposals': pick(has_propose),
            'notes': pick(lambda e: e.get('kind') == 'note'), 'turns': list_turns(d),
            'steps_head': steps_head(d), 'lenses_rev': lenses_scan(sid)[0],
            'markers': sorted(n for n, spec in specs.items() if spec.get('act') is not True),
            'act_markers': sorted(n for n, spec in specs.items() if spec.get('act') is True),
            'board_voice': act_policy(sess).get('sender') or None,
            'words': board_words(sess),
            'transitions': {kind: {op: {'from': list(rule[0]), 'to': rule[1]} for op, rule in ops.items()}
                            for kind, ops in TRANSITIONS.items()}}


def save_state(sid) -> None:
    d = sdir(sid)
    # Serialize writers so an older snapshot never overwrites a newer one.  No reclaim here: lock order is
    # seats -> log everywhere, and recover() takes the seats lock.
    with file_lock(d / '.log.lock'):
        write_json_atomic(d / 'state.json', get_state(sid, reclaim=False))


def get_log(sid, after=0, limit=None) -> list:
    d = sdir(sid)
    rows = load_entries(d)
    st, pst = reduce_entries(rows, load_session(sid).get('trust') or [HUMAN])
    out = [with_state(e, st, pst) for e in rows if e['seq'] > int(after or 0)]
    return out[:int(limit)] if limit else out


def session_auto(sess) -> dict:
    return {**(dflt('auto', fallback={}) or {}), **(sess.get('auto') or {})}


def topology(sid) -> dict:
    """Read-only reduction of seats, turns, log and steps into nodes / edges / artifacts (§8.9)."""
    d = sdir(sid)
    sess = load_session(sid)
    rows = load_entries(d)
    st, _ = reduce_entries(rows, sess.get('trust') or [HUMAN])
    seats = load_seats(d)
    adapters = load_adapters()
    turns = list_turns(d, limit=5000)
    nodes = []
    for s in seats:
        v = seat_view(d, s, adapters)
        leases = [{**p, 'current': False} for p in s.get('past_leases') or []]
        lease = s.get('lease') or {}
        if lease.get('handle'):
            leases.append({'handle': lease['handle'], 'born': lease.get('born'), 'turns': lease.get('turns', 0),
                           'current': True})
        mine = [e for e in rows if e.get('from') == s['id']]
        nodes.append({'id': s['id'], 'label': s.get('label') or s['id'], 'harness': s.get('harness'),
                      'model': s.get('model'), 'parent_seat': s.get('parent_seat'), 'created_by': s.get('created_by'),
                      'spawned_by_seq': s.get('spawned_by_seq'), 'forked_from': s.get('forked_from'),
                      'status': v['status'], 'running_turn': s.get('running_turn') if v['status'] != 'idle' else None,
                      'waiting_on': v['waiting_on'], 'queue': [q.get('seq') for q in s.get('queue') or []],
                      'leases': leases,
                      'open_asks': [e['seq'] for e in mine if e.get('kind') == 'ask' and st.get(e['seq']) == 'open'],
                      'worklog_open': [e['seq'] for e in mine
                                       if e.get('kind') == 'worklog' and st.get(e['seq']) == 'open']})
    edges = {}

    def edge(kind, frm, to, seq=None, turn=None, ts=None, live=False, held=False):
        e = edges.setdefault((kind, frm, to), {'kind': kind, 'from': frm, 'to': to, 'count': 0, 'seq': None,
                                               'turn': None, 'last_ts': None, 'live': False, 'held': False})
        e['count'] += 1
        if e['last_ts'] is None or (ts and str(ts) >= str(e['last_ts'])):
            e.update(seq=seq, turn=turn, last_ts=ts, held=held)
        e['live'] = e['live'] or live

    by_seat, queues = {}, {s['id']: s.get('queue') or [] for s in seats}
    for t in turns:
        by_seat.setdefault(t['seat'], []).append(t)

    def _num(t):
        n = str(t.get('id') or '')[2:]
        return int(n) if n.isdigit() else 0

    def _after(u, t):
        """u is a later turn of the receiver that started once t's reply existed."""
        return _num(u) > _num(t) and ((u.get('trigger') or 0) >= t['reply_seq']
                                      or str(u.get('started') or '') >= str(t.get('ended') or '~'))

    for s in seats:
        if s.get('parent_seat'):
            edge('spawn', s['parent_seat'], s['id'], s.get('spawned_by_seq'), None, s.get('created'))
        ff = s.get('forked_from') or {}
        if ff.get('seat'):
            edge('fork', ff['seat'], s['id'], ff.get('seq'), None, s.get('created'))
    for t in turns:
        busy = t.get('status') in ('running', 'queued')
        if not t.get('relay'):
            edge('dispatch', t.get('trigger_from') or HUMAN, t['seat'], t.get('trigger'), t['id'], t.get('started'),
                 live=busy)
        if t.get('reply_seq'):
            sig = t.get('signals') or []
            held = any(x == 'relay_held' or str(x).startswith('relay_paused') for x in sig)
            for to in t.get('reply_to') or [t.get('trigger_from') or HUMAN]:
                # the hold ends once the receiver has picked the reply up: it ran (or queued) a turn after it landed
                taken = held and (any(_after(u, t) for u in by_seat.get(to, ()))
                                  or any((q.get('seq') or 0) >= t['reply_seq'] for q in queues.get(to, ())))
                edge('reply', t['seat'], to, t['reply_seq'], t['id'], t.get('ended'), held=held and not taken)
    for s in seats:
        for q in s.get('queue') or []:
            edge('dispatch', q.get('from') or HUMAN, s['id'], q.get('seq'), None, q.get('ts'), live=True)
    running = {t['id'] for t in turns if t.get('status') == 'running'}
    shown = rail_filter(d)
    by_turn = {t['id']: t for t in turns}
    text_of = {e['seq']: e.get('text') for e in rows}
    arts, tasks = {}, {}

    def art(path):
        return arts.setdefault(path, {'path': path, 'name': path.rsplit('/', 1)[-1], 'last_step': None,
                                      'last_ts': None, 'seats': {}, 'live_turn': None, 'turn': None})

    def task(tid, seat, label=''):
        """Files grouped by the piece of work that made them: one per turn (§8.19); changes no turn made share one."""
        k = tasks.get(tid or '')
        if k is None:
            t = by_turn.get(tid) or {}
            title = task_title(text_of.get(t.get('trigger'))) if tid else str(dflt('rail', 'untracked_title', '') or '')
            k = tasks[tid or ''] = {'turn': tid, 'seat': t.get('seat') or seat, 'status': t.get('status'),
                                   'started': t.get('started'), 'ended': t.get('ended'), 'from': t.get('trigger_from'),
                                   'trigger': t.get('trigger'), 'title': title, 'label': label, 'files': {},
                                   'last_step': None, 'last_ts': None, 'live': tid in running}
        return k

    for s in load_steps(d):
        if s.get('baseline'):
            continue
        for f in s.get('files') or []:
            if not shown(f['path']):
                continue
            a = art(f['path'])
            a['last_step'], a['last_ts'], a['turn'] = s['n'], s.get('ts'), s.get('turn') or a['turn']
            if s.get('seat'):
                x = a['seats'].setdefault(s['seat'], {'seat': s['seat'], 'steps': 0, 'last_step': None})
                x['steps'] += 1
                x['last_step'] = s['n']
            if s.get('turn') in running:
                a['live_turn'] = s['turn']
            k = task(s.get('turn'), s.get('seat'), s.get('label') or '')
            k['files'][f['path']] = s['n']
            k['last_step'], k['last_ts'] = s['n'], s.get('ts')
    depth = int(dflt('rail', 'out_depth', 0) or 0)
    for t in turns:  # what a turn put in its own out/ that no probe has seen yet still belongs to that turn
        od = d / 'turns' / t['id'] / 'out'
        if not od.is_dir():
            continue
        for p, _size, _ in scan_shallow(od, depth):
            if not shown(p):
                continue
            a = art(p)
            a['turn'] = a['turn'] or t['id']
            a['seats'].setdefault(t['seat'], {'seat': t['seat'], 'steps': 0, 'last_step': None})
            if t['id'] in running:
                a['live_turn'] = t['id']
            k = task(t['id'], t['seat'])
            k['files'].setdefault(p, None)
            k['last_ts'] = k['last_ts'] or t.get('ended') or t.get('started')
    artifacts = sorted(({**a, 'seats': list(a['seats'].values())} for a in arts.values()),
                       key=lambda a: (-(a['last_step'] or 0), a['path']))
    task_list = sorted(({**k, 'files': list(k['files'])} for k in tasks.values() if k['files']),
                       key=lambda k: (str(k['last_ts'] or k['started'] or ''), k['last_step'] or 0), reverse=True)
    return {'root': sess.get('lead'), 'auto': session_auto(sess), 'seats': nodes,
            'edges': sorted(edges.values(), key=lambda e: (str(e['last_ts'] or ''), e['kind'])),
            'artifacts': artifacts, 'tasks': task_list}


# ----------------------------------------------------------------------------------------------------------------------
# entry-level actions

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

_DUR_RX = re.compile(r'(\d+(?:\.\d+)?)\s*([smhd])', re.I)
_DUR_UNIT = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}


def wake_policy() -> dict:
    p = dflt('wake', fallback={})
    return p if isinstance(p, dict) else {}


def _parse_in(s) -> float:
    s = str(s or '').strip().lower()
    parts = _DUR_RX.findall(s)
    if not parts or _DUR_RX.sub('', s).strip():
        raise BoardError(f'wake --in wants a duration like 90s, 30m, 2h or 1h30m, got {s!r}')
    return sum(float(n) * _DUR_UNIT[u] for n, u in parts)


def schedule_wake(sid, body: dict, now=None) -> dict:
    check_active(sid)
    pol = wake_policy()
    sess = load_session(sid)
    caller = _caller(sid)
    seat = body.get('seat') or (caller if caller != HUMAN else sess.get('lead'))
    if seat not in {s['id'] for s in load_seats(sdir(sid))}:
        raise BoardError(f'no seat {seat!r} to wake', 404)
    text = str(body.get('text') or '').strip()
    if not text:
        raise BoardError('wake needs --text: what to pick up when it fires')
    now = time.time() if now is None else float(now)
    if body.get('at'):
        at = parse_iso(body['at'])
        if at is None:
            raise BoardError(f"wake --at wants an ISO time, got {body['at']!r}")
    else:
        at = now + _parse_in(body.get('in'))
    at = max(at, now + float(pol.get('min_sec', 60)))
    if len([w for w in sess.get('wakes') or [] if w.get('seat') == seat]) >= int(pol.get('max_pending', 3)):
        raise BoardError(f'{seat} already has {int(pol.get("max_pending", 3))} alarms set; cancel one first', 409)
    at_iso = _dt.datetime.fromtimestamp(at).astimezone().isoformat(timespec='seconds')
    e = append_entry(sid, {'kind': 'wake', 'from': caller, 'to': [], 'text': text, 'data': {'seat': seat, 'at': at_iso}})
    w = {'id': e['seq'], 'seat': seat, 'at': at_iso, 'text': text, 'by': caller}
    update_session(sid, lambda s: s.__setitem__('wakes', [*(s.get('wakes') or []), w]))
    return {'wake': w, 'entry': e}


def cancel_wake(sid, wid) -> dict:
    check_active(sid)
    gone = []
    update_session(sid, lambda s: (gone.extend(w for w in s.get('wakes') or [] if w.get('id') == int(wid)),
                                   s.__setitem__('wakes', [w for w in s.get('wakes') or [] if w.get('id') != int(wid)])))
    if not gone:
        raise BoardError(f'no alarm #{wid}', 404)
    append_entry(sid, {'kind': 'mark', 'from': _caller(sid), 'to': [], 're': int(wid), 'text': '', 'data': {'op': 'dismiss'}})
    return {'cancelled': gone[0]}


def fire_due_wakes(sid, now=None) -> list:
    """Start the turns whose alarms are due (called by the server's sweep). An archived session keeps its alarms."""
    sess = load_session(sid)
    if not sess.get('wakes') or (sess.get('status') or 'active') == 'archived':
        return []
    now = time.time() if now is None else float(now)
    due = []

    def take(s):
        keep = []
        for w in s.get('wakes') or []:
            (due if (parse_iso(w.get('at')) or 0) <= now else keep).append(w)
        s['wakes'] = keep
    update_session(sid, take)
    words = wake_policy().get('words') or {}
    voice = act_policy(sess).get('sender') or HUMAN
    out = []
    for w in due:
        fill_ = _Blank({'text': w['text'], 'at': str(w.get('at') or '')[11:16], 'by': str(w.get('by') or '')})
        try:
            out.append(start_turn(sid, w['seat'], text=str(words.get('fire') or '{text}').format_map(fill_),
                                  from_=voice, re_=w['id'], detach=True, internal=True))
        except BoardError as ex:
            append_entry(sid, {'kind': 'msg', 'from': voice, 'to': [HUMAN], 're': w['id'],
                               'text': str(words.get('failed') or '{error}').format_map(_Blank({'error': str(ex)}))})
    return out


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
    update_turn(td, status=status, ended=now_iso(), waiting_on=None,
                signals=list(t.get('signals') or []) + [signal_])
    next_tid = None
    with contextlib.suppress(BoardError):
        active = (load_session(sid).get('status') or 'active') != 'archived'
        with seat_txn(sid, t['seat']) as (_, seat):
            next_tid = _settle_seat(sid, td.parent.parent, seat, t['id'], drain and active)
    append_jsonl(td / 'live.jsonl', {'i': _live_count(td) + 1, 'ts': now_iso(), 'turn': t['id'], 'seat': t['seat'],
                                     'ev': 'end', 'text': status,
                                     'data': {'status': status, **({'next_turn': next_tid} if next_tid else {})}})
    if next_tid:
        with contextlib.suppress(BoardError, OSError):
            spawn_runner(sid, next_tid)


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
    for t in _busy_turns(d):  # only turns that may still be alive, never every turn.json
        if not _runner_alive(t):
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
        (td / 'out').mkdir(parents=True)
        _busy_mark(d, tid, True)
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
        if cur.get('status') in BUSY:
            same_way = not reply_to or list(reply_to) == list(cur.get('reply_to') or [cur.get('trigger_from') or HUMAN])
            if same_way and try_inject(d, rt, item, trig):  # the running CLI reads it now (§8.16)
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
    p = spawn_detached(['_exec', sid, tid], td / 'runner.log')
    update_turn(td, runner_pid=p.pid, runner_ctime=process_create_time(p.pid))


# ---- workspace write locks (§8.8): one per checkout or non-git cwd, across sessions, FIFO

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


def ws_try(key, me: dict):
    """(True, None) when `me` holds the lock now; else (False, whom it waits on).  Dead holders/waiters drop out."""
    f = _ws_file(key)
    with file_lock(_ws_dir() / '.guard.lock'):
        doc = read_json(f, {}) or {}
        holder = doc.get('holder')
        if holder and not pid_alive(holder.get('pid'), holder.get('pid_ctime')):
            holder = None
        if _same(holder, me):
            return True, None
        waiters, placed = [], False
        for w in doc.get('waiters') or []:
            if _same(w, me):
                waiters.append(me)
                placed = True
            elif pid_alive(w.get('pid'), w.get('pid_ctime')):
                waiters.append(w)
        if not placed:
            waiters.append(me)
        if holder is None and _same(waiters[0], me):
            write_json_atomic(f, {'cwd': me.get('cwd'), 'holder': me, 'waiters': waiters[1:]})
            return True, None
        write_json_atomic(f, {'cwd': me.get('cwd'), 'holder': holder, 'waiters': waiters})
        return False, holder or waiters[0]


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


def wait_ws_lock(sid, td: Path, tid, seat_id, cwd, live):
    """Block (polling) until this turn holds the write lock of `cwd`.  While waiting the turn is 'queued' with
    waiting_on; a stop request cancels.  Returns the lock key, or None when stopped."""
    key = _workspace_key(cwd)
    me = {'session': sid, 'turn': tid, 'seat': seat_id, 'pid': os.getpid(),
          'pid_ctime': process_create_time(os.getpid()), 'cwd': norm_path(cwd), 'ts': now_iso()}
    poll = float(dflt('turn', 'lock_poll_sec', 0.5))
    waiting = None
    while not (td / 'stop').exists():
        ok, other = ws_try(key, me)
        if ok:
            if waiting is not None:
                update_turn(td, status='running', waiting_on=None)
                save_state(sid)
            return key
        w = {'cwd': norm_path(cwd), 'session': (other or {}).get('session'), 'turn': (other or {}).get('turn'),
             'seat': (other or {}).get('seat')}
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
            base = seat.get('last_merged_tree') or _worktree_base(seat, wt, repo)
            tree = _worktree_tree(wt)
            patch = _worktree_diff(wt, base, tree, '--binary')
            if not patch:
                return {'merged': False, 'reason': 'no changes', 'files_changed': 0, 'diff_stat': ''}
            stat = _worktree_diff(wt, base, tree, '--stat').decode('utf-8', 'replace').strip()
            paths = _worktree_diff(wt, base, tree, '--name-only', '-z')
            key = ws_key(repo)
            me = {'session': sid, 'turn': merge_id, 'seat': seat_id, 'pid': os.getpid(),
                  'pid_ctime': process_create_time(os.getpid()), 'cwd': norm_path(repo), 'ts': now_iso()}
            ok, other = ws_try(key, me)
            if not ok:
                raise BoardError('main repo is busy', 409, waiting_on=other)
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
        if key:
            ws_release(key, sid, merge_id)


class _Prober:
    """Debounced probe during a turn: tool_end/file events request one; it runs after a short quiet period."""

    def __init__(self, sid, tid, seat, on_step, own, delay):
        self.sid, self.tid, self.seat, self.on_step, self.own, self.delay = sid, tid, seat, on_step, own, delay
        self.ev = threading.Event()
        self.stop_ev = threading.Event()
        self.label = ''
        self.th = threading.Thread(target=self._loop, daemon=True)
        self.th.start()

    def poke(self, label, weak=False):
        if not (weak and self.label):  # a weak label (a bare file path) never replaces the command that wrote it
            self.label = label
        self.ev.set()

    def _loop(self):
        while not self.stop_ev.is_set():
            if not self.ev.wait(0.2):
                continue
            while self.ev.is_set() and not self.stop_ev.is_set():
                self.ev.clear()
                time.sleep(self.delay)
            if self.stop_ev.is_set():
                return
            with contextlib.suppress(Exception):
                label, self.label = self.label, ''
                s = probe(self.sid, cause='tool', label=clip(label, dflt('turn', 'step_label_chars', 0)), turn=self.tid,
                          seat=self.seat, own=self.own)
                if s:
                    self.on_step(s)

    def close(self):
        self.stop_ev.set()
        self.th.join(timeout=30)


# ---- live input (§8.16).  A CLI whose adapter says `live_input` reads more messages on its open stdin while it works
# (one reads them into the running turn, another answers them right after, in the same process).  While such a turn
# runs, a plain message to its seat goes into td/inbox.jsonl instead of the seat queue; the runner writes it to the
# CLI and closes the input once the CLI has answered.  Anything that did not get an answer (written too late, turn
# failed or stopped) goes back to the seat queue at close, so nothing is lost.

def _injectable(item, entry) -> bool:
    if not entry or item.get('seq') is None:
        return False
    if any(item.get(k) for k in ('relay', 'model', 'fresh', 'retry_of')) or item.get('effort') is not None:
        return False  # a call that asks for its own turn (other model, fresh lease, relay bookkeeping) gets one
    return not any(ref_images(entry))  # images travel as CLI arguments, which a running process cannot take


def try_inject(d: Path, tid: str, item: dict, entry) -> bool:
    """Hand `item` to the running turn `tid` if its input is still open.  Caller holds the seat lock."""
    if not tid or not _injectable(item, entry):
        return False
    td = d / 'turns' / tid
    with file_lock(td / '.inbox.lock'):
        if not (read_json(td / 'turn.json', {}) or {}).get('input_open'):
            return False
        append_jsonl(td / 'inbox.jsonl', item)
    return True


class _LiveInput:
    """The runner's side of a turn's open input: writes inbox messages to the CLI until it has answered."""

    def __init__(self, sid, td, ad, cwd, live):
        self.sid, self.td, self.ad, self.cwd, self.live = sid, td, ad, cwd, live
        self.answered = threading.Event()
        self.sent = len(read_jsonl(td / 'inbox.jsonl'))  # a second attempt does not resend the first one's
        self.injected = []

    def _take(self):
        rows = read_jsonl(self.td / 'inbox.jsonl')
        new, self.sent = rows[self.sent:], len(rows)
        return new

    def _write(self, p, item):
        sess = load_session(self.sid)
        e = next((x for x in load_entries(sdir(self.sid)) if x['seq'] == item['seq']), None)
        if not e:
            return
        text = render_template(kit_text('prompt.inject.md'), {'new': render_entry(e, self.cwd, formats_of(sess))},
                               ('new',))
        p.stdin.write(stdin_payload(self.ad, text))
        p.stdin.flush()
        self.injected.append(item['seq'])
        update_turn(self.td, injected=list(self.injected))
        self.live('inject', '', {'seq': item['seq'], 'from': item.get('from')})

    def run(self, p):
        """Feed thread body once the prompt went in; always ends with the input closed."""
        try:
            with file_lock(self.td / '.inbox.lock'):
                update_turn(self.td, input_open=True)
            while True:
                closing = self.answered.is_set() or p.poll() is not None or (self.td / 'stop').exists()
                with file_lock(self.td / '.inbox.lock'):
                    if closing:
                        update_turn(self.td, input_open=False)
                        return
                    rows = self._take()
                for item in rows:
                    self._write(p, item)
                self.answered.wait(0.25)
        except (OSError, ValueError):
            pass  # the CLI is gone: what was not written is re-queued at close
        finally:
            with contextlib.suppress(Exception):
                with file_lock(self.td / '.inbox.lock'):
                    update_turn(self.td, input_open=False)
            with contextlib.suppress(OSError, ValueError):
                p.stdin.close()


def _stream(argv, cwd, env, stdin_bytes, td: Path, timeout, on_line, on_start, live_in=None):
    """Run argv, feed stdin, tee stdout to events.jsonl and on_line, stderr to stderr.log.
    Returns (rc, timed_out, stopped).  Timeout/stop kill the exact PID tree.  timeout None = no limit.
    live_in (a _LiveInput): stdin stays open after the prompt and it feeds the CLI until the CLI has answered."""
    if (td / 'stop').exists():
        return None, False, True
    try:
        p = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=env, creationflags=_NO_WINDOW, start_new_session=not IS_WIN)
    except OSError as ex:
        with open(td / 'stderr.log', 'ab') as f:
            f.write(f'[board] cannot start {argv[0]}: {ex}\n'.encode('utf-8'))
        return 127, False, False
    p_ctime = process_create_time(p.pid)  # taken while we hold the handle: this PID cannot have been recycled
    on_start(p, p_ctime)
    abort = threading.Event()

    def feed():
        if live_in is None:
            with contextlib.suppress(OSError):
                p.stdin.write(stdin_bytes)
                p.stdin.close()
            return
        with contextlib.suppress(OSError, ValueError):
            p.stdin.write(stdin_bytes)
            p.stdin.flush()
        live_in.run(p)

    def pump_out():
        with open(td / 'events.jsonl', 'ab') as f:
            for raw in iter(p.stdout.readline, b''):
                f.write(raw)
                f.flush()
                try:
                    if on_line(raw.decode('utf-8', 'replace').rstrip('\r\n')) == 'abort':
                        abort.set()
                except Exception as ex:  # a handler bug must never stall the pipe
                    with open(td / 'stderr.log', 'ab') as ef:
                        ef.write(f'[board] event handler error: {ex!r}\n'.encode('utf-8'))

    def pump_err():
        with open(td / 'stderr.log', 'ab') as f:
            for raw in iter(p.stderr.readline, b''):
                f.write(raw)
                f.flush()

    threads = [threading.Thread(target=fn, daemon=True) for fn in (feed, pump_out, pump_err)]
    for th in threads:
        th.start()
    deadline = time.monotonic() + float(timeout) if timeout else None
    timed_out = stopped = False
    while True:
        try:
            rc = p.wait(timeout=0.25)
            break
        except subprocess.TimeoutExpired:
            if (td / 'stop').exists():
                stopped = True
            elif deadline is not None and time.monotonic() > deadline:
                timed_out = True
            if stopped or timed_out or abort.is_set():
                if not kill_tree(p.pid, p_ctime):
                    p.kill()  # identity not verifiable: end only the process behind our own handle
                try:
                    rc = p.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    p.kill()
                    rc = p.wait()
                break
    for th in threads if live_in is not None else threads[1:]:  # live input: its inbox is settled before close
        th.join(timeout=20)
    stopped = stopped or (td / 'stop').exists()
    return rc, timed_out, stopped


def execute_turn(sid, tid) -> dict:
    d = sdir(sid)
    td = d / 'turns' / tid
    t = update_turn(td, runner_pid=os.getpid(), runner_ctime=process_create_time(os.getpid()))
    seat_id = t['seat']
    signals = list(t.get('signals') or [])
    live_i = [_live_count(td)]
    live_lock = threading.Lock()
    text_chars = dflt('turn', 'live_text_chars', 0)
    turn_steps = []
    marks = {}  # (marker name, body) -> times posted live during this turn (§8.3)

    def live(ev, text='', data=None):
        with live_lock:
            live_i[0] += 1
            append_jsonl(td / 'live.jsonl', {'i': live_i[0], 'ts': now_iso(), 'turn': tid, 'seat': seat_id, 'ev': ev,
                                             'text': clip(text, text_chars), 'data': data or {}})

    def on_step(s):
        turn_steps.append(s['n'])
        update_turn(td, steps=list(turn_steps))

    res, prober, lock = None, None, None
    err_msg = None
    try:
        seat = get_seat(sid, seat_id)
        ad = get_adapter(seat.get('harness'))
        exe = resolve_exe(seat.get('harness'), ad)
    except BoardError as ex:
        live('start', '', {'error': str(ex)})
        return _close_turn(sid, td, seat_id, 'failed', None, '', None, signals + ['adapter_error'], str(ex), live)
    try:
        cwd, notes = effective_cwd(sid, seat)
        signals += notes
        writable = needs_ws_lock(ad, seat)
        if writable:
            lock = wait_ws_lock(sid, td, tid, seat_id, cwd, live)
        if (td / 'stop').exists() or (writable and lock is None):
            status, err_msg = 'stopped', 'stopped'
            signals.append(status)
        else:
            seat = get_seat(sid, seat_id)
            seat_snap = deep_copy(seat)
            s0 = probe(sid, cause='external', label='before turn', seat=seat_id)
            if s0:
                live('file', '', {'step': s0['n'], 'external': True})
            dirs = list(dict.fromkeys([cwd] + [norm_path(x) for x in seat_snap.get('add_dirs') or [] if x]))
            own = (dirs if writable else []) + [norm_path(td / 'out')]
            update_turn(td, cwd=cwd, probe_scope=own)
            git_dirs = {}
            for root in dirs:
                top = git_toplevel(root)
                if top:
                    git_dirs.setdefault(norm_path(top), []).append(root)
            git_before = [g for g in (git_snapshot(top, paths=roots) for top, roots in git_dirs.items()) if g]
            prober = _Prober(sid, tid, seat_id, on_step, own, float(dflt('turn', 'probe_debounce_sec', 0.6)))
            live('start', '', {'model': t.get('model'), 'effort': t.get('effort')})
            mode, reason = plan_mode(seat_snap, t.get('fresh'), ad)
            if reason and reason.startswith('policy'):
                signals.append(f'lease_rotated:{reason.split(":", 1)[1]}')
            if reason == 'fork_fresh':
                signals.append('fork_fresh')
            res = _attempt(sid, td, t, seat_snap, ad, exe, mode, reason, live, prober, cwd, marks)
            if mode in ('resume', 'fork') and res['handle_lost'] and not res['stopped'] and not res['timed_out']:
                signals.append('lease_reset' if mode == 'resume' else 'fork_fresh')
                live('text', 'lease handle lost; starting a fresh lease', {'kernel': True})
                if mode == 'fork':
                    with seat_txn(sid, seat_id) as (_, s):
                        s['lease'] = None
                mode = 'fresh'
                res = _attempt(sid, td, t, seat_snap, ad, exe, mode, 'handle_lost', live, prober, cwd, marks)
            prober.close()
            prober = None
            s_end = probe(sid, cause='turn_end', label='turn end', turn=tid, seat=seat_id, own=own)
            if s_end:
                on_step(s_end)
            patch = b''
            for top, tree_a in git_before:
                snap = git_snapshot(top, paths=git_dirs[top])
                if snap and snap[1] != tree_a:
                    patch += git_diff_patch(top, tree_a, snap[1])
            if patch:
                (td / 'diff.patch').write_bytes(patch)
                with contextlib.suppress(Exception):
                    recover_prev_from_git(d, git_before, turn_steps)

            if res['stopped'] or (td / 'stop').exists():
                status = 'stopped'
            elif res['timed_out']:
                status = 'timeout'
            elif res['rc'] != 0 or res['terminal_error']:
                status = 'failed'
            else:
                status = 'done'
            signals += res['notes']
            if not res['reply'].strip():
                signals.append('no_reply')
            if res['terminal_error'] and res['rc'] == 0:
                signals.append('protocol_error')
            if res['rc'] not in (0, None) and status == 'failed':
                signals.append('nonzero_exit')
            if status in ('timeout', 'stopped'):
                signals.append(status)
            if status != 'done':
                err_msg = '\n'.join(res['errors']).strip()[:600] or res['stderr_tail'][-600:]
                err_msg = err_msg or (f'exit_code={res["rc"]}' if res['rc'] not in (0, None) else status)
            changed = {f['path'] for s in load_steps(d) if s['n'] in turn_steps for f in s.get('files') or []}
            if changed:
                signals.append(f'files_changed:{len(changed)}')
            with seat_txn(sid, seat_id) as (_, seat):
                m = seat.setdefault('metrics', {})
                lease = seat.get('lease') or {}
                usage = res['usage'] or {}
                if ad.get('usage_cumulative') and usage:
                    # the CLI reports its whole conversation's running total: this turn is the difference to the last
                    # total seen on this lease (a new lease starts from zero)
                    prev = (lease.get('usage_total') or {}) if mode == 'resume' else {}
                    lease['usage_total'] = {k: int(usage.get(k) or 0) for k in ('input', 'cache_read', 'cache_write',
                                                                                'output')}
                    usage = {**usage, **{k: max(0, int(usage.get(k) or 0) - int(prev.get(k) or 0))
                                         for k in lease['usage_total']}}
                    res['usage'] = usage
                ctx = res['ctx']
                if res.get('ctx_window'):
                    m['ctx_window'] = res['ctx_window']
                if res['compacted'] or (mode == 'resume' and ctx and m.get('ctx_tokens') and ctx < int(m['ctx_tokens'])):
                    signals.append('ctx_dropped')
                    m['compacted'] = True
                # a CLI whose record keeps what a stopped turn did (adapter `resume_partial`) goes on from there next
                # time instead of from before it: the person stopping a long turn must not wipe its memory (§8.17)
                kept = status in ('stopped', 'timeout') and bool(ad.get('resume_partial')) and res['acted'] \
                    and bool(res['new_handle'] or mode in ('fresh', 'fork'))
                if status == 'done' or kept:
                    if res['new_handle']:
                        lease['handle'] = res['new_handle']
                    lease['cursor'] = res['cursor']
                    # messages it already answered mid-turn are not "new" in its next prompt (live input, §8.16)
                    answered = res['injected'] if status == 'done' else []
                    seen = sorted(s for s in {*(lease.get('seen') or []), *answered} if s > int(res['cursor'] or 0))
                    if seen:
                        lease['seen'] = seen
                    else:
                        lease.pop('seen', None)
                    lease['turns'] = int(lease.get('turns') or 0) + 1
                    seat['lease'] = lease if lease.get('handle') else None
                    if kept:
                        signals.append('kept_partial')
                if status == 'done':
                    for k in ('input', 'cache_read', 'cache_write', 'output'):
                        m[k] = int(usage.get(k) or 0)
                    if ctx:
                        m['ctx_tokens'] = ctx
                    if not res['compacted'] and mode in ('fresh', 'fork'):
                        m['compacted'] = False
                elif mode == 'fork' and not kept:  # the fork never took: the next turn tries the fork again
                    seat['lease'] = None
                m['last_active'] = now_iso()
            update_turn(td, lease_after=get_seat(sid, seat_id).get('lease'), injected=res['injected'])
    except Exception as ex:
        if prober:
            with contextlib.suppress(Exception):
                prober.close()
        with contextlib.suppress(OSError), open(td / 'stderr.log', 'ab') as f:
            f.write(f'[board] kernel error: {ex!r}\n'.encode('utf-8'))
        status, err_msg = 'failed', repr(ex)[:600]
        signals.append('kernel_error')
    finally:
        if lock:
            ws_release(lock, sid, tid)
    res = res or {}
    return _close_turn(sid, td, seat_id, status, res.get('rc'), res.get('reply', ''), res.get('usage'), signals,
                       err_msg, live, marks)


def _attempt(sid, td, t, seat, ad, exe, mode, reason, live, prober, cwd, marks) -> dict:
    tid, seat_id = t['id'], seat['id']
    new_handle = None
    if mode in ('fresh', 'fork'):
        with seat_txn(sid, seat_id) as (_, s):
            if mode == 'fresh':
                _end_lease(s, reason or 'fresh')
            nh = str(uuid.uuid4()) if ad.get('handle') == 'uuid' else None
            s['lease'] = {'handle': nh, 'born': now_iso(), 'turns': 0, 'cursor': None, 'harness': seat.get('harness')}
            seat = {**seat, 'lease': s['lease']}
        new_handle = (seat['lease'] or {}).get('handle')
        handle = (seat.get('forked_from') or {}).get('handle') if mode == 'fork' else None
    else:
        handle = seat['lease']['handle']
        if resume_switches_handle(ad):
            new_handle = str(uuid.uuid4())
    rmode = receipt_mode(load_session(sid), seat, t.get('allow_prose'))  # 8.20: decided when the turn really runs
    update_turn(td, receipt=rmode)
    trig_seqs = [x for x in (t.get('trigger'), *(t.get('drained') or ())) if x is not None]
    prompt, cursor, notes, images = build_prompt(sid, seat, mode, receipt=rmode, trigger_seqs=trig_seqs)
    if (td / 'prompt.md').exists():
        os.replace(td / 'prompt.md', td / f'prompt.{int(time.time() * 1000)}.md')
    (td / 'prompt.md').write_bytes(prompt.encode('utf-8'))
    access = access_spec(ad, seat)
    out = norm_path(td / 'out')
    add_dirs = [norm_path(x) for x in seat.get('add_dirs') or [] if x]
    if needs_ws_lock(ad, seat):
        add_dirs.append(out)
    add_dirs = list(dict.fromkeys(add_dirs))
    image_dirs = list(dict.fromkeys(norm_path(os.path.dirname(p)) for p in images))
    vars_ = {'model': t.get('model'), 'effort': t.get('effort'), 'cwd': norm_path(cwd), 'handle': handle,
             'new_handle': new_handle, 'add_dir': add_dirs, 'add_dirs_json': json.dumps(add_dirs) if add_dirs else '',
             'image': images, 'image_dir': image_dirs,
             'out': out, 'turn': tid, 'session': sid, 'seat': seat_id, 'hub': norm_path(hub()),
             'access': seat.get('access') or '', **(access.get('vars') or {}),
             'access_args': access.get('args') or [], 'extra_args': seat.get('extra_args') or [],
             'receipt_schema': norm_path(receipt_schema_file()) if rmode == 'json' and receipt_schema_file() else ''}
    argv = exe + expand_args(ad.get(mode) or ad.get('new') or [], vars_)
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in {x.upper() for x in ad.get('clear_env') or []}}
    env.update({str(k): str(v) for k, v in (seat.get('env') or {}).items()})
    # The CLI three ways: interpreter + script as two plain paths (any shell can call those), the two joined as a
    # ready command line for shells that split one, and the wrapper directory on PATH.
    env.update(HARNESS_BOARD_SESSION=sid, HARNESS_BOARD_SEAT=seat_id, HARNESS_BOARD_TURN=tid,
               HARNESS_BOARD_OUT=str(td / 'out'), HARNESS_BOARD_HUB=str(hub()), HARNESS_HUB_DIR=str(hub()),
               HARNESS_BOARD_PY=sys.executable, HARNESS_BOARD_SCRIPT=str(ROOT / 'board.py'),
               HARNESS_BOARD_CLI=f'"{sys.executable}" "{ROOT / "board.py"}"')
    path_key_ = next((k for k in env if k.upper() == 'PATH'), 'PATH')
    extra_path = [str(ROOT)]
    if IS_WIN:
        git_exe = shutil.which('git')
        if git_exe:
            git_bin = Path(git_exe).resolve().parent.parent / 'bin'
            if (git_bin / 'bash.exe').is_file():
                extra_path.append(str(git_bin))
        wsl_vars = 'HARNESS_BOARD_SESSION/u:HARNESS_BOARD_SEAT/u:HARNESS_BOARD_TURN/u:' \
                   'HARNESS_BOARD_OUT/up:HARNESS_BOARD_HUB/up:HARNESS_HUB_DIR/up:HARNESS_BOARD_PY/up'
        prev_wsl = env.get('WSLENV', '').strip(':')
        env['WSLENV'] = f'{prev_wsl}:{wsl_vars}' if prev_wsl else wsl_vars
    env[path_key_] = os.pathsep.join(extra_path + [env.get(path_key_, '')])  # hb / hb.cmd live next to this file
    update_turn(td, mode=mode, argv=argv, cwd=cwd, images=images, lease_after={'handle': new_handle or handle},
                lease_before=seat.get('lease') if mode == 'resume' else t.get('lease_before'))
    parser = make_parser(ad)
    # a receipt seat's text is never read for markers or acts (8.20): it reports through its receipt alone
    specs = {} if rmode else marker_specs(load_session(sid), include_acts=True)
    scanner = MarkerScanner(specs)
    reply_to = list(t.get('reply_to') or [t.get('trigger_from') or HUMAN])
    st = {'finals': [], 'texts': [], 'errors': [], 'terminal_error': False, 'usage': None, 'call': None,
          'compacted': False,
          'handle': None, 'lost': False, 'acted': False, 'tools': {}}
    live_in = _LiveInput(sid, td, ad, cwd, live) if ad.get('live_input') and ad.get('stdin_json') is not None else None

    def post_marks(found):
        for name, body in found:
            e = marker_entry(name, body, seat_id, reply_to, t.get('trigger'), specs)
            e['data'] = {**(e.get('data') or {}), 'turn': tid, 'live': True}
            with contextlib.suppress(BoardError):
                settle_own(sid, append_entry(sid, e))
                marks[(name, body)] = marks.get((name, body), 0) + 1

    tool_chars = dflt('turn', 'live_tool_chars', 0)

    def consume(evs):
        if st['lost']:
            return 'abort'
        for ev, text, data in evs:
            if ev in ('tool', 'tool_end'):  # display labels (live feed, step labels), never prompt content
                text = clip(text, tool_chars)
            if ev == 'handle':
                st['handle'] = text
                if mode == 'resume' and ad.get('resume_handle_check') and text and text not in (handle, new_handle):
                    st['lost'] = True  # the harness silently opened a new conversation instead of resuming
                    return 'abort'
                if mode in ('fresh', 'fork') and ad.get('handle') != 'uuid' and text:
                    with seat_txn(sid, seat_id) as (_, s):  # persist the handle the moment it appears
                        if s.get('lease') is not None and not s['lease'].get('handle'):
                            s['lease']['handle'] = text
                    update_turn(td, lease_after={'handle': text})
                continue
            if ev == 'final':
                st['finals'].append(text)  # a CLI with live input answers a late message with a second final
                if live_in:
                    live_in.answered.set()
                continue
            if ev == 'error':
                st['errors'].append(text)
                if data.get('signal') and data['signal'] not in notes:
                    notes.append(data['signal'])  # e.g. denied: the turn may be retried with the adapter's nudge
                if data.get('terminal') or not st['finals']:
                    st['terminal_error'] = True
                if live_in and data.get('terminal'):
                    live_in.answered.set()
                live('text', text, {'error': True})
                continue
            if ev == 'compact':
                st['compacted'] = True
                continue
            if ev == 'usage':
                st['call' if data.get('scope') == 'call' else 'usage'] = data
            if ev == 'text' and not data.get('raw'):
                st['texts'].append((text, data))
                st['acted'] = True
            if ev in ('tool', 'tool_end', 'file'):
                st['acted'] = True
            live(ev, text, data)
            if ev == 'text' and not data.get('raw') and not data.get('kernel'):
                if data.get('delta') or data.get('line'):
                    post_marks(scanner.stream(text + ('\n' if data.get('line') else '')))
                else:
                    post_marks(scanner.flush())
                    scanner.fence = None
                    post_marks(scanner.block(text))
            if ev == 'tool':
                st['tools'][data.get('id')] = text
            elif ev == 'tool_end':  # label the step with what was run, not with the bare "ok" of its result
                prober.poke(st['tools'].pop(data.get('id'), None) or text)
            elif ev == 'file':
                prober.poke(text, weak=True)
        return None

    def on_line(line):
        return consume(parser.feed_line(line))

    def on_start(p, p_ctime):
        update_turn(td, pid=p.pid, pid_ctime=p_ctime)

    with open(td / 'events.jsonl', 'ab') as f:
        f.write((json.dumps({'_board': 'attempt', 'mode': mode, 'ts': now_iso()}) + '\n').encode('utf-8'))
    err_off = (td / 'stderr.log').stat().st_size if (td / 'stderr.log').exists() else 0
    timeout = t.get('timeout_sec') or seat.get('timeout_sec') or ad.get('timeout_sec') or dflt('turn', 'timeout_sec')
    log0 = session_log_path(ad, handle) if mode == 'resume' else None  # only what this turn appends counts
    log_off = os.path.getsize(log0) if log0 else 0
    rc, timed_out, stopped = _stream(argv, cwd, env, stdin_payload(ad, prompt), td, timeout, on_line, on_start,
                                     live_in)
    consume(parser.finish())
    log_path = session_log_path(ad, st['handle'] or new_handle or handle)
    log_info = read_session_log(ad, log_path, log_off if log_path == log0 else 0) if log_path else {}
    if log_info.get('compacted'):
        st['compacted'] = True
    if not st['lost']:
        post_marks(scanner.flush())
    try:
        with open(td / 'stderr.log', 'rb') as f:
            f.seek(err_off)
            errtext = f.read().decode('utf-8', 'replace').rstrip()
    except OSError:
        errtext = ''
    if not st['lost'] and mode in ('resume', 'fork') and rc != 0 and not stopped and not timed_out \
            and not st['acted']:
        pats = ad.get('resume_fail') or []
        diagnostics = '\n'.join([errtext, *st['errors']])
        st['lost'] = any(re.search(p, diagnostics, re.I) for p in pats) if pats else True
    reply = '\n\n'.join(f for f in st['finals'] if f.strip()) if st['finals'] else None
    if reply is None:
        parts, prev = [], None
        separators = {'delta': '', 'line': '\n'}
        for text, data in st['texts']:
            kind = 'delta' if data.get('delta') else 'line' if data.get('line') else 'block'
            if text or kind == 'line':
                if parts:
                    parts.append(separators.get(kind, '\n\n') if kind == prev else '\n\n')
                parts.append(text)
                prev = kind
        reply = ''.join(parts)
    usage = st['usage'] or st['call']
    call = st['call'] or st['usage']
    ctx = sum(int(call.get(k) or 0) for k in ('input', 'cache_read', 'cache_write', 'output')) if call else None
    if log_info.get('ctx') is not None:  # the CLI's own record knows the real context size better than a total
        ctx = log_info['ctx']
    return {'rc': rc, 'timed_out': timed_out, 'stopped': stopped, 'reply': reply or '', 'usage': usage, 'ctx': ctx,
            'ctx_window': log_info.get('window'),
            'cursor': cursor, 'new_handle': new_handle if mode == 'resume' else None, 'handle_lost': st['lost'],
            'compacted': st['compacted'], 'notes': notes, 'errors': list(st['errors']),
            'terminal_error': bool(st['terminal_error']), 'stderr_tail': errtext[-1200:],
            'injected': list(live_in.injected) if live_in else [], 'acted': bool(st['acted'] or st['finals'])}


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

def do_action(sid, action, body: dict):
    body = dict(body or {})
    body.pop('action', None)
    if action == 'entry':
        return post_entry(sid, body)
    if action == 'say':
        return say(sid, body)
    if action == 'mark':
        return mark(sid, body)
    seat = body.pop('seat', None)
    if action == 'run':
        return start_turn(sid, seat, text=body.get('text'), model=body.get('model'), effort=body.get('effort'),
                          fresh=bool(body.get('fresh')), detach=True, refs=body.get('refs'))
    if action == 'stop':
        return stop(sid, seat, body.get('turn'))
    if action == 'release':
        return release(sid, seat, body.get('reason') or 'manual')
    if action == 'step':
        return manual_step(sid, body.get('label') or '')
    raise BoardError(f'unknown action {action!r}')


def ingest_inbox(sid) -> list:
    with hub_pinned():  # the files claimed here and the actions they trigger land in the same data root
        return _ingest_inbox(sid)


def _ingest_inbox(sid) -> list:
    ib = sdir(sid) / 'inbox'
    if not ib.is_dir():
        return []
    done_dir = ib / 'done'
    out = []
    for f in sorted(ib.glob('*.json')):
        try:
            age = time.time() - f.stat().st_mtime
        except OSError:
            continue
        if age < 0.2:  # probably still being written
            continue
        try:
            body = json.loads(f.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            if age < 10:
                continue
            body = None
        done_dir.mkdir(exist_ok=True)
        claimed = done_dir / f.name
        try:
            os.replace(f, claimed)  # claim first so two facades never run the same file
        except OSError:
            continue
        try:
            if not isinstance(body, dict):
                raise BoardError('inbox file is not a JSON object')
            result = {'ok': True, 'result': do_action(sid, body.get('action'), body)}
        except BoardError as ex:
            result = {'ok': False, 'error': str(ex)}
        except Exception as ex:  # one bad file must not stop the inbox
            result = {'ok': False, 'error': repr(ex)}
        write_json_atomic(done_dir / (f.stem + '.result.json'), result)
        out.append(f.name)
    return out


# ----------------------------------------------------------------------------------------------------------------------
# kit text (left-column editor)

def kit_path(name) -> Path:
    if not re.match(r'^[A-Za-z0-9_.-]+$', name or '') or name.startswith('.'):
        raise BoardError('bad kit name', 400)
    return ROOT / 'kit' / name


def kit_read(name) -> dict:
    p = kit_path(name)
    if not p.is_file():
        raise BoardError('not found', 404)
    return {'name': name, 'text': p.read_text(encoding='utf-8-sig')}


def kit_list() -> dict:
    files = sorted(p.name for p in (ROOT / 'kit').iterdir() if p.is_file() and not p.name.startswith('.'))
    dfl = load_defaults()
    preset = dfl.get('lead_seat') if isinstance(dfl.get('lead_seat'), dict) else {}
    return {'files': files, 'lead_mounts': list(dfl.get('lead_mounts') or []), 'lead_seat': preset}


def kit_write(name, text) -> dict:
    write_text_atomic(kit_path(name), str(text or ''))
    return {'name': name, 'bytes': len(str(text or '').encode('utf-8'))}


# ----------------------------------------------------------------------------------------------------------------------
# CLI

def out(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=1) + '\n')
    sys.stdout.flush()


def _json_arg(s, cwd=None):
    if not s:
        return None
    if s.startswith('@'):
        return json.loads((Path(cwd or '.') / s[1:]).read_text(encoding='utf-8-sig'))
    return json.loads(s)


SEAT_CLI_FIELDS = ('harness', 'model', 'effort', 'cwd', 'access', 'scope', 'label', 'preset')


def build_parser(parser_class=argparse.ArgumentParser, session_type=None):
    ap = parser_class(prog='board.py', description='harness-board kernel CLI (outputs JSON)')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('-s', '--session', type=session_type)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('init', parents=[common])
    p.add_argument('--title', default='')
    p.add_argument('--cwd')
    p.add_argument('--roots', nargs='*')
    sub.add_parser('sessions')
    sub.add_parser('state', parents=[common])
    p = sub.add_parser('post', parents=[common])
    p.add_argument('--kind', default='msg')
    p.add_argument('--text', default=argparse.SUPPRESS)
    p.add_argument('--to', nargs='*')
    p.add_argument('--re', type=int)
    p.add_argument('--refs', help='JSON list or @file')
    p.add_argument('--data', help='JSON object or @file')
    p.add_argument('--from', dest='from_')
    p = sub.add_parser('mark', parents=[common])
    p.add_argument('--re', type=int, required=True)
    p.add_argument('--op', required=True)
    p.add_argument('--text', default=argparse.SUPPRESS)
    p.add_argument('--run', action='store_true')
    p = sub.add_parser('seat', parents=[common])
    p.add_argument('id', nargs='?')
    for k in SEAT_CLI_FIELDS:
        p.add_argument('--' + k)
    p.add_argument('--json', help='JSON patch object or @file')
    p.add_argument('--delete', action='store_true')
    p.add_argument('--clear-queue', action='store_true')
    p.add_argument('--seat', dest='src', help='legacy spelling of `fork --seat <src> --id <new>`')
    p.add_argument('--id', dest='new_id')
    p = sub.add_parser('fork', parents=[common], help='new seat continuing <src>\'s native conversation')
    p.add_argument('--seat', dest='src', required=True)
    p.add_argument('--id', dest='new_id', required=True)
    for k in SEAT_CLI_FIELDS:
        p.add_argument('--' + k)
    p.add_argument('--json', help='JSON object or @file merged into the new seat')
    p = sub.add_parser('run', parents=[common])
    p.add_argument('--seat', required=True)
    p.add_argument('--text', default=argparse.SUPPRESS)
    p.add_argument('--re', type=int)
    p.add_argument('--refs', help='JSON list or @file')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--fresh', action='store_true')
    p.add_argument('--timeout', type=float)
    p.add_argument('--detach', action='store_true')
    p.add_argument('--wait', action='store_true')
    p.add_argument('--allow-prose', action='store_true',
                   help='a receipt seat (8.20) may answer this turn in free text, marked untrusted')
    p = sub.add_parser('wake', parents=[common], help='an alarm: the seat (default: you, or the lead) carries on later')
    p.add_argument('--seat')
    p.add_argument('--in', dest='in_', help='after this long: 90s, 30m, 2h, 1h30m')
    p.add_argument('--at', help='at this ISO time')
    p.add_argument('--text', default=argparse.SUPPRESS, help='what to pick up when it fires')
    p.add_argument('--cancel', type=int, help='cancel the alarm with this id')
    p = sub.add_parser('hub')
    p.add_argument('--set', dest='hub_dir')
    p.add_argument('--migrate', action='store_true')
    p = sub.add_parser('stop', parents=[common])
    p.add_argument('--seat')
    p.add_argument('--turn')
    p = sub.add_parser('release', parents=[common])
    p.add_argument('--seat', required=True)
    p.add_argument('--reason', default='manual')
    p = sub.add_parser('step', parents=[common])
    p.add_argument('--label', default='')
    p = sub.add_parser('restore', parents=[common])
    p.add_argument('n', type=int)
    p.add_argument('--paths', nargs='*')
    p = sub.add_parser('preview', parents=[common])
    p.add_argument('--seat', required=True)
    p.add_argument('--text')
    p.add_argument('--fresh', action='store_true')
    p.add_argument('--show', action='store_true', help='include the assembled prompt')
    p = sub.add_parser('watch', parents=[common])
    p.add_argument('--after', type=int)
    sub.add_parser('topology', parents=[common])
    p = sub.add_parser('archive', parents=[common])
    p.add_argument('--stop', action='store_true')
    sub.add_parser('unarchive', parents=[common])
    p = sub.add_parser('delete', parents=[common])
    p.add_argument('--confirm', required=True)
    p = sub.add_parser('upload', parents=[common])
    p.add_argument('file')
    p.add_argument('--name')
    p = sub.add_parser('serve')
    p.add_argument('--port', type=int, default=47800)
    p = sub.add_parser('_exec')
    p.add_argument('sid')
    p.add_argument('tid')
    p = sub.add_parser('_inline')
    p.add_argument('sid')
    p.add_argument('n', type=int)
    return ap


def _cli_seat_patch(a, cwd):
    body = {k: getattr(a, k) for k in SEAT_CLI_FIELDS if getattr(a, k) is not None}
    body.update(_json_arg(a.json, cwd) or {})
    if cwd and body.get('cwd'):
        body['cwd'] = os.path.join(cwd, body['cwd'])
    return body


def _execute_cli(a, emit=out, sid=None, cwd=None):
    if sid is None:
        if a.cmd == 'serve':
            import hub_server
            return hub_server.serve(a.port)
        if a.cmd == '_exec':
            execute_turn(a.sid, a.tid)
            return 0
        if a.cmd == '_inline':
            inline_baseline(a.sid, a.n)
            return 0
        if a.cmd == 'init':
            emit({'ok': True, 'session': create_session(a.title, a.cwd, a.roots, inline='detach')})
            return 0
        if a.cmd == 'sessions':
            emit({'ok': True, 'sessions': list_sessions()})
            return 0
        if a.cmd == 'hub':
            emit({'ok': True, **(set_hub_dir(a.hub_dir, a.migrate) if a.hub_dir else hub_info())})
            return 0
        sid = session_ref(a.session)
    if a.cmd == 'state':
        emit(get_state(sid))
    elif a.cmd == 'post':
        body = {'kind': a.kind, 'text': getattr(a, 'text', ''), 'to': a.to, 're': a.re, 'refs': _json_arg(a.refs, cwd),
                'data': _json_arg(a.data, cwd)}
        if a.from_:
            body['from'] = a.from_
        emit({'ok': True, 'entry': post_entry(sid, body)})
    elif a.cmd == 'mark':
        emit({'ok': True, **mark(sid, {'re': a.re, 'op': a.op, 'text': getattr(a, 'text', ''), 'run': a.run})})
    elif a.cmd == 'wake':
        if a.cancel is not None:
            emit({'ok': True, **cancel_wake(sid, a.cancel)})
        elif not hasattr(a, 'text') and not a.in_ and not a.at:
            emit({'ok': True, 'wakes': load_session(sid).get('wakes') or []})
        else:
            emit({'ok': True, **schedule_wake(sid, {'seat': a.seat, 'in': a.in_, 'at': a.at, 'text': getattr(a, 'text', '')})})
    elif a.cmd == 'fork' or (a.cmd == 'seat' and a.id == 'fork' and a.src):  # the latter: legacy spelling
        body = _cli_seat_patch(a, cwd)
        body['id'] = a.new_id
        emit({'ok': True, 'seat': fork_seat(sid, a.src, body)})
    elif a.cmd == 'seat':
        if not a.id:
            emit({'ok': True, 'seats': get_state(sid)['seats']})
        elif a.clear_queue:
            emit({'ok': True, **clear_queue(sid, a.id)})
        elif a.delete:
            emit({'ok': True, **delete_seat(sid, a.id)})
        else:
            patch = _cli_seat_patch(a, cwd)
            exists = any(s.get('id') == a.id for s in load_seats(sdir(sid)))
            seat = patch_seat(sid, a.id, patch) if exists else add_seat(sid, {'id': a.id, **patch})
            emit({'ok': True, 'seat': seat})
    elif a.cmd == 'run':
        detach = bool(a.detach or (os.environ.get('HARNESS_BOARD_TURN') and not a.wait))
        t = start_turn(sid, a.seat, text=getattr(a, 'text', None), model=a.model, effort=a.effort, fresh=a.fresh,
                       detach=detach, timeout=a.timeout, refs=_json_arg(a.refs, cwd), re_=a.re,
                       allow_prose=bool(getattr(a, 'allow_prose', False)))
        if t.get('queued'):
            emit({'ok': True, **t, 'turn': None})
            return 0
        emit({'ok': t.get('status') in ('running', 'queued', 'done'), 'turn': t})
        return 0 if t.get('status') in ('running', 'queued', 'done') else 1
    elif a.cmd == 'stop':
        emit({'ok': True, **stop(sid, a.seat, a.turn)})
    elif a.cmd == 'release':
        emit({'ok': True, 'seat': release(sid, a.seat, a.reason)})
    elif a.cmd == 'step':
        emit({'ok': True, 'step': manual_step(sid, a.label)})
    elif a.cmd == 'restore':
        emit({'ok': True, **restore(sid, a.n, a.paths)})
    elif a.cmd == 'preview':
        r = preview(sid, a.seat, a.text, a.fresh)
        if not a.show:
            r.pop('prompt', None)
        emit(r)
    elif a.cmd == 'topology':
        emit({'ok': True, **topology(sid)})
    elif a.cmd == 'archive':
        emit({'ok': True, 'session': archive_session(sid, a.stop)})
    elif a.cmd == 'unarchive':
        emit({'ok': True, 'session': unarchive_session(sid)})
    elif a.cmd == 'delete':
        emit({'ok': True, **delete_session(sid, a.confirm)})
    elif a.cmd == 'upload':
        emit({'ok': True, **upload(sid, a.name or os.path.basename(a.file), (Path(cwd or '.') / a.file).read_bytes())})
    elif a.cmd == 'watch':
        after = a.after if a.after is not None else (load_entries(sdir(sid)) or [{'seq': 0}])[-1]['seq']
        while True:
            for e in get_log(sid, after):
                sys.stdout.write(json.dumps(e, ensure_ascii=False) + '\n')
                after = e['seq']
            sys.stdout.flush()
            time.sleep(0.5)
    return 0


class _ActParser(argparse.ArgumentParser):
    def error(self, message):
        raise BoardError(message)

    def print_help(self, file=None):
        self.error(self.format_usage().strip())


def act_policy(sess) -> dict:
    policy = (sess or {}).get('act')
    return policy if isinstance(policy, dict) else (dflt('act', fallback={}) or {})


def acting_seats(sess) -> set:
    """The seats whose reply acts run (defaults / session `act.seats`; "$lead" = the session lead)."""
    return {(sess or {}).get('lead') if s == '$lead' else s for s in act_policy(sess).get('seats') or []}


def _run_reply_acts(sid, sess, turn, reply_seq, acts):
    policy = act_policy(sess)
    seat = turn['seat']
    allowed = seat in acting_seats(sess)
    commands, denied = set(policy.get('commands') or []), set(policy.get('deny_flags') or [])

    def same_session(ref):
        if ref != sid:
            raise argparse.ArgumentTypeError(f'session must be {sid!r}')
        return ref

    def execute(command, text):
        argv = shlex.split(command)
        if not argv:
            raise BoardError('no command given')
        if argv[0] not in commands:
            raise BoardError(f'command {argv[0]!r} is not allowed')
        for arg in argv[1:]:
            flag = arg.partition('=')[0]
            if flag in denied or (flag.startswith('--') and len(flag) > 2 and any(d.startswith(flag) for d in denied)):
                raise BoardError(f'flag {flag!r} is not allowed')
        a = parser.parse_args(argv)
        if not hasattr(a, 'session') or a.cmd == 'watch':
            raise BoardError(f'command {a.cmd!r} cannot run at turn close')
        if text and not hasattr(a, 'text'):
            # Pass the extra text through the same argument validation as an explicit --text.
            a = parser.parse_args([*argv, '--text=' + text])
        if a.cmd == 'run':
            a.detach = True
        results = []
        if _execute_cli(a, results.append, sid=sid, cwd=turn.get('cwd') or sess.get('cwd')):
            result = results[-1]
            raise BoardError(result.get('error') or (result.get('turn') or {}).get('status') or 'command failed')

    failures = 0
    parser = build_parser(_ActParser, same_session) if allowed else None
    token = _ACT_CALLER.set((sid, turn))
    try:
        for source, command, text in acts:
            if allowed:
                try:
                    execute(command, text)
                    continue
                except Exception as ex:
                    note = f'没执行：{source} —— {ex}'
            else:
                note = f'没执行（只有主控可以直接派活）：{source}'
            failures += 1
            append_entry(sid, {'kind': 'msg', 'from': policy.get('sender'), 'to': [seat, HUMAN],
                               're': reply_seq, 'text': note})
    finally:
        _ACT_CALLER.reset(token)
    return failures


def main(argv=None) -> int:
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding='utf-8')
    a = build_parser().parse_args(argv)
    try:
        return _execute_cli(a)
    except BoardError as ex:
        out({'ok': False, 'error': str(ex), 'status': ex.status, **ex.extra})
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
