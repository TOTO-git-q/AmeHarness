"""Tests for the AI Studio advisor driver and login detection."""

import base64
from collections import deque
from contextlib import nullcontext
import io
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
from drivers import aistudio_web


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



def request(request_id, rpc="StreamGenerateContent", *, method="POST", sent_at=110):
    return {"method": "Network.requestWillBeSent", "params": {
        "requestId": request_id, "wallTime": sent_at,
        "request": {"url": f"https://aistudio.google.com/rpc/MakerSuiteService/{rpc}", "method": method},
    }}


def finish(request_id):
    return {"method": "Network.loadingFinished", "params": {"requestId": request_id}}


def generate_body(*parts):
    return json.dumps([[[[None, text] + ([None] * 10 + [1] if thought else []) for text, thought in parts]]])


class FakeCDP:
    def __init__(self, browser):
        self.browser = browser
        self.calls = []
        self.events = deque()
        self.pending = deque()
        self.bodies = {}

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "Target.createTarget":
            return {"targetId": "test-tab"}
        if method == "Page.navigate":
            self.browser.url = params["url"]
            self.pending.extend(self.browser.on_navigate)
        if method == "Runtime.evaluate":
            assert params["userGesture"] is True
            return {"result": {"value": self.browser.js(1, params["expression"])}}
        if method == "Input.insertText":
            self.browser.prompts.append(params["text"])
        if method == "Network.getResponseBody":
            return self.bodies[params["requestId"]]
        return {}

    def _message(self):
        if not self.pending:
            raise TimeoutError
        return self.pending.popleft()

    def close(self):
        pass


class FakeBrowser:
    cdp_port = 9222
    instance_id = "test-instance"

    def __init__(self, hub_dir):
        self.hub_dir = hub_dir
        self.manager = SimpleNamespace(_browser_cdp_ws=lambda _: "ws://127.0.0.1:9222/test")
        self.url = ""
        self.closed = []
        self.prompts = []
        self.presses = 0
        self.paid_key = False
        self.needs_login = False
        self.on_run = []
        self.on_navigate = []
        self.cdp = FakeCDP(self)

    def available(self):
        return True

    def _ensure_instance(self):
        pass

    def _remember(self, target_id):
        assert target_id == self.target_id(1)
        return 1

    def target_id(self, page):
        return "test-tab"

    def _targets(self):
        return []

    def _tab_cdp(self, page, timeout):
        return nullcontext(self.cdp)

    def call(self, method, args):
        assert method == "tabs" and args["action"] == "close"
        self.closed.append(args["page"])

    def js(self, page, code, timeout_ms=20000):
        if "pressedAt" in code:
            self.presses += 1
            self.url = "https://aistudio.google.com/prompts/drivePrompt123"
            if self.on_run:
                self.cdp.pending.extend(self.on_run.pop(0))
            return {"pressedAt": 100}
        if "ed?.focus()" in code:
            return True
        if "button?.click()" in code or "item?.click()" in code:
            if "item?.click()" in code:
                self.cdp.pending.append({"method": "Page.fileChooserOpened", "params": {"backendNodeId": 42}})
            return True
        if "copyright acknowledgement" in code and code.startswith("return"):
            return False
        if "const a =" in code:
            return {"seen": 1, "busy": 0, "error": ""}
        return {"has_editor": not self.needs_login, "url": self.url, "paid_key": self.paid_key,
                "needs_login": self.needs_login, "latest_answer": "This text came from the DOM."}


@pytest.fixture
def advisor(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    fake = FakeBrowser(hub)
    monkeypatch.setenv("HARNESS_HUB_DIR", str(hub))
    monkeypatch.delenv("HARNESS_BOARD_SESSION", raising=False)
    monkeypatch.delenv("HARNESS_BOARD_TURN", raising=False)
    monkeypatch.setattr(aistudio_web, "CDPBrowser", lambda _: fake)
    monkeypatch.setattr(hub_browser, "_CDP", lambda *_: fake.cdp)
    monkeypatch.setattr(aistudio_web.HubSubmission, "bind", lambda *_: None)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"One question")))
    cfg = aistudio_web.load_cfg()
    cfg.update(ready_settle_sec=0, answer_timeout_sec=0.05)
    cfg["tools"]["limits"]["min_gap_sec"] = 0
    cfg["upload"]["menu_wait_sec"] = cfg["upload"]["settle_poll_sec"] = 0
    monkeypatch.setattr(aistudio_web, "load_cfg", lambda: cfg)
    return fake


def stream(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_answer_uses_finished_network_bodies(advisor, capsys):
    advisor.on_navigate = [request("old", sent_at=90), finish("old")]
    advisor.on_run = [[
        request("get", method="GET"), finish("get"),
        request("thought"), finish("thought"),
        request("answer", rpc="GenerateContent"), finish("answer"),
    ]]
    advisor.cdp.bodies = {
        "thought": {"body": generate_body(("Thinking", True))},
        "answer": {"body": base64.b64encode(generate_body(("One ", False), ("answer.", False)).encode()).decode(),
                   "base64Encoded": True},
    }

    assert aistudio_web.main(["--model", "gemini-4-carbon"]) == 0
    assert advisor.prompts == ["One question"]
    assert advisor.presses == 1
    assert advisor.closed == [1]
    calls = advisor.cdp.calls
    assert calls[0] == ("Target.createTarget", {"url": "about:blank", "background": True})
    assert calls.index(("Network.enable", {})) < calls.index(
        ("Page.navigate", {"url": "https://aistudio.google.com/prompts/new_chat?model=gemini-4-carbon"}))
    assert [args["requestId"] for method, args in calls if method == "Network.getResponseBody"] == ["thought", "answer"]

    events = stream(capsys)
    parser = adapters.make_parser(adapters.get_adapter("aistudio-web", advisor.hub_dir))
    parsed = [event for item in events for event in parser.feed_line(json.dumps(item))]
    assert [value for kind, value, _ in parsed if kind == "thinking"] == ["Thinking"]
    assert events[-1]["result"] == {"status": "SUCCESS", "response": "One answer."}


@pytest.mark.parametrize(("paid_key", "needs_login", "expected"), [
    (True, False, "Playground 现在绑着付费 API key（会扣 API 额度而不是订阅额度）。请在输入框左边的钥匙按钮里解绑后再用。"),
    (False, True, "检测到 Google AI Studio 需要登录账号，请打开右侧浏览器点击「弹窗登录」完成登录后重试"),
])
def test_refuses_paid_key_and_signin(advisor, capsys, paid_key, needs_login, expected):
    advisor.paid_key, advisor.needs_login = paid_key, needs_login
    with pytest.raises(SystemExit) as exc:
        aistudio_web.main([])
    assert exc.value.code == 4
    assert stream(capsys) == [{"event": "result", "result": {"status": "ERROR", "error": expected}}]
    assert advisor.prompts == advisor.closed == []
    assert advisor.presses == 0


@pytest.mark.parametrize(("failure", "expected"), [
    (True, "AI Studio 的回答请求失败：net::ERR_CONNECTION_RESET"),
    (False, "没拿到回答：服务器一个字节都没回，多半是这个模型今天额度用完或在出故障，换个模型再试。"),
])
def test_network_failure_and_no_body(advisor, capsys, failure, expected):
    events = [request("loading")]
    if failure:
        events.append({"method": "Network.loadingFailed", "params": {
            "requestId": "loading", "errorText": "net::ERR_CONNECTION_RESET",
        }})
    advisor.on_run = [events]
    with pytest.raises(SystemExit) as exc:
        aistudio_web.main([])
    assert exc.value.code == 2
    assert stream(capsys)[-1]["result"] == {"status": "ERROR", "error": expected}
    assert advisor.presses == 1


def test_list_models_uses_captured_body(advisor, capsys):
    advisor.on_navigate = [request("models", "ListModels"), finish("models")]
    fixture = Path(__file__).with_name("fixtures") / "aistudio_list_models.json"
    advisor.cdp.bodies["models"] = {"body": fixture.read_text(encoding="utf-8")}
    expected = [
        {"id": "gemini-4-neon", "label": "Gemini 4 Neon", "ctx_window": 1048576, "max_output": 65536},
        {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen", "ctx_window": 1048576, "max_output": 65536},
        {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon", "ctx_window": 1048576, "max_output": 32768},
    ]

    assert aistudio_web.main(["--list-models"]) == 0
    assert stream(capsys) == [expected]
    assert advisor.closed == [1]
    assert advisor.prompts == []
    assert advisor.cdp.calls[1:3] == [
        ("Network.enable", {}),
        ("Page.navigate", {"url": "https://aistudio.google.com/prompts/new_chat"}),
    ]


def test_named_attachments_use_all_three_gates(advisor, tmp_path, monkeypatch):
    work = tmp_path / "workspace"
    work.mkdir()
    for name in ("named notes.md", "untouched.md", "blocked.csv"):
        (work / name).write_text("contents", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    question = f'Consider `named notes.md`, blocked.csv and "{outside}".'
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(question.encode())))
    advisor.on_run = [[request("answer"), finish("answer")]]
    advisor.cdp.bodies["answer"] = {"body": generate_body(("Done.", False))}

    assert aistudio_web.main(["--cwd", str(work)]) == 0
    assert [params for method, params in advisor.cdp.calls if method == "DOM.setFileInputFiles"] == [
        {"files": [str(work / "named notes.md")], "backendNodeId": 42},
    ]


@pytest.mark.parametrize("tools", [False, True])
def test_write_tools_are_gone(advisor, tmp_path, capsys, tools):
    work = tmp_path / "workspace"
    work.mkdir()
    (work / "input.txt").write_text("local contents", encoding="utf-8")
    reply = 'See below.\n```hb-tools\nread input.txt\nwrite_file output.txt bad\nrun_command arbitrary\n```'
    advisor.on_run = [[request("ask"), finish("ask")], [request("final"), finish("final")]]
    advisor.cdp.bodies = {"ask": {"body": generate_body((reply, False))},
                          "final": {"body": generate_body(("Final answer.", False))}}
    args = ["--cwd", str(work)] + (["--tools"] if tools else [])

    assert aistudio_web.main(args) == 0
    assert sorted(p.name for p in work.iterdir()) == ["input.txt"]
    if tools:
        assert len(advisor.prompts) == 2
        assert "local contents" in advisor.prompts[1]
        assert stream(capsys)[-1]["result"]["response"] == "Final answer."
    else:
        assert advisor.prompts == ["One question"]
        assert stream(capsys)[-1]["result"]["response"] == reply


def test_missing_tab_lease_reports_conversation_not_found(advisor, capsys):
    with pytest.raises(SystemExit) as exc:
        aistudio_web.main(["--conversation", "tab:missing"])
    assert exc.value.code == 1
    assert stream(capsys)[-1]["result"]["error"] == "conversation not found: tab:missing"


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
