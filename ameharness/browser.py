"""Hub-owned browsers, tab operations, and the Dot subtask journal."""

import base64
import hashlib
import http.client
import json
import os
import shutil
import socket
import struct
import subprocess
import time
import uuid
from collections import deque
from contextlib import closing, contextmanager, suppress
from functools import wraps
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from . import config, store
from .contracts import BoardError, now_iso
from .workspace import process_create_time


class BrowserPaused(BoardError):
    def __init__(self):
        super().__init__("browser automation paused for human takeover", 409)


_CDP_ERRORS = (BoardError, OSError, ValueError, http.client.HTTPException)
_UNCONFIRMED = ("pending", "sending", "needs_reconciliation")
_GEMINI_URL = "https://gemini.google.com/app"
_AISTUDIO_URL = "https://aistudio.google.com/prompts/new_chat"
_HIDDEN_TAB_PREFIXES = ("chrome://webui-toolbar", "devtools://", "chrome://omnibox-popup")
_INPUT_METHODS = {"mouse": "Input.dispatchMouseEvent", "keyboard": "Input.dispatchKeyEvent",
                  "text": "Input.insertText"}


def _taken_over(db):
    return db.execute("SELECT 1 FROM browser_bindings WHERE takeover_active = 1 LIMIT 1").fetchone() is not None


def _require_automation(db):
    if _taken_over(db):
        raise BrowserPaused()


def _browser_lock(root):
    # Separate from SQLite's locks. Browser I/O must finish before handing the
    # browser over, and it must never be performed in a SQLite write transaction.
    return store._projection_lock(root / "browser-automation.lock")


@contextmanager
def automation_guard(hub_dir):
    """Serialize automated browser I/O with takeover, including in driver subprocesses."""
    root = config.hub(hub_dir)
    with _browser_lock(root):
        # The legacy runner can supply a hub directory before Wave A initializes it.
        if config.native_path(root / store.DB_NAME).is_file():
            with closing(store.connect(root)) as db:
                _require_automation(db)
        yield


def _cdp_json(port, path):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as connection:
        methods = ("GET", "PUT") if path.startswith("/json/new?") else ("GET",)
        for method in methods:
            connection.request(method, path)
            with connection.getresponse() as response:
                if response.status == 200:
                    return json.loads(response.read(2 ** 20 + 1))
                if response.status != 405 or method == methods[-1]:
                    raise BoardError(f"CDP HTTP status {response.status}", 502)
                connection.close()


class _CDP:
    """A bounded, synchronous WebSocket client for the local Chromium debugger."""

    _max_message = 8 * 2 ** 20

    def __init__(self, url, port, timeout=3):
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.hostname, parsed.port) != ("ws", "127.0.0.1", port):
            raise BoardError("CDP target is outside the local browser endpoint", 409)
        self.deadline = time.monotonic() + timeout
        self.socket = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self._incoming = bytearray()
        self._fragments = bytearray()
        self.sequence = 0
        self.events = deque(maxlen=8)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            expected = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
            ).digest()).decode("ascii")
            path = parsed.path + ("?" + parsed.query if parsed.query else "")
            self._send(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                       f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                       "Sec-WebSocket-Version: 13\r\n\r\n".encode("ascii"))
            status = self._readline().split()
            headers = {}
            for _ in range(32):
                line = self._readline()
                if line == b"\r\n":
                    break
                name, _, value = line.partition(b":")
                headers[name.lower()] = value.strip()
            if status[1:2] != [b"101"] or headers.get(b"sec-websocket-accept") != expected.encode():
                raise BoardError("CDP WebSocket upgrade failed", 502)
        except BaseException:
            self.close()
            raise

    def close(self):
        self.socket.close()

    def _set_timeout(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("CDP operation timed out")
        self.socket.settimeout(remaining)

    def _send(self, data):
        self._set_timeout()
        self.socket.sendall(data)

    def _frame(self, opcode, data):
        size = len(data)
        header = bytes((0x80 | opcode, 0x80 | min(size, 126 if size < 65536 else 127)))
        if size >= 126:
            header += struct.pack("!H" if size < 65536 else "!Q", size)
        mask = os.urandom(4)
        self._send(header + mask + bytes(byte ^ mask[i % 4] for i, byte in enumerate(data)))

    def _receive(self):
        self._set_timeout()
        data = self.socket.recv(65536)
        if not data:
            raise ConnectionError("CDP WebSocket closed")
        self._incoming.extend(data)

    def _readline(self):
        while True:
            end = self._incoming.find(b"\n", 0, 4096)
            if end >= 0:
                line = bytes(self._incoming[:end + 1])
                del self._incoming[:end + 1]
                return line
            if len(self._incoming) >= 4096:
                raise ConnectionError("CDP WebSocket header exceeds buffer limit")
            self._receive()

    def _fill(self, count):
        while len(self._incoming) < count:
            self._receive()

    def _message(self):
        while True:
            self._fill(2)
            flags, size = self._incoming[:2]
            if size & 0x80 or flags & 0x70:
                raise ConnectionError("invalid CDP WebSocket frame")
            header_size = 2
            if size >= 126:
                header_size = 4 if size == 126 else 10
                self._fill(header_size)
                size = int.from_bytes(self._incoming[2:header_size], "big")
            if len(self._fragments) + size > self._max_message:
                raise ConnectionError("CDP message exceeds buffer limit")
            # Retain a partial frame across an idle read timeout.
            self._fill(header_size + size)
            data = self._incoming[header_size:header_size + size]
            del self._incoming[:header_size + size]
            opcode = flags & 0x0F
            if opcode == 8:
                raise ConnectionError("CDP WebSocket closed")
            if opcode == 9:
                self._frame(10, data)
            elif opcode in (0, 1):
                self._fragments.extend(data)
                if flags & 0x80:
                    message = self._fragments
                    self._fragments = bytearray()
                    return json.loads(message)

    def call(self, method, **params):
        self.sequence += 1
        self._frame(1, store.dumps({"id": self.sequence, "method": method, "params": params}).encode())
        while True:
            message = self._message()
            if message.get("id") == self.sequence:
                if "error" in message:
                    raise BoardError(f"CDP {method} failed: {message['error']['message']}", 502)
                return message.get("result", {})
            if "method" in message:
                self.events.append(message)

    def next_event(self, method):
        while True:
            event = self.events.popleft() if self.events else self._message()
            if event.get("method") == method:
                return event["params"]


def _port(value):
    if type(value) is not int or not 0 < value <= 65535:
        raise BoardError("invalid CDP port")
    return value


def _verify_conversation_url(url, conversation_id):
    if conversation_id is None:
        return
    parts = urlsplit(url)
    ids = [unquote(segment) for segment in parts.path.split("/")]
    ids.extend(value for _, value in parse_qsl(parts.query))
    if not conversation_id or conversation_id not in ids:
        raise BoardError("conversation identity is absent from the verified tab URL", 409)


def _same_process(instance):
    started = instance["pid_ctime"]
    current = process_create_time(instance["pid"])
    if current == -1 or (current is not None and not started):
        raise BoardError("cannot verify managed BrowserOS process identity", 409)
    return current is not None and float(current) == started


def _terminate_windows(instance):
    # Check identity and terminate through the same handle so a reused PID
    # cannot redirect termination to an unrelated process.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x101001, False, instance["pid"])
    if not handle:
        if ctypes.get_last_error() == 87:
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in (created, exited, system, user))):
            raise ctypes.WinError(ctypes.get_last_error())
        identity = (created.dwHighDateTime << 32) | created.dwLowDateTime
        if float(identity) != instance["pid_ctime"] or exited.dwHighDateTime or exited.dwLowDateTime:
            return
        if not kernel.TerminateProcess(handle, 0) and kernel.WaitForSingleObject(handle, 0) != 0:
            raise ctypes.WinError(ctypes.get_last_error())
        if kernel.WaitForSingleObject(handle, 5000) != 0:
            raise TimeoutError("managed BrowserOS did not exit")
    finally:
        kernel.CloseHandle(handle)


class BrowserManager:
    """Manage a hub's browser instance and its durable exclusive tab bindings."""

    def __init__(self, hub_dir=None, *, hub_id=None, exe=None, frame_limit=4):
        if type(frame_limit) is not int or not 1 <= frame_limit <= 32:
            raise ValueError("frame_limit must be between 1 and 32")
        self.hub_dir = config.hub(hub_dir)
        self.hub_id = str(self.hub_dir) if hub_id is None else hub_id
        self.configured_exe = exe
        self.profile_dir = self.hub_dir / "browseros_profile"
        self._process = None
        self._visible = False
        self._frames = deque(maxlen=frame_limit)
        self._frames_lock = Lock()

    def _exe(self):
        configured = self.configured_exe or os.environ.get("HB_BROWSER_EXE") or os.environ.get("HB_BROWSEROS_EXE")
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_file():
                return candidate.resolve()

        for directories, executable in (
            (("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"), "Google/Chrome/Application/chrome.exe"),
            (("PROGRAMFILES(X86)", "PROGRAMFILES"), "Microsoft/Edge/Application/msedge.exe"),
            (("LOCALAPPDATA",), "BrowserOS/Application/chrome.exe"),
            (("LOCALAPPDATA",), "BrowserOS/Application/BrowserOS.exe"),
        ):
            for directory in directories:
                root = os.environ.get(directory)
                if root and (candidate := Path(root) / executable).is_file():
                    return candidate.resolve()

        if os.name != "nt":
            for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
                if executable := shutil.which(name):
                    return Path(executable).absolute()
        raise BoardError("未找到可用的本地浏览器（Chrome / Edge / BrowserOS）", 404)

    def detect_exe_info(self):
        try:
            exe = self._exe()
        except BoardError:
            return None
        name = exe.stem.lower()
        if name == "browseros" or any(part.lower() == "browseros" for part in exe.parts[:-1]):
            kind = "browseros"
        elif name in ("msedge", "microsoft-edge"):
            kind = "edge"
        elif name in ("chrome", "google-chrome", "chromium", "chromium-browser"):
            kind = "chrome"
        else:
            kind = "custom"
        return {"exe": str(exe), "kind": kind}

    def _set_instance(self, instance_id, status, **fields):
        values = {"status": status, "updated_at": now_iso(), **fields}
        updates = ", ".join(f"{key}=?" for key in values)
        with store.write_transaction(self.hub_dir) as db:
            db.execute(f"UPDATE browser_instances SET {updates} WHERE id=?", (*values.values(), instance_id))
            return dict(db.execute("SELECT * FROM browser_instances WHERE id=?", (instance_id,)).fetchone())

    def start(self, *, startup_timeout=20, headless=True, initial_url="about:blank"):
        """Start or reuse the hub's managed instance. Chromium selects a loopback port."""
        with _browser_lock(self.hub_dir):
            return self._start(startup_timeout=startup_timeout, headless=headless, initial_url=initial_url)

    def _start(self, *, startup_timeout, headless, initial_url):
        with closing(store.connect(self.hub_dir)) as db:
            rows = db.execute(
                "SELECT * FROM browser_instances WHERE profile_dir=? AND owned=1 AND status IN ('starting','running')",
                (str(self.profile_dir),),
            ).fetchall()
            for row in rows:
                if row["hub_id"] != self.hub_id:
                    raise BoardError("BrowserOS profile already belongs to another hub identity", 409)
                if row["status"] == "starting" and not row["pid"]:
                    raise BoardError("managed BrowserOS startup has an unresolved outcome", 409)
                if not _same_process(row):
                    self._set_instance(row["id"], "stopped")
                    continue
                if self._visible != (not headless):
                    if row["status"] == "starting":
                        self._wait_for_port(row, startup_timeout)
                    return self._switch_visibility(not headless, initial_url, startup_timeout)
                _require_automation(db)
                if row["status"] == "running":
                    return dict(row)
                return self._wait_for_port(row, startup_timeout)
            _require_automation(db)

        exe = self._exe()
        config.native_path(self.profile_dir).mkdir(parents=True, exist_ok=True)
        config.native_path(self.profile_dir / "DevToolsActivePort").unlink(missing_ok=True)
        instance_id, stamp = uuid.uuid4().hex, now_iso()
        with store.write_transaction(self.hub_dir) as db:
            db.execute(
                "INSERT INTO browser_instances (id,hub_id,profile_dir,owned,status,created_at,updated_at) "
                "VALUES (?,?,?,1,'starting',?,?)", (instance_id, self.hub_id, str(self.profile_dir), stamp, stamp),
            )
        window = (["--headless=new", "--window-size=1280,840"] if headless else
                  ["--window-position=80,80", "--window-size=1200,840"])
        process = None
        self._visible = False
        try:
            process = subprocess.Popen(
                [str(exe), f"--user-data-dir={self.profile_dir}", *window, "--remote-debugging-port=0",
                 "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check", initial_url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, close_fds=True,
            )
            self._process = (instance_id, process)
            created = process_create_time(process.pid)
            if created in (None, -1):
                raise BoardError("cannot identify the new BrowserOS process", 502)
            row = self._set_instance(instance_id, "starting", pid=process.pid, pid_ctime=created)
            instance = self._wait_for_port(row, startup_timeout)
            self._visible = not headless
            return instance
        except BaseException:
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            self._process = None
            self._set_instance(instance_id, "failed")
            raise

    def active_instance(self):
        with closing(store.connect(self.hub_dir)) as db:
            rows = db.execute(
                "SELECT * FROM browser_instances WHERE hub_id=? AND status='running' "
                "ORDER BY owned DESC, updated_at DESC", (self.hub_id,),
            ).fetchall()
        for row in rows:
            if not row["owned"] or _same_process(row):
                return dict(row)
            self._set_instance(row["id"], "stopped")
        return None

    def is_visible(self) -> bool:
        instance = self.active_instance() if self._visible else None
        return bool(instance and instance["owned"])

    def switch_visibility(self, visible: bool, *, initial_url=None, startup_timeout=20):
        with _browser_lock(self.hub_dir):
            return self._switch_visibility(visible, initial_url, startup_timeout)

    def _switch_visibility(self, visible, initial_url, startup_timeout):
        with store.write_transaction(self.hub_dir) as db:
            rows = db.execute(
                "SELECT id FROM browser_instances WHERE hub_id=? AND owned=1 AND status='running'", (self.hub_id,),
            ).fetchall()
            for row in rows:
                abandon_takeover(self.hub_dir, row["id"], conn=db)
            _require_automation(db)
        for row in rows:
            self._stop(row["id"])
        return self._start(startup_timeout=startup_timeout, headless=not visible, initial_url=initial_url or _GEMINI_URL)

    def _wait_for_port(self, instance, timeout):
        port_file = config.native_path(self.profile_dir / "DevToolsActivePort")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and _same_process(instance):
            try:
                port_text, endpoint, *_ = port_file.read_text(encoding="ascii").splitlines()
                port = _port(int(port_text))
                url = urlsplit(_cdp_json(port, "/json/version")["webSocketDebuggerUrl"])
                if (url.hostname, url.port, url.path) == ("127.0.0.1", port, endpoint) and _same_process(instance):
                    return self._set_instance(instance["id"], "running", cdp_port=port)
            except (OSError, KeyError, ValueError, BoardError, http.client.HTTPException):
                pass
            time.sleep(0.05)
        raise BoardError("managed BrowserOS CDP endpoint did not become ready", 502)

    def register_external(self, cdp_port, *, instance_id=None, conn=None):
        """Record an externally managed loopback endpoint without acquiring ownership."""
        instance_id = instance_id or uuid.uuid4().hex
        port, stamp = _port(cdp_port), now_iso()
        with store.write_transaction(self.hub_dir, conn=conn) as db:
            db.execute(
                "INSERT INTO browser_instances (id,hub_id,cdp_port,owned,status,created_at,updated_at) "
                "VALUES (?,?,?,0,'running',?,?) ON CONFLICT(id) DO NOTHING",
                (instance_id, self.hub_id, port, stamp, stamp),
            )
            row = db.execute("SELECT * FROM browser_instances WHERE id=?", (instance_id,)).fetchone()
            if row["owned"] or row["hub_id"] != self.hub_id or row["cdp_port"] != port:
                raise BoardError("browser instance identifier already in use", 409)
            return dict(row)

    def stop(self, instance_id):
        """Stop an owned browser only if its recorded process identity still matches."""
        with _browser_lock(self.hub_dir):
            return self._stop(instance_id)

    def stop_own(self):
        """Stop the browser this manager started, when the server that owns the manager goes away: nothing else would
        ever stop it, and it would hold its profile folder for good."""
        if self._process:
            with suppress(BoardError, OSError, subprocess.TimeoutExpired):
                self.stop(self._process[0])

    def _stop(self, instance_id):
        with closing(store.connect(self.hub_dir)) as db:
            row = db.execute("SELECT * FROM browser_instances WHERE id=? AND hub_id=?",
                             (instance_id, self.hub_id)).fetchone()
            if not row or not row["owned"] or row["status"] not in ("starting", "running"):
                return False
            _require_automation(db)
        if not row["pid"]:
            raise BoardError("managed BrowserOS startup has an unresolved outcome", 409)
        if _same_process(row):
            if self._process and self._process[0] == instance_id:
                process = self._process[1]
                process.terminate()
                process.wait(timeout=5)
            elif os.name == "nt":
                _terminate_windows(row)
            else:
                raise BoardError("cannot stop a recovered managed browser on this platform", 409)
        if self._process and self._process[0] == instance_id:
            self._process = None
            self._visible = False
        self._set_instance(instance_id, "stopped")
        return True

    def _browser_cdp_ws(self, inst):
        return _cdp_json(inst["cdp_port"], "/json/version")["webSocketDebuggerUrl"]

    def _require_instance(self):
        inst = self.active_instance()
        if inst is None:
            raise BoardError("browser instance not found", 404)
        return inst

    def _list_tabs(self, inst):
        targets = _cdp_json(inst["cdp_port"], "/json/list")
        with closing(store.connect(self.hub_dir)) as db:
            bindings = {row["cdp_target_id"]: dict(row) for row in db.execute(
                "SELECT * FROM browser_bindings WHERE instance_id=?", (inst["id"],),
            )}
        tabs = []
        for target in targets:
            tid, url = target.get("id"), target.get("url") or ""
            if not tid or target.get("type") != "page" or url.startswith(_HIDDEN_TAB_PREFIXES):
                continue
            binding = bindings.get(tid, {})
            tabs.append({
                "target_id": tid, "url": url, "title": target.get("title") or "", "instance_id": inst["id"],
                "binding_id": binding.get("id"), "session_id": binding.get("session_id"),
                "seat_id": binding.get("seat_id"), "takeover_active": bool(binding.get("takeover_active")),
                "submission_state": binding.get("submission_state"), "conversation_id": binding.get("conversation_id"),
            })
        return tabs

    def list_tabs(self):
        inst = self.active_instance()
        return self._list_tabs(inst) if inst else []

    def open_tab(self, url=_GEMINI_URL, *, headless=True):
        inst = self.active_instance()
        if inst is None:
            inst = self.start(headless=headless, initial_url=url)
            tabs = self._list_tabs(inst)
            if tabs:
                return next((tab for tab in tabs if tab["url"] == url), tabs[0])
        else:
            tabs = self._list_tabs(inst)
            if len(tabs) == 1 and tabs[0]["url"] == "about:blank":
                return {**tabs[0], **self._navigate_tab(inst, tabs[0]["target_id"], url=url)}

        port = inst["cdp_port"]
        try:
            with closing(_CDP(self._browser_cdp_ws(inst), port)) as cdp:
                tid = cdp.call("Target.createTarget", url=url)["targetId"]
        except (*_CDP_ERRORS, KeyError):
            tid = _cdp_json(port, f"/json/new?{quote(url)}")["id"]
        for tab in self._list_tabs(inst):
            if tab["target_id"] == tid:
                return tab
        raise BoardError("browser tab not found", 404)

    def close_tab(self, target_id):
        inst = self._require_instance()
        with closing(_CDP(self._browser_cdp_ws(inst), inst["cdp_port"])) as cdp:
            if not cdp.call("Target.closeTarget", targetId=target_id).get("success"):
                raise BoardError("browser tab could not be closed", 409)
        return {"closed": True, "target_id": target_id}

    def navigate_tab(self, target_id, *, url=None, action=None):
        return self._navigate_tab(self._require_instance(), target_id, url=url, action=action)

    def _navigate_tab(self, inst, target_id, *, url=None, action=None):
        tab = self._target(inst, target_id, require_url=False)
        with closing(_CDP(tab["webSocketDebuggerUrl"], inst["cdp_port"])) as cdp:
            if action == "reload":
                cdp.call("Page.reload")
            elif action in ("back", "forward"):
                history = cdp.call("Page.getNavigationHistory")
                index = history["currentIndex"] + (-1 if action == "back" else 1)
                if 0 <= index < len(history["entries"]):
                    cdp.call("Page.navigateToHistoryEntry", entryId=history["entries"][index]["id"])
            elif url:
                if "://" not in url and not url.startswith("about:"):
                    url = "https://" + url
                result = cdp.call("Page.navigate", url=url)
                if result.get("errorText"):
                    raise BoardError(result["errorText"], 502)
        tab = self._target(inst, target_id, require_url=False)
        return {"target_id": target_id, "url": tab.get("url") or url or "", "title": tab.get("title") or ""}

    def preview_frame(self, target_id=None, *, binding_id=None, quality=65):
        if binding_id:
            with closing(store.connect(self.hub_dir)) as db:
                inst = self._binding(db, binding_id)
            target_id = inst["cdp_target_id"]
        else:
            inst = self._require_instance()
            if not target_id:
                tabs = self._list_tabs(inst)
                if not tabs:
                    raise BoardError("browser tab not found", 404)
                target_id = tabs[0]["target_id"]
        tab = self._target(inst, target_id, require_url=False)
        with closing(_CDP(tab["webSocketDebuggerUrl"], inst["cdp_port"])) as cdp:
            size = {}
            with suppress(*_CDP_ERRORS):
                size = cdp.call(
                    "Runtime.evaluate", expression="({w: window.innerWidth || 1280, h: window.innerHeight || 840})",
                    returnByValue=True,
                ).get("result", {}).get("value") or {}
            cdp.deadline = time.monotonic() + 3.0
            data = cdp.call("Page.captureScreenshot", format="jpeg", quality=quality, fromSurface=True)["data"]
        return {"data": data, "mime": "image/jpeg", "target_id": target_id, "url": tab.get("url") or "",
                "title": tab.get("title") or "", "width": size.get("w", 1280), "height": size.get("h", 840)}

    def stream_frames(self, target_id, *, quality=60, max_width=1280, max_height=840, stop_check=None):
        try:
            if stop_check and stop_check():
                return
            inst = self._require_instance()
            tab = self._target(inst, target_id, require_url=False)
            with closing(_CDP(tab["webSocketDebuggerUrl"], inst["cdp_port"], timeout=15)) as cdp:
                screenshot = {"format": "jpeg", "quality": quality, "fromSurface": True}
                yield base64.b64decode(cdp.call("Page.captureScreenshot", **screenshot)["data"])
                if stop_check and stop_check():
                    return
                try:
                    cdp.deadline = time.monotonic() + 5.0
                    cdp.call("Page.startScreencast", format="jpeg", quality=quality, maxWidth=max_width,
                             maxHeight=max_height, everyNthFrame=1)
                    while not (stop_check and stop_check()):
                        cdp.deadline = time.monotonic() + 5.0
                        try:
                            frame = cdp.next_event("Page.screencastFrame")
                        except TimeoutError:
                            if stop_check and stop_check():
                                break
                            self._target(inst, target_id, require_url=False)
                            cdp.deadline = time.monotonic() + 5.0
                            yield base64.b64decode(cdp.call("Page.captureScreenshot", **screenshot)["data"])
                        else:
                            cdp.deadline = time.monotonic() + 5.0
                            cdp.call("Page.screencastFrameAck", sessionId=frame["sessionId"])
                            yield base64.b64decode(frame["data"])
                finally:
                    with suppress(*_CDP_ERRORS):
                        cdp.deadline = time.monotonic() + 1.0
                        cdp.call("Page.stopScreencast")
        except _CDP_ERRORS:
            return

    def dispatch_view_input(self, target_id, kind, **params):
        if kind not in _INPUT_METHODS:
            raise BoardError("unsupported browser input kind")
        with _browser_lock(self.hub_dir):
            inst = self._require_instance()
            with closing(store.connect(self.hub_dir)) as db:
                binding = db.execute(
                    "SELECT takeover_active FROM browser_bindings WHERE instance_id=? AND cdp_target_id=?",
                    (inst["id"], target_id),
                ).fetchone()
            if binding is not None and not binding["takeover_active"]:
                raise BoardError("请先点击「接管操作」再直接操作席位标签页", 409)
            tab = self._target(inst, target_id, require_url=False)
            with closing(_CDP(tab["webSocketDebuggerUrl"], inst["cdp_port"])) as cdp:
                return cdp.call(_INPUT_METHODS[kind], **params)

    def login_status(self, target_id=None):
        inst = self.active_instance()
        visible = bool(inst and inst["owned"] and self._visible)
        status = {"started": inst is not None, "visible": visible, "state": "stopped", "logged_in": False,
                  "target_id": None, "url": None, "title": None, "exe": self.detect_exe_info()}
        if inst is None:
            return status
        tabs = self._list_tabs(inst)
        if target_id:
            selected = next((tab for tab in tabs if tab["target_id"] == target_id), None)
        else:
            selected = next((tab for tab in tabs if urlsplit(tab["url"]).hostname in
                             ("aistudio.google.com", "gemini.google.com", "accounts.google.com")), tabs[0] if tabs else None)
        if selected is None:
            return {**status, "state": "no_tab"}
        url = selected["url"]
        status.update(target_id=selected["target_id"], url=url, title=selected["title"], state="loading")
        if urlsplit(url).hostname == "accounts.google.com":
            return {**status, "state": "needs_login"}
        expression = """({
            editor: (location.hostname === 'gemini.google.com' &&
                !!document.querySelector('rich-textarea, .ql-editor, [contenteditable="true"][role="textbox"]')) ||
                (location.hostname === 'aistudio.google.com' &&
                !!document.querySelector('ms-prompt-input-wrapper textarea, ms-autosize-textarea textarea, textarea[aria-label*="prompt" i], textarea[aria-label*="Type something" i], ms-run-button')),
            signIn: !!document.querySelector('a[href*="accounts.google.com/ServiceLogin"], a[href*="accounts.google.com/signin"], button[aria-label*="Sign in" i]')
        })"""
        with suppress(*_CDP_ERRORS):
            tab = self._target(inst, selected["target_id"])
            with closing(_CDP(tab["webSocketDebuggerUrl"], inst["cdp_port"])) as cdp:
                observed = cdp.call("Runtime.evaluate", expression=expression, returnByValue=True)
            detected = observed.get("result", {}).get("value") or {}
            if detected.get("signIn"):
                status["state"] = "needs_login"
            elif detected.get("editor"):
                status.update(state="ready", logged_in=True)
        return status

    def _binding(self, db, binding_id):
        row = db.execute(
            "SELECT b.*, i.cdp_port, i.status AS instance_status, i.owned, i.pid, i.pid_ctime "
            "FROM browser_bindings b JOIN browser_instances i ON i.id=b.instance_id WHERE b.id=? AND i.hub_id=?",
            (binding_id, self.hub_id),
        ).fetchone()
        if not row:
            raise BoardError("browser binding not found", 404)
        return dict(row)

    def _target(self, instance, target_id, *, require_url=True):
        status = instance.get("instance_status", instance.get("status"))
        if status != "running" or instance["owned"] and not _same_process(instance):
            raise BoardError("browser instance is unavailable", 409)
        port = instance["cdp_port"]
        for target in _cdp_json(port, "/json/list"):
            if target.get("id") == target_id and target.get("type") == "page" and (not require_url or target.get("url")):
                return target
        raise BoardError("bound browser tab could not be verified", 409)

    def _tab(self, binding, *, url=None):
        tab = self._target(binding, binding["cdp_target_id"])
        if url is not None and tab["url"] != url:
            raise BoardError("bound browser tab is on a different URL", 409)
        return tab

    def bind(self, session_id, seat_id, instance_id, cdp_target_id, *, binding_id=None, page_url=None,
             conversation_id=None, job_id=None):
        """Bind an exclusive CDP page, recording the URL read from that page."""
        with automation_guard(self.hub_dir):
            return self._bind_target(instance_id, session_id, seat_id, cdp_target_id, page_url, conversation_id,
                                     binding_id=binding_id or uuid.uuid4().hex, job_id=job_id)

    def _bind_target(self, instance_id, session_id, seat_id, target_id, url, conversation_id, *,
                     binding_id=None, job_id=None, conn=None):
        with store._read_snapshot(self.hub_dir, conn) as db:
            instance = db.execute("SELECT * FROM browser_instances WHERE id=? AND hub_id=?",
                                  (instance_id, self.hub_id)).fetchone()
            _require_automation(db)
        if not instance:
            raise BoardError("browser instance not found", 404)
        observed = self._target(dict(instance), target_id)["url"]
        if url is not None and observed != url:
            raise BoardError("bound browser tab is on a different URL", 409)
        _verify_conversation_url(observed, conversation_id)
        with store.write_transaction(self.hub_dir, conn=conn) as db:
            _require_automation(db)
            current = db.execute("SELECT * FROM browser_instances WHERE id=?", (instance_id,)).fetchone()
            if current != instance:
                raise BoardError("browser instance changed during target verification", 409)
            previous = db.execute(
                "SELECT * FROM browser_bindings WHERE instance_id=? AND cdp_target_id=?", (instance_id, target_id),
            ).fetchone()
            if previous:
                if binding_id is not None or (previous["session_id"], previous["seat_id"]) != (session_id, seat_id):
                    raise BoardError("browser tab or binding identifier already in use", 409)
                binding_id = previous["id"]
                conversation_id = conversation_id or previous["conversation_id"]
                _verify_conversation_url(observed, conversation_id)
                if (observed, conversation_id) != (previous["page_url"], previous["conversation_id"]):
                    db.execute("UPDATE browser_bindings SET page_url=?,conversation_id=?,updated_at=? WHERE id=?",
                               (observed, conversation_id, now_iso(), binding_id))
            else:
                binding_id = binding_id or uuid.uuid4().hex
                if db.execute("SELECT 1 FROM browser_bindings WHERE id=?", (binding_id,)).fetchone():
                    raise BoardError("browser tab or binding identifier already in use", 409)
                db.execute(
                    "INSERT INTO browser_bindings (id,session_id,seat_id,instance_id,cdp_target_id,page_url,"
                    "conversation_id,job_id,submission_state,updated_at) VALUES (?,?,?,?,?,?,?,?,'idle',?)",
                    (binding_id, session_id, seat_id, instance_id, target_id, observed, conversation_id, job_id, now_iso()),
                )
            return self._binding(db, binding_id)

    def begin_takeover(self, binding_id):
        with _browser_lock(self.hub_dir):
            with closing(store.connect(self.hub_dir)) as db:
                binding = self._binding(db, binding_id)
                if binding["takeover_active"]:
                    return binding
                _require_automation(db)
            self._tab(binding)
            self._clear_frames()
            with store.write_transaction(self.hub_dir) as db:
                db.execute("UPDATE browser_bindings SET takeover_active=1,updated_at=? WHERE id=?",
                           (now_iso(), binding_id))
                return self._binding(db, binding_id)

    def end_takeover(self, binding_id):
        with _browser_lock(self.hub_dir):
            with closing(store.connect(self.hub_dir)) as db:
                binding = self._binding(db, binding_id)
            if not binding["takeover_active"]:
                return binding
            url, status = binding["page_url"], binding["submission_state"]
            try:
                observed = self._tab(binding)["url"]
                if binding["conversation_id"] and urlsplit(observed).netloc != urlsplit(url).netloc:
                    raise BoardError("bound conversation changed origin", 409)
                _verify_conversation_url(observed, binding["conversation_id"])
                if observed != url and status in _UNCONFIRMED:
                    status = "needs_reconciliation"
                url = observed
            except _CDP_ERRORS:
                status = "needs_reconciliation"
            with store.write_transaction(self.hub_dir) as db:
                # A concurrent operator abandonment may already have released the flag.
                db.execute("UPDATE browser_bindings SET takeover_active=0,page_url=?,submission_state=?,updated_at=? "
                           "WHERE id=? AND takeover_active=1", (url, status, now_iso(), binding_id))
                return self._binding(db, binding_id)

    def _clear_frames(self):
        with self._frames_lock:
            self._frames.clear()

    def frames(self, binding_id):
        """Return buffered frames for one binding, or an empty list during takeover."""
        try:
            with automation_guard(self.hub_dir), self._frames_lock:
                return [frame.copy() for owner, frame in self._frames if owner == binding_id]
        except BrowserPaused:
            self._clear_frames()
            return []

    def capture_frame(self, binding_id):
        """Capture one preview frame via CDP and retain at most frame_limit frames.

        Close the screencast session before releasing the takeover lock so that
        frames cannot continue arriving during a human session.
        """
        try:
            with automation_guard(self.hub_dir):
                with closing(store.connect(self.hub_dir)) as db:
                    binding = self._binding(db, binding_id)
                tab = self._tab(binding, url=binding["page_url"])
                with closing(_CDP(tab["webSocketDebuggerUrl"], binding["cdp_port"])) as cdp:
                    cdp.call("Page.startScreencast", format="jpeg", quality=65, maxWidth=1280, maxHeight=720)
                    try:
                        frame = cdp.next_event("Page.screencastFrame")
                        cdp.call("Page.screencastFrameAck", sessionId=frame["sessionId"])
                    finally:
                        cdp.call("Page.stopScreencast")
                with self._frames_lock:
                    self._frames.append((binding_id, frame))
                return frame.copy()
        except BrowserPaused:
            self._clear_frames()
            return None

    def send_input(self, binding_id, kind, *, human=False, **params):
        """Send CDP mouse, keyboard or text input. Human input requires takeover."""
        if kind not in _INPUT_METHODS:
            raise BoardError("unsupported browser input kind")
        with _browser_lock(self.hub_dir):
            with closing(store.connect(self.hub_dir)) as db:
                binding = self._binding(db, binding_id)
                if human:
                    if not binding["takeover_active"]:
                        raise BoardError("human input requires active takeover of this tab", 409)
                else:
                    _require_automation(db)
            tab = self._tab(binding, url=None if human else binding["page_url"])
            with closing(_CDP(tab["webSocketDebuggerUrl"], binding["cdp_port"])) as cdp:
                return cdp.call(_INPUT_METHODS[kind], **params)

    def record_submission(self, binding_id, job_id, message_ordinal, *, conn=None, submission_state="pending"):
        """Persist send intent before clicking. Only a fresh intent authorizes a click."""
        if not isinstance(job_id, str) or not job_id or type(message_ordinal) is not int or message_ordinal < 1:
            raise BoardError("a job id and positive message ordinal are required")
        if submission_state not in ("pending", "sending"):
            raise BoardError("invalid browser send intent state")
        with store.write_transaction(self.hub_dir, conn=conn) as db:
            _require_automation(db)
            row = self._binding(db, binding_id)
            current = row["message_ordinal"]
            if (job_id, message_ordinal) == (row["job_id"], current):
                return {**row, "should_send": False}
            if row["submission_state"] in _UNCONFIRMED or message_ordinal != current + 1:
                raise BoardError("previous browser submission must be reconciled", 409)
            if submission_state == "sending" and db.execute(
                "SELECT 1 FROM browser_bindings WHERE session_id=? AND seat_id=? AND id<>? AND job_id=? "
                "AND message_ordinal>0 LIMIT 1", (row["session_id"], row["seat_id"], binding_id, job_id),
            ).fetchone():
                return {**row, "should_send": False}
            db.execute("UPDATE browser_bindings SET job_id=?,message_ordinal=?,submission_state=?,"
                       "updated_at=? WHERE id=?", (job_id, message_ordinal, submission_state, now_iso(), binding_id))
            return {**self._binding(db, binding_id), "should_send": True}

    def confirm_submission(self, binding_id, job_id, message_ordinal, *, page_url=None, conversation_id=None):
        """Confirm an adapter-observed submission on its original CDP tab."""
        return self.reconcile_binding(binding_id, job_id, message_ordinal, observed_ordinal=message_ordinal,
                                      page_url=page_url, conversation_id=conversation_id)

    def reconcile_binding(self, binding_id, job_id, message_ordinal, *, observed_ordinal=None, page_url=None,
                          conversation_id=None):
        """Resolve a pending send only on positive browser evidence for this ordinal.

        The adapter supplies the ordinal it observed on this page. Missing or
        older evidence leaves the send pending, so reconnecting never resends it.
        """
        if not job_id or type(message_ordinal) is not int or message_ordinal < 1:
            raise BoardError("a job id and positive message ordinal are required")
        with automation_guard(self.hub_dir):
            with closing(store.connect(self.hub_dir)) as db:
                row = self._binding(db, binding_id)
            if (job_id, message_ordinal) != (row["job_id"], row["message_ordinal"]):
                raise BoardError("submission identity does not match the binding", 409)
            if conversation_id is not None and row["conversation_id"] not in (None, conversation_id):
                raise BoardError("conversation does not match the binding", 409)
            if row["conversation_id"] and page_url not in (None, row["page_url"]):
                raise BoardError("bound conversation URL changed", 409)
            if conversation_id and not row["conversation_id"] and page_url in (None, row["page_url"]):
                raise BoardError("a new conversation requires its verified URL", 409)
            actual_url = self._tab(row, url=page_url or row["page_url"])["url"]
            _verify_conversation_url(actual_url, conversation_id)
            if observed_ordinal is None:
                return row
            if type(observed_ordinal) is not int or observed_ordinal not in (message_ordinal - 1, message_ordinal):
                raise BoardError("observed message ordinal does not match the binding", 409)
            if observed_ordinal != message_ordinal:
                return row
            with store.write_transaction(self.hub_dir) as db:
                latest = self._binding(db, binding_id)
                if (latest["job_id"], latest["message_ordinal"]) != (job_id, message_ordinal):
                    raise BoardError("submission changed during reconciliation", 409)
                conversation = conversation_id or row["conversation_id"]
                if (latest["submission_state"], latest["page_url"], latest["conversation_id"]) != (
                    "confirmed", actual_url, conversation
                ):
                    db.execute("UPDATE browser_bindings SET submission_state='confirmed',page_url=?,"
                               "conversation_id=?,updated_at=? WHERE id=?",
                               (actual_url, conversation, now_iso(), binding_id))
                return self._binding(db, binding_id)


def bind_target(root, *, instance_id, session_id, seat_id, target_id, url, conversation_id=None, conn=None) -> dict:
    """Upsert a verified page for its owning session and seat, preserving send state."""
    for value, label in ((instance_id, "browser instance id"), (session_id, "session id"), (seat_id, "seat id"),
                         (target_id, "CDP target id"), (url, "page URL")):
        _identifier(value, label)
    manager = BrowserManager(root)
    return manager._bind_target(instance_id, session_id, seat_id, target_id, url, conversation_id, conn=conn)


def abandon_takeover(root, instance_id, *, reason="operator_abandoned", conn=None) -> dict:
    """Release takeover for an instance even when CDP or its page is unavailable."""
    manager = BrowserManager(root)
    _identifier(reason, "abandonment reason")
    with store.write_transaction(manager.hub_dir, conn=conn) as db:
        if not db.execute("SELECT 1 FROM browser_instances WHERE id=? AND hub_id=?",
                          (instance_id, manager.hub_id)).fetchone():
            raise BoardError("browser instance not found", 404)
        rows = db.execute(
            "UPDATE browser_bindings SET takeover_active=0,submission_state='needs_reconciliation',updated_at=? "
            "WHERE instance_id=? AND takeover_active=1 RETURNING *", (now_iso(), instance_id),
        )
        bindings = [dict(row) for row in rows]
        return {"instance_id": instance_id, "reason": reason, "abandoned": len(bindings), "bindings": bindings}


def _reject_gate_claim(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "gate_verified" or (
                key in ("provenance", "source", "kind") and child == "gate_verified"
            ):
                raise BoardError("gate_verified provenance requires independent Hub evidence", 403)
            _reject_gate_claim(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _reject_gate_claim(child)


def _identifier(value, label):
    if not isinstance(value, str) or not value.strip():
        raise BoardError(f"{label} is required")
    return value


def _subtask_key(session_id, task_id, attempt):
    if type(attempt) is not int or attempt < 1:
        raise BoardError("attempt must be a positive integer")
    return _identifier(session_id, "session id"), _identifier(task_id, "task id"), attempt


def _subtask(db, key):
    row = db.execute("SELECT * FROM subtasks WHERE session_id=? AND task_id=? AND attempt=?", key).fetchone()
    return store.row_dict(row)


def register_subtask(hub_dir, session_id, task_id, attempt=1, *, parent_turn_id=None, parent_task_id=None,
                     project_id=None, native_task_id=None, assignee=None, input_ref=None, scope_cwd=None,
                     acceptance=None, provenance=None, conn=None):
    """Register the immutable input and routing of a logical subtask attempt."""
    key = _subtask_key(session_id, task_id, attempt)
    _reject_gate_claim({"provenance": provenance, "acceptance": acceptance})
    values = {
        "parent_turn_id": parent_turn_id, "parent_task_id": parent_task_id, "project_id": project_id,
        "native_task_id": native_task_id, "assignee": assignee, "input_ref": input_ref,
        "scope_cwd": scope_cwd, "acceptance": acceptance,
    }
    acceptance_json = store.dumps(acceptance)
    values["acceptance"] = json.loads(acceptance_json)
    with store.write_transaction(hub_dir, conn=conn) as db:
        _require_automation(db)
        previous = _subtask(db, key)
        if previous is not None:
            if any(previous[field] != value for field, value in values.items()):
                raise BoardError("subtask attempt already registered with different inputs", 409)
            return previous
        if not db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone():
            raise BoardError("session not found", 404)
        stamp = now_iso()
        db.execute(
            "INSERT INTO subtasks (session_id,task_id,attempt,parent_turn_id,parent_task_id,project_id,native_task_id,"
            "assignee,input_ref,scope_cwd,acceptance_json,status,provenance,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,'registered','self_reported',?,?)",
            (*key, parent_turn_id, parent_task_id, project_id, native_task_id, assignee, input_ref, scope_cwd,
             acceptance_json, stamp, stamp),
        )
        return _subtask(db, key)


_EVENT_FIELDS = ("producer_seq", "action_id", "kind", "source", "target_summary", "artifact_ref", "payload")
_TERMINAL = {"completed", "failed", "cancelled"}
_TASK_STATUS = {
    "start": "running", "started": "running", "task_started": "running", "running": "running",
    "action_started": "running", "waiting_human": "waiting_human", "blocked": "blocked",
    "completed": "completed", "failed": "failed", "cancelled": "cancelled",
}


def _journal_event(db, key, task, event, *, parent_summary=False):
    _reject_gate_claim(event)
    for field, value in zip(("session_id", "task_id", "attempt"), key):
        if field in event and event[field] != value:
            raise BoardError(f"subtask event {field} does not match its journal", 409)
    event_id = _identifier(event.get("event_id"), "event id")
    _identifier(event.get("kind"), "event kind")
    producer_seq = event.get("producer_seq")
    if producer_seq is not None and (type(producer_seq) is not int or producer_seq < 0):
        raise BoardError("producer_seq must be a nonnegative integer")
    data = {field: event.get(field) for field in _EVENT_FIELDS}
    if data["kind"] == "done":
        data["kind"] = "completed"
    for field in ("action_id", "source", "target_summary", "artifact_ref"):
        if data[field] is not None and not isinstance(data[field], str):
            raise BoardError(f"{field} must be a string")
    if not parent_summary and data["source"] == "parent_summary":
        raise BoardError("parent summary events require the parent summary import", 403)
    data["source"] = "parent_summary" if parent_summary else data["source"] or "self_reported"
    payload = store.dumps(data["payload"])
    data["payload"] = json.loads(payload)
    lookup = "SELECT * FROM subtask_events WHERE session_id=? AND task_id=? AND attempt=? AND event_id=?"
    previous = store.row_dict(db.execute(lookup, (*key, event_id)).fetchone())
    stamp = now_iso()
    if previous:
        existing = {field: previous[field] for field in _EVENT_FIELDS}
        if existing["kind"] == "done":
            existing["kind"] = "completed"
        existing_json = json.dumps(existing, ensure_ascii=False, sort_keys=True)
        incoming_json = json.dumps(data, ensure_ascii=False, sort_keys=True)
        if existing_json == incoming_json:
            return {**previous, "dedup": True, "conflict": False}
        # Preserve both envelopes, including metadata when only metadata differs.
        duplicate = db.execute(
            "SELECT 1 FROM subtask_conflicts WHERE session_id=? AND task_id=? AND attempt=? "
            "AND event_id=? AND incoming_payload_json=? LIMIT 1", (*key, event_id, incoming_json),
        ).fetchone() is not None
        if not duplicate:
            db.execute(
                "INSERT INTO subtask_conflicts (session_id,task_id,attempt,event_id,existing_payload_json,"
                "incoming_payload_json,created_at) VALUES (?,?,?,?,?,?,?)",
                (*key, event_id, existing_json, incoming_json, stamp),
            )
        return {**previous, "dedup": duplicate, "conflict": True}

    db.execute(
        "INSERT INTO subtask_events (session_id,task_id,attempt,event_id,producer_seq,action_id,kind,source,"
        "target_summary,artifact_ref,payload_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (*key, event_id, producer_seq, data["action_id"], data["kind"], data["source"], data["target_summary"],
         data["artifact_ref"], payload, stamp),
    )
    if parent_summary:
        status = data["payload"].get("status")
    else:
        status = _TASK_STATUS.get(data["kind"])
    current = "completed" if task["status"] == "done" else task["status"]
    if producer_seq is not None and status and status not in _TERMINAL:
        placeholders = ",".join("?" for _ in _TASK_STATUS)
        newer = db.execute(
            f"SELECT 1 FROM subtask_events WHERE session_id=? AND task_id=? AND attempt=? "
            f"AND source=? AND producer_seq>? AND kind IN ({placeholders}) LIMIT 1",
            (*key, data["source"], producer_seq, *_TASK_STATUS),
        ).fetchone()
        if newer:
            status = None
    if current in _TERMINAL:
        status = current
    status = status or current
    provenance = task["provenance"]
    if parent_summary and (status != current or current == "registered"):
        provenance = "parent_summary"
    elif not parent_summary and status != current:
        provenance = "self_reported"
    db.execute("UPDATE subtasks SET status=?,provenance=?,updated_at=? WHERE session_id=? AND task_id=? AND attempt=?",
               (status, provenance, stamp, *key))
    return {**store.row_dict(db.execute(lookup, (*key, event_id)).fetchone()), "dedup": False, "conflict": False}


def _ingest_legacy_event(hub_dir, session_id, task_id, attempt, event=None, *, conn=None, **fields):
    key = _subtask_key(session_id, task_id, attempt)
    if event is not None and fields:
        raise BoardError("provide a subtask event or event fields")
    event = fields if event is None else event
    if not isinstance(event, dict):
        raise BoardError("subtask event must be an object")
    with store.write_transaction(hub_dir, conn=conn) as db:
        _require_automation(db)
        task = _subtask(db, key)
        if task is None:
            raise BoardError("subtask attempt not found", 404)
        return _journal_event(db, key, task, event)


def _accept_legacy_events(ingest):
    # The CLI and HTTP facade still forward the Wave C event envelope.
    @wraps(ingest)
    def accept(root, sid, *args, **fields):
        if args or "attempt" in fields:
            return _ingest_legacy_event(root, sid, *args, **fields)
        return ingest(root, sid, **fields)
    return accept


@_accept_legacy_events
def ingest_subtask_event(root, sid, *, parent_turn_id, attempt_id=1, event_id, task_id, status,
                         summary="", provenance="self_reported", payload=None, conn=None) -> dict:
    """Record the parent's event and update the task attempt in the same transaction."""
    key = _subtask_key(sid, task_id, attempt_id)
    _identifier(parent_turn_id, "parent turn id")
    # The MCP bridge carries legacy event metadata through the payload.
    metadata = payload if isinstance(payload, dict) else {}
    parent_task_id, native_task_id = metadata.get("parent_task_id"), metadata.get("native_task_id")
    event = {"event_id": event_id, "kind": status, "target_summary": summary or metadata.get("target_summary"),
             "source": provenance, "payload": payload}
    event.update({key: metadata[key] for key in ("producer_seq", "action_id", "artifact_ref") if key in metadata})
    _reject_gate_claim(event)
    with store.write_transaction(root, conn=conn) as db:
        _require_automation(db)
        task = _subtask(db, key)
        if task is None:
            if parent_task_id is not None and (parent_task_id == task_id or not db.execute(
                "SELECT 1 FROM subtasks WHERE session_id=? AND parent_turn_id=? AND task_id=?",
                (sid, parent_turn_id, _identifier(parent_task_id, "parent task id")),
            ).fetchone()):
                raise BoardError("parent task must belong to this turn")
            parent = db.execute("SELECT project_id FROM turns WHERE session_id=? AND id=?",
                                (sid, parent_turn_id)).fetchone()
            task = register_subtask(root, *key, parent_turn_id=parent_turn_id, parent_task_id=parent_task_id,
                                    native_task_id=native_task_id, project_id=parent[0] if parent else None, conn=db)
        elif task["parent_turn_id"] != parent_turn_id:
            raise BoardError("subtask attempt does not belong to the parent turn", 403)
        elif any(value is not None and task[name] != value for name, value in
                 (("parent_task_id", parent_task_id), ("native_task_id", native_task_id))):
            raise BoardError("subtask identity has already been set", 409)
        return _journal_event(db, key, task, event)


def list_subtask_conflicts(root, sid, *, parent_turn_id=None, conn=None) -> list[dict]:
    """Read conflicting envelopes in recording order within the selected parent."""
    sql = ("SELECT c.*, t.parent_turn_id FROM subtask_conflicts c JOIN subtasks t "
           "USING (session_id, task_id, attempt) WHERE c.session_id=?")
    args = [sid]
    if parent_turn_id is not None:
        sql += " AND t.parent_turn_id=?"
        args.append(parent_turn_id)
    with store._read_snapshot(root, conn) as db:
        return [store.row_dict(row) for row in db.execute(sql + " ORDER BY c.id", args)]


def replay_subtask_events(hub_dir, session_id, after_hub_seq=0, task_id=None):
    """Read committed events in Hub order with an exclusive resume cursor."""
    with closing(store.connect(hub_dir)) as db:
        sql = "SELECT * FROM subtask_events WHERE session_id=? AND hub_seq>?"
        args = [session_id, after_hub_seq]
        if task_id is not None:
            sql += " AND task_id=?"
            args.append(task_id)
        return [store.row_dict(row) for row in db.execute(sql + " ORDER BY hub_seq", args)]


def import_parent_summary(hub_dir, session_id, parent_turn_id, summaries, *, summary_id="parent-summary", conn=None):
    """Import reported results for the parent's registered subtasks in one transaction."""
    _identifier(parent_turn_id, "parent turn id")
    _identifier(summary_id, "summary id")
    reports = []
    for report in summaries:
        if not isinstance(report, dict):
            raise BoardError("parent summary must contain subtask objects")
        _reject_gate_claim(report)
        key = _subtask_key(session_id, report.get("task_id"), report.get("attempt", 1))
        if report.get("session_id", session_id) != session_id or report.get("parent_turn_id", parent_turn_id) != parent_turn_id:
            raise BoardError("parent summary does not match the parent turn", 409)
        status = report.get("status")
        if status is not None and status not in (*_TERMINAL, "blocked", "waiting_human", "running"):
            raise BoardError("invalid parent summary status")
        reports.append((key, {"event_id": summary_id, "kind": "parent_summary", "payload": report,
                              "target_summary": report.get("target_summary"), "artifact_ref": report.get("artifact_ref")}))
    with store.write_transaction(hub_dir, conn=conn) as db:
        _require_automation(db)
        for key, _ in reports:
            task = _subtask(db, key)
            if task is None or task["parent_turn_id"] != parent_turn_id:
                raise BoardError("subtask attempt does not belong to the parent turn", 409)
        return [_journal_event(db, key, _subtask(db, key), event, parent_summary=True) for key, event in reports]


def list_subtasks(hub_dir, session_id, *, parent_turn_id=None, project_id=None, task_id=None):
    with closing(store.connect(hub_dir)) as db:
        sql = "SELECT * FROM subtasks WHERE session_id=?"
        args = [session_id]
        for column, value in (("parent_turn_id", parent_turn_id), ("project_id", project_id), ("task_id", task_id)):
            if value is not None:
                sql += f" AND {column}=?"
                args.append(value)
        return [store.row_dict(row) for row in db.execute(sql + " ORDER BY created_at, task_id, attempt", args)]
