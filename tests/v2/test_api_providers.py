"""Unit and mocked-SSE end-to-end tests for multi-provider HTTP API seats."""

from contextlib import closing
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from uuid import uuid4

import pytest

from ameharness import adapters, admission, config, facade, mail, providers, runner, store
from ameharness.contracts import BoardError, HUMAN


@pytest.fixture
def tmp_path():
    root = Path(tempfile.gettempdir()).resolve()
    directory = root / f"api-prov-{uuid4().hex[:10]}"
    directory.mkdir()
    try:
        yield directory
    finally:
        if directory.resolve() == directory and directory.parent == root:
            shutil.rmtree(config.native_path(directory, force=True), ignore_errors=True)


class _MockApiServer:
    """Thread-safe local HTTP/SSE mock supporting Gemini, Anthropic, and OpenAI (Responses + Chat)."""

    def __init__(self):
        self.requests: list[dict] = []
        self.gemini_429_once = False
        self.auto_404_responses = False
        self.anthropic_thinking_400_once = False
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _read_json(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                return json.loads(raw.decode("utf-8")) if raw else {}

            def _send_json(self, code: int, obj: dict):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_sse(self, events: list[tuple[str, dict | str]]):
                chunks = []
                for ev, data in events:
                    if ev:
                        chunks.append(f"event: {ev}\n".encode("utf-8"))
                    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
                    chunks.append(f"data: {payload}\n\n".encode("utf-8"))
                raw = b"".join(chunks)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                parent.requests.append({"method": "GET", "path": self.path, "headers": hdrs})
                if self.path.startswith("/gemini/models"):
                    if hdrs.get("x-goog-api-key") != "gem-secret-123456":
                        return self._send_json(401, {"error": {"message": "bad gemini key"}})
                    return self._send_json(200, {
                        "models": [
                            {
                                "name": "models/gemini-2.5-pro",
                                "displayName": "Gemini 2.5 Pro",
                                "inputTokenLimit": 1048576,
                                "supportedGenerationMethods": ["generateContent"],
                                "thinking": True,
                            },
                            {
                                "name": "models/embedding-001",
                                "supportedGenerationMethods": ["embedContent"],
                            },
                        ]
                    })
                if self.path.startswith("/anthropic/v1/models"):
                    if hdrs.get("x-api-key") != "ant-secret-123456":
                        return self._send_json(401, {"error": {"message": "bad anthropic key"}})
                    return self._send_json(200, {
                        "data": [{"id": "claude-sonnet-4-6", "display_name": "Claude Sonnet 4.6"}]
                    })
                if self.path.startswith("/openai/v1/models"):
                    if hdrs.get("authorization") != "Bearer oai-secret-123456":
                        return self._send_json(401, {"error": {"message": "bad openai key"}})
                    return self._send_json(200, {
                        "data": [
                            {"id": "gpt-5.3-codex", "created": 1770000000},
                            {"id": "text-embedding-3-large", "created": 1760000000},
                        ]
                    })
                return self._send_json(404, {"error": "not found"})

            def do_POST(self):
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                body = self._read_json()
                parent.requests.append({"method": "POST", "path": self.path, "headers": hdrs, "body": body})

                # ---- Gemini AI Studio
                if ":streamGenerateContent" in self.path:
                    if parent.gemini_429_once:
                        parent.gemini_429_once = False
                        return self._send_json(429, {"error": {"message": "rate limit hit gem-secret-123456"}})
                    contents = body.get("contents") or []
                    last_parts = (contents[-1] or {}).get("parts") or []
                    has_func_resp = any("functionResponse" in p for p in last_parts)
                    if not has_func_resp:
                        return self._send_sse([
                            ("", {
                                "candidates": [{
                                    "content": {
                                        "role": "model",
                                        "parts": [
                                            {"thought": True, "text": "Checking files"},
                                            {
                                                "functionCall": {"name": "write_file", "args": {"path": "note.txt", "content": "alpha"}},
                                                "thoughtSignature": "sig_gem_xyz",
                                            },
                                        ],
                                    }
                                }],
                                "usageMetadata": {"promptTokenCount": 120, "cachedContentTokenCount": 40, "candidatesTokenCount": 10, "thoughtsTokenCount": 5},
                            }),
                        ])
                    # Verify thoughtSignature was echoed back on model functionCall part
                    model_msg = next(c for c in contents if c.get("role") == "model")
                    assert any(p.get("thoughtSignature") == "sig_gem_xyz" for p in model_msg["parts"])
                    return self._send_sse([
                        ("", {
                            "candidates": [{"content": {"role": "model", "parts": [{"text": "Gemini done"}]}}],
                            "usageMetadata": {"promptTokenCount": 180, "cachedContentTokenCount": 100, "candidatesTokenCount": 8, "thoughtsTokenCount": 0},
                        }),
                    ])

                # ---- Anthropic Messages
                if self.path == "/anthropic/v1/messages":
                    if parent.anthropic_thinking_400_once and "thinking" in body:
                        parent.anthropic_thinking_400_once = False
                        return self._send_json(400, {"error": {"message": "thinking not enabled"}})
                    msgs = body.get("messages") or []
                    last_blocks = msgs[-1].get("content") or []
                    has_tool_result = any(isinstance(b, dict) and b.get("type") == "tool_result" for b in last_blocks)
                    if not has_tool_result:
                        return self._send_sse([
                            ("message_start", {"type": "message_start", "message": {"usage": {
                                "input_tokens": 50, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 20, "output_tokens": 0,
                            }}}),
                            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
                            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Inspect"}}),
                            ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tu_1", "name": "read_file"}}),
                            ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"path\":\"hello.txt\"}"}}),
                            ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 12}}),
                        ])
                    return self._send_sse([
                        ("message_start", {"type": "message_start", "message": {"usage": {
                            "input_tokens": 10, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 0, "output_tokens": 0,
                        }}}),
                        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Claude read ok"}}),
                        ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 6}}),
                    ])

                # ---- OpenAI Responses
                if self.path == "/openai/v1/responses":
                    if parent.auto_404_responses:
                        return self._send_json(404, {"error": {"message": "responses unsupported"}})
                    items = body.get("input") or []
                    has_output = any(isinstance(it, dict) and it.get("type") == "function_call_output" for it in items)
                    if not has_output:
                        return self._send_sse([
                            ("response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "delta": "Plan"}),
                            ("response.output_item.added", {"type": "response.output_item.added", "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "edit_file"}}),
                            ("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": "{\"path\":\"hello.txt\",\"old_text\":\"world\",\"new_text\":\"codex\"}"}),
                            ("response.output_item.done", {"type": "response.output_item.done", "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "edit_file"}}),
                            ("response.completed", {"type": "response.completed", "response": {"usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 25}, "output_tokens": 15, "output_tokens_details": {"reasoning_tokens": 4}}}}),
                        ])
                    return self._send_sse([
                        ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "OpenAI responses done"}),
                        ("response.completed", {"type": "response.completed", "response": {"usage": {"input_tokens": 130, "input_tokens_details": {"cached_tokens": 90}, "output_tokens": 9}}}),
                    ])

                # ---- OpenAI Chat Completions
                if self.path == "/openai/v1/chat/completions":
                    msgs = body.get("messages") or []
                    if any(m.get("role") == "tool" for m in msgs):
                        return self._send_sse([
                            ("", {"choices": [{"delta": {"content": "OpenAI chat done"}}], "usage": {"prompt_tokens": 90, "prompt_tokens_details": {"cached_tokens": 30}, "completion_tokens": 5}}),
                        ])
                    return self._send_sse([
                        ("", {"choices": [{"delta": {"reasoning_content": "Thinking", "tool_calls": [{"index": 0, "id": "chat_tc_1", "function": {"name": "list_dir", "arguments": "{}"}}]}}]}),
                        ("", {"choices": [{"delta": {}}], "usage": {"prompt_tokens": 60, "prompt_tokens_details": {"cached_tokens": 10}, "completion_tokens": 7, "completion_tokens_details": {"reasoning_tokens": 3}}}),
                    ])

                return self._send_json(404, {"error": "unknown route"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def mock_api():
    srv = _MockApiServer()
    try:
        yield srv
    finally:
        srv.close()


def test_providers_secret_store_masking_and_env_fallback(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    provs = {p["id"]: p for p in providers.list_providers(hub)}
    assert {"gemini-api", "claude-api", "openai-api", "openai-compat"} <= set(provs)
    assert provs["gemini-api"]["configured"] is False
    assert provs["gemini-api"]["masked_key"] == ""

    # Environment fallback when local store has no key
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvTest9999")
    provs = {p["id"]: p for p in providers.list_providers(hub)}
    assert provs["gemini-api"]["configured"] is True
    assert provs["gemini-api"]["source"] == "env"
    assert provs["gemini-api"]["masked_key"] == "AIza…9999"
    assert "api_key" not in provs["gemini-api"]

    # Local store takes precedence and never leaks unmasked key in public views
    saved = providers.save_provider(hub, "gemini-api", {
        "api_key": "AIzaStoredKey123456",
        "base_url": "http://127.0.0.1:9999/v1beta/",
    })
    assert saved["source"] == "store"
    assert saved["masked_key"] == "AIza…3456"
    assert saved["base_url"] == "http://127.0.0.1:9999/v1beta"
    assert "api_key" not in saved

    # adapters_public exposes masked api_auth without raw api_key
    pub = adapters.adapters_public(hub_dir=hub, non_blocking=True)
    assert pub["gemini-api"]["api_auth"]["masked_key"] == "AIza…3456"
    assert "AIzaStoredKey123456" not in json.dumps(pub)

    # Validation rejects non-http URLs and bad wire modes
    with pytest.raises(BoardError):
        providers.save_provider(hub, "openai-api", {"base_url": "ftp://bad.example"})
    with pytest.raises(BoardError):
        providers.save_provider(hub, "openai-api", {"wire_mode": "invalid"})

    # Clearing removes local key and falls back to env
    cleared = providers.clear_provider(hub, "gemini-api")
    assert cleared["has_stored_key"] is False
    assert cleared["source"] == "env"


def _run_driver(hub: Path, cwd: Path, args: list[str], stdin_text: str = "") -> tuple[int, list[dict]]:
    env = {**os.environ, "HARNESS_HUB_DIR": str(hub)}
    res = subprocess.run(
        [sys.executable, str(config.ROOT / "drivers" / "llm_api.py"), *args],
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    events = [json.loads(line) for line in res.stdout.splitlines() if line.strip().startswith("{")]
    return res.returncode, events


def test_driver_gemini_tool_write_thought_sig_and_redaction(tmp_path, mock_api):
    hub = tmp_path / "hub"
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    providers.save_provider(hub, "gemini-api", {
        "api_key": "gem-secret-123456",
        "base_url": f"{mock_api.base}/gemini",
    })
    # Also test connection & model discovery caching
    tested = providers.test_provider(hub, "gemini-api")
    assert tested["reachable"] is True
    assert [m["id"] for m in tested["models"]] == ["gemini-2.5-pro"]

    # Force one 429 retry to ensure retries work and secret is never exposed
    mock_api.gemini_429_once = True
    rc, events = _run_driver(
        hub, ws,
        ["--provider", "gemini-api", "--model", "gemini-2.5-pro", "--effort", "high", "--access", "write", "--cwd", str(ws)],
        stdin_text="Create note.txt with alpha",
    )
    assert rc == 0, events
    assert (ws / "note.txt").read_text(encoding="utf-8") == "alpha"
    assert events[0]["event"] == "init"
    handle = events[0]["conversation_id"]
    assert (hub / "api_conversations" / f"{handle}.json").is_file()
    res_ev = next(e for e in events if e.get("event") == "result")["result"]
    assert res_ev["status"] == "SUCCESS"
    assert res_ev["response"] == "Gemini done"
    assert res_ev["usage"]["cache_read_tokens"] == 140
    assert "gem-secret-123456" not in json.dumps(events)

    # Verify StepStream parser extracts file write and usage cleanly
    parser = adapters.make_parser(adapters.get_adapter("gemini-api", hub))
    parsed = []
    for ev in events:
        parsed.extend(parser.feed_line(json.dumps(ev)))
    assert any(kind == "file" and val == str(ws / "note.txt") for kind, val, _ in parsed)
    assert any(kind == "thinking" and "Checking files" in val for kind, val, _ in parsed)


def test_driver_anthropic_cache_write_and_read_tool_restriction(tmp_path, mock_api):
    hub = tmp_path / "hub"
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    (ws / "hello.txt").write_text("hello world\n", encoding="utf-8")
    providers.save_provider(hub, "claude-api", {
        "api_key": "ant-secret-123456",
        "base_url": f"{mock_api.base}/anthropic",
    })
    mock_api.anthropic_thinking_400_once = True
    rc, events = _run_driver(
        hub, ws,
        ["--provider", "claude-api", "--model", "claude-sonnet-4-6", "--effort", "medium", "--access", "read", "--cwd", str(ws)],
        stdin_text="Read hello.txt",
    )
    assert rc == 0, events
    res_ev = next(e for e in events if e.get("event") == "result")["result"]
    assert res_ev["response"] == "Claude read ok"
    assert res_ev["usage"]["cache_write_tokens"] == 20
    assert res_ev["usage"]["cache_read_tokens"] == 110

    # Verify StepStream preserves cache_write_tokens and cache_read_tokens
    parser = adapters.make_parser(adapters.get_adapter("claude-api", hub))
    parsed = []
    for ev in events:
        parsed.extend(parser.feed_line(json.dumps(ev)))
    turn_usage = next(d for k, _, d in parsed if k == "usage" and d.get("scope") == "turn")
    assert turn_usage["cache_write"] == 20 and turn_usage["cache_read"] == 110

    # Verify read-only access refuses write_file directly
    from drivers import llm_api
    ts = llm_api.LocalToolset(str(ws), [], "read")
    out_str, meta = ts.execute("write_file", {"path": "x.txt", "content": "nope"})
    assert meta["is_error"] is True and "Permission denied" in out_str

    # Verify write mode confines path inside workspace
    ts_write = llm_api.LocalToolset(str(ws), [], "write")
    outside = tmp_path / "outside.txt"
    out_str2, meta2 = ts_write.execute("write_file", {"path": str(outside), "content": "nope"})
    assert meta2["is_error"] is True and not outside.exists()


def test_driver_openai_responses_chat_fallback_resume_and_fork(tmp_path, mock_api):
    hub = tmp_path / "hub"
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    (ws / "hello.txt").write_text("hello world\n", encoding="utf-8")
    providers.save_provider(hub, "openai-api", {
        "api_key": "oai-secret-123456",
        "base_url": f"{mock_api.base}/openai/v1",
        "wire_mode": "responses",
    })
    rc, events = _run_driver(
        hub, ws,
        ["--provider", "openai-api", "--model", "gpt-5.3-codex", "--effort", "high", "--access", "write", "--cwd", str(ws)],
        stdin_text="Edit hello.txt",
    )
    assert rc == 0, events
    assert (ws / "hello.txt").read_text(encoding="utf-8") == "hello codex\n"
    h1 = events[0]["conversation_id"]
    assert next(e for e in events if e.get("event") == "result")["result"]["response"] == "OpenAI responses done"

    # Switch wire_mode to auto + 404 on /responses -> falls back cleanly to /chat/completions and resumes h1
    providers.save_provider(hub, "openai-api", {"wire_mode": "auto"})
    mock_api.auto_404_responses = True
    rc2, events2 = _run_driver(
        hub, ws,
        ["--provider", "openai-api", "--model", "gpt-5.3-codex", "--access", "write", "--cwd", str(ws), "--conversation", h1],
        stdin_text="List directory",
    )
    assert rc2 == 0, events2
    assert events2[0]["conversation_id"] == h1
    assert next(e for e in events2 if e.get("event") == "result")["result"]["response"] == "OpenAI chat done"

    # Fork produces a new conversation handle preserving prior turns
    rc3, events3 = _run_driver(
        hub, ws,
        ["--provider", "openai-api", "--model", "gpt-5.3-codex", "--access", "read", "--cwd", str(ws), "--fork-from", h1],
        stdin_text="Continue in fork",
    )
    assert rc3 == 0, events3
    h_fork = events3[0]["conversation_id"]
    assert h_fork != h1
    fork_data = json.loads((hub / "api_conversations" / f"{h_fork}.json").read_text(encoding="utf-8"))
    assert len(fork_data["messages"]) > 2


def test_http_provider_routes_and_runner_secret_hygiene(tmp_path, mock_api, monkeypatch):
    import hub_server

    hub = tmp_path / "hub"
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    (ws / "hello.txt").write_text("hello world\n", encoding="utf-8")
    store.create_session(hub, "API E2E", ws, session_id="s-api")
    store.add_seat(hub, "s-api", "lead", "claude-api", model="claude-sonnet-4-6")
    monkeypatch.setenv("HARNESS_HUB_DIR", str(hub))

    class Srv(hub_server.ThreadingHTTPServer):
        pass

    httpd = Srv(("127.0.0.1", 0), hub_server.Handler)
    httpd.token = hub_server._load_token()
    httpd.hub_epoch = 1
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        # Cross-origin write without token returns 403
        req_bad = urllib.request.Request(
            f"{base}/api/providers/claude-api",
            data=json.dumps({"api_key": "ant-secret-123456"}).encode("utf-8"),
            method="PUT",
            headers={"Content-Type": "application/json", "Origin": "http://evil.example"},
        )
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req_bad, timeout=5)
        assert err.value.code == 403

        # Authorized PUT saves key & returns masked view
        req_put = urllib.request.Request(
            f"{base}/api/providers/claude-api",
            data=json.dumps({
                "api_key": "ant-secret-123456",
                "base_url": f"{mock_api.base}/anthropic",
            }).encode("utf-8"),
            method="PUT",
            headers={"Content-Type": "application/json", "X-HB-Token": httpd.token},
        )
        with urllib.request.urlopen(req_put, timeout=10) as r:
            put_res = json.loads(r.read().decode("utf-8"))
        assert put_res["ok"] is True
        assert put_res["provider"]["masked_key"] == "ant-…3456"
        assert "ant-secret-123456" not in json.dumps(put_res)

        # POST /test validates connection & populates model list
        req_test = urllib.request.Request(
            f"{base}/api/providers/claude-api/test",
            data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json", "X-HB-Token": httpd.token},
        )
        with urllib.request.urlopen(req_test, timeout=15) as r:
            test_res = json.loads(r.read().decode("utf-8"))
        assert test_res["reachable"] is True and test_res["model_count"] == 1

        # Run a full kernel turn through runner.execute_turn and ensure API key NEVER leaks into turn artifacts
        with store.write_transaction(hub) as db:
            mail.send(db, hub, "s-api", sender=HUMAN, to="lead", text="Check hello.txt")
            started, = admission.admit(db, hub, "s-api")
        turn_id = started["turn_id"]
        runner.execute_turn(hub, "s-api", turn_id, synchronous=True)

        with closing(store.connect(hub)) as db:
            turn_row = dict(db.execute("SELECT * FROM turns WHERE session_id='s-api' AND id=?", (turn_id,)).fetchone())
        assert turn_row["status"] == "done"

        td = config.turn_dir(hub, "s-api", turn_id)
        for fname in ("prompt.md", "events.jsonl", "stderr.log"):
            fpath = td / fname
            if fpath.is_file():
                assert "ant-secret-123456" not in fpath.read_text(encoding="utf-8", errors="replace")
        assert "ant-secret-123456" not in (turn_row.get("extra_json") or "")
    finally:
        httpd.shutdown()
        httpd.server_close()
