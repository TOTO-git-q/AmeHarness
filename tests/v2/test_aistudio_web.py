"""Tests for Google AI Studio Web Playground driver, local web tool loop, and login detection."""

from contextlib import closing
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ameharness import adapters, browser as hub_browser, config, store
from ameharness.browser import BrowserManager
from drivers import aistudio_web, web_tools
from drivers.llm_api import LocalToolset


@pytest.fixture
def tmp_path():
    root = Path(tempfile.gettempdir()).resolve()
    directory = root / f"aistudio-web-{uuid4().hex[:10]}"
    directory.mkdir()
    try:
        yield directory
    finally:
        if directory.resolve() == directory and directory.parent == root:
            shutil.rmtree(config.native_path(directory, force=True), ignore_errors=True)


def test_web_tools_json_legacy_and_access_guards(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("line1\nline2\n", encoding="utf-8")

    # JSON single + array parsing
    reply_single = 'Let me check.\n```hb-tools\n{"tool": "read_file", "path": "a.txt", "start_line": 1}\n```'
    assert web_tools.parse_web_tools(reply_single) == [("read_file", {"path": "a.txt", "start_line": 1})]

    reply_multi = (
        'Editing now\n```hb-tools\n'
        '[{"tool": "write_file", "path": "b.txt", "content": "hello\\nworld"},'
        ' {"tool": "edit_file", "path": "a.txt", "old_text": "line2", "new_text": "LINE2"}]\n'
        '```'
    )
    calls = web_tools.parse_web_tools(reply_multi)
    assert calls == [
        ("write_file", {"path": "b.txt", "content": "hello\nworld"}),
        ("edit_file", {"path": "a.txt", "old_text": "line2", "new_text": "LINE2"}),
    ]

    # Legacy line syntax fallback
    reply_legacy = "```hb-tools\nls . 2\nread a.txt 1 2\n```"
    assert web_tools.parse_web_tools(reply_legacy) == [
        ("list_dir", {"path": ".", "depth": 2}),
        ("read_file", {"path": "a.txt", "start_line": 1, "end_line": 2}),
    ]

    # Plain answer without block -> None
    assert web_tools.parse_web_tools("All done, no tools needed.") is None

    # Read access rejects writes/shell
    ro_ts = LocalToolset(str(ws), [], "read")
    ro_prompts = []

    def ask_ro(msg):
        ro_prompts.append(msg)
        if len(ro_prompts) == 1:
            return '```hb-tools\n{"tool": "write_file", "path": "evil.txt", "content": "x"}\n```'
        return "Blocked write noticed."

    ans = web_tools.run_web_tool_loop(ask_ro, "Check workspace", ro_ts, access="read", min_gap_sec=0)
    assert ans == "Blocked write noticed."
    assert not (ws / "evil.txt").exists()
    assert "Permission denied" in ro_prompts[1]

    # Write access executes writes inside workspace & confines external paths
    rw_ts = LocalToolset(str(ws), [], "write")
    outside = tmp_path / "escape.txt"
    rw_prompts = []

    def ask_rw(msg):
        rw_prompts.append(msg)
        if len(rw_prompts) == 1:
            return (
                '```hb-tools\n'
                '[{"tool": "write_file", "path": "sub/out.txt", "content": "created"},'
                f' {{"tool": "write_file", "path": {json.dumps(str(outside))}, "content": "bad"}}]\n'
                '```'
            )
        return "Created sub/out.txt."

    ans_rw = web_tools.run_web_tool_loop(ask_rw, "Build out.txt", rw_ts, access="write", min_gap_sec=0)
    assert ans_rw == "Created sub/out.txt."
    assert (ws / "sub" / "out.txt").read_text(encoding="utf-8") == "created"
    assert not outside.exists()


class _FakeCDPBrowser:
    def __init__(self, script_fn):
        self.script_fn = script_fn
        self.pages = {}
        self.next_page = 1
        self.closed = []
        self.sent_prompts = []
        self.opened_urls = []
        self.instance_id = "inst-1"
        self.cdp_port = 9222
        self.targets = []
        self.hub_dir = None

    def available(self):
        return True

    def _ensure_instance(self):
        return None

    def _targets(self):
        return list(self.targets)

    def _remember(self, target_id):
        p = self.next_page
        self.next_page += 1
        self.pages[p] = target_id
        return p

    def target_id(self, page):
        return self.pages.get(page)

    def pump(self, page):
        return None

    def call(self, name, args, timeout=90, *, before_call=None):
        if before_call:
            before_call()
        if name == "tabs" and args.get("action") == "new":
            url = args["url"]
            self.opened_urls.append(url)
            tid = f"tid-{self.next_page}"
            self.targets.append({"id": tid, "type": "page", "url": url})
            return str(self._remember(tid))
        if name == "tabs" and args.get("action") == "close":
            self.closed.append(args.get("page"))
            return ""
        return ""

    def js(self, page, code, timeout_ms=20000):
        return self.script_fn(page, code, self)


def test_aistudio_driver_fresh_tool_loop_thoughts_and_stepstream(tmp_path, monkeypatch, capsys):
    hub = tmp_path / "hub"
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    hub.mkdir(parents=True)
    monkeypatch.setenv("HARNESS_HUB_DIR", str(hub))

    state = {
        "round": 0,
        "polls_after_send": 0,
        "url": "https://aistudio.google.com/prompts/new_chat?model=gemini-2.5-pro",
    }

    def script_fn(page, code, br):
        if "args.editor_selectors" in code:
            marker = '"text": '
            # Extract sent prompt from serialized JSON in send_prompt
            payload = json.loads(code.split("const args = ", 1)[1].split(";\n", 1)[0])
            br.sent_prompts.append(payload["text"])
            state["round"] += 1
            state["polls_after_send"] = 0
            if state["round"] == 1:
                state["url"] = "https://aistudio.google.com/prompts/drivePrompt123456"
            return {"ok": True, "clicked": True}

        state["polls_after_send"] += 1
        r = state["round"]
        p = state["polls_after_send"]
        if r == 0:
            return {
                "url": state["url"], "host": "aistudio.google.com",
                "needs_login": False, "blocked": "", "limit": "", "not_found": False,
                "has_editor": True, "is_running": False, "model_turns": 0,
                "latest_thought": "", "latest_answer": "",
            }
        if r == 1:
            ans = 'Let me create hello.py.\n```hb-tools\n{"tool": "write_file", "path": "hello.py", "content": "print(42)"}\n```'
            return {
                "url": state["url"], "host": "aistudio.google.com",
                "needs_login": False, "blocked": "", "limit": "", "not_found": False,
                "has_editor": True, "is_running": False, "model_turns": 1,
                "latest_thought": "Thinking step 1", "latest_answer": ans,
            }
        return {
            "url": state["url"], "host": "aistudio.google.com",
            "needs_login": False, "blocked": "", "limit": "", "not_found": False,
            "has_editor": True, "is_running": p < 2, "model_turns": 2,
            "latest_thought": "Thinking step 1\nThinking step 2",
            "latest_answer": "Done writing hello.py." if p >= 2 else "Done writing",
        }

    fake = _FakeCDPBrowser(script_fn)
    monkeypatch.setattr(aistudio_web, "CDPBrowser", lambda h: fake)
    monkeypatch.setattr(aistudio_web.HubSubmission, "bind", lambda self, p, c: None)
    monkeypatch.setattr(aistudio_web.time, "sleep", lambda _: None)
    orig_cfg = aistudio_web.load_cfg()
    monkeypatch.setattr(aistudio_web, "load_cfg", lambda: {
        **orig_cfg,
        "poll_sec": 0, "stable_polls": 2, "min_gap_sec": 0,
    })

    import io
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"Create hello.py")))
    rc = aistudio_web.main(["--model", "gemini-2.5-pro", "--access", "write", "--cwd", str(ws)])
    assert rc == 0
    assert (ws / "hello.py").read_text(encoding="utf-8") == "print(42)"
    assert fake.opened_urls == ["https://aistudio.google.com/prompts/new_chat?model=gemini-2.5-pro"]

    out_lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert out_lines[0] == {"event": "init", "conversation_id": "drivePrompt123456"}
    res = next(ev for ev in out_lines if ev.get("event") == "result")["result"]
    assert res["response"] == "Done writing hello.py."
    assert "Thinking step" not in res["response"]

    # StepStream captures thinking, file creation, and final result
    parser = adapters.make_parser(adapters.get_adapter("aistudio-web", hub))
    parsed = []
    for ev in out_lines:
        parsed.extend(parser.feed_line(json.dumps(ev)))
    assert any(k == "thinking" and "Thinking step" in v for k, v, _ in parsed)
    assert any(k == "file" and v == str(ws / "hello.py") for k, v, _ in parsed)


def test_aistudio_driver_tab_fallback_resume_and_login_stop(tmp_path, monkeypatch, capsys):
    hub = tmp_path / "hub"
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    hub.mkdir(parents=True)
    monkeypatch.setenv("HARNESS_HUB_DIR", str(hub))

    # Case 1: needs_login stops with exit code 4 and keeps tab open (never bypasses)
    def login_script(page, code, br):
        return {
            "url": "https://accounts.google.com/v3/signin", "host": "accounts.google.com",
            "needs_login": True, "blocked": "", "limit": "", "not_found": False,
            "has_editor": False, "is_running": False, "model_turns": 0,
            "latest_thought": "", "latest_answer": "",
        }

    fake_login = _FakeCDPBrowser(login_script)
    monkeypatch.setattr(aistudio_web, "CDPBrowser", lambda h: fake_login)
    monkeypatch.setattr(aistudio_web.HubSubmission, "bind", lambda self, p, c: None)
    monkeypatch.setattr(aistudio_web.time, "sleep", lambda _: None)
    import io
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"Hi")))
    with pytest.raises(SystemExit) as exc:
        aistudio_web.main(["--no-tools", "--cwd", str(ws)])
    assert exc.value.code == 4
    assert fake_login.closed == []
    err_ev = json.loads(capsys.readouterr().out.strip())
    assert "登录" in err_ev["result"]["error"]

    # Case 2: missing tab:<id> fails with conversation not found (triggers runner fresh rotation)
    def ok_script(page, code, br):
        return {}
    fake_missing = _FakeCDPBrowser(ok_script)
    fake_missing.targets = [{"id": "other-tab", "type": "page", "url": "https://aistudio.google.com/prompts/new_chat"}]
    monkeypatch.setattr(aistudio_web, "CDPBrowser", lambda h: fake_missing)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"Resume please")))
    with pytest.raises(SystemExit) as exc2:
        aistudio_web.main(["--conversation", "tab:missing-tab", "--no-tools", "--cwd", str(ws)])
    assert exc2.value.code == 1
    err_ev2 = json.loads(capsys.readouterr().out.strip())
    assert "conversation not found" in err_ev2["result"]["error"]


def test_browser_login_status_for_aistudio(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    store.create_session(hub, "AIStudio", tmp_path, session_id="s1")
    mgr = BrowserManager(hub)

    monkeypatch.setattr(mgr, "active_instance", lambda: {"id": "i1", "status": "running", "cdp_port": 9222, "owned": True})
    monkeypatch.setattr(mgr, "_list_tabs", lambda inst: [{
        "target_id": "t1", "url": "https://aistudio.google.com/prompts/new_chat", "title": "Google AI Studio",
    }])
    monkeypatch.setattr(mgr, "_target", lambda inst, tid, require_url=True: {
        "id": "t1", "type": "page", "url": "https://aistudio.google.com/prompts/new_chat", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/t1",
    })

    # Guest/unauthenticated page showing Sign in link must report needs_login even if editor exists
    eval_result = {"result": {"value": {"editor": True, "signIn": True}}}

    class FakeCDP:
        def __init__(self, *args, **kwargs):
            pass

        def call(self, method, **kwargs):
            return eval_result

        def close(self):
            pass

    monkeypatch.setattr(hub_browser, "_CDP", FakeCDP)
    assert mgr.login_status("t1")["state"] == "needs_login"

    # Signed-in editor without Sign in button reports ready
    eval_result["result"]["value"] = {"editor": True, "signIn": False}
    st = mgr.login_status("t1")
    assert st["state"] == "ready" and st["logged_in"] is True
