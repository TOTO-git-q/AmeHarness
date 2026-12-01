"""Run a seat's CLI and settle its outcome through the SQLite board."""

import argparse
from contextlib import closing, nullcontext, suppress
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from uuid import uuid4

from . import adapters, config, engine, inbox, markers, mcp_bridge, prompt, receipt, store, workspace, worktrees
from .contracts import BoardError, HUMAN, INFLIGHT, INFLIGHT_SQL, coalescible_prefix, now_iso

SETTLE_STEPS = ("reply", "markers", "acts", "requeue", "turn_end", "relay", "next")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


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
            return subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                                  creationflags=_NO_WINDOW, timeout=10).returncode == 0
        group = os.getpgid(pid)
        if group == pid and group != os.getpgrp():
            os.killpg(group, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def _add_live(db, sid, tid, seat_id, ev, text="", data=None):
    number = db.execute("SELECT COALESCE(MAX(i),0)+1 FROM turn_live_events WHERE session_id=? AND turn_id=?",
                        (sid, tid)).fetchone()[0]
    db.execute("INSERT INTO turn_live_events (session_id,turn_id,i,ts,seat_id,ev,text,data_json) VALUES (?,?,?,?,?,?,?,?)",
               (sid, tid, number, now_iso(), seat_id, ev, str(text or ""), store.dumps(data or {})))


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


def _stream(argv, cwd, env, stdin_bytes, td, timeout, on_line, on_start, live_in=None, *,
            should_stop=lambda: False, launch_lock=None):
    """Tee raw output while feeding stdin. Return (exit code, timed out, stopped)."""
    stdout_path = config.native_path(td / "events.jsonl")
    stderr_path = config.native_path(td / "stderr.log")
    with launch_lock if launch_lock is not None else nullcontext():
        if should_stop():
            return None, False, True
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
        except (OSError, ValueError):
            pass

    def pump(source, path, callback=None):
        with source, path.open("ab") as target:
            for raw in iter(source.readline, b""):
                target.write(raw)
                target.flush()
                if callback is not None and not abort.is_set():
                    if callback(raw.decode("utf-8", "replace").rstrip("\r\n")) == "abort":
                        abort.set()

    def worker(work, *args):
        try:
            work(*args)
        except Exception as error:
            faults.append(error)
            abort.set()

    threads = [threading.Thread(target=worker, args=args, daemon=True) for args in (
        (feed,), (pump, process.stdout, stdout_path, on_line), (pump, process.stderr, stderr_path))]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + float(timeout) if timeout is not None else math.inf
    stopped = timed_out = False
    try:
        while process.poll() is None:
            stopped = should_stop()
            timed_out = not stopped and time.monotonic() >= deadline
            if stopped or timed_out or abort.is_set():
                if not _kill_tree(process.pid, identity):
                    process.kill()
                break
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
    private = {"HARNESS_MCP_TOKEN", "HARNESS_MCP_TURN_TOKEN", "HARNESS_MCP_URL", "HARNESS_BOARD_TOKEN"}
    env = {key: value for key, value in env.items() if key.upper() not in private}
    scratch = td / "scratch" / "tmp"
    config.native_path(scratch).mkdir(parents=True, exist_ok=True)
    for key in ("TMP", "TEMP", "TMPDIR"):
        if key not in overrides:
            env[key] = str(scratch)
    env.update(HARNESS_BOARD_SESSION=sid, HARNESS_BOARD_SEAT=seat["id"], HARNESS_BOARD_TURN=tid,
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
    server = config.read_json(config.native_path(root / "server.json"), {}) or {}
    port = server.get("port")
    url = f"http://127.0.0.1:{port}/api/mcp/{token}" if type(port) is int and 0 < port < 65536 else ""
    board_token = ""
    with suppress(OSError):
        board_token = config.native_path(root / ".hb_token").read_text(encoding="ascii").strip()
    env.update(HARNESS_MCP_TOKEN=token, HARNESS_MCP_TURN_TOKEN=token, HARNESS_MCP_URL=url,
               HARNESS_BOARD_TOKEN=board_token)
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
        self.finals = 0
        self.template = prompt.kit_text(root, "prompt.inject.md")
        self.formats = prompt.formats_of(session, root)

    def _claim(self):
        with store.write_transaction(self.root) as db:
            turn = store.get_turn(self.root, self.sid, self.tid, conn=db)
            if turn["stop_requested"] or turn["status"] != "running" or self.closed.is_set():
                self.closed.set()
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
                    or any(item.get(key) != turn.get(key) for key in ("project_id", "attempt_id"))):
                return None
            entry = _queue_entry(db, self.sid, item["seq"])
            if not entry or entry.get("refs"):
                return None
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
            pending[ev] = True
            if pending["consumed"]:
                pending["state"] = "consumed"
            elif pending["written"]:
                pending["state"] = "written"
            _turn_fields(db, self.sid, self.tid, injected_json=store.dumps(rows))
            if db.execute("SELECT 1 FROM turn_queue WHERE session_id=? AND id=?",
                          (self.sid, pending["id"])).fetchone():
                _update_entry_delivery(db, self.sid, pending["seq"], "injected" if pending["consumed"] else "written")
            _add_live(db, self.sid, self.tid, turn["seat_id"], "inject", "",
                      {"seq": pending["seq"], "state": ev})
            store._defer_projection(db, self.root, self.sid)
        _sync_live(self.root, self.sid, self.tid)

    def run(self, process):
        while not self.closed.is_set() and process.poll() is None:
            if claimed := self._claim():
                queue_id, entry = claimed
                text = prompt.render_template(self.template, {"new": prompt.render_entry(
                    entry, self.turn["cwd"], self.formats)}, ("new",))
                process.stdin.write(adapters.stdin_payload(self.adapter, text))
                process.stdin.flush()
                self._record("written", queue_id=queue_id)
            else:
                self.closed.wait(0.08)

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
        self.closed.set()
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


def _lease_mode(turn, seat, ad):
    lease = seat.get("lease") or {}
    fork = seat.get("forked_from") or {}
    if not turn["fresh"]:
        if lease.get("handle") and ad.get("resume") and lease.get("harness") in (None, seat["harness"]):
            return "resume", lease["handle"]
        if (fork.get("handle") and ad.get("fork") and not lease and not seat.get("past_leases")
                and fork.get("harness") in (None, seat["harness"])):
            return "fork", fork["handle"]
    return "new", None


def _run_attempt(root, sid, turn, session, seat, ad, scope, mode, handle, stopped):
    tid = turn["id"]
    td = config.turn_dir(root, sid, tid)
    seat_id = seat["id"]
    cwd = turn["cwd"]
    rmode = turn["receipt_mode"]
    with store._read_snapshot(root) as db:
        withheld = {item["seq"] for item in store.get_queue(root, sid, seat_id, conn=db)}
        rows = [row for row in store.get_log(root, sid, conn=db) if row["seq"] not in withheld]
        seats = [store.row_dict(row) for row in db.execute("SELECT * FROM seats WHERE session_id=? ORDER BY id", (sid,))]
    triggers = [turn["trigger_seq"], *(turn.get("drained") or [])]
    prompt_seat = {**seat, "cwd": cwd, "worktree_dir": None}
    text, cursor, notes, images = prompt.build_prompt(root, sid, prompt_seat, mode, rows=rows, seats=seats, receipt=rmode,
                                                     trigger_seqs=triggers, session=session, adapter=ad,
                                                     meta_brief=turn.get("meta_brief"))
    config.atomic_write(td / "prompt.md", text.encode("utf-8"))
    env = _extra_environment(root, sid, tid, seat, ad, td)
    mcp_args = _turn_mcp(root, sid, turn, seat, ad, td, env)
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
        _extend_turn(db, sid, tid, mode=mode, argv=argv, trigger_reason=turn.get("trigger_reason") or mode)
    parser = adapters.make_parser(ad)
    live_input = _LiveInput(root, sid, turn, session, ad) if ad.get("live_input") and ad.get("stdin_json") else None
    finals, chunks, errors, evidence = [], [], [], {}
    usage = reported_handle = native = None
    wrote = terminal_error = lost = acted = False

    def consume(events):
        nonlocal usage, reported_handle, native, wrote, terminal_error, lost, acted
        for ev, value, data in events:
            data = data or {}
            if adapters.is_write_event((ev, value, data), ad):
                wrote = True
            if ev == "handle":
                reported_handle = value
                if mode == "resume" and ad.get("resume_handle_check") and value not in (handle, new_handle):
                    lost = True
                    return "abort"
            elif ev == "final":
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
                    live_input.closed.set()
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
                if usage is None or usage.get("scope") != "turn" or data.get("scope") == "turn":
                    usage = data
            elif ev == "quota":
                adapters.record_stream_quota(root, turn["harness"], (ev, value, data))
            acted |= ev in ("tool", "tool_end", "file", "final") or ev == "text" and not data.get("raw")
            if ev in ("text", "thinking", "tool", "tool_end", "file", "usage"):
                if rmode != "json" or ev in ("file", "usage"):
                    limit = int(config.dflt("turn", "live_tool_chars", 200, hub_dir=root) or 200)
                    _live(root, sid, turn, ev, value[:limit] if ev in ("tool", "tool_end") else value, data)
        return None

    def on_line(line):
        # Some adapters can carry explicit acknowledgments in an otherwise opaque wire event.
        if live_input and line.startswith("{"):
            with suppress(ValueError):
                wire = json.loads(line)
                if isinstance(wire, dict) and (wire.get("event") or wire.get("type")) == "input_consumed":
                    live_input.acknowledge(wire.get("input_consumed") or wire)
        return consume(parser.feed_line(line))

    def on_start(process, identity):
        with store.write_transaction(root) as db:
            _turn_fields(db, sid, tid, status="running", harness_pid=process.pid, harness_ctime=identity)
            _add_live(db, sid, tid, seat_id, "start", mode, {"pid": process.pid})
            store._defer_projection(db, root, sid)
        _sync_live(root, sid, tid)

    timeout = turn.get("timeout_sec")
    if timeout is None:
        timeout = seat.get("timeout_sec") or ad.get("timeout_sec") or config.dflt("turn", "timeout_sec", hub_dir=root)
    err_path = config.native_path(td / "stderr.log")
    err_offset = err_path.stat().st_size if err_path.exists() else 0
    rc, timed_out, was_stopped = _stream(argv, cwd, env, adapters.stdin_payload(ad, text), td, timeout,
                                         on_line, on_start, live_input, should_stop=stopped,
                                         launch_lock=_launch_lock(root, sid))
    consume(parser.finish())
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
        lease = {"handle": reported_handle or new_handle or handle, "cursor": cursor, "harness": seat["harness"],
                 "born": (old.get("born") if mode == "resume" else None) or now_iso(),
                 "turns": (old.get("turns", 0) if mode == "resume" else 0) + 1, "mode": mode,
                 "seen": old.get("seen", []) if mode == "resume" else []}
    return {"status": status, "rc": rc, "reply": raw, "usage": usage, "signals": list(dict.fromkeys(notes)),
            "error": error, "lease": lease, "native": native, "lost": lost, "evidence": evidence, "wrote": wrote}


def _probe(root, sid, turn, scope, exclusive, attempt=None):
    attempt = attempt or {}
    for _ in range(3):
        result = workspace.probe(root, sid, cause="turn" if attempt else "baseline", turn_id=turn["id"] if attempt else None,
                                 seat_id=turn["seat_id"] if attempt else None, own=scope,
                                 evidence=attempt.get("evidence"), adapter_wrote=attempt.get("wrote", False),
                                 exclusive_scope=exclusive)
        if not result or not result.get("stale"):
            return [step["n"] for step in (result or {}).get("steps", [])]
    raise BoardError("workspace manifest changed during probe", 409)


def _outcome(status, error):
    return {"status": status, "rc": None, "reply": "", "usage": None, "signals": [error], "error": error}


def execute_turn(hub_dir, session_id, turn_id):
    """Claim and run a Wave A admitted turn exactly once."""
    root, sid, tid = config.hub(hub_dir), session_id, turn_id
    td = config.turn_dir(root, sid, tid)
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

    scope, result = [], None
    try:
        if stopped():
            result = _outcome("stopped", "stopped")
        elif not seat or session["status"] != "active":
            result = _outcome("failed", "session or seat unavailable")
        else:
            adapter = adapters.get_adapter(turn["harness"], root)
            cwd = worktrees.prepare(root, sid, seat, session["cwd"])
            scope = [cwd, *(os.path.join(cwd, path) for path in seat.get("add_dirs") or [])]
            mode = receipt.receipt_mode(session, seat, turn["allow_prose"], hub_dir=root)
            with store.write_transaction(root) as db:
                _turn_fields(db, sid, tid, receipt_mode=mode, cwd=cwd, probe_scope_json=store.dumps(scope))
            turn.update(cwd=cwd, receipt_mode=mode)
            config.native_path(td / "out").mkdir(parents=True, exist_ok=True)
            exclusive = bool(seat.get("worktree_enabled")) or adapters.needs_ws_lock(adapter, seat)
            if exclusive:
                while not stopped():
                    lock = workspace.acquire_workspace_lock(root, sid, tid, seat["id"], cwd, scope[1:], pid, identity)
                    with store.write_transaction(root) as db:
                        _turn_fields(db, sid, tid, status="starting" if lock["acquired"] else "waiting_workspace",
                                     waiting_on_json=store.dumps(lock["waiting_on"]))
                    if lock["acquired"]:
                        break
                    time.sleep(0.15)
            if stopped():
                result = _outcome("stopped", "stopped")
            else:
                _probe(root, sid, turn, scope, exclusive)
                cli_mode, handle = _lease_mode(turn, seat, adapter)
                result = _run_attempt(root, sid, turn, session, seat, adapter, scope, cli_mode, handle, stopped)
                if result["lost"] and cli_mode != "new" and not stopped():
                    result = _run_attempt(root, sid, turn, session, seat, adapter, scope, "new", None, stopped)
                    result["signals"].append("resume_lost")
                steps = _probe(root, sid, turn, scope, exclusive, result)
                result["steps"] = steps
    except Exception as error:
        details = str(error)
        if turn.get("receipt_mode") == "json":
            with config.native_path(td / "stderr.log").open("ab") as stream:
                stream.write(f"[board] {type(error).__name__}: {details}\n".encode("utf-8", "replace"))
            details = "adapter failed"
        if result is None:
            result = _outcome("failed", details)
        else:
            result.update(status="failed", error=details)
    return settle(root, sid, tid, result, roots=scope)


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
    marks, acts, problems = [], [], []
    if turn.get("receipt_mode") and not outcome.get("orphan"):
        try:
            text, data = receipt.receipt_close(root, sid, turn, outcome["status"], text, rc=outcome["rc"],
                                               usage=outcome["usage"], ended=ended, pin=pin,
                                               native=outcome.get("native"), roots=roots)
        except (OSError, ValueError, BoardError, TypeError, KeyError, RecursionError) as error:
            status = "invalid_receipt" if outcome["status"] == "done" else "no_receipt"
            text = "Receipt processing failed."
            data = {"receipt_mode": turn["receipt_mode"], "harness": turn["harness"], "untrusted": True,
                    "receipt": {"status": status, "reason": type(error).__name__, "files_changed": [],
                                "candidate_files": []}}
    elif not outcome.get("orphan"):
        specs = markers.marker_specs(session, include_acts=True, hub_dir=root)
        scanner = markers.MarkerScanner(specs)
        for name, body in scanner.block(text, collect_acts=True):
            if specs[name].get("act"):
                acts.append(body)
            else:
                marks.append(markers.marker_entry(name, body, turn["seat_id"], to, None, specs))
        problems = scanner.problems(text, set(policy.get("commands") or []))

    signals = list(dict.fromkeys(outcome["signals"]))
    if data.get("receipt_source") in ("mcp", "native"):
        signals = [name for name in signals if name != "no_reply"]
    status = outcome["status"]
    auto = session.get("auto_cfg") or {}
    nudge = None
    if status == "failed" and "denied" in signals and not turn["retry_of"]:
        nudge = (adapters.load_adapters(root).get(turn["harness"]) or {}).get("denied_retry")
    relay = [dest for dest in to if dest != turn["seat_id"] and dest in seats
             and not (seats[dest].get("auto_policy") or {}).get("no_relay")]
    if (not relay or nudge or outcome.get("orphan") or status not in ("done", "failed", "timeout")
            or (seats.get(turn["seat_id"], {}).get("auto_policy") or {}).get("no_relay")):
        relay = []
    elif not auto.get("relay") or turn["hop"] + 1 > int(auto.get("max_hops") or 0):
        signals.append("relay_held" if not auto.get("relay") else "relay_paused:max_hops")
        relay = []
    plan = {"status": status, "rc": outcome["rc"], "text": text, "data": data, "ended": ended, "to": to,
            "error": outcome["error"], "usage": outcome["usage"], "signals": signals, "marks": marks,
            "acts": acts, "problems": problems, "policy": policy, "actors": actors, "lease": outcome.get("lease"),
            "steps": outcome.get("steps", []), "orphan": bool(outcome.get("orphan")), "relay": relay, "nudge": nudge}
    with store.write_transaction(root) as db:
        current = store.get_turn(root, sid, tid, conn=db)
        if current["frozen_outcome"] is None and current["status"] in INFLIGHT:
            if current["stop_requested"]:
                plan.update(status="stopped", error="stopped")
            _turn_fields(db, sid, tid, status="settling", frozen_outcome_json=store.dumps(plan))
            store._defer_projection(db, root, sid)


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
        parser.add_argument("--re", type=int)
    if action in ("run", "stop", "wake"):
        parser.add_argument("--seat", required=action == "run")
    if action == "run":
        parser.add_argument("--model")
        parser.add_argument("--effort")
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
    if action in ("seat", "fork"):
        if action == "seat":
            parser.add_argument("seat_id", nargs="?")
        else:
            parser.add_argument("--seat", dest="source", required=True)
            parser.add_argument("--id", dest="seat_id", required=True)
        parser.add_argument("--json", dest="fields", type=json.loads)
        for key in ("harness", "label", "access", "preset", "model", "effort", "cwd", "scope", "receipt"):
            parser.add_argument("--" + key)
    if action == "wake":
        parser.add_argument("--in", dest="delay")
        parser.add_argument("--at")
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
    json_keys = {"mounts", "add_dirs", "mcp_tools", "capabilities", "env", "extra_args", "auto_policy"}
    keys = {"harness", "label", "access", "preset", "model", "effort", "cwd", "scope", "receipt", "tool_json_only"}
    seat_id = config.path_component(fields.pop("seat_id"))
    source = fields.pop("source", None)
    extra = fields.pop("fields", None)
    if extra is not None and (not isinstance(extra, dict) or extra.keys() - keys - json_keys):
        raise BoardError("unsupported seat fields")
    requested = {**(extra or {}), **{key: value for key, value in fields.items() if value is not None}}
    if "receipt" in requested:
        requested["receipt_override"] = requested.pop("receipt")
    if requested.get("cwd"):
        requested["cwd"] = os.path.join(turn["cwd"], requested["cwd"])
    prior = _seat(db, sid, seat_id)
    if action == "fork":
        original = _seat(db, sid, source)
        if not original or prior:
            raise BoardError("fork needs an existing source and unused seat id", 409)
        lease = original["lease"] or {}
        requested = {**{key: original[key] for key in keys | json_keys | {"receipt_override"} if key in original},
                     **requested, "forked_from": {"seat": source, "seq": lease.get("cursor"), "handle": lease.get("handle"),
                                                  "harness": original["harness"]},
                     "parent_seat": source}
    if prior:
        if prior["running_turn"] and "harness" in requested:
            raise BoardError("seat is busy", 409)
        columns = {key + "_json" if key in json_keys else key: store.dumps(value) if key in json_keys else value
                   for key, value in requested.items()}
        if columns:
            sql = ", ".join(f"{key}=?" for key in columns)
            db.execute(f"UPDATE seats SET {sql} WHERE session_id=? AND id=?", (*columns.values(), sid, seat_id))
        return {"seat": seat_id}
    harness = requested.pop("harness", None) or turn["harness"]
    store.add_seat(root, sid, seat_id, harness, conn=db, **requested)
    return {"seat": seat_id}


def _act_wake(root, sid, fields, db, turn, key):
    seat = fields.get("seat") or turn["seat_id"]
    if not _seat(db, sid, seat):
        raise BoardError("seat not found", 404)
    if fields["cancel"] is not None:
        return {"cancelled": db.execute("UPDATE wakes SET status='cancelled' WHERE session_id=? AND id=? AND status='pending'",
                                         (sid, fields["cancel"])).rowcount}
    now = time.time()
    delay, at = fields["delay"], fields["at"]
    if bool(delay) == bool(at):
        raise BoardError("wake needs either --in or --at")
    if delay:
        tokens = re.findall(r"(\d+(?:\.\d+)?)([smhd])", delay)
        if "".join(number + unit for number, unit in tokens) != delay:
            raise BoardError("invalid wake interval")
        units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
        fire = now + sum(float(number) * units[unit] for number, unit in tokens)
    else:
        moment = datetime.fromisoformat(at)
        fire = (moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)).timestamp()
    options = config.dflt("wake", fallback={}, hub_dir=root)
    pending = db.execute("SELECT COUNT(*) FROM wakes WHERE session_id=? AND seat_id=? AND status='pending'",
                         (sid, seat)).fetchone()[0]
    if fire < now + options.get("min_sec", 60) or pending >= options.get("max_pending", 3):
        raise BoardError("wake interval or pending limit is out of bounds")
    wake = db.execute("""INSERT INTO wakes (session_id,seat_id,project_id,attempt_id,fire_at,text,created_by,
                                            status,delivery_id,created_at) VALUES (?,?,?,?,?,?,?,'pending',?,?)""",
                      (sid, seat, turn["project_id"], turn["attempt_id"], fire, fields.get("text"), turn["seat_id"],
                       key, now_iso())).lastrowid
    return {"wake": wake}


def _apply_act(root, sid, turn, plan, command, body, db, key):
    action, fields = _act_arguments(command, body, plan["policy"], sid)
    if action in ("seat", "fork"):
        return _act_seat(root, sid, action, fields, db, turn)
    if action == "wake":
        return _act_wake(root, sid, fields, db, turn, key)
    if action == "run":
        fields.update(parent_turn=turn["id"], hop=turn["hop"] + 1, project_id=turn["project_id"],
                      attempt_id=turn["attempt_id"])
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
    data = {"turn": turn["id"], "status": status, "signals": plan["signals"], "usage": plan["usage"],
            "exit_code": plan["rc"], **plan["data"]}
    if plan["error"]:
        data["error"] = plan["error"]
    delivery = (data.get("receipt") or {}).get("status")
    if delivery is None or status == "stopped":
        delivery = "no_reply" if status == "done" and "no_reply" in plan["signals"] else status
    data["delivery_status"] = delivery
    entry = store.append_entry(root, sid, kind="msg", from_seat=turn["seat_id"], to=plan["to"],
                               re=turn["trigger_seq"], text=plan["text"], data=data, conn=db)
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


def _acts_step(root, sid, turn, plan, db):
    policy = plan["policy"]
    actor = turn["seat_id"] in plan["actors"]

    def note(reason, source, error="", status=""):
        template = (policy.get("words") or {}).get(reason) or "{source} ({error})"
        message = template.format(source=source, error=error, status=status)
        return store.append_entry(root, sid, kind="msg", from_seat=policy.get("sender") or HUMAN,
                                  to=[turn["seat_id"], HUMAN], re=turn["reply_seq"], text=message,
                                  data={"turn": turn["id"], "act_diagnostic": reason}, conn=db)["seq"]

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

    if actor:
        for index, (reason, source) in enumerate(plan["problems"]):
            _effect(db, sid, turn["id"], f"problem:{index}", "acts", lambda: note(reason, source))
    for index, (source, command, body) in enumerate(plan["acts"]):
        _effect(db, sid, turn["id"], f"act:{index}", "acts", lambda: apply(index, source, command, body))


def _requeue_step(root, sid, turn, plan, db):
    for item in turn["injected"] or []:
        if item["state"] == "consumed":
            db.execute("DELETE FROM turn_queue WHERE session_id=? AND id=?", (sid, item["id"]))
            db.execute("UPDATE deliveries SET status='consumed',target_queue_id=NULL,target_turn_id=? "
                       "WHERE session_id=? AND target_queue_id=?", (turn["id"], sid, item["id"]))
        elif db.execute("SELECT 1 FROM turn_queue WHERE session_id=? AND id=?", (sid, item["id"])).fetchone():
            _update_entry_delivery(db, sid, item["seq"], "queued")


def _turn_end_step(root, sid, turn, plan, db):
    lease = plan["lease"] if not turn["stop_requested"] else None
    seat = _seat(db, sid, turn["seat_id"])
    before = (seat or {}).get("lease")
    if lease and seat:
        lease["seen"] = list(dict.fromkeys([*lease.get("seen", []), *(
            item["seq"] for item in turn["injected"] or [] if item["state"] == "consumed")]))
        history = seat["past_leases"] or []
        if before and lease["mode"] != "resume":
            history = [*history, {**before, "ended": plan["ended"], "reason": "fresh"}]
        db.execute("UPDATE seats SET lease_json=?,past_leases_json=? WHERE session_id=? AND id=?",
                   (store.dumps(lease), store.dumps(history), sid, turn["seat_id"]))
    status = "stopped" if turn["stop_requested"] else plan["status"]
    signals = list(dict.fromkeys([*plan["signals"], *(["stopped"] if status == "stopped" else [])]))
    _turn_fields(db, sid, turn["id"], ended_at=plan["ended"], exit_code=plan["rc"], usage_json=store.dumps(plan["usage"]),
                 steps_json=store.dumps(plan["steps"]), waiting_on_json=None, lease_after_json=store.dumps(lease),
                 error_text="stopped" if status == "stopped" else plan["error"], signals_json=store.dumps(signals))
    workspace.release_workspace_lock(root, sid, turn["id"], conn=db)
    mcp_bridge.revoke_turn_token(root, session_id=sid, turn_id=turn["id"], conn=db)


def _relay_step(root, sid, turn, plan, db):
    signals = turn["signals"] or []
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


def _promote(root, sid, seat, db, *, overrides=None):
    group = coalescible_prefix(store.get_queue(root, sid, seat, conn=db))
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


def _next_step(root, sid, turn, plan, db):
    tid, seat_id = turn["id"], turn["seat_id"]
    status = "stopped" if turn["stop_requested"] else plan["status"]
    signals = list(dict.fromkeys([*(turn["signals"] or []), *(["stopped"] if status == "stopped" else [])]))
    delivery = "stopped" if status == "stopped" else turn["delivery_status"] or status
    _turn_fields(db, sid, tid, status=status, error_text="stopped" if status == "stopped" else turn["error_text"],
                 signals_json=store.dumps(signals), delivery_status=delivery)
    released = db.execute("UPDATE seats SET running_turn=NULL WHERE session_id=? AND id=? AND running_turn=?",
                          (sid, seat_id, tid)).rowcount
    child = None
    if released and status != "stopped" and _session(db, sid)["status"] == "active":
        if plan["nudge"]:
            try:
                with inbox._action_unit(db):
                    result = store.admit_turn(root, sid, seat_id, text=plan["nudge"], from_seat=plan["policy"].get("sender"),
                                              re_seq=turn["reply_seq"], project_id=turn["project_id"],
                                              attempt_id=turn["attempt_id"], retry_of=tid, reply_to=plan["to"],
                                              parent_turn=turn["parent_turn"], hop=turn["hop"], conn=db)
                    child = (result.get("turn") or {}).get("id")
            except BoardError as error:
                if error.status >= 500:
                    raise
        if child is None:
            child = _promote(root, sid, seat_id, db)
    _add_live(db, sid, tid, seat_id, "end", status, {"status": status, "exit_code": plan["rc"],
              "reply_seq": turn["reply_seq"], "delivery_status": delivery, "signals": signals,
              **({"next_turn": child} if child else {})})
    return child


_STEPS = dict(zip(SETTLE_STEPS, (_reply_step, _marker_step, _acts_step, _requeue_step, _turn_end_step,
                                 _relay_step, _next_step), strict=True))


def _project_end(root, sid, tid):
    _sync_live(root, sid, tid)
    with store.write_transaction(root) as db:
        _extend_turn(db, sid, tid, end_projected=True)


def _notify_engine(root, sid, tid):
    try:
        result = engine.on_turn_finished(root, sid, tid)
        for admission in (result or {}).get("fired", []):
            spawn_admitted(root, sid, admission)
        with store.write_transaction(root) as db:
            _extend_turn(db, sid, tid, engine_notified=True)
    except Exception as error:
        print(f"[runner] engine turn_end {sid}/{tid}: {error!r}", file=sys.stderr)


def settle(hub_dir, session_id, turn_id, outcome=None, *, roots=()):
    """Freeze once and replay each committed step by its transaction key."""
    root, sid, tid = config.hub(hub_dir), session_id, turn_id
    if outcome is not None:
        with store._projection_lock(config.turn_dir(root, sid, tid) / ".freeze.lock"):
            _freeze(root, sid, tid, outcome, roots)
    for name, handler in _STEPS.items():
        with store.write_transaction(root) as db:
            turn = store.get_turn(root, sid, tid, conn=db)
            if turn["status"] != "settling":
                break
            _effect(db, sid, tid, f"step:{name}", name, lambda: handler(root, sid, turn, turn["frozen_outcome"], db))
            store._defer_projection(db, root, sid)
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
        for target in dict.fromkeys([*children, *act_children, *([child] if child else [])]):
            spawn_runner(root, sid, target)
        for action in stop_actions:
            for target in (action or {}).get("stopped", []):
                if target != tid:
                    _finish_stop(root, sid, target)
        if not turn.get("engine_notified"):
            _notify_engine(root, sid, tid)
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
            process = subprocess.Popen([sys.executable, "-B", "-m", "harness.runner", str(root), sid, tid],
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
            if not turn.get("end_projected"):
                _project_end(root, sid, tid)
            if not turn.get("engine_notified"):
                _notify_engine(root, sid, tid)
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
    return recovered


if __name__ == "__main__":
    execute_turn(*sys.argv[1:])

