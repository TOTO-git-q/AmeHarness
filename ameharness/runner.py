"""Execute and settle admitted seat turns."""

from contextlib import closing, nullcontext, suppress
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from uuid import uuid4

from . import (adapters, admission, browser, checkouts, config, engine, evidence, mail, mcp_bridge, orders, prompt, rail,
               store, workspace)
from .contracts import BoardError, INFLIGHT, INFLIGHT_SQL, now_iso

SETTLE_STEPS = ("reply", "end")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_LIVE_DETAILS = {"compact", "rate_limit_backoff", "plan_update", "subagent"}
_CALL_FIELDS = {"scope", "input", "cache_read", "cache_write", "output", "reasoning", "thinking",
                "total_tokens", "cost_usd", "call_id"}


def _launch_lock(root, sid):
    return store._projection_lock(config.session_dir(root, sid) / ".runner-launch.lock")


def _turn_fields(db, sid, tid, **fields):
    values = ", ".join(f"{key}=?" for key in fields)
    db.execute(f"UPDATE turns SET {values} WHERE session_id=? AND id=?", (*fields.values(), sid, tid))


def _extend_turn(db, sid, tid, **fields):
    row = db.execute("SELECT extra_json FROM turns WHERE session_id=? AND id=?", (sid, tid)).fetchone()
    _turn_fields(db, sid, tid, extra_json=store.dumps({**json.loads(row[0] or "{}"), **fields}))


def _session(db, sid):
    return store.row_dict(db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())


def _seat(db, sid, seat_id):
    return store.row_dict(db.execute("SELECT * FROM seats WHERE session_id=? AND id=?", (sid, seat_id)).fetchone())


def _identity_alive(turn, kind):
    return workspace.pid_alive(turn.get(kind + "_pid"), turn.get(kind + "_ctime"))


def _child_identity(process):
    identity = workspace.process_create_time(process.pid)
    if os.name != "nt" or identity not in (None, -1):
        return identity
    # A very short-lived Windows child may exit before a PID-based query.
    # Popen still owns its process handle, which retains the creation time.
    import ctypes
    from ctypes import wintypes

    get_times = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessTimes
    get_times.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    get_times.restype = wintypes.BOOL
    times = [wintypes.FILETIME() for _ in range(4)]
    if get_times(int(process._handle), *(ctypes.byref(stamp) for stamp in times)):
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    return identity


def _kill_tree(pid, ctime):
    if not pid or pid == os.getpid() or ctime in (None, -1, 0):
        return False
    current = workspace.process_create_time(pid)
    if current in (None, -1) or float(current) != float(ctime):
        return False
    try:
        if os.name == "nt":
            with suppress(OSError, subprocess.TimeoutExpired):
                if subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                                  creationflags=_NO_WINDOW, timeout=10).returncode == 0:
                    return True
            return _kill_windows_tree(pid, ctime)
        group = os.getpgid(pid)
        if group == pid and group != os.getpgrp():
            os.killpg(group, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def _kill_windows_tree(pid, ctime):
    """Use a native process snapshot when taskkill cannot enumerate the tree."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("exe", wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    if not workspace.pid_alive(pid, ctime):
        return False
    snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    children = {}
    if snapshot and snapshot != ctypes.c_void_p(-1).value:
        try:
            entry = ProcessEntry(size=ctypes.sizeof(ProcessEntry))
            available = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            while available:
                children.setdefault(entry.parent, []).append(entry.pid)
                available = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            kernel.CloseHandle(snapshot)
    tree = {pid: ctime}
    pending = [pid]
    while pending:
        parent = pending.pop()
        for child in children.get(parent, ()):
            if child not in tree:
                identity = workspace.process_create_time(child)
                if identity not in (None, -1) and float(identity) >= float(tree[parent]):
                    tree[child] = identity
                    pending.append(child)

    killed = False
    for process, identity in reversed(tree.items()):
        handle = kernel.OpenProcess(0x1001, False, process)  # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE
        if handle:
            try:
                times = [wintypes.FILETIME() for _ in range(4)]
                if kernel.GetProcessTimes(handle, *(ctypes.byref(stamp) for stamp in times)):
                    created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                    if float(created) == float(identity) and kernel.TerminateProcess(handle, 1):
                        killed |= process == pid
            finally:
                kernel.CloseHandle(handle)
    return killed


def _add_live(db, sid, tid, seat_id, ev, text="", data=None):
    stamp = now_iso()
    data = {"last_event_at": stamp, "current_action": ev, **(data or {})}
    number = db.execute("SELECT COALESCE(MAX(i),0)+1 FROM turn_live_events WHERE session_id=? AND turn_id=?",
                        (sid, tid)).fetchone()[0]
    db.execute("INSERT INTO turn_live_events (session_id,turn_id,i,ts,seat_id,ev,text,data_json) VALUES (?,?,?,?,?,?,?,?)",
               (sid, tid, number, stamp, seat_id, ev, str(text or ""), store.dumps(data)))


def _sync_live(root, sid, tid):
    td = config.turn_dir(root, sid, tid)
    with store._projection_lock(td / ".live.lock"):
        with config.native_path(td / "live.jsonl").open("a+b") as stream:
            tail, offset = store._log_tail(stream)
            try:
                after = int(json.loads(tail)["i"]) if tail else 0
            except (ValueError, TypeError, KeyError):
                after, offset = 0, 0
            stream.truncate(offset)
            with closing(store.connect(root)) as db:
                for row in db.execute("SELECT * FROM turn_live_events WHERE session_id=? AND turn_id=? AND i>? ORDER BY i",
                                      (sid, tid, after)).fetchall():
                    event = store.row_dict(row)
                    for key in ("id", "session_id", "turn_id", "seat_id"):
                        event.pop(key)
                    event.update(turn=tid, seat=row["seat_id"])
                    stream.write((store.dumps(event) + "\n").encode("utf-8"))


def _live(root, sid, turn, ev, text="", data=None):
    with store.write_transaction(root) as db:
        _add_live(db, sid, turn["id"], turn["seat_id"], ev, text, data)
    _sync_live(root, sid, turn["id"])


class _TurnActivity:
    def __init__(self, publish, action="starting"):
        self.publish = publish
        self.lock = threading.Lock()
        self.action = action
        self.last_event = time.monotonic()
        self.last_event_at = now_iso()
        self.silence_warned = False
        self.last_error = None
        self.error_count = 0
        self.last_tail = {}

    def fields(self):
        return {"last_event_at": self.last_event_at, "current_action": self.action}

    def _touch(self):
        self.last_event = time.monotonic()
        self.last_event_at = now_iso()
        self.silence_warned = False

    def observe_output(self, source, output=None, *, limit=200):
        tail = ""
        if isinstance(output, str):
            tail = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), "")
        with self.lock:
            self._touch()
            if tail and self.last_event - self.last_tail.get(source, -math.inf) >= 1:
                self.last_tail[source] = self.last_event
                self.publish("cmd_tail", tail[-limit:], {**self.fields(), "stream": source})

    def observe(self, ev, value, data):
        with self.lock:
            self._touch()
            if ev in ("tool", "tool_end"):
                self.action = str(data.get("tool") or value)[:200]
            elif ev not in ("usage", "file", "handle"):
                self.action = ev
            if ev == "tool_end" or ev == "error" and data.get("tool"):
                failed = (ev == "error" or data.get("is_error")
                          or data.get("exit_code") not in (None, 0, "0"))
                key = (data.get("tool"), value, data.get("exit_code"), data.get("error")) if failed else None
                if key != self.last_error or key is None:
                    self.last_error, self.error_count = key, 0
                if key is not None:
                    self.error_count += 1
                    if self.error_count == 3:
                        self.publish("stall_warning", "The same tool error occurred three times.",
                                     {**self.fields(), "reason": "repeated_tool_error", "count": self.error_count,
                                      "tool": data.get("tool")})
            return self.fields()

    def check_silence(self):
        with self.lock:
            silent = time.monotonic() - self.last_event
            if silent > 90 and not self.silence_warned:
                self.silence_warned = True
                self.publish("stall_warning", "No turn activity for over 90 seconds.",
                             {**self.fields(), "reason": "silence", "silence_sec": round(silent, 1)})


def _stream(argv, cwd, env, stdin_bytes, td, timeout, on_line, on_start, live_in=None, *,
            should_stop=lambda: False, launch_lock=None, on_idle=lambda: None, on_output=lambda *_: None):
    """Tee raw output while feeding stdin. Return (exit code, timed out, stopped)."""
    stdout_path = config.native_path(td / "events.jsonl")
    stderr_path = config.native_path(td / "stderr.log")
    deadline = time.monotonic() + float(timeout) if timeout is not None else math.inf
    with launch_lock if launch_lock is not None else nullcontext():
        if should_stop():
            return None, False, True
        if time.monotonic() >= deadline:
            return None, True, False
        try:
            process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, creationflags=_NO_WINDOW,
                                       start_new_session=os.name != "nt")
        except OSError as error:
            with stderr_path.open("ab") as stream:
                stream.write(f"[board] launch failed: {error}\n".encode("utf-8"))
            return 127, False, False
        identity = _child_identity(process)
        try:
            on_start(process, identity)
        except BaseException:
            if not _kill_tree(process.pid, identity):
                process.kill()
            process.wait()
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()
            raise

    abort = threading.Event()
    faults = []

    def feed():
        try:
            with process.stdin:
                process.stdin.write(stdin_bytes)
                process.stdin.flush()
                if live_in is not None:
                    live_in.run(process)
        except (OSError, ValueError) as error:
            if live_in is not None:
                live_in.end(f"{type(error).__name__}: {error}")

    def pump(source, path, name, callback=None):
        def emit(raw):
            if abort.is_set():
                return
            line = raw.decode("utf-8", "replace").rstrip("\r")
            if callback is None:
                on_output(name, line)
            elif callback(line) == "abort":
                abort.set()

        pending = bytearray()
        with source, path.open("ab") as target:
            for raw in iter(source.read1, b""):
                target.write(raw)
                target.flush()
                on_output(name)
                lines = raw.split(b"\n")
                pending.extend(lines[0])
                if len(lines) > 1:
                    complete = [pending, *lines[1:-1]]
                    if callback is None:
                        emit(b"\n".join(complete))
                    else:
                        for line in complete:
                            emit(line)
                    pending = bytearray(lines[-1])
            if pending:
                emit(pending)

    def worker(work, *args):
        try:
            work(*args)
        except Exception as error:
            faults.append(error)
            abort.set()

    threads = [threading.Thread(target=worker, args=args, daemon=True) for args in (
        (feed,), (pump, process.stdout, stdout_path, "stdout", on_line), (pump, process.stderr, stderr_path, "stderr"))]
    for thread in threads:
        thread.start()
    stopped = timed_out = False
    try:
        while process.poll() is None:
            stopped = should_stop()
            timed_out = not stopped and time.monotonic() >= deadline
            if stopped or timed_out or abort.is_set():
                if not _kill_tree(process.pid, identity):
                    process.kill()
                break
            on_idle()
            try:
                process.wait(timeout=min(0.15, max(0.001, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                continue
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            if not _kill_tree(process.pid, identity):
                process.kill()
            process.wait()
        if live_in is not None:
            live_in.closed.set()
        for thread in threads:
            thread.join(timeout=5)
    if faults:
        raise faults[0]
    if any(thread.is_alive() for thread in threads):
        raise BoardError("adapter pipes remained open after process exit", 500)
    return process.returncode, timed_out, stopped or should_stop()


def _extra_environment(root, sid, tid, seat, adapter, td):
    remove = {key.upper() for key in adapter.get("clear_env") or []}
    overrides = {str(key): str(value) for key, value in (seat.get("env") or {}).items()}
    if os.name == "nt":
        # Windows resolves environment keys case-insensitively.
        overrides = {key.upper(): value for key, value in overrides.items()}
    env = {key: value for key, value in os.environ.items() if key.upper() not in remove}
    if os.name == "nt":
        env = {key.upper(): value for key, value in env.items()}
    env.update(overrides)
    private = {"HARNESS_MCP_TOKEN", "HARNESS_MCP_TURN_TOKEN", "HARNESS_MCP_URL",
               "HARNESS_BOARD_TOKEN", "HARNESS_BOARD_URL"}
    env = {key: value for key, value in env.items() if key.upper() not in private}
    scratch = td / "scratch" / "tmp"
    config.native_path(scratch).mkdir(parents=True, exist_ok=True)
    for key in ("TMP", "TEMP", "TMPDIR"):
        if key not in overrides:
            env[key] = str(scratch)
    server = config.read_json(config.native_path(root / "server.json"), {}) or {}
    port = server.get("port") if isinstance(server, dict) else None
    if (type(port) is int and 0 < port < 65536
            and (server.get("pid") is None or workspace.pid_alive(server["pid"], server.get("pid_ctime")))):
        env["HARNESS_BOARD_URL"] = f"http://127.0.0.1:{port}"
    env.update(HARNESS_SESSION=sid, HARNESS_BOARD_SESSION=sid, HARNESS_BOARD_SEAT=seat["id"],
               HARNESS_BOARD_TURN=tid, HARNESS_BOARD_HUB=str(root), HARNESS_HUB_DIR=str(root),
               HARNESS_BOARD_OUT=str(td / "out"))
    return env


class _LiveInput:
    """Record receipt separately from a successful write to stdin."""

    def __init__(self, root, sid, turn, session, adapter):
        self.root, self.sid, self.turn, self.adapter = root, sid, turn, adapter
        self.tid = turn["id"]
        self.closed = threading.Event()
        self.pending = []
        self.written = []
        self.lock = threading.Lock()
        self.finals = 0
        self.template = prompt.kit_text(root, "prompt.inject.md")
        self.formats = prompt.formats_of(session, root)

    def _take(self):
        args = {"seat_id": self.turn["seat_id"], "order": self.turn["order_name"]}
        with store._read_snapshot(self.root) as db:
            if not mail.waiting(db, self.sid, **args):
                return []
        with store.write_transaction(self.root) as db:
            turn = store.get_turn(self.root, self.sid, self.tid, conn=db)
            if turn["status"] != "running" or turn["stop_requested"] or self.closed.is_set():
                return []
            rows = mail.take_live(db, self.sid, turn_id=self.tid, **args)
            return [store._entry_view(store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?",
                                                        self.sid, row["seq"])) for row in rows]

    def _record(self, seq, read):
        state = "consumed" if read else "written"
        with store.write_transaction(self.root) as db:
            if read:
                mail.ack_live(db, self.sid, turn_id=self.tid, seq=seq)
            _add_live(db, self.sid, self.tid, self.turn["seat_id"], "inject", data={"seq": seq, "state": state})
            _add_live(db, self.sid, self.tid, self.turn["seat_id"],
                      "inject_acked" if read else "inject_written", data={"seq": seq})
        _sync_live(self.root, self.sid, self.tid)

    def run(self, process):
        while not self.closed.is_set() and process.poll() is None:
            try:
                entries = self._take()
            except BoardError as error:
                if not error.extra.get("retryable"):
                    raise
                entries = []
            for entry in entries:
                if self.closed.is_set() or process.poll() is not None:
                    break
                seq = entry["seq"]
                text = prompt.render_template(self.template, {"new": prompt.render_entry(
                    entry, self.turn["cwd"], self.formats)}, ("new",))
                with self.lock:
                    self.pending.append(seq)
                process.stdin.write(adapters.stdin_payload(self.adapter, text))
                process.stdin.flush()
                self.written.append(seq)
                self._record(seq, False)
            if not entries:
                self.closed.wait(0.08)

    def end(self, why):
        if not self.closed.is_set():
            self.closed.set()
            with suppress(Exception):
                _live(self.root, self.sid, self.turn, "input_closed", str(why)[:200])

    def acknowledge(self, data):
        seqs = data.get("consumed_seqs")
        if not isinstance(seqs, (tuple, list)):
            seqs = (data.get("seq"),)
        with self.lock:
            taken = [seq for seq in self.pending if seq in seqs]
            self.pending = [seq for seq in self.pending if seq not in seqs]
        for seq in taken:
            self._record(seq, True)

    def final(self, data):
        self.end("the CLI gave its answer")
        self.finals += 1
        if data.get("consumed_seqs"):
            self.acknowledge(data)
        elif self.finals > 1 and self.adapter.get("parser") == "agy-stream":
            with self.lock:
                first = self.pending[:1]
            self.acknowledge({"consumed_seqs": first})


def _prepare_argv(root, name, adapter, mode, access, values):
    if not adapter.get(mode):
        raise BoardError(f"unsupported CLI mode {mode!r}")
    allowed = values["mcp_allowed"]
    if access in (adapter.get("access") or {}):
        profile = adapter["access"][access]
        args = [arg.replace("{mcp_allowed}", allowed) for arg in profile.get("args") or []]
        adapter = {**adapter, "access": {**adapter["access"], access: {**profile, "args": args}}}
    required = adapters._security_flags(adapter, mode, access)
    optional = adapters._mode_policy(adapter, "optional_flags", mode)
    if required or optional:
        return adapters.prepare_cli_argv(root, name, mode, values, access=access, adapter=adapter)
    # Static adapters without capability flags need no --help subprocess.
    extras = values["extra_args"]
    if ("--" in extras or adapters._SECURITY_FLAGS.intersection(adapters._template_flags(extras))
            or any(str(arg).startswith(flag) for flag in ("-c", "-s") for arg in extras)):
        raise BoardError("extra CLI arguments cannot override security settings", 409)
    profile = adapters.access_spec(adapter, {"access": access})
    settings = {**values, **(profile.get("vars") or {}), "access_args": profile.get("args") or []}
    return {"argv": adapters.resolve_exe(name, adapter) + adapters.expand_args(adapter[mode], settings), "signals": []}


def _ctx_window(ad, model, observed):
    effective = getattr(adapters, "effective_ctx_window", None)
    return effective(ad, model=model, observed=observed) if effective else observed or ad.get("ctx_window")


def _golden_head_valid(golden, turn, seat):
    expected = golden.get("git_head")
    if not expected:
        return True, None
    cwd = turn.get("cwd") or seat.get("cwd") or golden.get("cwd")
    if not cwd:
        return True, None
    cur_head = workspace.git_state_capsule(cwd).get("head_commit")
    if cur_head and cur_head != expected:
        return False, cur_head
    return True, cur_head


def _lease_plan(turn, seat, ad, *, hub_dir=None):
    lease = seat.get("lease") or {}
    fork = seat.get("forked_from") or {}
    extra = seat.get("extra") or seat
    golden = extra.get("golden_lease") or {}
    golden_handle = golden.get("handle") if ad.get("fork") and golden.get("harness") in (None, seat["harness"]) else None
    if golden_handle and (turn.get("extra") or turn).get("fork_from_golden"):
        ok, _ = _golden_head_valid(golden, turn, seat)
        return ("fork", golden_handle, None) if ok else ("new", None, "golden_head_drift")
    if not turn.get("fresh"):
        if lease.get("handle") and ad.get("resume") and lease.get("harness") in (None, seat["harness"]):
            policy = {**(config.dflt("seat", "lease_policy", hub_dir=hub_dir) or {}), **(seat.get("lease_policy") or {})}
            ratio, ctx = policy.get("max_ctx_ratio"), lease.get("ctx_tokens")
            if type(ratio) in (int, float) and 0 < ratio <= 1 and type(ctx) in (int, float) and ctx > 0:
                window = _ctx_window(ad, turn.get("model") or seat.get("model"), lease.get("ctx_window"))
                if type(window) in (int, float) and window > 0 and ctx / window >= ratio:
                    if golden_handle and extra.get("use_golden_fork"):
                        ok, _ = _golden_head_valid(golden, turn, seat)
                        return ("fork", golden_handle, "ctx_limit") if ok else ("new", None, "golden_head_drift")
                    return "new", None, "ctx_limit"
            return "resume", lease["handle"], None
        if (fork.get("handle") and ad.get("fork") and not lease and not seat.get("past_leases")
                and fork.get("harness") in (None, seat["harness"])):
            return "fork", fork["handle"], None
    return "new", None, None


def _lease_mode(turn, seat, ad):
    return _lease_plan(turn, seat, ad)[:2]


def _read_lease_log(ad, handle):
    read = getattr(adapters, "read_session_log", None)
    if not read or not handle:
        return {}
    try:
        return read(ad, handle) or {}
    except OSError:
        # The baseline adapter reads a resolved path. The new contract accepts a handle.
        locate = getattr(adapters, "session_log_path", None)
        with suppress(OSError):
            if locate and (path := locate(ad, handle)):
                return read(ad, path) or {}
    return {}


def _bridge_subagent(root, sid, turn, value, data):
    ingest = getattr(browser, "ingest_subtask_event", None)
    if ingest and data.get("task_id") and data.get("event_id"):
        with suppress(BoardError, OSError, sqlite3.Error, ValueError, TypeError):
            ingest(root, sid, parent_turn_id=turn["id"], task_id=data["task_id"], event_id=data["event_id"],
                   attempt_id=data.get("attempt_id", 1), status=data.get("status") or "running",
                   summary=data.get("summary") or value, payload=data.get("payload"))


def _run_attempt(root, sid, turn, session, seat, ad, scope, mode, handle, stopped, deadline):
    tid = turn["id"]
    td = config.turn_dir(root, sid, tid)
    seat_id = seat["id"]
    cwd = turn["cwd"]
    prompt_seat = {**seat, "cwd": cwd}
    golden = (seat.get("extra") or seat).get("golden_lease") or {}
    if mode == "fork" and golden.get("handle") == handle:
        prompt_seat["forked_from"] = golden
    prompt_metadata = {}
    text, cursor, notes, images = prompt.build_prompt(root, sid, prompt_seat, mode, turn=turn,
                                                     session=session, adapter=ad, metadata=prompt_metadata)
    env = _extra_environment(root, sid, tid, seat, ad, td)
    url = env.pop("HARNESS_BOARD_URL", None)
    if ad.get("mcp") and not url:
        raise BoardError("board server URL is unavailable", 503)
    mcp = mcp_bridge.turn_config(root, sid, turn, seat, ad, td, url)
    env.update(mcp["env"])
    config.atomic_write(td / "prompt.md", text.encode("utf-8"))
    access = adapters.seat_access(ad, seat.get("access"), legacy=True)
    dirs = list(dict.fromkeys([*scope[1:], str(td / "out"), str(td / "scratch" / "tmp")]))
    new_handle = str(uuid4()) if ad.get("handle") == "uuid" or (
        mode == "resume" and adapters.resume_switches_handle(ad)) else None
    options = {"model": turn["model"], "effort": turn["effort"], "cwd": cwd, "handle": handle,
               "new_handle": new_handle, "add_dir": dirs, "add_dirs_json": store.dumps(dirs),
               "image": images, "image_dir": list(dict.fromkeys(str(Path(image).parent) for image in images)),
               "out": str(td / "out"), "turn": tid, "session": sid, "seat": seat_id, "hub": str(root),
               "access": access, "extra_args": adapters.seat_args(ad, seat), "mcp_args": mcp["args"],
               **mcp["values"]}
    prepared = _prepare_argv(root, turn["harness"], ad, mode, access, options)
    argv = prepared["argv"]
    notes.extend(prepared["signals"])
    with store.write_transaction(root) as db:
        _turn_fields(db, sid, tid, images_json=store.dumps(images))
        _extend_turn(db, sid, tid, mode=mode, argv=argv, trigger_reason=turn.get("trigger_reason") or mode,
                     **prompt_metadata)
    parser = adapters.make_parser(ad)
    live_input = _LiveInput(root, sid, turn, session, ad) if ad.get("live_input") and ad.get("stdin_json") else None
    finals, interim, chunks, errors = [], [], [], []
    usage = reported_handle = held = None
    terminal_error = lost = acted = compacted = False
    activity = _TurnActivity(lambda ev, value, data: _live(root, sid, turn, ev, value, data))
    live_limit = int(config.dflt("turn", "live_tool_chars", 200, hub_dir=root) or 200)
    calls = {}
    last_call_ts = None
    call_lock = threading.Lock()
    last_call_live, pending_call = -math.inf, None

    def record_call(record):
        nonlocal last_call_ts
        if not calls:
            with store._read_snapshot(root) as db:
                for row in store.list_api_calls(root, sid, turn_id=tid, conn=db):
                    if row["response_id"] is not None:
                        calls[row["response_id"]] = {key: row[key] for key in (
                            "call_index", "is_first_call", "idle_since_prev_sec", "ts")}
                last_call_ts = db.execute(
                    "SELECT MAX(ts) FROM turn_api_calls WHERE session_id=? AND seat_id=? AND response_id IS NOT NULL",
                    (sid, seat_id)).fetchone()[0]
        response_id = record["response_id"]
        if response_id not in calls:
            ts = now_iso()
            idle = ((datetime.fromisoformat(ts) - datetime.fromisoformat(last_call_ts)).total_seconds()
                    if last_call_ts else None)
            calls[response_id] = {"call_index": len(calls) + 1, "is_first_call": not calls,
                                  "idle_since_prev_sec": idle, "ts": ts}
            last_call_ts = ts
        store.record_api_call(root, sid, tid, seat_id, {**record, **calls[response_id],
                                                       "model": record.get("model") or turn["model"]})

    def flush_call(*, force=False):
        nonlocal last_call_live, pending_call
        with call_lock:
            if pending_call is not None and (force or time.monotonic() - last_call_live >= 0.5):
                _live(root, sid, turn, "usage", data=pending_call)
                last_call_live, pending_call = time.monotonic(), None

    def on_idle():
        activity.check_silence()
        flush_call()

    def on_output(source, line=None):
        activity.observe_output(source, line, limit=live_limit)

    def consume(events):
        nonlocal usage, reported_handle, terminal_error, lost, acted, compacted, pending_call, held
        for ev, value, data in events:
            data = data or {}
            telemetry = activity.observe(ev, value, data)
            if ev == "handle":
                reported_handle = value
                if mode == "resume" and ad.get("resume_handle_check") and value not in (handle, new_handle):
                    lost = True
                    return "abort"
            elif ev == "final":
                if data.get("opening"):
                    continue
                if data.get("background"):
                    # Said while its background work still runs: one loop of the agent ended, the turn has not.
                    # Input stays open (the CLI runs the agent again when that work reports back, and takes what
                    # the person says meanwhile); the text is the answer only if nothing better follows.
                    interim.append(value)
                else:
                    finals.append(value)
                    if live_input:
                        live_input.final(data)
            elif ev == "input_consumed":
                if live_input:
                    live_input.acknowledge(data)
            elif ev == "error":
                errors.append(value)
                terminal_error |= bool(data.get("terminal")) or not finals
                if data.get("signal"):
                    notes.append(data["signal"])
                if live_input and data.get("terminal"):
                    live_input.end("the CLI reported a fatal error")
            elif ev == "text" and not data.get("raw") and not data.get("kernel"):
                kind = "delta" if data.get("delta") else "line" if data.get("line") else "block"
                if chunks:
                    chunks.append(("" if kind == "delta" else "\n" if kind == "line" else "\n\n", "separator"))
                chunks.append((value, kind))
            elif ev == "usage":
                if not data.get("side") and (usage is None or usage.get("scope") != "turn" or data.get("scope") == "turn"):
                    usage = {key: value for key, value in data.items() if key != "record"}
                if data.get("scope") == "call":
                    if not data.get("side"):
                        # What the conversation itself holds after this call: everything the call was sent.
                        held = sum(int(data.get(key) or 0) for key in ("input", "cache_read", "cache_write")) or held
                    if record := data.get("record"):
                        # bookkeeping: a busy hub must not cost the turn that is being counted
                        with suppress(BoardError, OSError, sqlite3.Error):
                            record_call(record)
                    with call_lock:
                        pending_call = {**{key: data[key] for key in _CALL_FIELDS if key in data}, **telemetry}
                    flush_call()
                    continue
                flush_call(force=True)
            elif ev == "compact":
                compacted = True
            elif ev == "subagent":
                _bridge_subagent(root, sid, turn, value, data)
            elif ev == "cmd_tail":
                on_output("stderr" if data.get("stream") == "stderr" else "stdout", value or data.get("output"))
            elif ev == "quota":
                adapters.record_stream_quota(root, turn["harness"], (ev, value, data))
            acted |= ev in ("tool", "tool_end", "file", "final") or ev == "text" and not data.get("raw")
            if ev in _LIVE_DETAILS:
                _live(root, sid, turn, ev, str(value or "")[:live_limit], {**data, **telemetry})
            elif ev in ("text", "thinking", "tool", "tool_end", "file", "usage"):
                if ev in ("tool", "tool_end"):
                    value = value[:live_limit]
                _live(root, sid, turn, ev, value, {**data, **telemetry})
        return None

    def on_line(line):
        events = parser.feed_line(line)
        if getattr(parser, "json_lines", False) and line.lstrip().startswith("{"):
            with suppress(ValueError):
                wire = json.loads(line)
                name = wire.get("event") or wire.get("type")
                if isinstance(name, str) and not any(ev == name for ev, _, _ in events):
                    # Accept the normalized wire envelope even when the dialect parser omits it.
                    if name in _LIVE_DETAILS or name in ("cmd_tail", "input_consumed"):
                        body = wire.get(name) or wire.get("data") or wire
                        if isinstance(body, dict):
                            events = [*events, (name, wire.get("text") or body.get("text") or "", body)]
                item = wire.get("item")
                if isinstance(item, dict) and isinstance(item.get("aggregated_output"), str):
                    on_output("stdout", item["aggregated_output"])
        elif line.strip():
            on_output("stdout", line)
        return consume(events)

    def on_start(process, identity):
        telemetry = activity.observe("start", "", {})
        with store.write_transaction(root) as db:
            _turn_fields(db, sid, tid, status="running", harness_pid=process.pid, harness_ctime=identity)
            _add_live(db, sid, tid, seat_id, "start", mode, {"pid": process.pid, **telemetry})
            store._defer_projection(db, root, sid)
        _sync_live(root, sid, tid)

    err_path = config.native_path(td / "stderr.log")
    err_offset = err_path.stat().st_size if err_path.exists() else 0
    rc, timed_out, was_stopped = _stream(argv, cwd, env, adapters.stdin_payload(ad, text), td,
                                         deadline - time.monotonic(),
                                         on_line, on_start, live_input, should_stop=stopped,
                                         launch_lock=_launch_lock(root, sid), on_idle=on_idle,
                                         on_output=on_output)
    consume(parser.finish())
    flush_call(force=True)
    if interim and not finals:
        # The CLI left without answering after its background work: what it said before is all there is.
        finals.append(interim[-1])
        notes.append("interim_only")
    raw = "\n\n".join(store.dumps(part) if isinstance(part, dict) else part
                      for part in finals if isinstance(part, dict) or isinstance(part, str) and part.strip())
    if not finals:
        raw = "".join(part for part, _ in chunks)
    stderr = ""
    if err_path.exists():
        with err_path.open("rb") as stream:
            stream.seek(max(err_offset, stream.seek(0, os.SEEK_END) - 8000))
            stderr = stream.read().decode("utf-8", "replace")
    if mode != "new" and not acted and rc and not timed_out and not was_stopped:
        lost |= any(re.search(pattern, stderr + "\n" + "\n".join(errors), re.I) for pattern in ad.get("resume_fail") or [])
    status = ("stopped" if was_stopped else "timeout" if timed_out else
              "failed" if rc or terminal_error or lost else "done")
    if status == "done" and not raw.strip():
        notes.append("no_reply")
    error = (status if status in ("timeout", "stopped") else "adapter failed" if status == "failed" else None)
    if status == "failed":
        error = (errors[-1] if errors else stderr.strip() or error)[-1200:]
    old = seat.get("lease") or {}
    lease = None
    if status == "done":
        final_handle = reported_handle or new_handle or handle
        observed = _read_lease_log(ad, final_handle)
        if observed.get("quota"):
            # bookkeeping, like the calls: a busy hub must not cost the turn
            with suppress(BoardError, OSError, sqlite3.Error):
                adapters.record_quota(root, seat["harness"], "session_log", observed["quota"],
                                      format_name=ad["session_log"]["quota"]["format"])
        previous = old if mode == "resume" and final_handle == handle else {}
        # How much the conversation holds: the CLI's own log when it keeps one, else the last call of the main
        # agent as the stream reported it, else what the lease already knew.
        ctx = observed.get("ctx") if observed.get("ctx") is not None else held or previous.get("ctx_tokens")
        win = _ctx_window(ad, turn["model"], observed.get("window") or previous.get("ctx_window"))
        context = {"ctx_tokens": ctx, "ctx_window": win,
                   "compacted": bool(compacted or observed.get("compacted") or previous.get("compacted"))}
        touched = now_iso()
        lease = {"handle": final_handle, "cursor": cursor, "harness": seat["harness"],
                 "born": (old.get("born") if mode == "resume" else None) or touched, "touched": touched,
                 "turns": (old.get("turns", 0) if mode == "resume" else 0) + 1, "mode": mode,
                 "seen": old.get("seen", []) if mode == "resume" else [], **context}
        if usage is not None or ctx is not None or win is not None or context["compacted"]:
            usage = {**(usage or {}), **context}
    elif compacted:
        usage = {**(usage or {}), "compacted": True}
    return {"status": status, "rc": rc, "reply": raw, "usage": usage, "signals": list(dict.fromkeys(notes)),
            "error": error, "lease": lease, "lost": lost,
            "read_all": live_input.written if live_input and ad.get("reads_all_input") else []}


def _outcome(status, error):
    return {"status": status, "rc": None, "reply": "", "usage": None, "signals": [error], "error": error}


def _own_cost(usage, adapter, before, lease):
    """A turn's usage with cost_usd as that turn's own cost. A CLI that reports its conversation's running total
    (adapter: result_cost_cumulative) has the total the same conversation stood at before this turn subtracted. The
    running total stays on the lease for the next turn and in usage.cost_total_usd."""
    if not usage or usage.get("cost_usd") is None or not (adapter or {}).get("result_cost_cumulative"):
        return usage
    total = usage["cost_usd"]
    resumed = bool(lease and before and lease.get("mode") == "resume")  # it carried the earlier conversation on
    carried = before.get("cost_total") if resumed else 0
    if lease is not None:
        lease["cost_total"] = total
    # a resumed conversation whose earlier total was never recorded: its own cost is not known
    return {**usage, "cost_usd": None if carried is None else max(0.0, total - carried), "cost_total_usd": total}


def _recorded_cost(calls, prices):
    fields = ("input_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens", "output_tokens")
    total = 0
    for call in calls:
        rates = prices.get(call["model"], {})
        if any(call[key] is None or key not in rates for key in fields):
            return None
        total += sum(call[key] * rates[key] for key in fields)
    return total / 1_000_000 if calls else None


def _effect(db, sid, tid, key, step, action):
    prior = db.execute("SELECT result_json FROM settle_effects WHERE session_id=? AND turn_id=? AND effect_key=?",
                       (sid, tid, key)).fetchone()
    if prior:
        return json.loads(prior[0])
    result = action()
    db.execute("INSERT INTO settle_effects VALUES (?,?,?,?,?,?,?)",
               (sid, tid, key, step, "done", store.dumps(result), now_iso()))
    return result




def _prepare_order(root, sid, turn):
    from . import work

    space = work.workspace(root, sid)
    name = turn["order_name"]
    with store._read_snapshot(root) as db:
        order = orders._get(db, sid, name)
    cwd, branch, base = order["checkout"], order["branch"], order["base"]
    if cwd is None:
        cwd = space["cwd"]
        if space["kind"] == "git":
            checkout = work._order_dir(root, sid, name)
            branch = f"hb/{sid}/{name}"
            if checkout.exists():
                # The previous runner created the worktree before recording it.
                head = checkouts._git(checkout, "symbolic-ref", "HEAD").stdout.strip()
                if head != f"refs/heads/{branch}":
                    raise BoardError(f"unexpected branch at {checkout}", 409)
                base = checkouts._git(checkout, "rev-parse", "HEAD").stdout.strip()
            else:
                checkout.parent.mkdir(parents=True, exist_ok=True)
                base = checkouts.create(cwd, checkout, branch, f'refs/heads/{space["main_branch"]}')
            cwd = str(checkout)
        with store.write_transaction(root) as db:
            if orders._get(db, sid, name)["state"] == "working":
                orders.set_checkout(db, sid, name, checkout=cwd, branch=branch, base=base)
    files = None
    if branch:
        before = order["candidate"] or base
    else:
        snapshot = work._scan(root, cwd)
        before, files = snapshot["tree"], snapshot["files"]
    with store.write_transaction(root) as db:
        _turn_fields(db, sid, turn["id"], cwd=cwd, candidate_before=before)
    turn.update(cwd=cwd, candidate_before=before)
    return files


def execute_turn(hub_dir, session_id, turn_id, *, synchronous=True):
    """Claim an admitted turn and run its CLI."""
    root, sid, tid = config.hub(hub_dir), session_id, turn_id
    pid = os.getpid()
    identity = workspace.process_create_time(pid)
    started = time.monotonic()
    with _launch_lock(root, sid):
        turn = store.get_turn(root, sid, tid)
        if turn["status"] != "starting" or (_identity_alive(turn, "runner") and
                                           (turn["runner_pid"] != pid or turn["started_at"] is not None)):
            return turn
        with store.write_transaction(root) as db:
            session, seat = _session(db, sid), _seat(db, sid, turn["seat_id"])
            _turn_fields(db, sid, tid, runner_pid=pid, runner_ctime=identity, started_at=now_iso(),
                         lease_before_json=store.dumps(seat.get("lease") if seat else None))
            store._defer_projection(db, root, sid)
    turn = store.get_turn(root, sid, tid)

    def stopped():
        return bool(store.get_turn(root, sid, tid)["stop_requested"])

    files = None
    try:
        if stopped():
            result = _outcome("stopped", "stopped")
        elif not seat or session["status"] != "active":
            result = _outcome("failed", "session or seat unavailable")
        else:
            adapter = adapters.get_adapter(turn["harness"], root)
            timeout = turn["timeout_sec"] or seat.get("timeout_sec") or adapter.get("timeout_sec")
            if timeout is None:
                timeout = config.dflt("turn", "timeout_sec", hub_dir=root)
            deadline = started + float(timeout) if timeout is not None else math.inf
            if turn["order_name"]:
                files = _prepare_order(root, sid, turn)
            elif adapters.access_spec(adapter, seat).get("lock") != "shared":
                seat = {**seat, "access": config.dflt("turn", "conversation_access", hub_dir=root)}
            cwd = turn["cwd"]
            scope = [cwd, *(os.path.join(cwd, path) for path in seat.get("add_dirs") or [])]
            config.native_path(config.turn_dir(root, sid, tid) / "out").mkdir(parents=True, exist_ok=True)
            mode, handle, rotation_reason = _lease_plan(turn, seat, adapter, hub_dir=root)
            if rotation_reason:
                with store.write_transaction(root) as db:
                    _extend_turn(db, sid, tid, rotation_reason=rotation_reason,
                                 **({"golden_invalidated": True} if rotation_reason == "golden_head_drift" else {}))
            result = _run_attempt(root, sid, turn, session, seat, adapter, scope, mode, handle, stopped, deadline)
            if result["lost"] and mode != "new" and not stopped() and time.monotonic() < deadline:
                result = _run_attempt(root, sid, turn, session, seat, adapter, scope, "new", None, stopped, deadline)
                result["signals"].append("resume_lost")
    except Exception as error:
        result = _outcome("failed", str(error))
    return settle(root, sid, tid, result, before_files=files)


def _candidate(root, turn, order, before_files):
    from . import work

    if not order or order["state"] == "dropped" or turn["candidate_before"] is None:
        return None, []
    cwd = turn["cwd"]
    if order["branch"]:
        candidate = checkouts.commit_candidate(cwd, f'{order["name"]}: {turn["id"]}')
        return candidate, checkouts.diff(cwd, turn["candidate_before"], candidate["commit"])
    snapshot = work._scan(root, cwd)
    tree = snapshot["tree"]
    return {"commit": tree, "tree": tree}, (
        checkouts.scan_diff(before_files, snapshot["files"]) if before_files is not None else [])


def _freeze(root, sid, tid, outcome, before_files):
    with store._read_snapshot(root) as db:
        turn = store.get_turn(root, sid, tid, conn=db)
        if turn["frozen_outcome"] is not None or turn["status"] not in INFLIGHT:
            return
        session = _session(db, sid)
        order = orders._get(db, sid, turn["order_name"]) if turn["order_name"] else None
    try:
        candidate, changes = _candidate(root, turn, order, before_files)
    except (checkouts.CheckoutError, OSError) as error:
        outcome = {**outcome, "status": "failed", "error": str(error), "lease": None}
        candidate, changes = None, []
    refs = list(turn.get("shown") or [])
    hand_back = turn["hand_back"]
    td = config.turn_dir(root, sid, tid)
    for path in (hand_back or {}).get("artifacts") or []:
        ref = rail.shown_ref(path, turn["cwd"], td / "out", [*(session["roots"] or []), td.parent.parent])
        if ref and ref not in refs:
            refs.append(ref)
    data = {"changes": changes, "hand_back": hand_back}
    text = outcome["reply"]
    with suppress(OSError, ValueError, TypeError):
        proof = evidence.check(text, [ref["path"] for ref in refs if ref.get("path")],
                               [turn["cwd"], session["cwd"]], config.dflt("evidence", fallback={}, hub_dir=root))
        if proof:
            data["evidence"] = proof
    adapter = adapters.load_adapters(root).get(turn["harness"]) or {}
    usage = _own_cost(outcome["usage"], adapter, turn["lease_before"], outcome.get("lease"))
    if (outcome["usage"] or {}).get("cost_usd") is None and (prices := adapter.get("prices_usd_per_million")):
        cost = _recorded_cost(store.list_api_calls(root, sid, turn_id=tid), prices)
        if cost is not None:
            usage = {**(usage or {}), "cost_usd": cost}
    plan = {**outcome, "usage": usage, "data": data, "refs": refs, "candidate": candidate, "ended": now_iso()}
    with store.write_transaction(root) as db:
        _turn_fields(db, sid, tid, status="settling", frozen_outcome_json=store.dumps(plan))


def _reply_step(root, sid, turn, plan, db):
    data = {"turn": turn["id"], "status": plan["status"], "signals": plan["signals"], "usage": plan["usage"],
            "exit_code": plan["rc"], "error": plan["error"], **plan["data"]}
    entry = store.append_entry(root, sid, conn=db, kind="msg", from_seat=turn["seat_id"],
                               to=turn["reply_to"], re=turn["trigger_seq"], text=plan["reply"],
                               data=data, refs=plan["refs"])
    _turn_fields(db, sid, turn["id"], reply_seq=entry["seq"])
    return entry["seq"]


def _turn_end_step(root, sid, turn, plan, db):
    tid = turn["id"]
    status = plan["status"]
    lease = plan.get("lease") if status == "done" else None
    seat = _seat(db, sid, turn["seat_id"])
    if status == "done":
        for seq in plan.get("read_all", []):
            mail.ack_live(db, sid, turn_id=tid, seq=seq)
    if lease and seat:
        read = store._select_all(db, "SELECT seq FROM turn_queue WHERE session_id=? AND taken_by=? AND taken_how='read'",
                                 sid, tid)
        lease["seen"] = list(dict.fromkeys([*lease["seen"], *(row["seq"] for row in read)]))
        before = seat["lease"]
        history = seat["past_leases"] or []
        if before and lease["mode"] != "resume":
            reason = turn.get("rotation_reason") or before.get("rotation_reason") or "fresh"
            history = [*history, {**before, "ended": plan["ended"], "reason": reason}]
        db.execute("UPDATE seats SET lease_json=?,past_leases_json=? WHERE session_id=? AND id=?",
                   (store.dumps(lease), store.dumps(history), sid, turn["seat_id"]))
    _turn_fields(db, sid, tid, ended_at=plan["ended"], exit_code=plan["rc"], usage_json=store.dumps(plan["usage"]),
                 lease_after_json=store.dumps(lease), error_text=plan["error"], signals_json=store.dumps(plan["signals"]))
    context = {key: value for key, value in (plan["usage"] or {}).items()
               if key in ("ctx_tokens", "ctx_window", "compacted")}
    if context:
        _extend_turn(db, sid, tid, **context)
    if name := turn["order_name"]:
        order = orders._get(db, sid, name)
        if order["state"] == "working" and (candidate := plan["candidate"]):
            orders.set_candidate(db, sid, name, candidate=candidate["commit"], tree=candidate["tree"], turn_id=tid)
    how = {"done": "normal", "failed": "died", "timeout": "timeout", "stopped": "stopped"}[status]
    unread = store._select_all(db, "SELECT id, seq FROM turn_queue WHERE session_id=? AND taken_by=? AND taken_how='live'",
                               sid, tid)
    orders.turn_ended(db, root, sid, turn_id=tid, how=how)
    for row in unread:
        if store._select_one(db, "SELECT 1 FROM turn_queue WHERE id=? AND taken_by IS NULL", row["id"]):
            _add_live(db, sid, tid, turn["seat_id"], "inject_requeued", data={"seq": row["seq"]})
    mcp_bridge.revoke_turn_token(root, session_id=sid, turn_id=tid, conn=db)
    engine.on_turn_finished(root, sid, tid, conn=db)
    _add_live(db, sid, tid, turn["seat_id"], "end", status, {"exit_code": plan["rc"]})
    return admission.admit(db, root, sid)


def settle(hub_dir, session_id, turn_id, outcome=None, *, before_files=None):
    """Persist the external results, then apply the two settlement effects."""
    from . import work

    root, sid, tid = config.hub(hub_dir), session_id, turn_id
    if outcome is not None:
        with store._projection_lock(config.turn_dir(root, sid, tid) / ".freeze.lock"):
            _freeze(root, sid, tid, outcome, before_files)
    started = []
    with store.write_transaction(root) as db:
        turn = store.get_turn(root, sid, tid, conn=db)
        if turn["status"] == "settling":
            plan = turn["frozen_outcome"]
            if turn["stop_requested"] and not plan.get("orphan"):
                plan.update(status="stopped", error="stopped",
                            signals=list(dict.fromkeys([*plan["signals"], "stopped"])))
                _turn_fields(db, sid, tid, frozen_outcome_json=store.dumps(plan))
            _effect(db, sid, tid, "step:reply", "reply", lambda: _reply_step(root, sid, turn, plan, db))
            started = _effect(db, sid, tid, "step:end", "end", lambda: _turn_end_step(root, sid, turn, plan, db))
            store._defer_projection(db, root, sid)
    if turn["status"] == "settling":
        _sync_live(root, sid, tid)
    work.launch(root, sid, started)
    work.start_jobs(root)
    return store.get_turn(root, sid, tid)


def _spawn(log_path, module, *args):
    config.native_path(log_path.parent).mkdir(parents=True, exist_ok=True)
    with config.native_path(log_path).open("ab") as log:
        return subprocess.Popen([sys.executable, "-B", "-m", module, *map(str, args)],
                                cwd=config.ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                creationflags=(subprocess.DETACHED_PROCESS | _NO_WINDOW if os.name == "nt" else 0),
                                start_new_session=os.name != "nt")


def spawn_runner(hub_dir, session_id, turn_id):
    """Start the detached process of an admitted turn."""
    root, sid, tid = config.hub(hub_dir), session_id, turn_id
    with _launch_lock(root, sid):
        turn = store.get_turn(root, sid, tid)
        if turn["status"] != "starting" or turn["runner_pid"] is not None:
            return None
        td = config.turn_dir(root, sid, tid)
        process = _spawn(td / "runner.log", "ameharness.runner", root, sid, tid)
        identity = _child_identity(process)
        with store.write_transaction(root) as db:
            _turn_fields(db, sid, tid, runner_pid=process.pid, runner_ctime=identity)
        return process.pid


def request_stop(hub_dir, session_id, seat_id=None, turn_id=None, *, conn=None):
    sid = session_id
    with store.write_transaction(hub_dir, conn=conn) as db:
        if turn_id is None and seat_id is not None:
            seat = _seat(db, sid, seat_id)
            turn_id = seat["running_turn"] if seat else None
        turn = store.get_turn(hub_dir, sid, turn_id, conn=db) if turn_id else None
        if not turn or turn["status"] not in INFLIGHT:
            return []
        _turn_fields(db, sid, turn_id, stop_requested=1)
        mail.hold(db, sid, seat_id=turn["seat_id"])
        mcp_bridge.revoke_turn_token(hub_dir, session_id=sid, turn_id=turn_id, conn=db)
        store._defer_projection(db, hub_dir, sid)
        return [turn_id]


def _reap_turn(root, sid, tid):
    with _launch_lock(root, sid):
        turn = store.get_turn(root, sid, tid)
        if turn["status"] not in INFLIGHT or _identity_alive(turn, "runner"):
            return False
        unlaunched = turn["status"] == "starting" and turn["runner_pid"] is None and not turn["stop_requested"]
        if not unlaunched:
            _kill_tree(turn["harness_pid"], turn["harness_ctime"])
            deadline = time.monotonic() + 5
            while _identity_alive(turn, "harness") and time.monotonic() < deadline:
                time.sleep(0.05)
            if _identity_alive(turn, "harness"):
                return False
            pid = os.getpid()
            identity = workspace.process_create_time(pid)
            with store.write_transaction(root) as db:
                _turn_fields(db, sid, tid, runner_pid=pid, runner_ctime=identity)
    if unlaunched:
        return spawn_runner(root, sid, tid) is not None
    if turn["status"] == "settling" and turn["frozen_outcome"]:
        settle(root, sid, tid)
    else:
        stopped_before_launch = turn["runner_pid"] is None and turn["stop_requested"]
        outcome = _outcome("stopped", "stopped") if stopped_before_launch else _outcome("failed", "orphaned")
        settle(root, sid, tid, {**outcome, "orphan": not stopped_before_launch})
    return True


def reap(hub_dir, session_id):
    """Reclaim dead runners after stopping their exact CLI processes."""
    root, sid = config.hub(hub_dir), session_id
    with store._read_snapshot(root) as db:
        turns = store._select_all(db, f"SELECT id FROM turns WHERE session_id=? AND status IN ({INFLIGHT_SQL}) "
                                  "ORDER BY turn_num", sid, *INFLIGHT)
    return [turn["id"] for turn in turns if _reap_turn(root, sid, turn["id"])]


def _finish_stop(hub_dir, sid, tid):
    root = config.hub(hub_dir)
    turn = store.get_turn(root, sid, tid)
    killed = _kill_tree(turn["harness_pid"], turn["harness_ctime"]) if turn["stop_requested"] else False
    _reap_turn(root, sid, tid)
    return killed


def stop(hub_dir, session_id, seat_id=None, turn_id=None):
    root, sid = config.hub(hub_dir), session_id
    with _launch_lock(root, sid):
        ids = request_stop(root, sid, seat_id, turn_id)
    if not ids:
        return {"stopped": []}
    killed = _finish_stop(root, sid, ids[0])
    turn = store.get_turn(root, sid, ids[0])
    deadline = time.monotonic() + 5
    while (turn["status"] in INFLIGHT and turn["runner_pid"] != os.getpid()
           and _identity_alive(turn, "runner") and time.monotonic() < deadline):
        time.sleep(0.05)
        turn = store.get_turn(root, sid, ids[0])
    return {"stopped": ids, "killed": killed, "turn": turn}


def stop_all(hub_dir, session_id, clear_queues=False):
    root, sid = config.hub(hub_dir), session_id
    with _launch_lock(root, sid):
        with store.write_transaction(root) as db:
            ids = [row[0] for row in db.execute(
                f"SELECT id FROM turns WHERE session_id=? AND status IN ({INFLIGHT_SQL}) ORDER BY turn_num",
                (sid, *INFLIGHT))]
            # every seat is held before any runner settles and runs admission
            for tid in ids:
                request_stop(root, sid, turn_id=tid, conn=db)
            if clear_queues:
                # what a running turn has taken stays with it; its settlement finishes or returns it
                db.execute("DELETE FROM turn_queue WHERE session_id=? AND taken_by IS NULL", (sid,))
            store._defer_projection(db, root, sid)
    for tid in ids:
        _finish_stop(root, sid, tid)
    pending = [tid for tid in ids if store.get_turn(root, sid, tid)["status"] in INFLIGHT]
    return {"stopped": [tid for tid in ids if tid not in pending], "pending": pending}


if __name__ == "__main__":
    execute_turn(*sys.argv[1:], synchronous=False)
