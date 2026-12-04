"""Run a seat's CLI and settle its outcome through the SQLite board."""

import argparse
from contextlib import closing, nullcontext, suppress
from datetime import datetime
import itertools
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from uuid import uuid4

from . import (adapters, browser, config, engine, evidence, inbox, markers, mcp_bridge, prompt, receipt, store, workspace,
               worktrees)
from .contracts import (BoardError, HUB_RETRY, HUMAN, INFLIGHT, INFLIGHT_SQL, STEP_OUTSIDE, STEP_TURN, coalescible_prefix,
                        entry_seq, now_iso)

SETTLE_STEPS = ("reply", "markers", "acts", "requeue", "turn_end", "relay", "next")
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

    def observe_output(self, source, output=None, *, private=False, limit=200):
        tail = ""
        if isinstance(output, str):
            tail = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), "")
        with self.lock:
            self._touch()
            if tail and self.last_event - self.last_tail.get(source, -math.inf) >= 1:
                self.last_tail[source] = self.last_event
                self.publish("cmd_tail", "" if private else tail[-limit:], {**self.fields(), "stream": source})

    def observe(self, ev, value, data, *, private=False):
        with self.lock:
            self._touch()
            if ev in ("tool", "tool_end"):
                self.action = str(data.get("tool") or ("tool" if private else value))[:200]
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
    """Workers can send HARNESS_BOARD_TOKEN as X-HB-Token at HARNESS_BOARD_URL.

    HARNESS_BOARD_SESSION/SEAT/TURN identify the board context. The scoped
    HARNESS_MCP_URL and HARNESS_MCP_TURN_TOKEN are available with MCP grants.
    """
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
    board_token = ""
    with suppress(OSError, UnicodeError):
        board_token = config.native_path(root / ".hb_token").read_text(encoding="ascii").strip()
    env.update(HARNESS_SESSION=sid, HARNESS_BOARD_TOKEN=board_token,
               HARNESS_BOARD_SESSION=sid, HARNESS_BOARD_SEAT=seat["id"], HARNESS_BOARD_TURN=tid,
               HARNESS_BOARD_HUB=str(root), HARNESS_HUB_DIR=str(root), HARNESS_BOARD_OUT=str(td / "out"),
               HARNESS_BOARD_PY=sys.executable, HARNESS_BOARD_SCRIPT=str(config.ROOT / "board.py"),
               HARNESS_BOARD_CLI=f'"{sys.executable}" "{config.ROOT / "board.py"}"')
    env["PATH"] = os.pathsep.join((str(config.ROOT), env.get("PATH", "")))
    return env


def _turn_mcp(root, sid, turn, seat, adapter, td, env):
    preset = config.dflt("seat_presets", seat.get("preset"), {}, hub_dir=root) or {}
    grants = seat.get("mcp_tools")
    if not (preset.get("mcp_tools") if grants is None else grants):
        return []
    token = mcp_bridge.issue_turn_token(root, sid, seat["id"], turn["id"])
    url = env.get("HARNESS_BOARD_URL")
    env.update(HARNESS_MCP_TOKEN=token, HARNESS_MCP_TURN_TOKEN=token,
               HARNESS_MCP_URL=f"{url}/api/mcp/{token}" if url else "")
    launch = ["-B", str(config.ROOT / "board.py"), "_mcp"]
    settings = adapter.get("mcp") or {}
    if not settings.get("args"):
        return []
    if settings.get("format") == "json":
        path = td / "scratch" / "mcp.json"
        config.atomic_write(path, store.dumps({"mcpServers": {"harness_board": {
            "command": sys.executable, "args": launch}}}).encode("utf-8"))
        return adapters.expand_args(settings["args"], {"mcp_config": str(path)})
    if settings.get("format") == "toml":
        return adapters.expand_args(settings["args"], {"mcp_command": store.dumps(sys.executable),
                                                         "mcp_launcher": store.dumps(launch)})
    raise BoardError("unknown MCP config format", 409)


def _queue_entry(db, sid, seq):
    row = store.row_dict(db.execute("SELECT * FROM entries WHERE session_id=? AND seq=?", (sid, seq)).fetchone())
    return {**row, "from": row["from_seat"], "re": row["re_seq"]} if row else None


def _update_entry_delivery(db, sid, seq, state):
    db.execute("UPDATE entries SET state=?,updated_at=? WHERE session_id=? AND seq=? AND kind='msg'",
               (state, now_iso(), sid, seq))


class _LiveInput:
    """Track bytes written separately from adapter acknowledgments."""

    def __init__(self, root, sid, turn, session, adapter):
        self.root, self.sid, self.turn, self.adapter = root, sid, turn, adapter
        self.tid = turn["id"]
        self.closed = threading.Event()
        self.why = None
        self.finals = 0
        self.template = prompt.kit_text(root, "prompt.inject.md")
        self.formats = prompt.formats_of(session, root)

    def _claimable(self, db):
        """(queue item, its board entry, what the turn has taken so far) for the next message this running turn
        can take, or None."""
        turn = store.get_turn(self.root, self.sid, self.tid, conn=db)
        if turn["stop_requested"] or turn["status"] != "running" or self.closed.is_set():
            self.why = "asked to stop" if turn["stop_requested"] else f"turn status {turn['status']}"
            return None
        injected = turn["injected"] or []
        seen = {item["id"] for item in injected}
        item = next((item for item in store.get_queue(self.root, self.sid, turn["seat_id"], conn=db)
                     if item["id"] not in seen), None)
        if item is None or any(row["seq"] == item["seq"] for row in injected):
            return None
        if (item["seq"] is None or any(item.get(key) for key in ("relay", "fresh", "allow_prose", "separate",
                                                                "retry_of", "parent_turn", "reply_to"))
                or any(item.get(key) is not None for key in ("timeout_sec", "model", "effort", "eta_min"))
                # A message that belongs to another work order waits for its own turn. One that belongs to none
                # (what the person says in passing) is conversation: the running turn takes it, whatever its order.
                or any(item.get(key) is not None and item.get(key) != turn.get(key) for key in ("project_id", "attempt_id"))):
            return None
        entry = _queue_entry(db, self.sid, item["seq"])
        if not entry or entry.get("refs"):
            return None
        return item, entry, injected

    def _claim(self):
        # Asked many times a second for as long as the turn runs. It looks with a read, and writes only when there
        # is a message to take: a writer keeps every other writer of the hub out.
        with store._read_snapshot(self.root) as db:
            if not self._claimable(db):
                return None
        with store.write_transaction(self.root) as db:
            found = self._claimable(db)     # again, now that nothing can change under it
            if not found:
                return None
            item, entry, injected = found
            injected.append({"id": item["id"], "seq": item["seq"], "state": "writing",
                             "written": False, "consumed": False})
            _turn_fields(db, self.sid, self.tid, injected_json=store.dumps(injected))
            return item["id"], entry

    def _record(self, ev, seq=None, *, queue_id=None):
        with store.write_transaction(self.root) as db:
            turn = store.get_turn(self.root, self.sid, self.tid, conn=db)
            if turn["status"] != "running":
                return
            rows = turn["injected"] or []
            pending = next((row for row in rows if (seq is None or row["seq"] == seq)
                            and (queue_id is None or row["id"] == queue_id) and not row.get(ev)), None)
            if not pending:
                return
            states = ("written", ev) if ev == "consumed" and not pending["written"] else (ev,)
            for state in states:
                pending[state] = True
            if pending["consumed"]:
                pending["state"] = "consumed"
            elif pending["written"]:
                pending["state"] = "written"
            _turn_fields(db, self.sid, self.tid, injected_json=store.dumps(rows))
            if db.execute("SELECT 1 FROM turn_queue WHERE session_id=? AND id=?",
                          (self.sid, pending["id"])).fetchone():
                _update_entry_delivery(db, self.sid, pending["seq"], "injected" if pending["consumed"] else "written")
            for state in states:
                _add_live(db, self.sid, self.tid, turn["seat_id"], "inject", "",
                          {"seq": pending["seq"], "state": state})
                _add_live(db, self.sid, self.tid, turn["seat_id"],
                          "inject_acked" if state == "consumed" else "inject_written",
                          data={"seq": pending["seq"], "queue_id": pending["id"]})
            store._defer_projection(db, self.root, self.sid)
        _sync_live(self.root, self.sid, self.tid)

    def run(self, process):
        while not self.closed.is_set() and process.poll() is None:
            try:
                claimed = self._claim()
            except BoardError as error:
                if not error.extra.get("retryable"):
                    raise
                claimed = None      # the hub was busy for this one look: the turn goes on, the next look asks again
            if claimed:
                queue_id, entry = claimed
                text = prompt.render_template(self.template, {"new": prompt.render_entry(
                    entry, self.turn["cwd"], self.formats)}, ("new",))
                process.stdin.write(adapters.stdin_payload(self.adapter, text))
                process.stdin.flush()
                self._record("written", queue_id=queue_id)
            elif self.why:
                self.end(self.why)
            else:
                self.closed.wait(0.08)

    def end(self, why):
        """This turn takes no more of what the person says. The live log says so once, with the reason: a word
        sent after this waits for the next turn, and whoever sent it can see that it will."""
        if not self.closed.is_set():
            self.closed.set()
            with suppress(Exception):
                _live(self.root, self.sid, self.turn, "input_closed", str(why)[:200], {})

    def acknowledge(self, data):
        if not isinstance(data, dict):
            return
        seqs = data.get("consumed_seqs")
        if not isinstance(seqs, (tuple, list)):
            seqs = (data.get("seq"),)
        for seq in seqs:
            if type(seq) is int:
                self._record("consumed", seq)

    def final(self, data):
        self.end("the CLI gave its answer")
        self.finals += 1
        if data.get("consumed_seqs"):
            self.acknowledge(data)
        elif self.finals > 1 and self.adapter.get("parser") == "agy-stream":
            # The AGY protocol emits a separate result for each separately answered input.
            self._record("consumed")


def _prepare_argv(root, name, adapter, mode, access, values):
    if not adapter.get(mode):
        raise BoardError(f"unsupported CLI mode {mode!r}")
    required = adapters._security_flags(adapter, mode, access)
    optional = adapters._mode_policy(adapter, "optional_flags", mode)
    if required or optional:
        if values["receipt_schema"] and "--output-schema" in adapters._template_flags(adapter[mode]):
            optional.setdefault("receipt_schema", "--output-schema")
        checked = {**adapter, "optional_flags": {mode: optional}}
        return adapters.prepare_cli_argv(root, name, mode, values, access=access, adapter=checked)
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
    cwd = turn.get("cwd") or seat.get("worktree_dir") or seat.get("cwd") or golden.get("cwd")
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
    rmode = turn["receipt_mode"]
    with store._read_snapshot(root) as db:
        withheld = {item["seq"] for item in store.get_queue(root, sid, seat_id, conn=db)}
        rows = [row for row in store.get_log(root, sid, conn=db) if row["seq"] not in withheld]
        seats = [store.row_dict(row) for row in db.execute("SELECT * FROM seats WHERE session_id=? ORDER BY id", (sid,))]
        handoff = prompt.project_handoff(db, sid, turn["project_id"]) if turn["project_id"] else None
    triggers = [turn["trigger_seq"], *(turn.get("drained") or [])]
    prompt_seat = {**seat, "cwd": cwd, "worktree_dir": None}
    golden = (seat.get("extra") or seat).get("golden_lease") or {}
    if mode == "fork" and golden.get("handle") == handle:
        prompt_seat["forked_from"] = golden
    prompt_metadata = {}
    text, cursor, notes, images = prompt.build_prompt(root, sid, prompt_seat, mode, rows=rows, seats=seats, receipt=rmode,
                                                     trigger_seqs=triggers, session=session, adapter=ad,
                                                     meta_brief=turn.get("meta_brief"), handoff=handoff,
                                                     metadata=prompt_metadata, asked_fresh=bool(turn.get("fresh")))
    env = _extra_environment(root, sid, tid, seat, ad, td)
    mcp_args = _turn_mcp(root, sid, turn, seat, ad, td, env)
    if env.get("HARNESS_MCP_URL"):
        text += "\nBoard MCP HTTP fallback: send JSON-RPC to HARNESS_MCP_URL using the turn's MCP grants.\n"
    if look := turn.get("look_only"):
        holder = next((row.get("label") or row["id"] for row in seats if row["id"] == look.get("holder")), look.get("holder") or "")
        text += "\n" + config.dflt("turn", hub_dir=root)["words"]["look_only"].format(holder=holder) + "\n"
    config.atomic_write(td / "prompt.md", text.encode("utf-8"))
    access = adapters.seat_access(ad, seat.get("access"), legacy=True)
    dirs = list(dict.fromkeys([*scope[1:], str(td / "out"), str(td / "scratch" / "tmp")]))
    new_handle = str(uuid4()) if ad.get("handle") == "uuid" or (
        mode == "resume" and adapters.resume_switches_handle(ad)) else None
    options = {"model": turn["model"], "effort": turn["effort"], "cwd": cwd, "handle": handle,
               "new_handle": new_handle, "add_dir": dirs, "add_dirs_json": store.dumps(dirs),
               "image": images, "image_dir": list(dict.fromkeys(str(Path(image).parent) for image in images)),
               "out": str(td / "out"), "turn": tid, "session": sid, "seat": seat_id, "hub": str(root),
               "access": access, "extra_args": adapters.seat_args(ad, seat), "mcp_args": mcp_args,
               "receipt_schema": str(receipt.receipt_schema_file(root)) if rmode == "json" else ""}
    prepared = _prepare_argv(root, turn["harness"], ad, mode, access, options)
    argv = prepared["argv"]
    notes.extend(prepared["signals"])
    native_schema = any(arg == "--output-schema" or arg.startswith("--output-schema=") for arg in argv)
    with store.write_transaction(root) as db:
        _turn_fields(db, sid, tid, images_json=store.dumps(images))
        _extend_turn(db, sid, tid, mode=mode, argv=argv, trigger_reason=turn.get("trigger_reason") or mode,
                     **prompt_metadata)
    parser = adapters.make_parser(ad)
    live_input = _LiveInput(root, sid, turn, session, ad) if ad.get("live_input") and ad.get("stdin_json") else None
    finals, interim, chunks, errors, evidence = [], [], [], [], {}
    usage = reported_handle = native = held = None
    wrote = terminal_error = lost = acted = compacted = False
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
        activity.observe_output(source, line, private=rmode == "json", limit=live_limit)

    def consume(events):
        nonlocal usage, reported_handle, native, wrote, terminal_error, lost, acted, compacted, pending_call, held
        for ev, value, data in events:
            data = data or {}
            telemetry = activity.observe(ev, value, data, private=rmode == "json")
            if adapters.is_write_event((ev, value, data), ad):
                wrote = True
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
            elif ev == "native_receipt":
                native = data.get("receipt", value)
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
            elif ev == "file":
                match = workspace.turn_file_evidence(value, cwd, [*scope, td / "out"], data.get("kind"),
                                                     digest=data.get("sha256"))
                if match:
                    evidence[match[0]] = match[1]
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
                    if rmode == "json":
                        # A receipt seat's prose stays off the board, but which command it is running or which file
                        # it is editing is what the person watching needs to see: the call's short summary stays,
                        # its arguments and output do not.
                        data = {key: data[key] for key in ("tool", "is_error", "exit_code") if key in data}
                    _live(root, sid, turn, ev, value[:live_limit], {**data, **telemetry})
                elif rmode != "json" or ev in ("file", "usage"):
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
    if native is None and native_schema:
        native = finals[-1] if finals else raw
    if not raw and isinstance(native, dict):
        raw = store.dumps(native)
    stderr = ""
    if err_path.exists():
        with err_path.open("rb") as stream:
            stream.seek(max(err_offset, stream.seek(0, os.SEEK_END) - 8000))
            stderr = stream.read().decode("utf-8", "replace")
    if mode != "new" and not acted and rc and not timed_out and not was_stopped:
        lost |= any(re.search(pattern, stderr + "\n" + "\n".join(errors), re.I) for pattern in ad.get("resume_fail") or [])
    status = ("stopped" if was_stopped else "timeout" if timed_out else
              "failed" if rc or terminal_error or lost else "done")
    if status == "done" and not raw.strip() and native is None:
        notes.append("no_reply")
    error = (status if status in ("timeout", "stopped") else "adapter failed" if status == "failed" else None)
    if status == "failed" and not rmode:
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
            "error": error, "lease": lease, "native": native, "lost": lost, "evidence": evidence, "wrote": wrote}


def _probe(root, sid, turn, scope, exclusive, attempt=None, *, since_step=None):
    attempt = attempt or {}
    for _ in range(3):
        result = workspace.probe(root, sid, cause=STEP_TURN if attempt else STEP_OUTSIDE, turn_id=turn["id"] if attempt else None,
                                 seat_id=turn["seat_id"] if attempt else None, own=scope,
                                 evidence=attempt.get("evidence"), adapter_wrote=attempt.get("wrote", False),
                                 exclusive_scope=exclusive, since_step=since_step)
        if not result or not result.get("stale"):
            return [step["n"] for step in (result or {}).get("steps", [])]
    raise BoardError("workspace manifest changed during probe", 409)


def _look_only_level(root, sid, turn, seat, adapter):
    """The access level at which a seat waiting for the workspace can run right now, when the person is waiting on
    it: its turn answers them, or a message of theirs is queued for it. That is the harness's first level that takes
    no workspace lock. None: nobody is waiting on it (or the harness has no such level), so it keeps waiting."""
    if seat.get("worktree_enabled"):
        return None
    if turn.get("trigger_from") != HUMAN and not any(
            item["from_seat"] == HUMAN for item in store.get_queue(root, sid, seat["id"])):
        return None
    return next((level for level in adapter.get("access") or {}
                 if not adapters.needs_ws_lock(adapter, {**seat, "access": level})), None)


def _run_look_only(root, sid, turn, seat, adapter, level, waiting_on):
    """Stop waiting for the workspace and run the turn at `level` instead (see _look_only_level): it can read and
    answer, not change or run anything. Returns the seat and the adapter as this one turn runs them: the level's
    `look_args`, where the adapter gives them, stand in for its `args`."""
    tid = turn["id"]
    spec = adapter["access"][level]
    if spec.get("look_args"):
        adapter = {**adapter, "access": {**adapter["access"], level: {**spec, "args": spec["look_args"]}}}
    workspace.release_workspace_lock(root, sid, tid)
    turn["look_only"] = {"access": level, "holder": waiting_on.get("seat_id")}
    with store.write_transaction(root) as db:
        _turn_fields(db, sid, tid, status="starting", waiting_on_json=None)
        _extend_turn(db, sid, tid, look_only=turn["look_only"])
        _add_live(db, sid, tid, seat["id"], "look_only", data=turn["look_only"])
        store._defer_projection(db, root, sid)
    _sync_live(root, sid, tid)
    return {**seat, "access": level}, adapter


def _outcome(status, error):
    return {"status": status, "rc": None, "reply": "", "usage": None, "signals": [error], "error": error}


def execute_turn(hub_dir, session_id, turn_id, *, synchronous=True):
    """Claim and run a Wave A admitted turn exactly once."""
    root, sid, tid = config.hub(hub_dir), session_id, turn_id
    td = config.turn_dir(root, sid, tid)
    started = time.monotonic()
    pid = os.getpid()
    identity = workspace.process_create_time(pid)
    with _launch_lock(root, sid):
        with store.write_transaction(root) as db:
            turn = store.get_turn(root, sid, tid, conn=db)
            if turn["status"] != "queued" or (turn.get("runner_pid") not in (None, pid)
                                               and _identity_alive(turn, "runner")):
                return turn
            session, seat = _session(db, sid), _seat(db, sid, turn["seat_id"])
            _turn_fields(db, sid, tid, status="starting", runner_pid=pid, runner_ctime=identity,
                         started_at=now_iso(), lease_before_json=store.dumps(seat.get("lease") if seat else None))
            store._defer_projection(db, root, sid)
    turn = store.get_turn(root, sid, tid)

    def stopped():
        return bool(store.get_turn(root, sid, tid)["stop_requested"])

    scope, result, deadlock = [], None, None
    try:
        if stopped():
            result = _outcome("stopped", "stopped")
        elif not seat or session["status"] != "active":
            result = _outcome("failed", "session or seat unavailable")
        else:
            adapter = adapters.get_adapter(turn["harness"], root)
            timeout = turn["timeout_sec"]
            if timeout is None:
                timeout = seat.get("timeout_sec") or adapter.get("timeout_sec") or config.dflt(
                    "turn", "timeout_sec", hub_dir=root)
            deadline = started + float(timeout) if timeout is not None else math.inf
            cwd = worktrees.prepare(root, sid, seat, session["cwd"])
            scope = [cwd, *(os.path.join(cwd, path) for path in seat.get("add_dirs") or [])]
            mode = receipt.receipt_mode(session, seat, turn["allow_prose"], hub_dir=root)
            with store.write_transaction(root) as db:
                _turn_fields(db, sid, tid, receipt_mode=mode, cwd=cwd, probe_scope_json=store.dumps(scope))
            turn.update(cwd=cwd, receipt_mode=mode)
            config.native_path(td / "out").mkdir(parents=True, exist_ok=True)
            exclusive = bool(seat.get("worktree_enabled")) or adapters.needs_ws_lock(adapter, seat)
            if exclusive:
                waiting_on = None
                activity = _TurnActivity(lambda ev, value, data: _live(root, sid, turn, ev, value, data),
                                         "waiting_workspace")
                while not stopped() and time.monotonic() < deadline:
                    lock = workspace.acquire_workspace_lock(root, sid, tid, seat["id"], cwd, scope[1:],
                                                            pid, identity, waiting_caller=turn["parent_turn"]
                                                            if synchronous else None)
                    if lock["acquired"]:
                        if waiting_on is not None:
                            with store.write_transaction(root) as db:
                                _turn_fields(db, sid, tid, status="starting", waiting_on_json=None)
                                # the wait is over: from here on, silence is the turn's own
                                _add_live(db, sid, tid, seat["id"], "workspace_ready")
                                store._defer_projection(db, root, sid)
                            _sync_live(root, sid, tid)
                        break
                    look = _look_only_level(root, sid, turn, seat, adapter) if waiting_on is not None else None
                    if look:
                        seat, adapter = _run_look_only(root, sid, turn, seat, adapter, look, waiting_on)
                        exclusive = False
                        break
                    if lock["waiting_on"] != waiting_on:
                        first_wait = waiting_on is None
                        waiting_on = lock["waiting_on"]
                        with store.write_transaction(root) as db:
                            _turn_fields(db, sid, tid, status="waiting_workspace",
                                         waiting_on_json=store.dumps(waiting_on))
                            if first_wait:
                                _add_live(db, sid, tid, seat["id"], "waiting_workspace",
                                          data={"waiting_on": waiting_on, **activity.fields()})
                            store._defer_projection(db, root, sid)
                        if first_wait:
                            _sync_live(root, sid, tid)
                    # Waiting for another seat to let go of the workspace is not a stall: the turn says whom it
                    # waits on. Silence counts from the moment it has the workspace.
                    time.sleep(min(0.15, max(0, deadline - time.monotonic())))
            if stopped():
                result = _outcome("stopped", "stopped")
            elif time.monotonic() >= deadline:
                result = _outcome("timeout", "timeout")
            else:
                _probe(root, sid, turn, scope, exclusive)
                with closing(store.connect(root)) as db:
                    baseline = db.execute("SELECT COALESCE(MAX(n),0) FROM steps WHERE session_id=?", (sid,)).fetchone()[0]
                cli_mode, handle, rotation_reason = _lease_plan(turn, seat, adapter, hub_dir=root)
                if rotation_reason:
                    with store.write_transaction(root) as db:
                        extra_rot = {"rotation_reason": rotation_reason}
                        if rotation_reason == "golden_head_drift":
                            extra_rot["golden_invalidated"] = True
                        _extend_turn(db, sid, tid, **extra_rot)
                result = _run_attempt(root, sid, turn, session, seat, adapter, scope, cli_mode, handle, stopped, deadline)
                if result["lost"] and cli_mode != "new" and not stopped() and time.monotonic() < deadline:
                    result = _run_attempt(root, sid, turn, session, seat, adapter, scope, "new", None, stopped, deadline)
                    result["signals"].append("resume_lost")
                _run_checks(root, sid, turn, result, stopped)
                steps = _probe(root, sid, turn, scope, exclusive, result, since_step=baseline)
                result["steps"] = steps
    except Exception as error:
        details = str(error)
        if isinstance(error, BoardError) and error.extra.get("waiting_on"):
            deadlock = error
        elif turn.get("receipt_mode") == "json":
            with config.native_path(td / "stderr.log").open("ab") as stream:
                stream.write(f"[board] {type(error).__name__}: {details}\n".encode("utf-8", "replace"))
            details = "adapter failed"
        if result is None:
            result = _outcome("failed", details)
        else:
            result.update(status="failed", error=details)
        if isinstance(error, BoardError) and error.extra.get("retryable"):
            result["signals"].append(HUB_RETRY)
    settled = settle(root, sid, tid, result, roots=scope)
    if deadlock is not None:
        raise deadlock
    return settled


def _run_checks(root, sid, turn, result, stopped):
    """Check the work while the delivering seat still holds the workspace."""
    if not turn["project_id"] or turn["relay"] or result["status"] != "done" or stopped():
        return
    with store._read_snapshot(root) as db:
        project = engine._project(db, turn["project_id"], sid)
    criteria = [engine._criterion(item) for item in project["acceptance"] or []]
    cfg = config.dflt("checks", hub_dir=root)
    env = {**os.environ, "HARNESS_BOARD_OUT": str(config.native_path(config.turn_dir(root, sid, turn["id"]) / "out"))}
    rows, runs = [], []
    for criterion in criteria:
        if not (command := criterion.get("command")):
            continue
        _live(root, sid, turn, "check", command, {"state": "running"})
        cwd = str(Path(turn["cwd"], criterion.get("cwd") or ".").resolve())
        run = engine._run_gate(command, cwd, cfg["timeout_sec"], env=env)
        runs.append({**run, "criterion_id": criterion["id"], "command": command})
        rows.append({"command": command, "passed": run["passed"], "exit_code": run["exit_code"],
                     "seconds": run["seconds"], "tail": run["output"].strip()[-cfg["tail_chars"]:],
                     **({"timed_out": True, "limit_sec": cfg["timeout_sec"]} if run["timed_out"] else {})})
        _live(root, sid, turn, "check", command, {"state": "passed" if run["passed"] else "failed"})
    if runs:
        result["checks"] = rows
        result["gate_run"] = {"runs": runs}


def _freeze(root, sid, tid, outcome, roots):
    """Close receipt intake and persist the plan before its first effect."""
    with store.write_transaction(root) as db:
        turn = store.get_turn(root, sid, tid, conn=db)
        if turn["frozen_outcome"] is not None or turn["status"] not in INFLIGHT:
            return
        session = _session(db, sid)
        seats = {row["id"]: store.row_dict(row) for row in
                 db.execute("SELECT * FROM seats WHERE session_id=?", (sid,))}
        pin = receipt.pinned_receipt(db, sid, turn)
        _extend_turn(db, sid, tid, receipt_pin_closed=True)

    outcome = dict(outcome)
    ended = now_iso()
    text = outcome["reply"]
    data = {}
    if turn["stop_requested"]:
        outcome.update(status="stopped", error="stopped")
    policy = markers.act_policy(session, root)
    actors = sorted(markers.acting_seats(session, policy) - {None})
    recipients = store._recipients(turn["reply_to"] or [turn["trigger_from"] or HUMAN])
    to = list(dict.fromkeys(HUMAN if dest == policy.get("sender") else dest for dest in recipients))
    marks, acts, problems, shown = [], [], [], []
    if turn.get("receipt_mode") and not outcome.get("orphan"):
        try:
            text, data = receipt.receipt_close(root, sid, turn, outcome["status"], text, rc=outcome["rc"],
                                               usage=outcome["usage"], ended=ended, pin=pin,
                                               native=outcome.get("native"), roots=roots)
            # a receipt seat does not write on the board; the decisions it reports are posted as its worklog
            marks += [{"kind": "worklog", "from": turn["seat_id"], "to": to, "re": None, "text": body}
                      for body in (data.get("receipt") or {}).get("decisions") or []]
        except (OSError, ValueError, BoardError, TypeError, KeyError, RecursionError) as error:
            status = "invalid_receipt" if outcome["status"] == "done" else "no_receipt"
            text = "Receipt processing failed."
            data = {"receipt_mode": turn["receipt_mode"], "harness": turn["harness"], "untrusted": True,
                    "receipt": {"status": status, "reason": type(error).__name__, "files_changed": [],
                                "candidate_files": []}}
    elif not outcome.get("orphan"):
        try:
            verified, candidates, unknown = receipt.turn_files(root, sid, tid, turn.get("cwd"))
            data["artifacts"] = receipt.turn_artifacts(root, sid, tid, verified=verified,
                                                      candidates=candidates, unknown=unknown)
        except (OSError, ValueError) as error:
            data["artifact_error"] = type(error).__name__
        specs = markers.marker_specs(session, include_acts=True, hub_dir=root)
        scanner = markers.MarkerScanner(specs)
        for name, body in scanner.block(text, collect_acts=True):
            if name == "protocol_error":
                continue  # Scanner diagnostics below carry the same source.
            if specs[name].get("act"):
                acts.append(body)
            elif specs[name].get("ref"):
                # "look at this": the reply itself carries it as a ref, so the rail lists it and the stage opens it
                # anything the stage may open can be pointed at: the session's folders and its own directory in
                # the hub (every turn's products, not only this turn's)
                ref = receipt.shown_ref(body, turn.get("cwd"), config.turn_dir(root, sid, tid) / "out",
                                        [*roots, *(session.get("roots") or []), config.session_dir(root, sid)])
                if ref and ref not in shown:
                    shown.append(ref)
            else:
                marks.append(markers.marker_entry(name, body, turn["seat_id"], to, None, specs))
        problems = scanner.problems(text, set(policy.get("commands") or []))

    if not outcome.get("orphan"):
        # What the reply cites, checked here once so that nobody who reads it has to check it again.
        cited = [ref["path"] for ref in shown if ref.get("path")] + list((data.get("receipt") or {}).get("artifact_paths") or [])
        with suppress(OSError, ValueError, TypeError):
            proof = evidence.check(text, cited, [turn.get("cwd"), session.get("cwd")], config.dflt("evidence", fallback={}, hub_dir=root))
            if proof:
                data["evidence"] = proof
    checks = outcome.get("checks") or []
    if checks and not outcome.get("orphan"):
        # a check the seat itself edited this turn says less: name the files, so whoever reads the result knows
        with suppress(OSError, ValueError):
            changed = {f["path"].replace("\\", "/") for group in receipt.turn_files(root, sid, tid, turn.get("cwd"))
                       for f in group}
            for row in checks:
                if touched := sorted(path for path in changed if path in row["command"].replace("\\", "/")):
                    row["touched"] = touched
        data["checks"] = checks
    signals = list(dict.fromkeys(outcome["signals"]))
    if data.get("receipt_source") in ("mcp", "native"):
        signals = [name for name in signals if name != "no_reply"]
    status = outcome["status"]
    auto = session.get("auto_cfg") or {}
    nudge = None
    check_nudge = None
    # A check the board cut off at its time limit gave no verdict: nothing says the work is wrong, so it is not a
    # reason to send the work back. Whoever wrote the check hears of it and can make the check smaller.
    failed_checks = [row for row in data.get("checks") or [] if not row["passed"] and not row.get("timed_out")]
    if status == "done" and any(row.get("timed_out") for row in data.get("checks") or []):
        signals.append("checks_timed_out")
    if status == "failed" and "denied" in signals and not turn["retry_of"]:
        nudge = (adapters.load_adapters(root).get(turn["harness"]) or {}).get("denied_retry")
    elif status == "failed" and HUB_RETRY in signals and not turn["retry_of"]:
        nudge = config.dflt("turn", hub_dir=root)["words"]["hub_retry"]
    elif status == "done" and failed_checks:
        # The seat says it is done and the work order's own checks say otherwise: it goes back to the seat, in the
        # same conversation, and whoever handed the work out is told only once it passes or the returns run out.
        # A seat that reports itself blocked, or asks for a decision, is not sent round again: that is for them.
        cfg = config.dflt("checks", hub_dir=root)
        waits = ((data.get("receipt") or {}).get("status") not in (None, "done")
                 or any(mark.get("kind") == "ask" for mark in marks))
        if not waits:
            check_nudge = cfg["words"]["returned"].format(
                failed="\n\n".join(cfg["words"]["failed_row"].format(**row) for row in failed_checks))
        else:
            signals.append("checks_failed")
    relay = [dest for dest in to if dest != turn["seat_id"] and dest in seats
             and not (seats[dest].get("auto_policy") or {}).get("no_relay")]
    if (not relay or nudge or outcome.get("orphan") or status not in ("done", "failed", "timeout")
            or (seats.get(turn["seat_id"], {}).get("auto_policy") or {}).get("no_relay")):
        relay = []
    elif not auto.get("relay") or turn["hop"] + 1 > int(auto.get("max_hops") or 0):
        signals.append("relay_held" if not auto.get("relay") else "relay_paused:max_hops")
        relay = []
    adapter = adapters.load_adapters(root).get(turn["harness"]) or {}
    usage = _own_cost(outcome["usage"], adapter, (seats.get(turn["seat_id"]) or {}).get("lease"), outcome.get("lease"))
    if (outcome["usage"] or {}).get("cost_usd") is None and (prices := adapter.get("prices_usd_per_million")):
        cost = _recorded_cost(store.list_api_calls(root, sid, turn_id=tid), prices)
        if cost is not None:
            usage = {**(usage or {}), "cost_usd": cost}
    plan = {"status": status, "rc": outcome["rc"], "text": text, "data": data, "ended": ended, "to": to,
            "error": outcome["error"], "usage": usage, "signals": signals, "marks": marks, "refs": shown,
            "acts": acts, "problems": problems, "policy": policy, "actors": actors, "lease": outcome.get("lease"),
            "steps": outcome.get("steps", []), "orphan": bool(outcome.get("orphan")), "relay": relay, "nudge": nudge}
    if check_nudge:
        plan["check_nudge"] = check_nudge
    if outcome.get("gate_run"):
        plan["gate_run"] = outcome["gate_run"]
    with store.write_transaction(root) as db:
        current = store.get_turn(root, sid, tid, conn=db)
        if current["frozen_outcome"] is None and current["status"] in INFLIGHT:
            if current["stop_requested"]:
                plan.update(status="stopped", error="stopped")
            _apply_verdict(plan)
            _turn_fields(db, sid, tid, status="settling", frozen_outcome_json=store.dumps(plan))
            store._defer_projection(db, root, sid)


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


def _apply_verdict(plan):
    data = plan["data"]
    record = data.get("receipt")
    claimed = data.get("claimed_receipt_status")
    if "claimed_receipt_status" not in data and data.get("receipt_source"):
        claimed = (record or {}).get("status")
    effective = receipt.delivery_verdict(plan["status"], plan["rc"], (record or {}).get("status"),
                                         no_reply="no_reply" in plan["signals"])
    verdict = {"claimed_receipt_status": claimed, "process_exit_code": plan["rc"],
               "effective_delivery_status": effective}
    plan.update(verdict)
    data.update(verdict)
    if record is not None:
        record.update(verdict)
        if data.get("receipt_source"):
            record["status"] = effective
            plan["text"] = receipt.render_receipt(record)


class _ActParser(argparse.ArgumentParser):
    def error(self, message):
        raise BoardError(message)


def _act_arguments(command, body, policy, sid):
    args = shlex.split(command)
    if not args or args[0] not in (policy.get("commands") or []):
        raise BoardError("board command is not allowed")
    denied = {"--from", "--delete", "--text-file", *(policy.get("deny_flags") or [])}
    if any(arg.partition("=")[0] in denied for arg in args[1:]):
        raise BoardError("board command flag is not allowed")
    action = args[0]
    parser = _ActParser(prog=action, add_help=False, allow_abbrev=False)
    parser.add_argument("-s", "--session")
    if action in ("run", "post", "mark", "wake"):
        parser.add_argument("--text")
    if action in ("run", "post", "mark"):
        parser.add_argument("--re", type=entry_seq)
    if action in ("run", "stop", "wake"):
        parser.add_argument("--seat", required=action == "run")
    if action == "run":
        parser.add_argument("--model")
        parser.add_argument("--effort")
        parser.add_argument("--project", "--project-id", dest="project_id")
        parser.add_argument("--timeout", dest="timeout_sec", type=float)
        for flag in ("fresh", "detach", "wait", "allow-prose", "separate"):
            parser.add_argument("--" + flag, action="store_true")
        parser.add_argument("--refs", type=json.loads)
    if action == "post":
        parser.add_argument("--kind", default="msg")
        parser.add_argument("--to", nargs="*")
        parser.add_argument("--refs", type=json.loads)
        parser.add_argument("--data", type=json.loads)
    if action == "mark":
        parser.add_argument("--op", required=True)
        parser.add_argument("--run", action="store_true")
    if action == "stop":
        parser.add_argument("--turn")
    if action == "project":
        parser.add_argument("action", choices=["close"])
        parser.add_argument("project_id")
    if action in ("seat", "fork"):
        if action == "seat":
            parser.add_argument("seat_id", nargs="?")
        else:
            parser.add_argument("--seat", dest="source", required=True)
            parser.add_argument("--id", dest="seat_id", required=True)
        parser.add_argument("--json", dest="fields", type=json.loads)
        for key in ("harness", "label", "access", "preset", "model", "effort", "cwd", "scope", "receipt"):
            parser.add_argument("--" + key)
        parser.add_argument("--worktree", action="store_true", default=None)
    if action == "wake":
        parser.add_argument("--in", dest="delay")
        parser.add_argument("--at")
        parser.add_argument("--when")
        parser.add_argument("--cancel", type=int)
    fields = vars(parser.parse_args(args[1:]))
    if fields.pop("session") not in (None, sid):
        raise BoardError("board command must address this session")
    if body:
        if "text" not in fields or fields["text"] is not None:
            raise BoardError("board command cannot take a separate body")
        fields["text"] = body
    return action, fields


def _act_seat(root, sid, action, fields, db, turn):
    from .facade import _SEAT_FIELDS, _SEAT_JSON, _seat_fields, _seat_settings, _set_extra

    seat_id = config.path_component(fields.pop("seat_id"))
    if seat_id == HUMAN:
        raise BoardError("the human identity is reserved", 403)
    source = fields.pop("source", None)
    extra = fields.pop("fields", None)
    if extra is not None and (not isinstance(extra, dict) or extra.keys() - _SEAT_FIELDS):
        raise BoardError("unsupported seat fields")
    requested = {**(extra or {}), **{key: value for key, value in fields.items() if value is not None}}
    for field in ("worktree", "worktree_enabled"):
        if field in requested and type(requested[field]) is not bool:
            raise BoardError(f"{field} must be a boolean")
    prior = _seat(db, sid, seat_id)
    original = None
    if action == "fork":
        original = _seat(db, sid, source)
        if not original or prior:
            raise BoardError("fork needs an existing source and unused seat id", 409)
        inherited = _seat_fields(original)
        for field in ("label", "harness", "parent_seat"):
            inherited.pop(field, None)
        if requested.get("harness", original["harness"]) != original["harness"]:
            for field in ("access", "preset", "model", "effort"):
                inherited.pop(field, None)
        lease = original["lease"] or {}
        requested = {**inherited, **requested,
                     "forked_from": {"seat": source, "seq": lease.get("cursor"), "handle": lease.get("handle"),
                                     "harness": original["harness"]},
                     "parent_seat": source}
    harness = requested.pop("harness", None) or (prior or original or turn)["harness"]
    if requested.get("cwd"):
        requested["cwd"] = os.path.join(turn["cwd"], requested["cwd"])
    adapter = adapters.get_adapter(harness, root)
    defaults = config.load_defaults(root)
    requested = _seat_settings(requested, adapter, defaults, _session(db, sid), creating=prior is None)
    if prior:
        if harness != prior["harness"]:
            requested = {"harness": harness, "model": None, "effort": None, "lease": None,
                         "forked_from": None, "access": adapters.seat_access(adapter), **requested}
            if prior["lease"]:
                requested["past_leases"] = [*(prior["past_leases"] or []),
                                            {**prior["lease"], "reason": "harness changed", "ended": now_iso()}]
        if prior["running_turn"] and any(key in requested and requested[key] != prior.get(key)
                                         for key in ("harness", "access", "cwd", "worktree_enabled")):
            raise BoardError("seat is busy", 409)
        seat_columns = {row[1] for row in db.execute("PRAGMA table_info(seats)")}
        columns = {key + "_json" if key in _SEAT_JSON else key: store.dumps(value) if key in _SEAT_JSON else value
                   for key, value in requested.items() if key in seat_columns or key in _SEAT_JSON}
        if "lease" in requested:
            columns["lease_json"] = None
        extra_fields = {key: value for key, value in requested.items()
                        if key not in seat_columns and key not in _SEAT_JSON}
        if extra_fields:
            columns["extra_json"] = _set_extra(db, "seats", "session_id=? AND id=?", (sid, seat_id), extra_fields)
        if columns:
            sql = ", ".join(f"{key}=?" for key in columns)
            db.execute(f"UPDATE seats SET {sql} WHERE session_id=? AND id=?", (*columns.values(), sid, seat_id))
            store._defer_projection(db, root, sid)
        return {"seat": seat_id}
    requested = {**_seat_fields(defaults.get("seat", {})), **requested}
    requested.pop("worktree", None)
    requested["label"] = requested.get("label") or seat_id
    store.add_seat(root, sid, seat_id, harness, conn=db, **requested)
    return {"seat": seat_id}


_WAKE_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def wake_time(delay, at, now, earliest):
    """When an alarm goes off: `delay` from now (90s, 30m, 1h30m) or at the ISO time `at` (local when it names no
    zone), and not before `earliest`."""
    if bool(delay) == bool(at):
        raise BoardError("wake needs either --in or --at")
    if at:
        return max(datetime.fromisoformat(at).timestamp(), earliest)
    pattern, delay = r"(\d+(?:\.\d+)?)\s*([smhd])", delay.strip().lower()
    tokens = re.findall(pattern, delay)
    if not tokens or re.sub(pattern, "", delay).strip():
        raise BoardError("wake --in wants a duration like 90s, 30m, 2h or 1h30m")
    return max(now + sum(float(number) * _WAKE_UNITS[unit] for number, unit in tokens), earliest)


def _act_wake(root, sid, fields, db, turn, key):
    seat = fields.get("seat") or turn["seat_id"]
    if not _seat(db, sid, seat):
        raise BoardError("seat not found", 404)
    if fields["cancel"] is not None:
        return {"cancelled": db.execute("UPDATE wakes SET status='cancelled' WHERE session_id=? AND id=? AND status='pending'",
                                         (sid, fields["cancel"])).rowcount}
    now = time.time()
    delay, at, when = fields["delay"], fields["at"], fields["when"]
    if not delay and not at and not when:
        from .facade import _wake_view

        wakes = [_wake_view(row) for row in store._select_all(db, "SELECT * FROM wakes WHERE session_id=? "
                 "AND status='pending' AND (? IS NULL OR seat_id=?) ORDER BY id", sid, fields["seat"], fields["seat"])]
        text = "\n".join(f"#{wake['id']} {wake['seat']} at {wake['at']}"
                         f"{' or when `' + wake['when']['command'] + '`' if wake['when'] else ''} — {wake['text'] or ''}"
                         for wake in wakes)
        sender = markers.act_policy(_session(db, sid), root).get("sender") or HUMAN
        note = store.append_entry(root, sid, kind="note", from_seat=sender, to=[turn["seat_id"], HUMAN],
                                  re=turn["reply_seq"], text=text or "No pending wakes.",
                                  data={"turn": turn["id"], "wakes": wakes}, conn=db)
        return {"wakes": wakes, "note": note["seq"]}
    options = config.dflt("wake", fallback={}, hub_dir=root)
    fire = wake_time(delay, at, now, now + options.get("min_sec", 60))
    # A seat's alarm is its note of what to do if nothing else wakes it. One set in a later turn says what that is
    # now, so those it set for itself in earlier turns end here; alarms set in the same turn stand side by side.
    replaced = []
    if seat == turn["seat_id"]:
        replaced = [row[0] for row in db.execute(
            "SELECT id FROM wakes WHERE session_id=? AND seat_id=? AND created_by=? AND status='pending' "
            "AND delivery_id NOT LIKE ?", (sid, seat, seat, f"act:{turn['id']}:%"))]
        db.executemany("UPDATE wakes SET status='cancelled' WHERE id=?", [(wid,) for wid in replaced])
    pending = db.execute("SELECT COUNT(*) FROM wakes WHERE session_id=? AND seat_id=? AND status='pending'",
                         (sid, seat)).fetchone()[0]
    if pending >= options.get("max_pending", 3):
        raise BoardError("wake pending limit reached")
    wake = db.execute("""INSERT INTO wakes (session_id,seat_id,project_id,attempt_id,fire_at,text,created_by,
                                            status,delivery_id,created_at,when_json)
                         VALUES (?,?,?,?,?,?,?,'pending',?,?,?)""",
                      (sid, seat, turn["project_id"], turn["attempt_id"], fire, fields.get("text"), turn["seat_id"],
                       key, now_iso(), store.dumps({"command": when, "cwd": turn["cwd"]}) if when else None)).lastrowid
    return {"wake": wake, **({"replaced": replaced} if replaced else {})}


def _guard_seat_wait(root, sid, db, caller, target):
    seat = _seat(db, sid, target)
    if seat is None:
        return
    ad = adapters.get_adapter(seat["harness"], root)
    if seat.get("worktree_enabled") or adapters.needs_ws_lock(ad, seat):
        if seat.get("worktree_enabled"):
            cwd = str(worktrees._path(root, sid, target))
        else:
            cwd = seat.get("cwd") or _session(db, sid)["cwd"]
        workspace.guard_ancestor_locks(db, sid, caller, [cwd, *(
            os.path.join(cwd, path) for path in seat.get("add_dirs") or [])])


def _act_run(root, sid, fields, db, turn, key):
    if fields.get("wait"):
        _guard_seat_wait(root, sid, db, turn["id"], fields["seat"])
    return inbox.do_action(root, sid, "run", {**fields, "parent_turn": turn["id"], "hop": turn["hop"] + 1},
                           conn=db, delivery_id=key, sender=turn["seat_id"])


def _apply_act(root, sid, turn, plan, command, body, db, key):
    action, fields = _act_arguments(command, body, plan["policy"], sid)
    if action in ("seat", "fork"):
        return _act_seat(root, sid, action, fields, db, turn)
    if action == "wake":
        return _act_wake(root, sid, fields, db, turn, key)
    if action == "run":
        return _act_run(root, sid, fields, db, turn, key)
    if action == "project":
        result = engine.close_project(root, sid, fields["project_id"], conn=db)
        if not result["closed"]:
            words = config.dflt("project", "close_refused", {}, hub_dir=root)
            raise BoardError(words.get("join", ", ").join(words.get(code, code) for code in result["blocking_reasons"]),
                             409, blocking_reasons=result["blocking_reasons"])
        return result
    return inbox.do_action(root, sid, "entry" if action == "post" else action, fields,
                           conn=db, delivery_id=key, sender=turn["seat_id"])



def _effect(db, sid, tid, key, step, action):
    prior = db.execute("SELECT result_json FROM settle_effects WHERE session_id=? AND turn_id=? AND effect_key=?",
                       (sid, tid, key)).fetchone()
    if prior:
        return json.loads(prior[0])
    result = action()
    db.execute("INSERT INTO settle_effects VALUES (?,?,?,?,?,?,?)",
               (sid, tid, key, step, "done", store.dumps(result), now_iso()))
    return result


def _reply_step(root, sid, turn, plan, db):
    if plan["orphan"]:
        return
    status = "stopped" if turn["stop_requested"] else plan["status"]
    plan["status"] = status
    _apply_verdict(plan)
    data = {"turn": turn["id"], "status": status, "signals": plan["signals"], "usage": plan["usage"],
            "exit_code": plan["rc"], **plan["data"]}
    if plan["error"]:
        data["error"] = plan["error"]
    delivery = plan["effective_delivery_status"]
    data["delivery_status"] = delivery
    entry = store.append_entry(root, sid, kind="msg", from_seat=turn["seat_id"], to=plan["to"],
                               re=turn["trigger_seq"], text=plan["text"], data=data, refs=plan.get("refs") or None,
                               conn=db)
    _turn_fields(db, sid, turn["id"], reply_seq=entry["seq"], delivery_status=delivery)
    return entry["seq"]


def _marker_step(root, sid, turn, plan, db):
    def post(entry):
        row = store.append_entry(root, sid, {**entry, "re": turn["reply_seq"],
                                 "data": {**(entry.get("data") or {}), "turn": turn["id"]}}, conn=db)
        inbox.settle_own(root, sid, row, db, actors=plan["actors"])
        return row["seq"]

    for index, entry in enumerate(plan["marks"]):
        _effect(db, sid, turn["id"], f"marker:{index}", "markers", lambda: post(entry))


def _acts_step(root, sid, turn, plan, db, *, closing_projects=False):
    policy = plan["policy"]
    actor = turn["seat_id"] in plan["actors"]

    def note(reason, source, error="", status=""):
        template = (policy.get("words") or {}).get(reason) or "{source} ({error})"
        message = template.format(source=source, error=error, status=status)
        return store.append_entry(root, sid, kind="msg", from_seat=policy.get("sender") or HUMAN,
                                  to=[turn["seat_id"]], re=turn["reply_seq"], text=message,
                                  data={"turn": turn["id"], "act_diagnostic": reason,
                                        **({"protocol_error": reason} if reason == "unclosed" else {})}, conn=db)["seq"]

    def apply(index, source, command, body):
        current = store.get_turn(root, sid, turn["id"], conn=db)
        status = "stopped" if current["stop_requested"] else plan["status"]
        if not actor:
            return {"note": note("not_lead", source)}
        if status != "done" or _session(db, sid)["status"] != "active":
            return {"note": note("withheld", source, status=(policy.get("status_words") or {}).get(status, status))}
        try:
            with inbox._action_unit(db):
                return _apply_act(root, sid, current, plan, command, body, db, f"act:{turn['id']}:{index}")
        except (BoardError, TypeError, ValueError, OverflowError) as error:
            return {"note": note("failed", source, str(error))}

    for index, (reason, source) in enumerate(plan["problems"]):
        if actor or reason == "unclosed":
            def report():
                if reason == "unclosed":
                    _add_live(db, sid, turn["id"], turn["seat_id"], "protocol_error",
                              "Unclosed board command fence.", {"reason": reason})
                return note(reason, source)
            _effect(db, sid, turn["id"], f"problem:{index}", "acts", report)
    for index, (source, command, body) in enumerate(plan["acts"]):
        if (command.split(maxsplit=1)[0].strip("\"'") == "project") == closing_projects:
            _effect(db, sid, turn["id"], f"act:{index}", "acts", lambda: apply(index, source, command, body))


def _taken(root, turn, status):
    """The states of an injected message that mean the turn has had it. `consumed`: the CLI said so. `written`
    counts too when the turn ended well on a CLI that reads everything written to it before it leaves (adapter:
    reads_all_input); such a CLI gives no receipt, and running the message again would answer it twice."""
    read_all = status == "done" and not turn["stop_requested"] and adapters.get_adapter(turn["harness"], root).get("reads_all_input")
    return ("consumed", "written") if read_all else ("consumed",)


def _requeue_step(root, sid, turn, plan, db):
    taken = _taken(root, turn, plan["status"])
    for item in turn["injected"] or []:
        if item["state"] in taken:
            if item["state"] != "consumed":
                _update_entry_delivery(db, sid, item["seq"], "injected")
            db.execute("DELETE FROM turn_queue WHERE session_id=? AND id=?", (sid, item["id"]))
            db.execute("UPDATE deliveries SET status='consumed',target_queue_id=NULL,target_turn_id=? "
                       "WHERE session_id=? AND target_queue_id=?", (turn["id"], sid, item["id"]))
        elif db.execute("SELECT 1 FROM turn_queue WHERE session_id=? AND id=?", (sid, item["id"])).fetchone():
            _update_entry_delivery(db, sid, item["seq"], "queued")
            _add_live(db, sid, turn["id"], turn["seat_id"], "inject_requeued",
                      data={"seq": item["seq"], "queue_id": item["id"]})


def _turn_end_step(root, sid, turn, plan, db):
    lease = plan["lease"] if not turn["stop_requested"] else None
    seat = _seat(db, sid, turn["seat_id"])
    before = (seat or {}).get("lease")
    if lease and seat:
        if not lease.get("touched"):
            lease["touched"] = now_iso()
        taken = _taken(root, turn, plan["status"])
        lease["seen"] = list(dict.fromkeys([*lease.get("seen", []), *(
            item["seq"] for item in turn["injected"] or [] if item["state"] in taken)]))
        history = seat["past_leases"] or []
        if before and lease["mode"] != "resume":
            reason = turn.get("rotation_reason") or before.get("rotation_reason") or "fresh"
            history = [*history, {**before, "ended": plan["ended"], "reason": reason}]
        db.execute("UPDATE seats SET lease_json=?,past_leases_json=? WHERE session_id=? AND id=?",
                   (store.dumps(lease), store.dumps(history), sid, turn["seat_id"]))
    status = "stopped" if turn["stop_requested"] else plan["status"]
    signals = list(dict.fromkeys([*plan["signals"], *(["stopped"] if status == "stopped" else [])]))
    _turn_fields(db, sid, turn["id"], ended_at=plan["ended"], exit_code=plan["rc"], usage_json=store.dumps(plan["usage"]),
                 steps_json=store.dumps(plan["steps"]), waiting_on_json=None, lease_after_json=store.dumps(lease),
                 error_text="stopped" if status == "stopped" else plan["error"], signals_json=store.dumps(signals))
    context = {key: value for key, value in (plan["usage"] or {}).items()
               if key in ("ctx_tokens", "ctx_window", "compacted")}
    if context:
        _extend_turn(db, sid, turn["id"], **context)
    workspace.release_workspace_lock(root, sid, turn["id"], conn=db)
    mcp_bridge.revoke_turn_token(root, session_id=sid, turn_id=turn["id"], conn=db)


def _relay_step(root, sid, turn, plan, db):
    signals = turn["signals"] or []
    if "checks_returned" in signals:
        return
    parent = db.execute("SELECT reply_to_json FROM turns WHERE session_id=? AND id=?",
                        (sid, turn["parent_turn"])).fetchone() if turn["parent_turn"] else None
    to = json.loads(parent[0]) if parent and parent[0] else [HUMAN]
    for destination in plan["relay"]:
        def send():
            if turn["stop_requested"]:
                return {"cancelled": "source turn stopped"}
            try:
                with inbox._action_unit(db):
                    return store.admit_turn(root, sid, destination, re_seq=turn["reply_seq"], from_seat=turn["seat_id"],
                                            project_id=turn["project_id"], attempt_id=turn["attempt_id"],
                                            relay=True, parent_turn=turn["id"], hop=turn["hop"] + 1, reply_to=to,
                                            delivery_id=f"relay:{turn['id']}:{destination}", conn=db)
            except BoardError as error:
                if error.status >= 500:
                    raise
                return {"cancelled": str(error)}
        result = _effect(db, sid, turn["id"], f"relay:{destination}", "relay", send)
        if result.get("ok") and not result.get("approval_pending"):
            signals.append(f"relay:{destination}")
    _turn_fields(db, sid, turn["id"], signals_json=store.dumps(list(dict.fromkeys(signals))))


def _promote(root, sid, seat, db, *, overrides=None, only_from=None):
    """Start the seat's next turn from the head of its queue. only_from: take nothing but that sender's messages."""
    queue = store.get_queue(root, sid, seat, conn=db)
    if only_from is not None:
        queue = list(itertools.takewhile(lambda item: item["from_seat"] == only_from, queue))
    group = coalescible_prefix(queue)
    if not group:
        return None
    first = group[0]
    context_keys = ("relay", "parent_turn", "reply_to", "eta_min", "hop")
    for index, item in enumerate(group[1:], 1):
        if any(first.get(key) != item.get(key) for key in context_keys):
            group = group[:index]
            break
    options = {name: first.get(name) for name in ("model", "effort", "fresh", "timeout_sec", "allow_prose",
                                                  "project_id", "attempt_id", "relay", "parent_turn", "retry_of",
                                                  "reply_to", "eta_min")}
    options.update({key: value for key, value in (overrides or {}).items() if value is not None})
    try:
        with inbox._action_unit(db):
            result = store.admit_turn(root, sid, seat, re_seq=first["seq"], from_seat=first["from_seat"],
                                      hop=first.get("hop") or 0, allow_approval_bypass=True, conn=db, **options)
    except BoardError as error:
        if error.status >= 500:
            raise
        return None
    if not result.get("turn"):
        raise BoardError("idle seat could not claim its queue", 500)
    child = result["turn"]["id"]
    _turn_fields(db, sid, child, drained_json=store.dumps([item["seq"] for item in group if item["seq"] is not None]))
    for item in group:
        db.execute("DELETE FROM turn_queue WHERE session_id=? AND id=?", (sid, item["id"]))
        db.execute("UPDATE deliveries SET status='admitted',target_turn_id=?,target_queue_id=NULL "
                   "WHERE session_id=? AND target_queue_id=?", (child, sid, item["id"]))
        _update_entry_delivery(db, sid, item["seq"], "admitted")
    return child


def _finish_turn(sid, turn, plan, db):
    tid = turn["id"]
    status = "stopped" if turn["stop_requested"] else plan["status"]
    signals = list(dict.fromkeys([*(turn["signals"] or []), *(["stopped"] if status == "stopped" else [])]))
    late_stop = status == "stopped" and plan["status"] != "stopped"
    plan["status"] = status
    if late_stop:
        plan["error"] = "stopped"
    _apply_verdict(plan)
    delivery = plan["effective_delivery_status"]
    if late_stop and turn["reply_seq"] is not None:
        reply = _queue_entry(db, sid, turn["reply_seq"])
        data = {**reply["data"], **plan["data"], "status": status, "error": "stopped",
                "delivery_status": delivery, "signals": signals}
        db.execute("UPDATE entries SET text=?,data_json=?,updated_at=? WHERE session_id=? AND seq=?",
                   (plan["text"], store.dumps(data), now_iso(), sid, turn["reply_seq"]))
        _extend_turn(db, sid, tid, reproject_reply=True)
    _turn_fields(db, sid, tid, status=status, error_text="stopped" if status == "stopped" else turn["error_text"],
                 signals_json=store.dumps(signals), delivery_status=delivery, frozen_outcome_json=store.dumps(plan))
    verdict = {key: plan[key] for key in ("claimed_receipt_status", "process_exit_code", "effective_delivery_status")}
    _extend_turn(db, sid, tid, **verdict)


def _promote_concurrency(root, sid, db):
    promoted = []
    if _session(db, sid)["status"] != "active":
        return promoted
    rows = db.execute(
        "SELECT DISTINCT q.seat_id FROM turn_queue q JOIN seats s ON s.session_id=q.session_id AND s.id=q.seat_id "
        "WHERE q.session_id=? AND q.blocked_reason='concurrency_limit' AND s.running_turn IS NULL ORDER BY q.id",
        (sid,),
    ).fetchall()
    for (other,) in rows:
        if pid := _promote(root, sid, other, db):
            promoted.append(pid)
    return promoted


def _promote_person(root, sid, db):
    """Start a turn on every idle seat whose queue opens with what the person sent. Their own words never wait for
    someone to press "carry on"; what other seats queued behind a stop still does."""
    if _session(db, sid)["status"] != "active":
        return []
    rows = db.execute(
        "SELECT DISTINCT q.seat_id FROM turn_queue q JOIN seats s ON s.session_id=q.session_id AND s.id=q.seat_id "
        "WHERE q.session_id=? AND q.from_seat=? AND q.blocked_reason IS NULL AND s.running_turn IS NULL ORDER BY q.id",
        (sid, HUMAN),
    ).fetchall()
    return [tid for (seat,) in rows if (tid := _promote(root, sid, seat, db, only_from=HUMAN))]


def _next_step(root, sid, turn, plan, db):
    tid, seat_id, status = turn["id"], turn["seat_id"], turn["status"]
    released = db.execute("UPDATE seats SET running_turn=NULL WHERE session_id=? AND id=? AND running_turn=?",
                          (sid, seat_id, tid)).rowcount
    child = None
    extra_turns = []
    check_nudge = plan.get("check_nudge")
    returned = False
    # A turn the person stopped does not carry on with what other seats queued for this seat: stopping means
    # "hold on". What the person themself has queued is the opposite: it is what they stopped the turn for.
    waiting = store.get_queue(root, sid, seat_id, conn=db)
    carry_on = status != "stopped" or bool(waiting and waiting[0]["from_seat"] == HUMAN)
    only_from = HUMAN if status == "stopped" else None
    if released and carry_on and _session(db, sid)["status"] == "active":
        if nudge := check_nudge or plan["nudge"]:
            try:
                with inbox._action_unit(db):
                    result = store.admit_turn(root, sid, seat_id, text=nudge, from_seat=plan["policy"].get("sender"),
                                              re_seq=turn["reply_seq"], project_id=turn["project_id"],
                                              attempt_id=turn["attempt_id"], retry_of=tid, reply_to=plan["to"],
                                              parent_turn=turn["parent_turn"], hop=turn["hop"],
                                              allow_approval_bypass=bool(check_nudge), conn=db)
                    child = (result.get("turn") or {}).get("id")
                    returned = bool(check_nudge and result.get("ok"))
            except BoardError as error:
                if error.status >= 500:
                    raise
        if child is None:
            child = _promote(root, sid, seat_id, db, only_from=only_from)
        extra_turns = _promote_concurrency(root, sid, db)
        if extra_turns:
            _extend_turn(db, sid, tid, concurrency_turns=extra_turns)
    if check_nudge and status == "done":
        signal = "checks_returned" if returned else "checks_failed"
        turn["signals"] = [*(turn["signals"] or []), signal]
        plan["signals"].append(signal)
        if returned:
            plan["data"]["checks_returned"] = True
        _turn_fields(db, sid, tid, signals_json=store.dumps(turn["signals"]), frozen_outcome_json=store.dumps(plan))
        if turn["reply_seq"] is not None:
            reply = _queue_entry(db, sid, turn["reply_seq"])
            data = {**reply["data"], **plan["data"], "signals": turn["signals"]}
            db.execute("UPDATE entries SET data_json=?, updated_at=? WHERE session_id=? AND seq=?",
                       (store.dumps(data), now_iso(), sid, turn["reply_seq"]))
            _extend_turn(db, sid, tid, reproject_reply=True)
    _add_live(db, sid, tid, seat_id, "end", status, {"status": status, "exit_code": plan["rc"],
              "reply_seq": turn["reply_seq"], "delivery_status": turn["delivery_status"], "signals": turn["signals"],
              **{key: plan[key] for key in ("claimed_receipt_status", "process_exit_code", "effective_delivery_status")},
              **({"next_turn": child} if child else {})})
    return child


_STEPS = dict(zip(SETTLE_STEPS, (_reply_step, _marker_step, _acts_step, _requeue_step, _turn_end_step,
                                 _relay_step, _next_step), strict=True))


def _project_end(root, sid, tid):
    if store.get_turn(root, sid, tid).get("reproject_reply"):
        directory = config.session_dir(root, sid)
        with store._projection_lock(directory / ".projection.lock"):
            with store._read_snapshot(root) as db:
                entries = store._select_all(db, "SELECT * FROM entries WHERE session_id=? ORDER BY seq", sid)
            config.atomic_write(directory / "log.jsonl", "".join(
                store.dumps(store._entry_view(entry, include_state=False)) + "\n" for entry in entries).encode("utf-8"))
    _sync_live(root, sid, tid)
    with store.write_transaction(root) as db:
        _extend_turn(db, sid, tid, end_projected=True, reproject_reply=None)


def _notify_engine(root, sid, tid, db):
    result = engine.on_turn_finished(root, sid, tid, conn=db)
    children = [admission["turn"]["id"] for admission in (result or {}).get("fired", []) if admission.get("turn")]
    _extend_turn(db, sid, tid, engine_notified=True, **({"engine_turns": children} if children else {}))
    plan = store.get_turn(root, sid, tid, conn=db)["frozen_outcome"]
    if plan and plan.pop("gate_run", None):
        _turn_fields(db, sid, tid, frozen_outcome_json=store.dumps(plan))


def settle(hub_dir, session_id, turn_id, outcome=None, *, roots=()):
    """Freeze once and replay each committed step by its transaction key."""
    root, sid, tid = config.hub(hub_dir), session_id, turn_id
    if outcome is not None:
        with store._projection_lock(config.turn_dir(root, sid, tid) / ".freeze.lock"):
            _freeze(root, sid, tid, outcome, roots)
    def apply(name, db):
        turn = store.get_turn(root, sid, tid, conn=db)
        _effect(db, sid, tid, f"step:{name}", name,
                lambda: _STEPS[name](root, sid, turn, turn["frozen_outcome"], db))
        store._defer_projection(db, root, sid)

    for name in ("reply", "markers"):
        with store.write_transaction(root) as db:
            turn = store.get_turn(root, sid, tid, conn=db)
            if turn["status"] != "settling":
                break
            apply(name, db)
    with store.write_transaction(root) as db:
        turn = store.get_turn(root, sid, tid, conn=db)
        if turn["status"] == "settling":
            # Commit the checkpoint and all successor admissions together. The engine
            # needs the terminal status, but the seat stays occupied until promotion.
            for name in ("acts", "requeue", "turn_end"):
                apply(name, db)
            turn = store.get_turn(root, sid, tid, conn=db)
            _finish_turn(sid, turn, turn["frozen_outcome"], db)
            _notify_engine(root, sid, tid, db)
            turn = store.get_turn(root, sid, tid, conn=db)
            _acts_step(root, sid, turn, turn["frozen_outcome"], db, closing_projects=True)
            # Settle the retry before relaying a failed check so a refused retry still wakes the dispatcher.
            for name in (("next", "relay") if turn["frozen_outcome"].get("check_nudge") else ("relay", "next")):
                apply(name, db)
        elif turn["frozen_outcome"] is not None and turn["status"] not in INFLIGHT and not turn.get("engine_notified"):
            _notify_engine(root, sid, tid, db)
    turn = store.get_turn(root, sid, tid)
    if turn["frozen_outcome"] is not None and turn["status"] not in INFLIGHT:
        if not turn.get("end_projected"):
            _project_end(root, sid, tid)
        with closing(store.connect(root)) as db:
            next_row = db.execute("SELECT result_json FROM settle_effects WHERE session_id=? AND turn_id=? "
                                  "AND effect_key='step:next'", (sid, tid)).fetchone()
            child = json.loads(next_row[0]) if next_row else None
            children = [row[0] for row in db.execute(
                "SELECT id FROM turns WHERE session_id=? AND parent_turn=? AND status='queued'", (sid, tid))]
            stop_actions = [json.loads(row[0]) for row in db.execute(
                "SELECT result_json FROM settle_effects WHERE session_id=? AND turn_id=? AND effect_key LIKE 'act:%'",
                (sid, tid))]
        act_children = []
        for action in stop_actions:
            admitted = (action or {}).get("turn") or {}
            child_turn = admitted.get("turn") or admitted
            if child_turn.get("id"):
                act_children.append(child_turn["id"])
        for target in dict.fromkeys([*children, *act_children, *(turn.get("engine_turns") or []),
                                     *(turn.get("concurrency_turns") or []), *([child] if child else [])]):
            spawn_runner(root, sid, target)
        for action in stop_actions:
            for target in (action or {}).get("stopped", []):
                if target != tid:
                    _finish_stop(root, sid, target)
        turn = store.get_turn(root, sid, tid)
    return turn



def spawn_runner(hub_dir, session_id, turn_id):
    """Start the detached owner of an admitted turn under the shared launch lock."""
    root, sid, tid = config.hub(hub_dir), session_id, turn_id
    td = config.turn_dir(root, sid, tid)
    with _launch_lock(root, sid):
        turn = store.get_turn(root, sid, tid)
        if turn["status"] != "queued" or turn["stop_requested"] or _identity_alive(turn, "runner"):
            return None
        config.native_path(td).mkdir(parents=True, exist_ok=True)
        with config.native_path(td / "runner.log").open("ab") as log:
            process = subprocess.Popen([sys.executable, "-B", "-m", "ameharness.runner", str(root), sid, tid],
                                       cwd=config.ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       creationflags=(subprocess.DETACHED_PROCESS if os.name == "nt" else 0),
                                       start_new_session=os.name != "nt")
        identity = _child_identity(process)
        with store.write_transaction(root) as db:
            _turn_fields(db, sid, tid, runner_pid=process.pid, runner_ctime=identity)
        return process.pid


def spawn_admitted(hub_dir, session_id, admission):
    if turn := (admission or {}).get("turn"):
        return spawn_runner(hub_dir, session_id, turn["id"])
    return None


def request_stop(hub_dir, session_id, seat_id=None, turn_id=None, *, conn=None):
    sid = session_id
    with store.write_transaction(hub_dir, conn=conn) as db:
        if turn_id is None and seat_id is not None:
            seat = _seat(db, sid, seat_id)
            turn_id = seat["running_turn"] if seat else None
        if turn_id is None:
            return []
        updated = db.execute(f"UPDATE turns SET stop_requested=1 WHERE session_id=? AND id=? "
                             f"AND status IN ({INFLIGHT_SQL})", (sid, turn_id, *INFLIGHT)).rowcount
        if updated:
            mcp_bridge.revoke_turn_token(hub_dir, session_id=sid, turn_id=turn_id, conn=db)
            store._defer_projection(db, hub_dir, sid)
        return [turn_id] if updated else []


def _reclaim(root, sid, tid):
    """Take over a dead or pre-launch stopped owner after its exact harness has exited."""
    with _launch_lock(root, sid):
        turn = store.get_turn(root, sid, tid)
        status = turn["status"]
        if status == "settling":
            return "settle", turn
        if status not in INFLIGHT:
            return None, turn
        if status == "queued" and not turn["stop_requested"]:
            return "spawn", turn
        if status != "queued" and _identity_alive(turn, "runner"):
            return None, turn
        if _identity_alive(turn, "harness"):
            return None, turn
        prior = turn.get("recovering")
        if prior and workspace.pid_alive(prior["pid"], prior["ctime"]):
            return None, turn
        pid = os.getpid()
        identity = workspace.process_create_time(pid)
        with store.write_transaction(root) as db:
            _turn_fields(db, sid, tid, status="starting")
            _extend_turn(db, sid, tid, recovering={"pid": pid, "ctime": identity})
        return "orphan", turn


def _settle_orphan(root, sid, turn):
    stopped = bool(turn["stop_requested"])
    outcome = _outcome("stopped" if stopped else "failed", "stopped" if stopped else "orphaned")
    try:
        settle(root, sid, turn["id"], {**outcome, "orphan": True})
    finally:
        with store.write_transaction(root) as db:
            _extend_turn(db, sid, turn["id"], recovering=None)


def _finish_stop(hub_dir, sid, tid):
    root = config.hub(hub_dir)
    turn = store.get_turn(root, sid, tid)
    killed = _kill_tree(turn["harness_pid"], turn["harness_ctime"]) if turn["stop_requested"] else False
    action, turn = _reclaim(root, sid, tid)
    if action == "settle":
        settle(root, sid, tid)
    elif action == "orphan":
        _settle_orphan(root, sid, turn)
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
            db.executemany("UPDATE turns SET stop_requested=1 WHERE session_id=? AND id=?", [(sid, tid) for tid in ids])
            for tid in ids:
                mcp_bridge.revoke_turn_token(root, session_id=sid, turn_id=tid, conn=db)
            if clear_queues:
                db.execute("UPDATE deliveries SET status='cancelled',target_queue_id=NULL "
                           "WHERE session_id=? AND target_queue_id IS NOT NULL", (sid,))
                db.execute("UPDATE entries SET state='cancelled',updated_at=? WHERE session_id=? AND kind='msg' "
                           "AND seq IN (SELECT seq FROM turn_queue WHERE session_id=?) AND state IN ('queued','written')",
                           (now_iso(), sid, sid))
                db.execute("DELETE FROM turn_queue WHERE session_id=?", (sid,))
            store._defer_projection(db, root, sid)
    for tid in ids:
        _finish_stop(root, sid, tid)
    pending = [tid for tid in ids if store.get_turn(root, sid, tid)["status"] in INFLIGHT]
    return {"stopped": [tid for tid in ids if tid not in pending], "pending": pending}


def recover(hub_dir, session_id):
    """Finish frozen settlements, reap orphan harnesses and start unlaunched admissions."""
    root, sid = config.hub(hub_dir), session_id
    _guard_pending_cli_wait(root, sid)
    with closing(store.connect(root)) as db:
        ids = [row[0] for row in db.execute(
            f"SELECT id FROM turns WHERE session_id=? AND (status IN ({INFLIGHT_SQL}) OR "
            "(frozen_outcome_json IS NOT NULL AND (COALESCE(json_extract(extra_json,'$.end_projected'),0)=0 "
            "OR COALESCE(json_extract(extra_json,'$.engine_notified'),0)=0))) "
            "ORDER BY turn_num", (sid, *INFLIGHT))]
    recovered = []
    for tid in ids:
        turn = store.get_turn(root, sid, tid)
        if turn["status"] not in INFLIGHT:
            settle(root, sid, tid)
            recovered.append(tid)
            continue
        if turn["stop_requested"] or not _identity_alive(turn, "runner"):
            _kill_tree(turn["harness_pid"], turn["harness_ctime"])
        action, turn = _reclaim(root, sid, tid)
        if action == "settle":
            settle(root, sid, tid)
        elif action == "orphan":
            _settle_orphan(root, sid, turn)
        elif action == "spawn":
            if spawn_runner(root, sid, tid) is None:
                continue
        else:
            continue
        recovered.append(tid)
    with store.write_transaction(root) as db:
        waiting_turns = [*_promote_concurrency(root, sid, db), *_promote_person(root, sid, db)]
    for target in waiting_turns:
        if spawn_runner(root, sid, target) is not None:
            recovered.append(target)
    return recovered


def _guard_pending_cli_wait(root, sid):
    # The CLI's busy-seat --wait path calls recover while waiting for admission.
    caller = os.environ.get("HARNESS_BOARD_TURN")
    if not caller or os.environ.get("HARNESS_BOARD_SESSION") != sid or "--wait" not in sys.argv[1:]:
        return
    blocked = None
    with store.write_transaction(root) as db:
        deliveries = store._select_all(db, """
            SELECT d.delivery_id, d.result_json, d.target_queue_id, t.id AS active_turn
            FROM deliveries d LEFT JOIN turns t ON d.session_id=t.session_id AND d.target_turn_id=t.id
            WHERE d.session_id=? AND d.delivery_id LIKE 'cli:%'
              AND (d.status='queued' OR t.status='waiting_workspace')
            """, sid)
        for delivery in deliveries:
            result = delivery["result"]
            item = result.get("queued_item") or result.get("turn") or {}
            if item.get("parent_turn") != caller:
                continue
            try:
                _guard_seat_wait(root, sid, db, caller, item["seat_id"])
            except BoardError as error:
                if not error.extra.get("waiting_on"):
                    raise
                blocked = error
                if queue_id := delivery["target_queue_id"]:
                    db.execute("DELETE FROM turn_queue WHERE session_id=? AND id=?", (sid, queue_id))
                    db.execute("UPDATE deliveries SET status='cancelled',target_queue_id=NULL "
                               "WHERE session_id=? AND delivery_id=?", (sid, delivery["delivery_id"]))
                    _update_entry_delivery(db, sid, item["seq"], "cancelled")
                    store._defer_projection(db, root, sid)
                elif tid := delivery["active_turn"]:
                    request_stop(root, sid, turn_id=tid, conn=db)
    if blocked is not None:
        raise blocked


if __name__ == "__main__":
    # A turn's owner loads the whole kernel before it starts, so the code it ends on is the code it began with even
    # when the kernel's files are replaced while the turn runs (some modules are otherwise loaded at first use).
    import importlib
    import pkgutil
    for module in pkgutil.iter_modules(sys.modules[__package__].__path__):
        importlib.import_module(f"{__package__}.{module.name}")
    execute_turn(*sys.argv[1:], synchronous=False)

