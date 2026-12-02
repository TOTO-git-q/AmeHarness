import base64
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest

from drivers import gemini_web
from ameharness import browser, config, store
from ameharness.browser import (
    BrowserManager,
    BrowserPaused,
    abandon_takeover,
    bind_target,
    import_parent_summary,
    ingest_subtask_event,
    list_subtask_conflicts,
    list_subtasks,
    register_subtask,
    replay_subtask_events,
)
from ameharness.contracts import BoardError


HOME = "https://gemini.google.com/app"


@pytest.fixture
def tmp_path():
    # Inherit the Windows sandbox temp root's ACL, as in test_foundation.py.
    root = Path(tempfile.gettempdir()).resolve()
    directory = root / f"browser-{uuid4().hex[:10]}"
    directory.mkdir()
    try:
        yield directory
    finally:
        if directory.resolve() == directory and directory.parent == root:
            shutil.rmtree(config.native_path(directory, force=True))


@pytest.fixture
def hub(tmp_path):
    root = tmp_path / "hub"
    store.create_session(root, "Browser and Dot", tmp_path, session_id="session")
    return root


@pytest.fixture
def tabs(hub, monkeypatch):
    pages = {
        target_id: {"id": target_id, "type": "page", "url": HOME,
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:9222/devtools/page/{target_id}"}
        for target_id in ("tab-a", "tab-b")
    }
    calls = []

    class FakeCDP:
        def __init__(self, endpoint, port):
            assert port == 9222
            self.target = endpoint.rsplit("/", 1)[-1]

        def call(self, method, **params):
            calls.append((self.target, method, params))
            return {}

        def next_event(self, method):
            assert method == "Page.screencastFrame"
            return {"sessionId": len(calls), "data": "ZnJhbWU="}

        def close(self):
            pass

    monkeypatch.setattr(browser, "_cdp_json", lambda port, path: list(pages.values()))
    monkeypatch.setattr(browser, "_CDP", FakeCDP)
    manager = BrowserManager(hub, frame_limit=2)
    instance = manager.register_external(9222)["id"]
    for seat in ("a", "b"):
        manager.bind("session", seat, instance, f"tab-{seat}", binding_id=seat)
    return manager, instance, pages, calls


def test_managed_lifecycle_uses_isolated_profile_and_only_stops_owned_process(hub, tmp_path, monkeypatch):
    app = tmp_path / "local" / "BrowserOS" / "Application"
    app.mkdir(parents=True)
    exe = app / "chrome.exe"
    exe.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    for variable in ("HB_BROWSER_EXE", "HB_BROWSEROS_EXE", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        monkeypatch.delenv(variable, raising=False)
    manager = BrowserManager(hub)
    process_table = {}
    launches = []

    class Process:
        pid = 1234

        def __init__(self, argv, **kwargs):
            launches.append(argv)
            process_table[self.pid] = 5678
            profile = Path(next(arg.partition("=")[2] for arg in argv if arg.startswith("--user-data-dir=")))
            assert profile == hub / "browseros_profile"
            (profile / "DevToolsActivePort").write_text("41738\n/devtools/browser/managed\n", encoding="ascii")

        def poll(self):
            return None if self.pid in process_table else 0

        def terminate(self):
            del process_table[self.pid]

        def wait(self, timeout):
            assert timeout > 0 and self.poll() == 0

    monkeypatch.setattr(browser.subprocess, "Popen", Process)
    monkeypatch.setattr(browser, "process_create_time", process_table.get)
    def cdp_json(port, path):
        if path == "/json/list":
            return [{"id": "managed-tab", "type": "page", "url": HOME}]
        assert path == "/json/version"
        return {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/managed"}

    monkeypatch.setattr(browser, "_cdp_json", cdp_json)
    external = manager.register_external(9999)
    managed = manager.start()
    assert managed["owned"] == 1 and managed["cdp_port"] == 41738 and managed["pid_ctime"] == 5678
    assert launches[0][0] == str(exe)
    assert "--remote-debugging-address=127.0.0.1" in launches[0]
    assert "--headless=new" in launches[0] and "--window-size=1280,840" in launches[0]
    assert BrowserManager(hub).start()["id"] == managed["id"]
    assert len(launches) == 1 and not manager.stop(external["id"])
    assert manager.stop(managed["id"]) and process_table == {}
    assert not manager.stop(managed["id"])
    with closing(store.connect(hub)) as db:
        assert dict(db.execute("SELECT owned, status FROM browser_instances WHERE id=?", (external["id"],))
                    .fetchone()) == {"owned": 0, "status": "running"}

    restarted = manager.start()
    process_table[1234] = 9876
    assert manager.stop(restarted["id"])
    assert process_table == {1234: 9876}

    headless = manager.start()
    assert manager.active_instance()["id"] == headless["id"]
    manager.bind("session", "a", headless["id"], "managed-tab", binding_id="visible-test")
    manager.begin_takeover("visible-test")
    visible = manager.switch_visibility(True)
    assert manager.is_visible() and visible["id"] != headless["id"]
    assert launches[-1][-1] == HOME
    assert "--window-position=80,80" in launches[-1] and "--window-size=1200,840" in launches[-1]
    assert "--headless=new" not in launches[-1]
    assert manager.start(headless=False)["id"] == visible["id"]
    with closing(store.connect(hub)) as db:
        previous = db.execute("SELECT status FROM browser_instances WHERE id=?", (headless["id"],)).fetchone()
        binding = db.execute("SELECT takeover_active,submission_state FROM browser_bindings "
                             "WHERE id='visible-test'").fetchone()
    assert previous["status"] == "stopped" and tuple(binding) == (0, "needs_reconciliation")

    headless_again = manager.start(initial_url="about:blank")
    assert not manager.is_visible() and headless_again["id"] != visible["id"]
    assert launches[-1][-1] == "about:blank" and "--headless=new" in launches[-1]
    process_table.clear()
    assert manager.active_instance()["id"] == external["id"]
    with closing(store.connect(hub)) as db:
        assert db.execute("SELECT status FROM browser_instances WHERE id=?", (headless_again["id"],)
                          ).fetchone()["status"] == "stopped"


def test_executable_precedence_and_kind(hub, tmp_path, monkeypatch):
    local, program, program_x86 = (tmp_path / name for name in ("local", "program", "program-x86"))
    for name, directory in (("LOCALAPPDATA", local), ("PROGRAMFILES", program), ("PROGRAMFILES(X86)", program_x86)):
        monkeypatch.setenv(name, str(directory))
    for name in ("HB_BROWSER_EXE", "HB_BROWSEROS_EXE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(browser.shutil, "which", lambda name: None)
    manager = BrowserManager(hub)
    with pytest.raises(BoardError) as error:
        manager._exe()
    assert error.value.status == 404 and manager.detect_exe_info() is None

    installs = [
        (local / "BrowserOS/Application/BrowserOS.exe", "browseros"),
        (local / "BrowserOS/Application/chrome.exe", "browseros"),
        (program / "Microsoft/Edge/Application/msedge.exe", "edge"),
        (program_x86 / "Microsoft/Edge/Application/msedge.exe", "edge"),
        (program_x86 / "Google/Chrome/Application/chrome.exe", "chrome"),
        (program / "Google/Chrome/Application/chrome.exe", "chrome"),
        (local / "Google/Chrome/Application/chrome.exe", "chrome"),
    ]
    for executable, kind in installs:
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.touch()
        assert manager._exe() == executable.resolve()
        assert manager.detect_exe_info() == {"exe": str(executable.resolve()), "kind": kind}

    legacy, configured = tmp_path / "legacy.exe", tmp_path / "custom.exe"
    legacy.touch()
    configured.touch()
    monkeypatch.setenv("HB_BROWSEROS_EXE", str(legacy))
    assert manager._exe() == legacy.resolve()
    monkeypatch.setenv("HB_BROWSER_EXE", str(configured))
    assert manager.detect_exe_info() == {"exe": str(configured.resolve()), "kind": "custom"}
    assert BrowserManager(hub, exe=legacy)._exe() == legacy.resolve()


def test_failed_launch_is_recorded_and_explicit_executable_is_used(hub, tmp_path, monkeypatch):
    exe = tmp_path / "custom-browser.exe"
    exe.touch()

    def fail_launch(argv, **kwargs):
        assert argv[0] == str(exe)
        raise OSError("execution failed")

    monkeypatch.setattr(browser.subprocess, "Popen", fail_launch)
    with pytest.raises(OSError, match="execution failed"):
        BrowserManager(hub, exe=exe).start()
    with closing(store.connect(hub)) as db:
        assert db.execute("SELECT status FROM browser_instances").fetchone()["status"] == "failed"


def test_list_tabs_filters_internal_targets_and_joins_bindings(tabs):
    manager, instance, pages, _ = tabs
    manager.begin_takeover("a")
    pages["tab-a"]["title"] = "Seat A"
    pages["manual"] = {"id": "manual", "type": "page", "url": "about:blank"}
    for name, url in (
        ("toolbar", "chrome://webui-toolbar/"), ("tools", "devtools://devtools/"),
        ("omnibox", "chrome://omnibox-popup/"),
    ):
        pages[name] = {"id": name, "type": "page", "url": url}
    pages["worker"] = {"id": "worker", "type": "worker", "url": HOME}
    pages["missing-id"] = {"type": "page", "url": HOME}

    first, second, manual = manager.list_tabs()
    assert first == {"target_id": "tab-a", "url": HOME, "title": "Seat A", "instance_id": instance,
                     "binding_id": "a", "session_id": "session", "seat_id": "a", "takeover_active": True,
                     "submission_state": "idle", "conversation_id": None}
    assert second["binding_id"] == "b" and not second["takeover_active"]
    assert manual["target_id"] == "manual" and manual["binding_id"] is None


def test_open_navigate_preview_and_close_tab(hub, monkeypatch):
    manager = BrowserManager(hub)
    instance = manager.register_external(9222)
    pages = {}
    calls = []

    def add_page(target, url):
        pages[target] = {"id": target, "type": "page", "url": url, "title": target,
                         "webSocketDebuggerUrl": f"ws://127.0.0.1:9222/devtools/page/{target}"}

    def cdp_json(port, path):
        assert port == 9222
        if path == "/json/version":
            return {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/root"}
        if path == "/json/new?https%3A//example.org/fallback":
            add_page("fallback", "https://example.org/fallback")
            return pages["fallback"]
        assert path == "/json/list"
        return list(pages.values())

    class FakeCDP:
        def __init__(self, endpoint, port):
            assert port == 9222
            self.target = endpoint.rsplit("/", 1)[-1]

        def call(self, method, **params):
            calls.append((self.target, method, params))
            if method == "Page.navigate":
                pages[self.target]["url"] = params["url"]
            elif method == "Target.createTarget":
                if params["url"].endswith("/fallback"):
                    raise BoardError("target creation unavailable", 502)
                add_page("new", params["url"])
                return {"targetId": "new"}
            elif method == "Target.closeTarget":
                return {"success": pages.pop(params["targetId"], None) is not None}
            elif method == "Page.getNavigationHistory":
                return {"currentIndex": 1, "entries": [{"id": 11}, {"id": 12}, {"id": 13}]}
            elif method == "Runtime.evaluate":
                assert "window.innerWidth" in params["expression"]
                return {"result": {"value": {"w": 900, "h": 600}}}
            elif method == "Page.captureScreenshot":
                return {"data": "ZnJhbWU="}
            return {}

        def close(self):
            pass

    monkeypatch.setattr(browser, "_cdp_json", cdp_json)
    monkeypatch.setattr(browser, "_CDP", FakeCDP)
    add_page("blank", "about:blank")
    assert manager.open_tab(HOME)["target_id"] == "blank"
    assert calls[-1] == ("blank", "Page.navigate", {"url": HOME})
    tab = manager.open_tab("https://example.org/")
    assert (tab["target_id"], tab["url"], tab["instance_id"]) == ("new", "https://example.org/", instance["id"])
    assert calls[-1] == ("root", "Target.createTarget", {"url": "https://example.org/"})
    assert manager.open_tab("https://example.org/fallback")["target_id"] == "fallback"

    assert manager.navigate_tab("new", url="example.org/login") == {
        "target_id": "new", "url": "https://example.org/login", "title": "new",
    }
    manager.navigate_tab("new", action="reload")
    assert calls[-1] == ("new", "Page.reload", {})
    for action, entry in (("back", 11), ("forward", 13)):
        manager.navigate_tab("new", action=action)
        assert calls[-2:] == [("new", "Page.getNavigationHistory", {}),
                              ("new", "Page.navigateToHistoryEntry", {"entryId": entry})]

    manager.bind("session", "a", instance["id"], "new", binding_id="preview")
    assert manager.preview_frame(binding_id="preview", quality=42) == {
        "data": "ZnJhbWU=", "mime": "image/jpeg", "target_id": "new", "title": "new",
        "url": "https://example.org/login", "width": 900, "height": 600,
    }
    assert calls[-1] == ("new", "Page.captureScreenshot", {"format": "jpeg", "quality": 42, "fromSurface": True})
    assert manager.close_tab("new") == {"closed": True, "target_id": "new"}
    assert calls[-1] == ("root", "Target.closeTarget", {"targetId": "new"})
    assert [tab["target_id"] for tab in manager.list_tabs()] == ["blank", "fallback"]


def test_view_input_allows_unbound_tabs_and_requires_takeover_for_seats(tabs):
    manager, _, pages, calls = tabs
    pages["manual"] = {**pages["tab-a"], "id": "manual", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/manual"}
    manager.dispatch_view_input("manual", "text", text="login")
    assert calls == [("manual", "Input.insertText", {"text": "login"})]
    with pytest.raises(BoardError) as error:
        manager.dispatch_view_input("tab-a", "text", text="blocked")
    assert error.value.status == 409 and len(calls) == 1
    manager.begin_takeover("a")
    manager.dispatch_view_input("tab-a", "mouse", type="mouseMoved", x=5, y=6)
    manager.dispatch_view_input("tab-a", "keyboard", type="keyDown", key="Enter")
    assert calls[-2:] == [("tab-a", "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 5, "y": 6}),
                          ("tab-a", "Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter"})]


def test_login_status_uses_google_host_and_editor(hub, monkeypatch):
    manager = BrowserManager(hub)
    stopped = manager.login_status()
    assert stopped == {"started": False, "visible": False, "state": "stopped", "logged_in": False,
                       "target_id": None, "url": None, "title": None, "exe": manager.detect_exe_info()}
    manager.register_external(9222)
    pages = []
    monkeypatch.setattr(browser, "_cdp_json", lambda port, path: pages)
    assert manager.login_status()["state"] == "no_tab"
    login_url = "https://accounts.google.com/signin"
    test_tab = {"id": "test", "type": "page", "url": login_url, "title": "Sign in",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/test"}
    pages.extend([{"id": "blank", "type": "page", "url": "about:blank"}, test_tab])
    status = manager.login_status()
    assert status["started"] and not status["logged_in"] and not status["visible"]
    assert (status["state"], status["target_id"], status["url"]) == ("needs_login", "test", login_url)

    class EditorCDP:
        reply = {"editor": True, "signIn": False}

        def __init__(self, endpoint, port):
            assert endpoint == test_tab["webSocketDebuggerUrl"] and port == 9222

        def call(self, method, *, expression, returnByValue):
            assert method == "Runtime.evaluate" and returnByValue
            assert "rich-textarea" in expression and "accounts.google.com/ServiceLogin" in expression
            return {"result": {"value": dict(self.reply)}}

        def close(self):
            pass

    monkeypatch.setattr(browser, "_CDP", EditorCDP)
    test_tab.update(url=HOME, title="Gemini")
    status = manager.login_status("test")
    assert status["state"] == "ready" and status["logged_in"]
    assert (status["target_id"], status["url"], status["title"]) == ("test", HOME, "Gemini")
    EditorCDP.reply = {"editor": True, "signIn": True}
    guest = manager.login_status("test")
    assert guest["state"] == "needs_login" and not guest["logged_in"]


def test_stream_yields_screenshot_acks_frames_and_keeps_idle_target_alive(tabs, monkeypatch):
    manager, _, _, calls = tabs
    events = iter([{"sessionId": 7, "data": "bGl2ZQ=="}, TimeoutError()])

    class StreamCDP:
        def __init__(self, endpoint, port, timeout):
            assert endpoint.endswith("/tab-a") and port == 9222 and timeout == 15

        def call(self, method, **params):
            calls.append((method, params))
            return {"data": "c3RpbGw="} if method == "Page.captureScreenshot" else {}

        def next_event(self, name):
            assert name == "Page.screencastFrame"
            event = next(events)
            if isinstance(event, TimeoutError):
                raise event
            return event

        def close(self):
            calls.append(("closed", {}))

    monkeypatch.setattr(browser, "_CDP", StreamCDP)
    stopped = False
    with closing(manager.stream_frames("tab-a", stop_check=lambda: stopped)) as stream:
        assert next(stream) == b"still"
        assert next(stream) == b"live"
        assert calls[-1] == ("Page.screencastFrameAck", {"sessionId": 7})
        assert next(stream) == b"still"
        stopped = True
        assert list(stream) == []
    assert [method for method, _ in calls] == [
        "Page.captureScreenshot", "Page.startScreencast", "Page.screencastFrameAck",
        "Page.captureScreenshot", "Page.stopScreencast", "closed",
    ]


def test_binding_exclusivity_and_page_identity(tabs):
    manager, instance, pages, _ = tabs
    with pytest.raises(BoardError, match="already in use"):
        manager.bind("session", "other", instance, "tab-a")
    pages["tab-c"] = {"id": "tab-c", "type": "worker", "url": HOME}
    with pytest.raises(BoardError, match="could not be verified"):
        manager.bind("session", "other", instance, "tab-c")


def test_bounded_screencast_acks_and_stops_each_capture(tabs):
    manager, _, _, calls = tabs
    captures = [manager.capture_frame("a") for _ in range(3)]
    assert manager.frames("a") == captures[1:]
    assert manager.frames("b") == []
    assert [method for _, method, _ in calls] == [
        "Page.startScreencast", "Page.screencastFrameAck", "Page.stopScreencast",
    ] * 3
    assert calls[4][2] == {"sessionId": captures[1]["sessionId"]}


def test_takeover_gates_all_seats_and_can_end_after_a_login_redirect(tabs):
    manager, _, pages, calls = tabs
    manager.capture_frame("b")
    manager.send_input("a", "mouse", type="mouseMoved", x=9, y=7)
    assert calls[-1] == ("tab-a", "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 9, "y": 7})
    assert manager.begin_takeover("a")["takeover_active"] == 1
    restarted = BrowserManager(manager.hub_dir)
    assert restarted.begin_takeover("a")["takeover_active"] == 1
    count = len(calls)
    with pytest.raises(BrowserPaused):
        restarted.begin_takeover("b")
    with pytest.raises(BrowserPaused):
        restarted.send_input("b", "keyboard", type="keyDown", key="Enter")
    with pytest.raises(BoardError, match="requires active takeover"):
        restarted.send_input("b", "text", human=True, text="wrong tab")
    assert manager.capture_frame("b") is None and manager.frames("b") == []
    assert len(calls) == count

    pages["tab-a"]["url"] = "https://accounts.google.com/signin"
    restarted.send_input("a", "keyboard", human=True, type="keyDown", key="Enter")
    restarted.send_input("a", "text", human=True, text="human input")
    assert calls[-1] == ("tab-a", "Input.insertText", {"text": "human input"})
    with pytest.raises(BrowserPaused):
        manager.record_submission("b", "job", 1)
    pages["tab-a"]["url"] = f"{HOME}/abcdef01"
    handback = restarted.end_takeover("a")
    assert handback["takeover_active"] == 0 and handback["page_url"] == pages["tab-a"]["url"]
    assert manager.capture_frame("b") is not None


@pytest.mark.parametrize("closed", [False, True])
def test_abandon_takeover_after_navigation_or_closure(tabs, monkeypatch, closed):
    manager, instance, pages, _ = tabs
    manager.record_submission("a", "job", 1)
    manager.begin_takeover("a")
    if closed:
        del pages["tab-a"]
    else:
        pages["tab-a"]["url"] = "https://accounts.google.com/signin"
    with store.write_transaction(manager.hub_dir) as db:
        db.execute("UPDATE browser_instances SET owned=1,pid=1234,pid_ctime=123 WHERE id=?", (instance,))
    monkeypatch.setattr(browser, "process_create_time", lambda pid: None)
    with pytest.raises(BrowserPaused):
        manager.stop(instance)

    recovered = abandon_takeover(manager.hub_dir, instance, reason="operator_recovered")
    assert recovered["reason"] == "operator_recovered" and recovered["abandoned"] == 1
    row, = recovered["bindings"]
    assert (row["id"], row["submission_state"], row["takeover_active"]) == ("a", "needs_reconciliation", 0)
    assert (row["job_id"], row["message_ordinal"]) == ("job", 1)
    assert abandon_takeover(manager.hub_dir, instance)["abandoned"] == 0
    assert manager.record_submission("b", "next-job", 1)["should_send"]
    assert manager.stop(instance)


def test_end_takeover_releases_a_closed_tab(tabs):
    manager, _, pages, _ = tabs
    manager.begin_takeover("a")
    del pages["tab-a"]
    row = manager.end_takeover("a")
    assert (row["submission_state"], row["takeover_active"]) == ("needs_reconciliation", 0)
    assert manager.capture_frame("b") is not None


def test_bind_target_verifies_url_conversation_and_target_ownership(tabs):
    manager, instance, pages, _ = tabs
    manager.record_submission("a", "job", 1)
    url = f"{HOME}/abcdef01"
    pages["tab-a"]["url"] = url
    options = dict(instance_id=instance, session_id="session", seat_id="a", target_id="tab-a", url=url)
    with pytest.raises(BoardError, match="different URL"):
        bind_target(manager.hub_dir, **{**options, "url": HOME})
    with pytest.raises(BoardError, match="absent"):
        bind_target(manager.hub_dir, **options, conversation_id="abcdef02")
    with pytest.raises(BoardError, match="already in use"):
        bind_target(manager.hub_dir, **{**options, "seat_id": "b"})
    row = bind_target(manager.hub_dir, **options, conversation_id="abcdef01")
    assert (row["id"], row["page_url"], row["conversation_id"]) == ("a", url, "abcdef01")
    assert (row["job_id"], row["message_ordinal"], row["submission_state"]) == ("job", 1, "pending")
    assert bind_target(manager.hub_dir, **options) == row
    pages["tab-c"] = {**pages["tab-a"], "id": "tab-c"}
    with store.write_transaction(manager.hub_dir) as db:
        created = bind_target(manager.hub_dir, **{**options, "target_id": "tab-c"}, conn=db)
    assert created["id"] != row["id"] and created["submission_state"] == "idle"


def test_takeover_drains_inflight_automation_and_driver_skips_pump(tabs, monkeypatch):
    manager, _, _, _ = tabs
    monkeypatch.setenv("HARNESS_HUB_DIR", str(manager.hub_dir))
    driver = gemini_web.Browser("unused")
    entered, requested, release = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def mcp_call(name, args, timeout):
        calls.append(name)
        if name == "act":
            entered.set()
            assert release.wait(3)

    monkeypatch.setattr(driver, "_call", mcp_call)

    def takeover():
        requested.set()
        return manager.begin_takeover("a")

    with ThreadPoolExecutor(max_workers=2) as pool:
        action = pool.submit(driver.click, 7, 10, 20)
        assert entered.wait(3)
        handover = pool.submit(takeover)
        try:
            assert requested.wait(3) and not handover.done()
            with closing(store.connect(manager.hub_dir)) as db:
                assert db.execute("SELECT takeover_active FROM browser_bindings WHERE id='a'").fetchone()[0] == 0
        finally:
            release.set()
        action.result(timeout=3)
        assert handover.result(timeout=3)["takeover_active"] == 1

    driver.pump(7)
    with pytest.raises(BrowserPaused):
        driver.js(7, "document.body.click()")
    with pytest.raises(BrowserPaused):
        driver.click(7, 10, 20)
    assert calls == ["act"]
    manager.end_takeover("a")
    driver.pump(7)
    assert calls == ["act", "screenshot"]


def test_takeover_flag_reaches_a_driver_subprocess(tabs, monkeypatch):
    manager, _, _, _ = tabs
    monkeypatch.setenv("HARNESS_HUB_DIR", str(manager.hub_dir))
    code = """
from drivers.gemini_web import Browser
driver = Browser("an endpoint that must never be opened during takeover")
driver.pump(7)
assert driver.n == 0
"""
    manager.begin_takeover("a")
    result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def test_submission_recovery_uses_tab_job_and_ordinal(tabs):
    manager, _, pages, _ = tabs
    assert manager.record_submission("a", "job", 1)["should_send"]
    recovered = BrowserManager(manager.hub_dir)
    assert not recovered.record_submission("a", "job", 1)["should_send"]
    assert recovered.reconcile_binding("a", "job", 1, observed_ordinal=0)["submission_state"] == "pending"
    with pytest.raises(BoardError, match="ordinal"):
        recovered.reconcile_binding("a", "job", 1, observed_ordinal=2)
    with pytest.raises(BoardError, match="must be reconciled"):
        recovered.record_submission("a", "job", 2)
    with pytest.raises(BoardError, match="identity"):
        recovered.confirm_submission("a", "different-job", 1)
    pages["tab-a"]["url"] = url = f"{HOME}/abcdef01"
    pages["tab-b"]["url"] = f"{HOME}/abcdef02"
    with pytest.raises(BoardError, match="different URL"):
        recovered.confirm_submission("a", "job", 1, page_url=pages["tab-b"]["url"], conversation_id="abcdef02")
    with pytest.raises(BoardError, match="absent from the verified tab URL"):
        recovered.confirm_submission("a", "job", 1, page_url=url, conversation_id="abcdef02")
    confirmed = recovered.confirm_submission("a", "job", 1, page_url=url, conversation_id="abcdef01")
    assert confirmed["submission_state"] == "confirmed" and confirmed["conversation_id"] == "abcdef01"
    assert recovered.confirm_submission("a", "job", 1) == confirmed
    assert not recovered.record_submission("a", "job", 1)["should_send"]
    assert recovered.record_submission("a", "job", 2)["message_ordinal"] == 2
    assert recovered.record_submission("b", "job-b", 1)["message_ordinal"] == 1


def test_submission_and_dot_writes_can_roll_back_with_caller_transaction(tabs):
    manager, _, _, _ = tabs
    hub = manager.hub_dir
    with pytest.raises(RuntimeError, match="rollback"):
        with store.write_transaction(hub) as db:
            assert manager.record_submission("a", "job", 1, conn=db)["should_send"]
            register_subtask(hub, "session", "dot", conn=db)
            ingest_subtask_event(hub, "session", "dot", 1, event_id="start", kind="start", conn=db)
            raise RuntimeError("rollback")
    assert list_subtasks(hub, "session") == [] and replay_subtask_events(hub, "session") == []
    assert manager.record_submission("a", "job", 1)["should_send"]


def test_dot_journal_replays_hub_order_and_dedups_within_session_task_attempt(hub, tmp_path):
    store.create_session(hub, "Other session", tmp_path, session_id="other")
    for session_id, task, attempt in (("session", "a", 1), ("session", "a", 2), ("session", "b", 1), ("other", "a", 1)):
        register_subtask(hub, session_id, task, attempt, parent_turn_id="parent", acceptance=["gate"])
    event = {"event_id": "shared", "producer_seq": 2, "kind": "completed", "payload": {"a": 1, "b": 2}}
    first = ingest_subtask_event(hub, "session", "a", 1, event)
    with ThreadPoolExecutor(max_workers=4) as pool:
        keys = [("session", "a", 2), ("session", "b", 1), ("other", "a", 1), ("session", "b", 1)]
        parallel = list(pool.map(lambda key: ingest_subtask_event(hub, *key, event), keys))
    assert parallel[1]["hub_seq"] == parallel[3]["hub_seq"]
    dup = ingest_subtask_event(hub, "session", "a", 1, {**event, "payload": {"b": 2, "a": 1}})
    assert dup["dedup"] and dup["hub_seq"] == first["hub_seq"]
    late = ingest_subtask_event(hub, "session", "a", 1, event_id="start", producer_seq=1, kind="start")
    events = replay_subtask_events(hub, "session")
    assert [row["hub_seq"] for row in events] == sorted(row["hub_seq"] for row in events)
    assert len(events) == 4
    assert [row["hub_seq"] for row in replay_subtask_events(hub, "session", first["hub_seq"], "a")] == [
        parallel[0]["hub_seq"], late["hub_seq"],
    ]
    assert list_subtasks(hub, "session", task_id="a")[0]["status"] == "completed"
    assert register_subtask(hub, "session", "a", parent_turn_id="parent", acceptance=["gate"])["status"] == "completed"
    with pytest.raises(BoardError, match="different inputs"):
        register_subtask(hub, "session", "a", parent_turn_id="another")


def test_dot_conflicts_keep_both_payloads_without_overwriting(hub):
    register_subtask(hub, "session", "a")
    first = ingest_subtask_event(hub, "session", "a", 1, event_id="same", kind="start", payload={"body": "old"})
    changed = ingest_subtask_event(hub, "session", "a", 1, event_id="same", kind="completed", payload={"body": "new"})
    assert changed["hub_seq"] == first["hub_seq"] and changed["conflict"]
    retry = ingest_subtask_event(hub, "session", "a", 1, event_id="same", kind="completed", payload={"body": "new"})
    assert retry["hub_seq"] == first["hub_seq"] and retry["conflict"] and retry["dedup"]
    assert list_subtasks(hub, "session")[0]["status"] == "running"
    assert replay_subtask_events(hub, "session")[0]["payload"] == {"body": "old"}
    with closing(store.connect(hub)) as db:
        row, = db.execute("SELECT existing_payload_json, incoming_payload_json FROM subtask_conflicts").fetchall()
    assert json.loads(row[0])["payload"] == {"body": "old"}
    assert json.loads(row[1])["payload"] == {"body": "new"}


def test_dot_done_transition_and_conflict_are_atomic(hub):
    options = dict(parent_turn_id="parent", attempt_id=2, task_id="dot")
    ingest_subtask_event(hub, "session", **options, event_id="start", status="running")
    completed = dict(event_id="finish", status="done", summary="Reported", payload={"body": "original"})
    with pytest.raises(RuntimeError, match="rollback completion"):
        with store.write_transaction(hub) as db:
            event = ingest_subtask_event(hub, "session", **options, **completed, conn=db)
            assert event["kind"] == "completed"
            assert db.execute("SELECT status FROM subtasks WHERE attempt=2").fetchone()[0] == "completed"
            assert db.execute("SELECT kind FROM subtask_events WHERE event_id='finish'").fetchone()[0] == "completed"
            raise RuntimeError("rollback completion")
    assert list_subtasks(hub, "session")[0]["status"] == "running"
    assert [row["event_id"] for row in replay_subtask_events(hub, "session")] == ["start"]

    event = ingest_subtask_event(hub, "session", **options, **completed)
    assert list_subtasks(hub, "session")[0]["status"] == "completed"
    canonical = ingest_subtask_event(hub, "session", **options, **{**completed, "status": "completed"})
    assert canonical["dedup"] and canonical["hub_seq"] == event["hub_seq"]
    changed = {**completed, "payload": {"body": "changed"}}
    with store.write_transaction(hub) as db:
        first = ingest_subtask_event(hub, "session", **options, **changed, conn=db)
        again = ingest_subtask_event(hub, "session", **options, **changed, conn=db)
        assert first["conflict"] and not first["dedup"]
        assert again["conflict"] and again["dedup"]
        conflict, = list_subtask_conflicts(hub, "session", parent_turn_id="parent", conn=db)
    assert conflict["attempt"] == 2 and conflict["event_id"] == "finish"
    assert conflict["existing_payload"]["payload"] == completed["payload"]
    assert conflict["incoming_payload"]["payload"] == changed["payload"]
    assert list_subtask_conflicts(hub, "session", parent_turn_id="other") == []
    with pytest.raises(BoardError, match="does not belong"):
        ingest_subtask_event(hub, "session", **{**options, "parent_turn_id": "other"}, **completed)


@pytest.mark.parametrize("claim", [
    {"provenance": "gate_verified"}, {"source": "gate_verified"}, {"kind": "gate_verified"},
    {"payload": {"receipts": [{"provenance": "gate_verified"}]}},
])
def test_dot_rejects_forged_provenance(hub, claim):
    register_subtask(hub, "session", "a", parent_turn_id="parent")
    with pytest.raises(BoardError, match="independent Hub evidence"):
        ingest_subtask_event(hub, "session", "a", 1, {"event_id": "fake", "kind": "start", **claim})
    with pytest.raises(BoardError, match="independent Hub evidence"):
        register_subtask(hub, "session", "fake", provenance="gate_verified")
    with pytest.raises(BoardError, match="independent Hub evidence"):
        import_parent_summary(hub, "session", "parent", [{"task_id": "a", **claim}])
    assert replay_subtask_events(hub, "session") == []


def test_parent_summary_is_idempotent_and_bound_to_parent(hub):
    register_subtask(hub, "session", "a", parent_turn_id="parent")
    register_subtask(hub, "session", "b", parent_turn_id="other")
    report = {"task_id": "a", "status": "completed", "artifact_ref": "report.md"}
    with pytest.raises(BoardError, match="does not belong"):
        import_parent_summary(hub, "session", "parent", [report, {"task_id": "b"}])
    assert replay_subtask_events(hub, "session") == []
    event, = import_parent_summary(hub, "session", "parent", [report])
    again, = import_parent_summary(hub, "session", "parent", [report])
    assert again["dedup"] and again["hub_seq"] == event["hub_seq"]
    assert event["source"] == "parent_summary" and event["artifact_ref"] == "report.md"
    task, = list_subtasks(hub, "session", parent_turn_id="parent")
    assert task["status"] == "completed" and task["provenance"] == "parent_summary"


def test_dot_writes_pause_during_takeover_and_resume_after_handback(tabs):
    manager, _, _, _ = tabs
    hub = manager.hub_dir
    register_subtask(hub, "session", "b", parent_turn_id="parent")
    manager.begin_takeover("a")
    with pytest.raises(BrowserPaused):
        register_subtask(hub, "session", "new")
    with pytest.raises(BrowserPaused):
        ingest_subtask_event(hub, "session", "b", 1, event_id="start", kind="start")
    with pytest.raises(BrowserPaused):
        ingest_subtask_event(hub, "session", parent_turn_id="parent", task_id="b", event_id="start", status="running")
    with pytest.raises(BrowserPaused):
        import_parent_summary(hub, "session", "parent", [{"task_id": "b"}])
    assert replay_subtask_events(hub, "session") == []
    manager.end_takeover("a")
    assert not ingest_subtask_event(hub, "session", "b", 1, event_id="start", kind="start")["dedup"]


class DriverClock:
    def __init__(self):
        self.now = 0

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("crash", [True, False])
def test_gemini_send_intent_is_durable_before_click_and_deduplicated(tabs, monkeypatch, crash):
    manager, _, pages, _ = tabs
    monkeypatch.setenv("HARNESS_HUB_DIR", str(manager.hub_dir))
    monkeypatch.setenv("HARNESS_SESSION", "session")
    monkeypatch.setenv("HARNESS_SEAT", "a")
    monkeypatch.setenv("HARNESS_TURN", "turn-a")
    monkeypatch.delenv("HARNESS_JOB_ID", raising=False)
    monkeypatch.delenv("HARNESS_TURN_ID", raising=False)
    monkeypatch.delenv("HB_BROWSEROS_CDP_PORT", raising=False)
    monkeypatch.setattr(gemini_web, "time", DriverClock())
    url = f"{HOME}/abcdef01"
    pages["tab-a"]["url"] = pages["tab-b"]["url"] = url
    pages["tab-a"] = pages.pop("tab-a")  # Check the other target at the identical URL first.
    marker = None
    clicked, opened, closed, events = [], [], [], []

    class VerifyCDP:
        def __init__(self, endpoint, port):
            self.target = endpoint.rsplit("/", 1)[-1]

        def call(self, method, *, expression, returnByValue):
            assert method == "Runtime.evaluate" and returnByValue and marker in expression
            return {"result": {"value": self.target == "tab-a"}}

        def close(self):
            pass

    def journal():
        with closing(store.connect(manager.hub_dir)) as db:
            return tuple(db.execute(
                "SELECT job_id,message_ordinal,submission_state,page_url,conversation_id FROM browser_bindings "
                "WHERE id='a'",
            ).fetchone())

    def mcp_call(self, name, args, timeout):
        nonlocal marker
        if name == "tabs":
            if args["action"] == "new":
                opened.append(args["url"])
                return "opened page 7"
            if args["action"] == "close":
                closed.append(args["page"])
            return ""
        assert args["page"] == 7
        if name == "act":
            assert journal() == ("turn-a", 1, "sending", url, "abcdef01")
            clicked.append(args["kind"])
            if crash:
                raise SystemExit(77)
            return "ok"
        if name == "screenshot":
            return ""
        if name == "read":
            return "complete reply"
        code = args["code"]
        if "setAttribute(\"data-hb-target-" in code:
            marker = re.search(r"data-hb-target-[0-9a-f]+", code)[0]
            return json.dumps(url)
        if "return {host:" in code:
            return json.dumps({"host": "gemini.google.com", "url": url, "convo": "abcdef01", "editor": True,
                               "queries": len(clicked), "responses": len(clicked), "ids": ["new"] if clicked else [],
                               "fresh": bool(clicked), "text": "complete reply", "footer": 1,
                               "animating": False, "stop": False})
        if "ClipboardEvent" in code:
            return json.dumps("prompt")
        if "getBoundingClientRect" in code:
            return '{"x":1,"y":2}'
        return "true"

    def run_driver():
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"prompt")))
        gemini_web.main()

    monkeypatch.setattr(browser, "_CDP", VerifyCDP)
    monkeypatch.setattr(gemini_web.Browser, "_call", mcp_call)
    monkeypatch.setattr(gemini_web, "emit", events.append)
    monkeypatch.setattr(sys, "argv", ["gemini_web.py", "--no-tools", "--conversation", "abcdef01"])
    if crash:
        with pytest.raises(SystemExit) as exc:
            run_driver()
        assert exc.value.code == 77
    else:
        run_driver()
        assert events[-1]["result"]["response"] == "complete reply"
    assert journal()[2] == ("sending" if crash else "confirmed")
    with pytest.raises(SystemExit) as retry:
        run_driver()
    assert retry.value.code == 4
    assert opened == [url] and clicked == ["click_at"]
    assert closed == ([] if crash else [7])


def test_gemini_retries_input_readiness_on_the_same_live_conversation(monkeypatch):
    clock = DriverClock()
    pumps = []

    class Driver:
        def pump(self, page):
            pumps.append(page)

    monkeypatch.setattr(gemini_web, "time", clock)
    monkeypatch.setitem(gemini_web.CFG, "ready_timeout_sec", 45)

    def tab_state(b, page):
        if clock.now == 45:
            raise RuntimeError("temporary BrowserOS evaluation timeout")
        return {"host": "gemini.google.com", "convo": "abcdef01", "editor": clock.now >= 48}

    monkeypatch.setattr(gemini_web, "state", tab_state)
    observed = gemini_web.wait_ready(Driver(), 7, "abcdef01")
    assert observed["convo"] == "abcdef01" and observed["editor"] and clock.now == 48
    assert len(pumps) == 49 and set(pumps) == {7}

    monkeypatch.setattr(gemini_web, "state", lambda b, page: {
        "host": "gemini.google.com", "convo": "abcdef01", "editor": False,
    })
    with pytest.raises(gemini_web.InputNotReady):
        gemini_web.wait_ready(Driver(), 7, "abcdef01")


@pytest.mark.parametrize(('url', 'blocked', 'conversation', 'event', 'reason', 'exit_code'), [
    ('https://accounts.google.com/signin', None, None, 'auth_or_captcha_needed', 'sign-in', 4),
    (HOME, 'unusual traffic', None, 'auth_or_captcha_needed', 'unusual traffic', 4),
    ('https://example.org/redirect', None, None, 'tab_navigated', 'unexpected_host', 4),
    ('https://gemini.google.com/redirect', None, None, 'tab_navigated', 'unexpected_path', 4),
    (f'{HOME}/abcdef02', None, None, 'tab_navigated', 'conversation_changed', 4),
    (HOME, None, 'abcdef01', 'tab_navigated', 'conversation_not_found', 3),
])
def test_gemini_readiness_reports_the_first_blocked_or_diverted_page(
        monkeypatch, capfd, url, blocked, conversation, event, reason, exit_code):
    clock = DriverClock()
    calls = []

    def mcp_call(self, name, args, timeout):
        calls.append((name, args))
        if name == 'tabs' and args['action'] == 'new':
            return 'opened page 7'
        if name == 'evaluate':
            return json.dumps({'url': url, 'host': url.split('/')[2], 'blocked': blocked, 'editor': False, 'loaded': True,
                               'convo': 'abcdef02' if url.endswith('/abcdef02') else None})
        return ''

    monkeypatch.delenv('HARNESS_SESSION', raising=False)
    monkeypatch.delenv('HARNESS_BOARD_SESSION', raising=False)
    monkeypatch.setattr(gemini_web, 'time', clock)
    monkeypatch.setattr(gemini_web.Browser, '_call', mcp_call)
    monkeypatch.setattr(sys, 'stdin', io.TextIOWrapper(io.BytesIO(b'prompt')))
    args = ['--conversation', conversation] if conversation else []
    monkeypatch.setattr(sys, 'argv', ['gemini_web.py', '--no-tools', *args])
    with pytest.raises(SystemExit) as exc:
        gemini_web.main()
    assert exc.value.code == exit_code
    diagnostic, terminal = [json.loads(line) for line in capfd.readouterr().out.splitlines()]
    assert diagnostic == {'event': event, 'url': url, 'reason': reason}
    assert terminal['event'] == 'result' and terminal['result']['status'] == 'ERROR'
    assert set(terminal['result']) == {'status', 'error'}
    expected_calls = ['tabs', 'tabs', 'screenshot', 'evaluate']
    if exit_code == 3:
        assert calls[-1] == ('tabs', {'action': 'close', 'page': 7})
        expected_calls.append('tabs')
    assert [name for name, _ in calls] == expected_calls
    assert clock.now == 0


@pytest.mark.parametrize(('observed', 'event', 'reason'), [
    ({'url': HOME, 'host': 'gemini.google.com', 'blocked': 'captcha'}, 'auth_or_captcha_needed', 'captcha'),
    ({'url': HOME, 'host': 'gemini.google.com', 'convo': None}, 'tab_navigated', 'conversation_changed'),
    ({'url': f'{HOME}/abcdef02', 'host': 'gemini.google.com', 'convo': 'abcdef02'},
     'tab_navigated', 'conversation_changed'),
])
def test_gemini_answer_reports_a_bound_tab_problem_on_the_first_poll(monkeypatch, capsys, observed, event, reason):
    clock = DriverClock()
    monkeypatch.setattr(gemini_web, 'time', clock)
    monkeypatch.setitem(gemini_web.CFG, 'poll_sec', 1)

    class Driver:
        def pump(self, page):
            assert page == 7

        def js(self, page, code):
            assert page == 7 and 'const SEEN = ["old"];' in code
            return observed

    handle = {'id': 'abcdef01', 'sent': True}
    with pytest.raises(gemini_web.NeedsPerson):
        gemini_web.answer(Driver(), 7, {'ids': ['old']}, handle, binding_id='binding-a')
    assert json.loads(capsys.readouterr().out) == {'event': event, 'url': observed['url'], 'reason': reason,
                                                 'binding_id': 'binding-a'}
    assert clock.now == 1 and handle == {'id': 'abcdef01', 'sent': True}


def test_gemini_reads_a_long_reply_and_closing_hb_fence_from_dom_chunks():
    full = "a" * 511 + "🌟" + "b" * 6200 + "\n\nCode snippet\n```\nrun --seat worker inspect\n```"
    utf16 = full.encode("utf-16-le")
    offsets = []

    class Driver:
        def js(self, page, code):
            assert page == 7
            if "data-hb-full" not in code:
                assert "const SEEN = [\"old\"]" in code
                return {"length": len(full)}
            assert "el.innerText" in code
            offset = int(re.search(r"const offset = (\d+);", code)[1])
            offsets.append(offset)
            chunk = utf16[2 * offset:2 * (offset + 512)]
            return {"chunk": chunk.decode("utf-16-le", "surrogatepass"), "done": 2 * (offset + 512) >= len(utf16)}

        def call(self, *args):
            pytest.fail("the capped Markdown transport was used")

    reply = gemini_web.final_markdown(Driver(), 7, ["old"])
    assert offsets == list(range(0, len(utf16) // 2, 512))
    assert reply == full.replace("Code snippet\n```", "```hb")


@pytest.mark.parametrize("tab_b_updates", [True, False])
def test_concurrent_gemini_tabs_ignore_each_others_history_links(monkeypatch, tab_b_updates):
    class Clock(threading.local):
        def __init__(self):
            self.now = 0

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    monkeypatch.setattr(gemini_web, "time", Clock())
    monkeypatch.setitem(gemini_web.CFG, "poll_sec", 1)
    monkeypatch.setitem(gemini_web.CFG, "stable_polls", 2)
    arrivals = threading.Barrier(2)
    polls = {"a": 0, "b": 0}
    handles = {page: {"sent": False, "id": None} for page in polls}
    ids = {"a": "abcdef01", "b": "abcdef02"}
    emitted = []

    class Driver:
        def pump(self, page):
            pass

    def tab_state(driver, page, seen):
        polls[page] += 1
        if polls[page] == 1:
            arrivals.wait(timeout=3)
        conversation = ids[page] if polls[page] >= 4 and (page == "a" or tab_b_updates) else None
        other = "b" if page == "a" else "a"
        return {"host": "gemini.google.com", "convo": conversation, "fresh": True, "text": page,
                "stop": False, "animating": False, "footer": 1, "responses": 1,
                "links": [f"/app/{ids[other]}", f"/app/{ids[page]}"]}

    monkeypatch.setattr(gemini_web, "state", tab_state)
    monkeypatch.setattr(gemini_web, "emit", lambda event: emitted.append((threading.current_thread().name, event)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(gemini_web.answer, Driver(), page, {"ids": [], "links": []}, handle, stream_text=False)
                for page, handle in handles.items()]
        for job in jobs:
            job.result(timeout=3)
    assert handles["a"] == {"sent": True, "id": ids["a"]}
    assert handles["b"] == ({"sent": True, "id": ids["b"]} if tab_b_updates else {"sent": False, "id": None})
    assert {event["conversation_id"] for _, event in emitted} == ({ids["a"], ids["b"]} if tab_b_updates else {ids["a"]})


def test_cdp_websocket_handles_interleaved_fragmented_events():
    received = []

    class Debugger(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def frame(self, opcode, data, *, final=True):
            self.wfile.write(bytes(((0x80 if final else 0) | opcode, len(data))) + data)

        def do_GET(self):
            key = self.headers["Sec-WebSocket-Key"]
            accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
            self.send_response(101)
            self.send_header("Sec-WebSocket-Accept", accept.decode())
            self.end_headers()
            flags, size = self.rfile.read(2)
            assert flags == 0x81 and size & 0x80
            mask = self.rfile.read(4)
            raw = self.rfile.read(size & 127)
            command = json.loads(bytes(byte ^ mask[i % 4] for i, byte in enumerate(raw)))
            received.append(command)
            self.frame(1, b'{"method":"Example.', final=False)
            self.frame(0, b'event","params":{"val":9}}')
            self.frame(1, json.dumps({"id": command["id"], "result": {"ok": True}}).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Debugger) as server:
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        port = server.server_port
        try:
            with closing(browser._CDP(f"ws://127.0.0.1:{port}/devtools/page/a", port)) as cdp:
                assert cdp.call("Example.command", text="hello") == {"ok": True}
                assert cdp.next_event("Example.event") == {"val": 9}
        finally:
            server.shutdown()
            serving.join(timeout=3)
    assert received == [{"id": 1, "method": "Example.command", "params": {"text": "hello"}}]
