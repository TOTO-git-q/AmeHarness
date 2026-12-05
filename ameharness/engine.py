"""Deterministic heartbeat and read-only meta seats."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
from uuid import uuid4

from . import adapters, admission, config, mail, store, work
from .contracts import BoardError, HUB_RETRY, HUMAN, INFLIGHT, INFLIGHT_SQL, now_iso


_SYSTEM = "harness-engine"
_ROLES = {"curator": 7200, "critic": 14400}
_HOOK_OUTPUT_LIMIT = 64 * 1024
_SUCCESS = {"done", "completed", "finished", "ok"}


def _epoch(value=None):
    if value is None:
        return time.time()
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        value = (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("nonfinite timestamp")
    return value


def _stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="microseconds")


def _session(db, session_id):
    session = store._select_one(db, "SELECT * FROM sessions WHERE id=?", session_id)
    if session is None:
        raise BoardError("session not found", 404)
    return session


def _seat(db, session_id, seat_id):
    return store._select_one(db, "SELECT * FROM seats WHERE session_id=? AND id=?", session_id, seat_id)


def _meta_role(seat):
    if seat:
        role = seat.get("meta_role") or seat.get("preset")
        if role in _ROLES and (seat.get("auto_policy") or {}).get("meta"):
            return role
    return None


def _is_meta(seat):
    return bool(seat and (seat.get("auto_policy") or {}).get("meta"))


def _run_gate(command, cwd, timeout_sec, *, env=None):
    began = time.monotonic()
    result = _run_local_command(command, cwd, timeout_sec, env=env, shell=isinstance(command, str), tail=True)
    return {"cwd": cwd, "passed": result["ok"], "exit_code": result["exit_code"],
            "output": result.get("error") or result["output"], "timed_out": result["timed_out"],
            "seconds": round(time.monotonic() - began, 1)}


def _hook_paths(hub_dir):
    root = config.hub(hub_dir)
    return config.native_path(root / "health_hooks.json"), root / "health_hooks.lock"


def _normalize_hook(hook):
    if not isinstance(hook, dict):
        raise BoardError("health hook must be an object")
    identity = config.path_component(hook.get("id"))
    argv = hook.get("argv")
    if (not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) or "\0" in arg for arg in argv) or not argv[0].strip()):
        raise BoardError("health hook requires an argv list")
    try:
        timeout = float(hook.get("timeout_sec", 15))
    except (ValueError, TypeError, OverflowError):
        raise BoardError("invalid health hook timeout") from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise BoardError("invalid health hook timeout")
    cwd = hook.get("cwd")
    if cwd is not None and (not isinstance(cwd, str) or not Path(cwd).is_absolute()):
        raise BoardError("health hook cwd must be absolute")
    if type(hook.get("enabled", True)) is not bool:
        raise BoardError("health hook enabled must be a boolean")
    return {"id": identity, "argv": argv, "timeout_sec": min(timeout, 30), "cwd": cwd,
            "enabled": hook.get("enabled", True)}


def _read_hooks(path):
    doc = config.read_json(path, {"hooks": []})
    hooks = doc.get("hooks") if isinstance(doc, dict) else doc
    if not isinstance(hooks, list):
        raise BoardError("health_hooks.json must contain a hooks array")
    result = []
    for raw in hooks:
        hook = _normalize_hook(raw)
        failures = raw.get("consecutive_failures", 0)
        if type(failures) is not int or failures < 0:
            raise BoardError("invalid health hook failure count")
        result.append({**hook, "consecutive_failures": failures, "enabled": hook["enabled"] and failures < 3})
    return result


def _write_hooks(path, hooks):
    config.atomic_write(path, (store.dumps({"hooks": hooks}) + "\n").encode("utf-8"))


def set_health_hooks(hub_dir, hooks, *, actor):
    """Replace the hub's shell-free hook definitions using a trusted human identity."""
    if actor != HUMAN:
        raise BoardError("only the human may configure health hooks", 403)
    if not isinstance(hooks, list):
        raise BoardError("health hooks must be a list")
    hooks = [_normalize_hook(hook) for hook in hooks]
    if len({hook["id"] for hook in hooks}) != len(hooks):
        raise BoardError("duplicate health hook ID")
    path, lock = _hook_paths(hub_dir)
    with store._projection_lock(lock):
        _write_hooks(path, hooks)
    return hooks


def _JobLimits():
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION (Windows)."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                    ("flags", wintypes.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
                    ("active_processes", wintypes.DWORD), ("affinity", ctypes.c_size_t),
                    ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io_counters", ctypes.c_ulonglong * 6),
                    ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                    ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

    return Extended()


class _HookProcessTree:
    """Own the exact process group on POSIX and an assigned job on Windows."""

    def __init__(self, argv, **kwargs):
        self.job = None
        if os.name != "nt":
            self.process = subprocess.Popen(argv, start_new_session=True, **kwargs)
            return

        # A suspended process cannot launch children before it is assigned to the job.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._close_job = kernel.CloseHandle
        self._close_job.argtypes = (wintypes.HANDLE,)
        self._terminate_job = kernel.TerminateJobObject
        self._terminate_job.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        resume = ctypes.WinDLL("ntdll").NtResumeProcess
        resume.argtypes = (wintypes.HANDLE,)
        resume.restype = wintypes.LONG

        self.job = kernel.CreateJobObjectW(None, None)
        if not self.job:
            raise ctypes.WinError(ctypes.get_last_error())
        # The tree dies with the handle: if the process that runs the command is killed (a job process, the server),
        # its command and everything the command started go too. Only this command is in the job, not its owner.
        limits = _JobLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        if not kernel.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.get_last_error()
            self._close_job(self.job)
            raise ctypes.WinError(error)
        try:
            self.process = subprocess.Popen(argv, creationflags=0x00000004 | subprocess.CREATE_NO_WINDOW, **kwargs)
            handle = int(self.process._handle)
            try:
                if not kernel.AssignProcessToJobObject(self.job, handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                if resume(handle) != 0:
                    raise OSError("could not resume health hook")
            except BaseException:
                self.process.kill()
                self.process.wait()
                self.process.stdout.close()
                raise
        except BaseException:
            self._close_job(self.job)
            raise

    def terminate(self):
        if self.job is not None:
            self._terminate_job(self.job, 1)
            self._close_job(self.job)
            self.job = None
        elif os.name != "nt":
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _run_local_command(command, cwd, timeout, *, env=None, shell=False, tail=False):
    try:
        tree = _HookProcessTree(command, cwd=cwd, env=env, shell=shell,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as error:
        return {"ok": False, "error": str(error), "output": "", "timed_out": False, "exit_code": None}
    process = tree.process
    output = bytearray()
    truncated = False

    def read_output():
        nonlocal truncated
        for chunk in iter(lambda: process.stdout.read1(8192), b""):
            room = _HOOK_OUTPUT_LIMIT - len(output)
            if tail:
                if len(chunk) > room:
                    del output[:len(chunk) - room]
                output.extend(chunk)
            else:
                output.extend(chunk[:room])
            truncated |= len(chunk) > room

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        tree.terminate()
        process.wait()
        reader.join()
        process.stdout.close()
    rendered = output.decode("utf-8", "replace").encode("utf-8")[:_HOOK_OUTPUT_LIMIT].decode("utf-8", "ignore")
    return {"ok": not timed_out and process.returncode == 0, "timed_out": timed_out,
            "exit_code": process.returncode, "output": rendered, "truncated": truncated}


def _run_hook(hook, root):
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("HARNESS_")}
    return _run_local_command(hook["argv"], hook["cwd"] or root, hook["timeout_sec"], env=env)


def run_health_hooks(hub_dir):
    """Run enabled human-defined checks with bounded output and persist failure streaks."""
    root = config.hub(hub_dir)
    path, lock = _hook_paths(root)
    if not path.exists():
        return []
    with store._projection_lock(lock):
        try:
            hooks = _read_hooks(path)
        except (OSError, BoardError, ValueError) as error:
            return [{"id": "health_hooks.json", "ok": False, "error": str(error), "enabled": False}]
        results = []
        for hook in hooks:
            if not hook["enabled"]:
                results.append({"id": hook["id"], "enabled": False,
                                "consecutive_failures": hook["consecutive_failures"]})
                continue
            result = _run_hook(hook, root)
            hook["consecutive_failures"] = 0 if result["ok"] else hook["consecutive_failures"] + 1
            hook["enabled"] = hook["consecutive_failures"] < 3
            _write_hooks(path, hooks)
            results.append({"id": hook["id"], "enabled": hook["enabled"],
                            "consecutive_failures": hook["consecutive_failures"], **result})
        return results


def _health_tick(root):
    path = config.native_path(config.hub(root) / "health_hook_tick.json")
    try:
        tick = config.read_json(path)
    except (OSError, ValueError):
        return {}
    return tick if isinstance(tick, dict) else {}


def run_hub_health_hooks(root, *, now=None, conn=None) -> list[dict]:
    """Claim the hub's interval across processes before running its checks."""
    root = config.hub(root)
    settings = config.load_defaults(root)["heartbeat"]
    interval = float(settings["interval_sec"])
    if not settings.get("enabled", True) or interval <= 0 or not _hook_paths(root)[0].exists():
        return []
    now = _epoch(now)
    path = root / "health_hook_tick.json"
    lock = root / "health_hook_tick.lock"
    with store._projection_lock(lock):
        tick = _health_tick(root)
        previous = tick.get("started_at")
        if isinstance(previous, (int, float)) and now < previous + interval:
            return []
        tick["started_at"] = now
        config.atomic_write(path, store.dumps(tick).encode("utf-8"))
    results = run_health_hooks(root)
    with store._projection_lock(lock):
        if _health_tick(root).get("started_at") == now:
            config.atomic_write(path, store.dumps({**tick, "results": results}).encode("utf-8"))
    return results


def _ordinary_entries(entries, seats, turns):
    meta_seats = {seat["id"] for seat in seats if _is_meta(seat)}
    meta_turns = {turn["id"] for turn in turns if turn["seat_id"] in meta_seats or turn.get("no_trigger_meta")}
    hidden = set()
    for entry in entries:
        data = entry.get("data") or {}
        turn = data.get("turn")
        if (entry["from"] in meta_seats or entry.get("re") in hidden or entry["kind"] in {"meta_report", "heartbeat_notice"}
                or entry["to"] and set(entry["to"]) <= meta_seats
                or isinstance(turn, str) and turn in meta_turns
                or entry.get("no_trigger_meta") or data.get("no_trigger_meta")):
            hidden.add(entry["seq"])
        else:
            yield entry


def _consensus(entries):
    entries = list(entries)
    human_accepts = {entry["re"] for entry in entries if entry["kind"] == "mark" and entry["from"] == HUMAN
                     and (entry["data"] or {}).get("op") == "accept"}
    return [{**entry, "accepted_by_human": entry["seq"] in human_accepts}
            for entry in entries if (entry["kind"] == "pin" and entry["state"] == "active")
            or (entry["kind"] == "worklog" and entry["state"] == "pinned")]


def _collect_turns(turns, latest_live, now):
    active, terminal = [], []
    token_count = 0
    for turn in turns:
        if turn["status"] in INFLIGHT:
            started = _epoch(turn["started_at"]) if turn["started_at"] else now
            last = max(started, _epoch(latest_live[turn["id"]])) if latest_live.get(turn["id"]) else started
            elapsed = max(0, now - started)
            eta = turn["eta_min"] * 60 if turn["eta_min"] is not None else None
            active.append({"id": turn["id"], "seat_id": turn["seat_id"], "status": turn["status"],
                           "elapsed_sec": elapsed, "silence_sec": max(0, now - last), "eta_sec": eta,
                           "eta_remaining_sec": None if eta is None else eta - elapsed})
            continue
        if not turn["ended_at"]:
            continue
        ended = _epoch(turn["ended_at"])
        if ended > now:
            continue
        terminal.append((ended, turn["turn_num"], turn))
        if ended >= now - 3600:
            usage = turn["usage"] or {}
            total = usage.get("total_tokens")
            if usage.get("scope", "turn") == "turn":
                token_count += total if isinstance(total, (float, int)) else sum(
                    value for key in ("input", "output", "cache_read", "cache_write")
                    if isinstance(value := usage.get(key), (float, int)))
    failures = []
    for _, _, turn in sorted(terminal, reverse=True):
        if (turn["status"] in {"failed", "timeout", "timed_out", "error", "orphaned", "invalid_receipt", "blocked"}
                or turn["exit_code"] not in (None, 0)):
            failures.append(turn)
        else:
            break
    return active, token_count, failures


def heartbeat_settings(hub_dir, session=None, cfg=None):
    """The heartbeat's settings as one document: kit data, the hub's overrides, the session's own, then the caller's.
    Every threshold, notice text and tier is read from here (kit/defaults.json: heartbeat); none lives in code."""
    defaults = config.load_defaults(hub_dir)
    settings = config.merge_defaults(defaults["heartbeat"], defaults.get("meta_seats", {}))
    auto = (session or {}).get("auto_cfg") or {}
    settings = config.merge_defaults(settings, auto.get("heartbeat") or {})
    if "auto_wake" in auto:
        settings["auto_wake"] = auto["auto_wake"]
    return config.merge_defaults(settings, cfg or {})


def _stop_loss_at(rule, turn, task):
    """How many failures in a row stop a model family: the rule's own count, or its sooner one for the cases it lists."""
    def applies(case):
        return ((not case.get("harness") or case["harness"] == turn["harness"])
                and (not case.get("model") or re.search(case["model"], turn["model"] or "", re.IGNORECASE))
                and (not case.get("task") or re.search(case["task"], task, re.IGNORECASE)))

    sooner = rule.get("sooner") or {}
    return sooner["at"] if any(applies(case) for case in sooner.get("when") or ()) else rule["at"]


def _failure_streak(failures, entries, definitions, rule):
    if not failures:
        return {"count": 0, "threshold": rule["at"]}
    latest = failures[0]

    def family(turn):
        harness = turn["harness"] or "unknown"
        return (definitions.get(harness, {}).get("vendor") or harness).casefold()

    vendor = family(latest)
    count = 0
    for turn in failures:
        if family(turn) != vendor or turn["order_name"] != latest["order_name"]:
            break
        count += 1
    trigger = entries.get(latest["trigger_seq"], {})
    tags = store.dumps([latest.get("task_kind"), latest.get("category"), latest.get("profile"),
                        trigger.get("text"), trigger.get("data")])
    return {"count": count, "threshold": _stop_loss_at(rule, latest, tags), "family": vendor,
            "turn_id": latest["id"], "order_name": latest["order_name"]}


def collect(hub_dir, session_id, now=None, *, cfg=None):
    """Gather heartbeat observations using persisted adapter telemetry and local hooks."""
    now = _epoch(now)
    definitions = adapters.load_adapters(hub_dir)
    with store._read_snapshot(hub_dir) as db:
        session = _session(db, session_id)
        seats = store._select_all(db, "SELECT * FROM seats WHERE session_id=?", session_id)
        turns = store._select_all(db, "SELECT * FROM turns WHERE session_id=? ORDER BY turn_num", session_id)
        entries = list(_ordinary_entries(store.get_log(hub_dir, session_id, conn=db), seats, turns))
        meta_ids = {seat["id"] for seat in seats if _is_meta(seat)}
        turns = [turn for turn in turns if turn["seat_id"] not in meta_ids and not turn.get("no_trigger_meta")
                 and HUB_RETRY not in (turn.get("signals") or [])]
        latest_live = dict(db.execute("SELECT turn_id, MAX(ts) FROM turn_live_events WHERE session_id=? GROUP BY turn_id",
                                      (session_id,)).fetchall())
        pools = adapters.get_quotas(hub_dir, conn=db)
    by_seq = {entry["seq"]: entry for entry in entries}
    active, token_count, failures = _collect_turns(turns, latest_live, now)
    counts = Counter(" ".join(entry["text"].casefold().split()) for entry in _consensus(entries) if entry["text"].strip())
    total = sum(counts.values())
    entropy = -sum((count / total) * math.log2(count / total) for count in counts.values())
    by_vendor = {
        definition["vendor"]: [] for definition in definitions.values()
        if definition.get("vendor") and (definition.get("capabilities") or {}).get("quota")
    }
    for row in pools:
        if row["vendor"] in by_vendor:
            by_vendor[row["vendor"]].append(row)
    quotas = {}
    for vendor, rows in by_vendor.items():
        named = adapters.governing(rows, definitions)
        ratio = store.active_quota_ratio(named, now) if named else None
        if ratio is None:
            ratio = store.active_quota_ratio(rows, now)
        if ratio is not None:
            quotas[vendor] = {"used_ratio": ratio, "status_state": adapters.quota_status(ratio), "pools": rows}
        else:
            quotas[vendor] = {"used_ratio": None, "status_state": "unknown", "pools": rows}
    session_quota_vendors = sorted({
        definitions[seat["harness"]]["vendor"] for seat in seats
        if seat.get("harness") in definitions and definitions[seat["harness"]].get("vendor")
        and (definitions[seat["harness"]].get("capabilities") or {}).get("quota")
    })
    return {"session_id": session_id, "ts": _stamp(now), "consensus_entropy": max(0.0, entropy),
            "consensus_count": total, "consensus_duplicates": total - len(counts), "turns": active,
            "tokens_1h": token_count, "consecutive_failures": len(failures), "quotas": quotas,
            "session_quota_vendors": session_quota_vendors,
            "fail_streak": _failure_streak(failures, by_seq, definitions,
                                           heartbeat_settings(hub_dir, session, cfg)["rules"]["fail_streak"]),
            "health_hooks": _health_tick(hub_dir).get("results", []) if session["status"] == "active" else []}


def rules(metrics, cfg=None):
    """Evaluate local observations against the rule catalogue (settings: heartbeat.rules). Each rule's thresholds,
    wording and tier are data; this function only knows how each observation is measured. A rule switched off in
    the catalogue says nothing. Only consensus and health events can request meta review."""
    catalogue = config.merge_defaults(config.read_json(config.KIT / "defaults.json")["heartbeat"]["rules"],
                                      (cfg or {}).get("rules") or {})
    events = []

    def add(name, *, role=None, severity="warning", scope=None, **facts):
        rule = catalogue[name]
        events.append({"rule": name, "text": rule["text"].format(**facts), "role": role, "severity": severity,
                       "scope": scope, "tier": rule["tier"]})

    def on(name):
        rule = catalogue[name]
        return rule if rule.get("enabled", True) else None

    if (rule := on("consensus")) and (metrics["consensus_entropy"] >= rule["entropy"]
                                      or metrics["consensus_duplicates"] >= rule["duplicates"]):
        add("consensus", role="curator")
    for turn in metrics["turns"]:
        if ((rule := on("turn_silence")) and turn["status"] in {"starting", "running"}
                and turn["silence_sec"] > rule["over_sec"]):
            add("turn_silence", scope=turn["id"], turn=turn["id"], seconds=f"{turn['silence_sec']:.0f}")
        remaining = turn["eta_remaining_sec"]
        if (rule := on("turn_eta")) and remaining is not None and remaining < -rule["grace_sec"]:
            add("turn_eta", scope=turn["id"], turn=turn["id"], seconds=f"{-remaining:.0f}")
    if (rule := on("tokens_1h")) and metrics["tokens_1h"] >= rule["at"]:
        add("tokens_1h", tokens=metrics["tokens_1h"])
    if (rule := on("turn_failures")) and metrics["consecutive_failures"] >= rule["at"]:
        add("turn_failures", count=metrics["consecutive_failures"])
    streak = metrics.get("fail_streak", {})
    if on("fail_streak") and streak and streak["count"] >= streak["threshold"]:
        add("fail_streak", scope=f"{streak['order_name'] or metrics['session_id']}:{streak['family']}",
            family=streak["family"], count=streak["count"])
    active_vendors = metrics.get("session_quota_vendors")
    for vendor, quota in metrics["quotas"].items():
        if active_vendors is not None and vendor not in active_vendors:
            continue
        ratio = quota["used_ratio"]
        if (rule := on("quota")) and ratio is not None and ratio >= rule["at"]:
            add("quota", scope=vendor, vendor=vendor, percent=f"{ratio:.0%}")
    for hook in metrics["health_hooks"]:
        if on("health_hook") and hook.get("ok") is False:
            severity = "critical" if not hook["enabled"] else "warning"
            add("health_hook", role="critic", severity=severity, scope=hook["id"], hook=hook["id"])
    return events


def _available_harnesses(definitions):
    available = []
    for name, definition in definitions.items():
        try:
            adapters.resolve_exe(name, definition)
        except BoardError:
            continue
        available.append(name)
    return available


def _choose_meta_harness(definitions, lead_harness, candidates, blocked):
    lead_vendor = definitions.get(lead_harness, {}).get("vendor")
    choices = []
    for name in candidates:
        read = definitions.get(name, {}).get("access", {}).get("read")
        if name not in blocked and read is not None and not read.get("writes"):
            choices.append(name)
    return next((name for name in choices if definitions[name].get("vendor") and
                 definitions[name].get("vendor") != lead_vendor), choices[0] if choices else None)


def select_meta_harness(hub_dir, lead_harness, preferred=(), *, candidates=None, blocked=()):
    """Choose a configured read-capable harness, with a different vendor first."""
    definitions = adapters.load_adapters(hub_dir)
    if candidates is None:
        choices = dict.fromkeys([*preferred, *_available_harnesses(definitions)])
    else:
        available = list(candidates)
        choices = dict.fromkeys([*(name for name in preferred if name in available), *available])
    return _choose_meta_harness(definitions, lead_harness, choices, blocked)


def _guard(db, sid, role):
    db.execute("INSERT OR IGNORE INTO meta_guards (session_id, seat_role) VALUES (?, ?)", (sid, role))
    return store._select_one(db, "SELECT * FROM meta_guards WHERE session_id=? AND seat_role=?", sid, role)


def _quiet_hour(now, cfg):
    start, end = cfg["quiet_hours"]
    offset = cfg.get("utc_offset_min")
    hour = datetime.fromtimestamp(now).hour if offset is None else datetime.fromtimestamp(
        now + offset * 60, timezone.utc).hour
    return start <= hour < end if start <= end else hour >= start or hour < end


def _meta_prompt(role, template, hub_dir, db, sid, metrics, events):
    seats = store._select_all(db, "SELECT * FROM seats WHERE session_id=?", sid)
    turns = store._select_all(db, "SELECT * FROM turns WHERE session_id=?", sid)
    entries = list(_ordinary_entries(store.get_log(hub_dir, sid, conn=db), seats, turns))
    context = {"events": events}
    if role == "curator":
        context["consensus"] = [{"seq": row["seq"], "text": row["text"], "human_pinned": _human_pinned(row)}
                                for row in _consensus(entries)]
    else:
        context.update(metrics=metrics, recent_entries=[{"seq": row["seq"], "kind": row["kind"],
                                                          "text": row["text"][:2000]} for row in entries[-20:]])
    return template + "\n\nObservations (JSON data)\n" + store.dumps(context)


def build_meta_turn_prompt(root, sid, turn, *, conn=None):
    """Render a meta turn from its frozen request without the ordinary board convention."""
    if turn.get("meta_role") not in _ROLES:
        return None
    with store._read_snapshot(root, conn) as db:
        entry = store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", sid, turn["trigger_seq"])
    if not entry or entry["from_seat"] != _SYSTEM or turn["seat_id"] not in entry["to"]:
        raise BoardError("meta turn is missing its review request", 409)
    return entry["text"] + "\n", entry["seq"], [], []


def _wake_meta(hub_dir, db, session, role, metrics, events, now, cfg, template, definitions, candidates, preset, started):
    sid = session["id"]
    guard = _guard(db, sid, role)
    day = _stamp(now)[:10]
    count = guard["day_count"] if day == guard["day_str"] else 0
    role_cfg = cfg.get(role, {})
    cooldown = max(_ROLES[role], role_cfg.get("cooldown_sec", _ROLES[role]))
    if ((guard["last_run_at"] is not None and now - guard["last_run_at"] < cooldown)
            or count >= min(4, role_cfg.get("max_per_day", 4))):
        return None
    seats = store._select_all(db, "SELECT * FROM seats WHERE session_id=? ORDER BY created_at, id", sid)
    existing = next((seat for seat in seats if _meta_role(seat) == role), None)
    pools = adapters.get_quotas(hub_dir, conn=db)
    over_limit = set()
    for harness in {row["harness"] for row in pools}:
        ratio = store.active_quota_ratio((row for row in pools if row["harness"] == harness), now)
        if ratio is not None and ratio > min(0.95, role_cfg.get("max_quota_ratio", 0.95)):
            over_limit.add(harness)
    if existing:
        if (existing["harness"] in over_limit or existing["running_turn"] or existing["held"]
                or db.execute(f"SELECT 1 FROM turns WHERE session_id=? AND seat_id=? AND status IN ({INFLIGHT_SQL})",
                              (sid, existing["id"], *INFLIGHT)).fetchone()
                or db.execute("SELECT 1 FROM turn_queue WHERE session_id=? AND seat_id=? AND taken_by IS NULL",
                              (sid, existing["id"])).fetchone()):
            return None
        policy = existing.get("auto_policy") or {}
        if existing["access"] != "read" or not policy.get("no_relay") or not policy.get("no_trigger_meta"):
            return None
        seat_id = existing["id"]
    else:
        lead = next((seat for seat in seats if seat["id"] == session["lead_seat"]), {})
        harness = _choose_meta_harness(definitions, lead.get("harness"), candidates, over_limit)
        if harness is None:
            return None
        occupied = {seat["id"] for seat in seats}
        seat_id = role if role not in occupied else f"meta-{role}-{uuid4().hex[:8]}"
        store.add_seat(hub_dir, sid, seat_id, harness, conn=db, access="read", scope="addressed",
                       preset=role, meta_role=role, role="advisor",
                       capabilities=[],
                       auto_policy={**preset.get("auto_policy", {}), "meta": True,
                                    "no_relay": True, "no_trigger_meta": True})
    delivery_id = f"heartbeat:{role}:{_stamp(now)}"
    text = _meta_prompt(role, template, hub_dir, db, sid, metrics, events)
    seq = mail.send(db, hub_dir, sid, sender=_SYSTEM, to=seat_id, text=text, fresh=True, delivery_id=delivery_id)
    admitted = admission.admit(db, hub_dir, sid, now=now)
    started.extend(admitted)
    wake = next((item for item in admitted if item["seat_id"] == seat_id and seq in item["seqs"]), None)
    if wake:
        flags = {"meta_role": role, "no_relay": True, "no_trigger_meta": True}
        db.execute("UPDATE turns SET extra_json=json_patch(COALESCE(extra_json, '{}'),?) WHERE session_id=? AND id=?",
                   (store.dumps(flags), sid, wake["turn_id"]))
        db.execute("UPDATE meta_guards SET last_run_at=?, day_str=?, day_count=? WHERE session_id=? AND seat_role=?",
                   (now, day, count + 1, sid, role))
        return {"role": role, "seat_id": seat_id, "turn": store.get_turn(hub_dir, sid, wake["turn_id"], conn=db)}
    return None


def run_heartbeat_once(hub_dir, session_id, now=None, *, cfg=None):
    """Log every tick, apply notice cooldowns, and optionally admit one review per role."""
    now = _epoch(now)
    defaults = config.load_defaults(hub_dir)
    metrics = collect(hub_dir, session_id, now, cfg=cfg)
    with store._read_snapshot(hub_dir) as db:
        session = _session(db, session_id)
        lead = _seat(db, session_id, session["lead_seat"])
    settings = heartbeat_settings(hub_dir, session, cfg)
    events = rules(metrics, settings)
    prepared = {}
    roles = {event["role"] for event in events if event["role"] in _ROLES}
    if settings.get("auto_wake") is True and roles:
        definitions = adapters.load_adapters(hub_dir)
        available = _available_harnesses(definitions)
        if lead:
            available.append(lead["harness"])
        for role in roles:
            preset = defaults.get("seat_presets", {}).get(role, {})
            preferred = settings.get(role, {}).get("prefer_harnesses", preset.get("prefer_harnesses", []))
            candidates = dict.fromkeys([*preferred, *available])
            template = (config.KIT / f"prompt.{role}.md").read_text(encoding="utf-8").strip()
            prepared[role] = (template, definitions, candidates, preset)
    notices, wakes, started = [], [], []
    with store.write_transaction(hub_dir) as db:
        session = _session(db, session_id)
        log = store._insert(db, "heartbeat_log", {"session_id": session_id, "ts": _stamp(now),
                                                  "metrics_json": store.dumps(metrics),
                                                  "events_json": store.dumps(events)}).lastrowid
        if session["status"] != "active" or not events:
            return {"id": log, "metrics": metrics, "events": events, "notices": notices, "wakes": wakes}
        guard = _guard(db, session_id, "heartbeat")
        last_notice = guard["last_notice_by_rule"] or {}
        role_events = defaultdict(list)

        def condition(event):
            return store.dumps([event["rule"], event["scope"], event["severity"]])

        # A notice says that a condition began. While the condition keeps holding (it was already there at the
        # previous tick) it is not said again; the cooldown only keeps a condition that comes and goes from chattering.
        previous = store._select_one(db, "SELECT events_json FROM heartbeat_log WHERE session_id=? AND id<? "
                                     "ORDER BY id DESC LIMIT 1", session_id, log)
        standing = {condition(event) for event in (previous or {}).get("events") or ()}
        for event in events:
            rule = settings["rules"][event["rule"]]
            quiet_suppressed = bool(_quiet_hour(now, settings) and event["tier"] == "os_tray_alert")
            key = condition(event)
            cooldown = rule.get("cooldown_sec", settings["notice_cooldown_sec"])
            if key not in standing and (key not in last_notice or now - last_notice[key] >= cooldown):
                notices.append(store.append_entry(
                    hub_dir, session_id, kind="note", from_seat=_SYSTEM, to=[session["lead_seat"]],
                    text=event["text"],
                    data={**event, "kind": "heartbeat_notice",
                          "quiet_suppressed": quiet_suppressed, "no_trigger_meta": True},
                    conn=db))
                last_notice[key] = now
            role = event["role"]
            if role in prepared and not (role == "critic" and event["severity"] == "critical" and _quiet_hour(now, settings)):
                role_events[role].append(event)
        db.execute("UPDATE meta_guards SET last_notice_by_rule_json=? WHERE session_id=? AND seat_role='heartbeat'",
                   (store.dumps(last_notice), session_id))
        live_auto = session["auto_cfg"] or {}
        live_wake = live_auto.get("auto_wake", (live_auto.get("heartbeat") or {}).get("auto_wake"))
        if "auto_wake" in (cfg or {}) or live_wake is not False:
            for role, selected in role_events.items():
                wake = _wake_meta(hub_dir, db, session, role, metrics, selected, now, settings, *prepared[role], started)
                if wake:
                    wakes.append(wake)
    if started:
        work.launch(hub_dir, session_id, started)
        work.start_jobs(hub_dir)
    return {"id": log, "metrics": metrics, "events": events, "notices": notices, "wakes": wakes}


_PATHS = re.compile(
    r"(?P<quote>[\x60\"'])(?P<quoted_path>[^\x60\"'\r\n]*[/\\][^\x60\"'\r\n]+)(?P=quote)|"
    r"(?<![\w:/\\])(?:[A-Za-z]:[/\\]|[/\\]{1,2}|(?:\.{1,2}[/\\])+)?"
    r"(?:[\w@.~+-]+[/\\])+[\w@.~+-]+|"
    r"(?<![\w.])(?:\.[a-z][\w-]*|[\w@-]+(?:\.[a-z][\w-]*)+)(?![\w.])"
    r"|\b(?:Dockerfile|Makefile|README|LICENSE|Gemfile|Procfile)\b"
    r"|(?<=\x60)(?:[A-Z][A-Z_0-9]+|[A-Z][a-z]+)(?=\x60)", re.IGNORECASE
)
_MONTH = (r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
          r"Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?")
_DATES = re.compile(
    r"(?<!\d)(?:\d{4}[-/.年]\d{1,2}(?:[-/.月]\d{1,2}日?)?|\d{1,2}月\d{1,2}日|"
    r"\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{1,2}:\d{2}(?:\s*(?:UTC|JST|AM|PM))?)(?!\d)|"
    r"\b(?:by|before|due(?: on)?|deadline(?: is|:)?|no later than)\s+"
    r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|today|tomorrow|next\s+\w+)\b|"
    rf"\b(?:{_MONTH})\s+\d{{1,2}}(?:,?\s+\d{{4}})?\b|"
    rf"\b\d{{1,2}}\s+(?:{_MONTH})(?:\s+\d{{4}})?\b|"
    r"(?:周[一二三四五六日天]|星期[一二三四五六日天]|明天|后天|今晚|明晚)(?:前|截止|之前)?",
    re.IGNORECASE,
)
_NUMBERS = re.compile(
    r"(?<![A-Za-z0-9_.])(?:[$€£¥]\s*)?[+-]?\d+(?:[,.]\d+)*(?:\s*(?:%|‰|"
    r"(?:ns|ms|s|min|sec(?:ond)?s?|h|hr|hours?|days?|weeks?|KB|KiB|MB|MiB|GB|GiB|TB|"
    r"tokens?|times|turns?|retries|attempts?|USD|EUR|JPY|CNY|requests?|dollars?|bytes?|k|m)\b|"
    r"秒|分钟|小时|天|次|轮|回合|元|万元|字节))?", re.IGNORECASE,
)
_STRONG = re.compile(
    r"\b(?:must(?:\s+not)?|never|always|only|shall(?:\s+not)?|prohibited|forbidden|required|"
    r"do\s+not|cannot|can't|no\s+(?:more|less)\s+than|at\s+(?:least|most)|up\s+to|"
    r"may\s+not|shall|without|no|not|exactly)\b|必须|务必|不得|不许|严禁|禁止|只能|仅限|不可|"
    r"不要|不准|一律|至少|至多|不超过|不低于|上限|下限", re.IGNORECASE,
)


def _invariants(text):
    normalize = lambda value: " ".join(value.split()).casefold()
    dates = {normalize(match.group()) for match in _DATES.finditer(text)}
    paths = {(match["quoted_path"] or match.group()).rstrip("./\\") for match in _PATHS.finditer(text)
             if any(character.isalpha() for character in match.group())}
    remaining = _DATES.sub(" ", text)
    numbers = {normalize(match.group()) for match in _NUMBERS.finditer(remaining)}
    sentences = re.split(r"[\n;。；！？]+|[.!?](?=\s|$)", text)
    constraints = {normalize(sentence.strip(" \t-")) for sentence in sentences if _STRONG.search(sentence)}
    return {"paths": paths, "numbers": numbers, "dates": dates, "strong_constraints": constraints}


def _human_pinned(entry):
    return (entry.get("pinned_by") == HUMAN
            or entry["kind"] == "pin" and entry["state"] == "active"
            and (entry.get("from") == HUMAN or entry.get("accepted_by_human")))


def check_curator_invariants(entries, replacement):
    """Compare literal protected facts and clauses in the cited sources and proposed text."""
    expected = defaultdict(set)
    for entry in entries:
        for category, facts in _invariants(entry["text"]).items():
            expected[category].update(facts)
    observed = _invariants(replacement)
    violations = [key for key, actual in observed.items() if actual != expected[key]]
    if any(_human_pinned(entry) for entry in entries):
        violations.append("human_pinned")
    return violations


def _meta_report(hub_dir, session, role, text, data, db, *, ask=False, meta_seat=None):
    sid, lead = session["id"], session["lead_seat"]
    sender = meta_seat or _SYSTEM
    flags = {"role": role, "no_relay": True, "no_trigger_meta": True}
    question = None
    if ask:
        question = store.append_entry(hub_dir, sid, kind="ask", from_seat=sender, to=[HUMAN], text=text,
                                      data={**data, **flags}, conn=db)
    proposal = {"label": "Send reviewed finding to lead" if ask else "Send for review",
                "action": {"method": "POST", "path": "/entries",
                           "body": {"kind": "note", "to": [lead], "text": text,
                                    "re": question["seq"] if question else None}}}
    return store.append_entry(hub_dir, sid, kind="meta_report", from_seat=sender, to=[HUMAN if ask else lead],
                              re=question["seq"] if question else None, text=text,
                              data={**data, **flags, "propose": proposal}, conn=db)


def _curator_result(hub_dir, session_id, proposal, db, meta_seat=None):
    session = _session(db, session_id)
    if not isinstance(proposal, dict):
        raise BoardError("curator output must be an object")
    if proposal == {"status": "ok"}:
        return None, []
    seqs, text = proposal.get("supersedes"), proposal.get("text")
    if (not isinstance(seqs, list) or not seqs or any(type(seq) is not int or seq <= 0 for seq in seqs)
            or len(set(seqs)) != len(seqs) or not isinstance(text, str) or not text.strip()):
        raise BoardError("curator requires replacement text and distinct superseded entry sequences")
    seats = store._select_all(db, "SELECT * FROM seats WHERE session_id=?", session_id)
    turns = store._select_all(db, "SELECT * FROM turns WHERE session_id=?", session_id)
    ordinary = _ordinary_entries(store.get_log(hub_dir, session_id, conn=db), seats, turns)
    by_seq = {entry["seq"]: entry for entry in _consensus(ordinary)}
    if any(seq not in by_seq for seq in seqs):
        raise BoardError("superseded sequences must identify active consensus", 409)
    violations = check_curator_invariants([by_seq[seq] for seq in seqs], text)
    data = {"supersedes": seqs, "violations": violations}
    if violations:
        ask = _meta_report(hub_dir, session, "curator", f"Curator proposal requires human review.\n\n{text}",
                           {**data, "replacement": text}, db, ask=True, meta_seat=meta_seat)
        return ask, violations
    return _meta_report(hub_dir, session, "curator", text, data, db, meta_seat=meta_seat), []


def process_curator_proposal(hub_dir, session_id, proposal):
    """Publish a read-only proposal or persist an ask before returning a 409."""
    with store.write_transaction(hub_dir) as db:
        result, violations = _curator_result(hub_dir, session_id, proposal, db)
    if violations:
        raise BoardError("curator invariants require human review", 409, violations=violations, ask_seq=result["re"])
    return result


_HUMAN_TOPICS = {
    "legal": r"\b(?:legal|law(?:s|ful)?|licen[cs]e|copyright|compliance|regulatory|liability)\b|法律|法务|合规|授权",
    "budget": r"\b(?:budget|price|pricing|spend|costs?|billing|payment|purchase|currency|USD|EUR|JPY|CNY)\b|[$€£¥]|预算|花费|成本|付费",
    "taste": r"\b(?:taste|aesthetics?|preferences?|subjective|styling|visual style|color palette)\b|审美|品味|偏好|风格",
}


def _critic_result(hub_dir, session_id, report, db, meta_seat=None):
    session = _session(db, session_id)
    if isinstance(report, str):
        report = {"status": "ok"} if report.strip().casefold() == "ok" else {"text": report}
    if not isinstance(report, dict):
        raise BoardError("critic output must be an object")
    text, proposals = report.get("text", ""), report.get("proposals", [])
    if not isinstance(text, str) or not isinstance(proposals, list) or len(proposals) > 2:
        raise BoardError("critic report may have at most two proposals")
    if report.get("status") == "ok":
        if not text.strip() and not proposals:
            return None
        raise BoardError("silent critic status cannot include a report")
    rendered = [text.strip()] if text.strip() else []
    topics = set()
    for proposal in proposals:
        details = {"text": proposal} if isinstance(proposal, str) else proposal
        if not isinstance(details, dict) or not isinstance(details.get("text"), str) or not details["text"].strip():
            raise BoardError("critic proposal requires text")
        rendered.append("- " + details["text"].strip())
        category = details.get("category", "")
        if not isinstance(category, str):
            raise BoardError("critic proposal category must be text")
        if category.casefold() in _HUMAN_TOPICS:
            topics.add(category.casefold())
    body = "\n".join(rendered)
    if not body or len(body.splitlines()) > 10:
        raise BoardError("critic report must contain one to ten lines")
    topics.update(topic for topic, pattern in _HUMAN_TOPICS.items() if re.search(pattern, body, re.IGNORECASE))
    data = {"proposals": proposals, "topics_requiring_human": sorted(topics)}
    return _meta_report(hub_dir, session, "critic", body, data, db, ask=bool(topics), meta_seat=meta_seat)


def process_critic_report(hub_dir, session_id, report):
    with store.write_transaction(hub_dir) as db:
        return _critic_result(hub_dir, session_id, report, db)


def _meta_tool_submission(db, turn, role):
    tool = "submit_pin_diff" if role == "curator" else "submit_critique"
    sid, tid = turn["session_id"], turn["id"]
    effect = store._select_one(db, "SELECT result_json FROM settle_effects WHERE session_id=? AND turn_id=? "
                               "AND status='done' AND (step_name=? OR effect_key IN (?, ?)) "
                               "ORDER BY created_at DESC, rowid DESC LIMIT 1", sid, tid, tool, tool, f"mcp:{tool}")
    if effect:
        value = effect["result"]
        if isinstance(value, dict):
            value = value.get("entry", value)
        if not isinstance(value, dict):
            raise BoardError(f"invalid {tool} result")
        return value
    field = "pin_diff" if role == "curator" else "critique"
    return store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND from_seat=? "
                             "AND json_extract(data_json,'$.turn')=? AND json_extract(data_json,?) IS NOT NULL "
                             "ORDER BY seq DESC LIMIT 1", sid, turn["seat_id"], tid, f"$.{field}")


def _curator_tool_result(hub_dir, sid, submission, db, seat):
    payload = submission.get("data") or submission
    if not isinstance(payload, dict):
        raise BoardError("invalid submit_pin_diff result")
    diff = payload.get("pin_diff", payload)
    if not isinstance(diff, dict):
        raise BoardError("invalid submit_pin_diff result")
    added, removed = diff.get("add") or [], diff.get("remove") or []
    if (not isinstance(added, list) or any(not isinstance(text, str) or not text.strip() for text in added)
            or not isinstance(removed, list) or any(type(seq) is not int or seq <= 0 for seq in removed)
            or not (added or removed)):
        raise BoardError("invalid submit_pin_diff result")
    if added and removed:
        report, _ = _curator_result(hub_dir, sid, {"supersedes": removed, "text": "\n".join(added)}, db, seat)
        return report
    text = "\n".join(added) if added else "Review removal of pins " + ", ".join(f"#{seq}" for seq in removed)
    return _meta_report(hub_dir, _session(db, sid), "curator", text, {"pin_diff": diff}, db,
                        ask=bool(removed), meta_seat=seat)


def _meta_reply(turn, entry, output):
    if output is None:
        outcome = turn.get("frozen_outcome") or {}
        data = (entry or {}).get("data") or {}
        output = (outcome.get("meta_output") or data.get("meta_output") or outcome.get("reply")
                  or outcome.get("text") or (entry or {}).get("text"))
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except (ValueError, RecursionError):
            raise BoardError("meta output must be JSON") from None
    if not isinstance(output, dict):
        raise BoardError("meta output must be a JSON object")
    return output


def on_turn_finished(hub_dir, session_id, turn_id, *, output=None, conn=None):
    """Settle meta effects once a terminal turn is durable."""
    with store.write_transaction(hub_dir, conn=conn) as db:
        turn = store.get_turn(hub_dir, session_id, turn_id, conn=db)
        if turn["status"] in INFLIGHT:
            return {"meta_report": None}
        seat = _seat(db, session_id, turn["seat_id"])
        role = _meta_role(seat)
        keys = (session_id, turn_id, "engine:finished")
        prior = store._select_one(db, "SELECT result_json FROM settle_effects "
                                    "WHERE session_id=? AND turn_id=? AND effect_key=?", *keys)
        effect = prior["result"] if prior else {}
        if prior is None:
            entry = store._select_one(db, "SELECT * FROM entries WHERE session_id=? AND seq=?", session_id, turn["reply_seq"])
            if role and turn["exit_code"] == 0 and turn["status"] in _SUCCESS:
                try:
                    submission = _meta_tool_submission(db, turn, role)
                    if submission is not None and role == "curator":
                        report = _curator_tool_result(hub_dir, session_id, submission, db, turn["seat_id"])
                    elif submission is not None:
                        report = _critic_result(hub_dir, session_id, {"text": submission.get("text")}, db, turn["seat_id"])
                    elif role == "curator":
                        reply = _meta_reply(turn, entry, output)
                        report, _ = _curator_result(hub_dir, session_id, reply, db, turn["seat_id"])
                    else:
                        reply = _meta_reply(turn, entry, output)
                        report = _critic_result(hub_dir, session_id, reply, db, turn["seat_id"])
                    effect["meta_report"] = report
                except BoardError as error:
                    effect["error"] = {"message": str(error), "status": error.status}
                    session = _session(db, session_id)
                    effect["error_entry"] = store.append_entry(
                        hub_dir, session_id, kind="note", from_seat=_SYSTEM, to=[HUMAN, session["lead_seat"]],
                        re=turn["reply_seq"], text=f"{role.title()} turn {turn_id}: {error}",
                        data={"turn": turn_id, **effect["error"], "no_trigger_meta": True}, conn=db)
            db.execute("INSERT INTO settle_effects (session_id, turn_id, effect_key, step_name, status, result_json, created_at) "
                       "VALUES (?, ?, ?, 'engine', 'done', ?, ?)", (*keys, store.dumps(effect), now_iso()))
    return {"meta_report": None, **effect, "dedup": bool(prior)}


def run_meta(hub_dir, session_id, role):
    """Admit a human-requested review through the same seat and quota guards."""
    if role not in _ROLES:
        raise BoardError("unknown meta role", 404)
    defaults = config.load_defaults(hub_dir)
    preset = defaults.get("seat_presets", {}).get(role, {})
    definitions = adapters.load_adapters(hub_dir)
    with store._read_snapshot(hub_dir) as db:
        session = _session(db, session_id)
        existing = _seat(db, session_id, session["lead_seat"])
    available = _available_harnesses(definitions)
    if existing and existing["harness"] not in available:
        available.append(existing["harness"])
    settings = heartbeat_settings(hub_dir, session)
    preferred = settings.get(role, {}).get("prefer_harnesses", preset.get("prefer_harnesses", []))
    candidates = list(dict.fromkeys([*(name for name in preferred if name in available), *available]))
    template = (config.KIT / f"prompt.{role}.md").read_text(encoding="utf-8").strip()
    now = _epoch()
    metrics = collect(hub_dir, session_id, now)
    started = []
    with store.write_transaction(hub_dir) as db:
        session = _session(db, session_id)
        if session["status"] != "active":
            raise BoardError("session archived", 409)
        wake = _wake_meta(hub_dir, db, session, role, metrics, [], now, settings, template, definitions,
                          candidates, preset, started)
    if started:
        work.launch(hub_dir, session_id, started)
        work.start_jobs(hub_dir)
    if not wake:
        raise BoardError("meta seat unavailable, busy, or rate limited", 409)
    return wake
