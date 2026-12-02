"""Stdlib-only multi-provider direct HTTP/SSE agent driver for AmeHarness.

Supports Gemini AI Studio (v1beta), Anthropic Messages (/v1/messages),
and OpenAI / OpenAI-compatible endpoints (Responses API & Chat Completions),
emitting standard `agy-stream` JSONL events with native tool calling,
multi-turn persistence, prompt cache telemetry, and live model discovery.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import json
import mimetypes
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for _p in (str(_HERE), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ameharness import adapters, config, providers  # noqa: E402
from tool_proxy import Refused, ToolProxy  # noqa: E402

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_HANDLE_RX = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
_READ_TOOLS = {"list_dir", "find_files", "grep_files", "read_file"}
_WRITE_TOOLS = {"write_file", "edit_file", "run_command"}
_WRITE_ACCESS = {"write", "full", "max"}
_RETRY_CODES = {429, 502, 503, 529}
_THINKING_BUDGETS = {"low": 2048, "medium": 8192, "high": 24576, "xhigh": 32768, "max": 32768}
_ANTHROPIC_BUDGETS = {"low": 2048, "medium": 8192, "high": 16384, "xhigh": 24576, "max": 24576}
_EXCLUDED_OPENAI_MODEL_TOKENS = (
    "embedding", "whisper", "tts-", "dall-e", "moderation", "davinci", "babbage",
    "omni-moderation", "sora", "gpt-image", "transcribe", "realtime", "audio",
)
_SUPPORTED_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif"}


class DriverError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _reconfigure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with suppress(OSError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")


def redact(text, api_key: str) -> str:
    msg = str(text or "")
    key = str(api_key or "").strip()
    if key and len(key) >= 4:
        msg = msg.replace(key, providers.mask_key(key))
    return msg


def emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".tmp-", suffix=".tmp", delete=False
    )
    try:
        with tmp:
            tmp.write(content)
        os.replace(tmp.name, path)
    finally:
        with suppress(OSError):
            os.unlink(tmp.name)


def _ssl_context():
    return ssl.create_default_context()


def _http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict | None = None,
    *,
    api_key: str = "",
    timeout: float = 120.0,
    stream: bool = False,
):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    last_exc = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, method=method)
        for k, v in headers.items():
            req.add_header(k, v)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())
            if stream:
                return resp
            with resp:
                raw = resp.read().decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = ""
            with suppress(OSError):
                err_body = exc.read().decode("utf-8", "replace")
            msg = redact(_extract_http_error(exc.code, err_body or exc.reason), api_key)
            if exc.code in _RETRY_CODES and attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                last_exc = DriverError(msg, exc.code)
                continue
            raise DriverError(msg, exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            msg = redact(f"网络请求失败：{exc}", api_key)
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
                last_exc = DriverError(msg, None)
                continue
            raise DriverError(msg, None) from None
    raise last_exc or DriverError("请求失败")


def _extract_http_error(code: int, body: str) -> str:
    detail = body.strip()
    if detail.startswith("{"):
        with suppress(ValueError, TypeError):
            obj = json.loads(detail)
            err = obj.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("status") or detail)
            elif err:
                detail = str(err)
            elif obj.get("message"):
                detail = str(obj["message"])
    if len(detail) > 600:
        detail = detail[:600] + "…"
    return f"HTTP {code}: {detail}" if detail else f"HTTP {code}"


def _iter_sse(resp, api_key: str):
    """Yield (event_name, data_str) tuples from an HTTP SSE response."""
    event_name = ""
    data_lines: list[str] = []
    try:
        while True:
            raw = resp.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if data_lines:
                    yield event_name, "\n".join(data_lines)
                    event_name = ""
                    data_lines = []
                continue
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "event":
                event_name = value.strip()
            elif field == "data":
                data_lines.append(value)
        if data_lines:
            yield event_name, "\n".join(data_lines)
    except (OSError, TimeoutError) as exc:
        raise DriverError(redact(f"流式读取中断：{exc}", api_key)) from None
    finally:
        with suppress(Exception):
            resp.close()


def _resolve_driver_runtime(args) -> tuple[dict, dict]:
    hub_dir = config.hub()
    all_ads = adapters.load_adapters(hub_dir)
    ad = all_ads.get(args.provider) if args.provider else None
    if ad is None:
        ad = {
            "vendor": args.provider or args.protocol,
            "label": args.provider or args.protocol,
            "api_provider": {"protocol": args.protocol or "openai", "env_keys": []},
        }
    rt = providers.resolve_runtime(args.provider or "", ad, hub_dir=hub_dir)
    if args.protocol:
        rt["protocol"] = args.protocol
    if args.test_connection:
        if os.environ.get("HARNESS_API_TEST_KEY"):
            rt["api_key"] = os.environ["HARNESS_API_TEST_KEY"].strip()
            rt["source"] = "override"
        if os.environ.get("HARNESS_API_TEST_BASE_URL"):
            rt["base_url"] = os.environ["HARNESS_API_TEST_BASE_URL"].strip().rstrip("/")
        if os.environ.get("HARNESS_API_TEST_WIRE_MODE"):
            rt["wire_mode"] = os.environ["HARNESS_API_TEST_WIRE_MODE"].strip().lower()
    return ad, rt


def _conv_path(hub_dir: Path, handle: str) -> Path:
    if not _HANDLE_RX.fullmatch(handle or ""):
        raise DriverError(f"conversation not found: {handle}")
    return hub_dir / "api_conversations" / f"{handle}.json"


def _load_conversation(hub_dir: Path, handle: str) -> list[dict]:
    path = config.native_path(_conv_path(hub_dir, handle))
    if not path.is_file():
        raise DriverError(f"conversation not found: {handle}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise DriverError(f"conversation not found: {handle}") from None
    msgs = data.get("messages") if isinstance(data, dict) else None
    return list(msgs) if isinstance(msgs, list) else []


def _save_conversation(hub_dir: Path, handle: str, provider_id: str, model: str, messages: list[dict]) -> None:
    path = _conv_path(hub_dir, handle)
    payload = json.dumps(
        {"handle": handle, "provider": provider_id, "model": model, "messages": messages},
        ensure_ascii=False,
        indent=2,
    )
    _atomic_write_text(config.native_path(path), payload)


def _encode_image(path_str: str) -> tuple[str, str] | None:
    p = Path(path_str)
    if not p.is_file():
        return None
    mime, _ = mimetypes.guess_type(str(p))
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime not in _SUPPORTED_IMAGE_MIMES:
        return None
    with suppress(OSError):
        raw = p.read_bytes()
        if raw:
            return mime, base64.b64encode(raw).decode("ascii")
    return None


def _tool_specs(access: str) -> list[dict]:
    specs = [
        {
            "name": "list_dir",
            "description": "List files and subdirectories inside the allowed workspace folders.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path relative to workspace or absolute."},
                    "depth": {"type": "integer", "description": "Directory traversal depth (1-5, default 2)."},
                },
                "required": [],
            },
        },
        {
            "name": "find_files",
            "description": "Find files matching a glob pattern (e.g. '*.py') under the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "glob": {"type": "string", "description": "Filename or path glob pattern."},
                    "path": {"type": "string", "description": "Starting directory path (default '.')."},
                },
                "required": ["glob"],
            },
        },
        {
            "name": "grep_files",
            "description": "Search workspace text files using a regular expression pattern.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regular expression pattern."},
                    "path": {"type": "string", "description": "File or directory to search (default '.')."},
                    "glob": {"type": "string", "description": "Filename glob filter (default '*')."},
                },
                "required": ["pattern"],
            },
        },
        {
            "name": "read_file",
            "description": "Read numbered lines from a text file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to read."},
                    "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                    "end_line": {"type": "integer", "description": "1-based inclusive end line (optional)."},
                },
                "required": ["path"],
            },
        },
    ]
    if access in _WRITE_ACCESS:
        specs.extend([
            {
                "name": "write_file",
                "description": "Write full content to a file (creates parent directories if needed).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Target file path."},
                        "content": {"type": "string", "description": "Complete UTF-8 file content."},
                    },
                    "required": ["path", "content"],
                },
            },
            {
                "name": "edit_file",
                "description": "Replace an exact string block in an existing text file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Target file path."},
                        "old_text": {"type": "string", "description": "Exact existing text to replace."},
                        "new_text": {"type": "string", "description": "Replacement text."},
                        "replace_all": {"type": "boolean", "description": "Replace every match instead of requiring uniqueness."},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
            },
            {
                "name": "run_command",
                "description": "Execute a shell command in the workspace and capture stdout/stderr and exit code.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "Command line to run."},
                        "cwd": {"type": "string", "description": "Working directory (default workspace root)."},
                        "timeout_sec": {"type": "integer", "description": "Timeout in seconds (default 120, max 300)."},
                    },
                    "required": ["command"],
                },
            },
        ])
    return specs


class LocalToolset:
    def __init__(self, cwd: str, roots: list[str], access: str):
        self.cwd = os.path.realpath(cwd or os.getcwd())
        all_roots = [self.cwd]
        for r in roots:
            if r and os.path.isdir(r):
                all_roots.append(os.path.realpath(r))
        self.access = access
        self.proxy = ToolProxy(
            all_roots,
            deny_ext=(),
            limits={
                "max_depth": 5,
                "max_read_lines": 500,
                "max_list_entries": 300,
                "max_find_hits": 200,
                "max_grep_hits": 120,
                "max_chars_per_result": 30000,
                "max_file_mb": 4,
            },
        )

    def _resolve_writable(self, raw_path: str, *, must_exist: bool = False) -> str:
        raw = str(raw_path or "").strip()
        if not raw:
            raise ValueError("path is required")
        candidate = raw if os.path.isabs(raw) else os.path.join(self.cwd, raw)
        real = os.path.realpath(candidate)
        if self.access == "write" and not self.proxy._inside(real):
            raise PermissionError("Permission denied: path is outside allowed workspace roots")
        if must_exist and not os.path.isfile(real):
            raise FileNotFoundError(f"file not found: {raw}")
        return real

    def execute(self, name: str, args: dict) -> tuple[str, dict]:
        """Run one tool call and return (result_text, metadata)."""
        args = args if isinstance(args, dict) else {}
        if name in _WRITE_TOOLS and self.access not in _WRITE_ACCESS:
            return (
                json.dumps({"ok": False, "error": f"Permission denied: seat access is {self.access!r} (read-only)"}, ensure_ascii=False),
                {"is_error": True},
            )
        try:
            if name == "list_dir":
                out = self.proxy.ls(str(args.get("path") or "."), str(args.get("depth") or 2))
                return out, {"is_error": False}
            if name == "find_files":
                out = self.proxy.find(str(args.get("glob") or "*"), str(args.get("path") or "."))
                return out, {"is_error": False}
            if name == "grep_files":
                out = self.proxy.grep(str(args.get("pattern") or ""), str(args.get("path") or "."), str(args.get("glob") or "*"))
                return out, {"is_error": False}
            if name == "read_file":
                start = args.get("start_line") or 1
                end = args.get("end_line")
                out = self.proxy.read(str(args.get("path") or ""), str(start), None if end is None else str(end))
                return out, {"is_error": False}
            if name == "write_file":
                real = self._resolve_writable(args.get("path"), must_exist=False)
                content = str(args.get("content") if args.get("content") is not None else "")
                _atomic_write_text(Path(real), content)
                show = self.proxy.show(real)
                return json.dumps({"ok": True, "path": show, "bytes": len(content.encode("utf-8"))}, ensure_ascii=False), {
                    "is_error": False,
                    "path": real,
                }
            if name == "edit_file":
                real = self._resolve_writable(args.get("path"), must_exist=True)
                old_text = str(args.get("old_text") if args.get("old_text") is not None else "")
                new_text = str(args.get("new_text") if args.get("new_text") is not None else "")
                replace_all = bool(args.get("replace_all"))
                if not old_text:
                    raise ValueError("old_text must be non-empty")
                text = Path(real).read_text(encoding="utf-8")
                count = text.count(old_text)
                if count == 0:
                    raise ValueError("old_text not found in file")
                if count > 1 and not replace_all:
                    raise ValueError(f"old_text matched {count} times; provide more context or set replace_all=true")
                updated = text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
                _atomic_write_text(Path(real), updated)
                show = self.proxy.show(real)
                return json.dumps({"ok": True, "path": show, "replacements": count if replace_all else 1}, ensure_ascii=False), {
                    "is_error": False,
                    "path": real,
                }
            if name == "run_command":
                cmd = str(args.get("command") or "").strip()
                if not cmd:
                    raise ValueError("command is required")
                raw_cwd = str(args.get("cwd") or ".").strip() or "."
                run_cwd = os.path.realpath(raw_cwd if os.path.isabs(raw_cwd) else os.path.join(self.cwd, raw_cwd))
                if self.access == "write" and not self.proxy._inside(run_cwd):
                    raise PermissionError("Permission denied: cwd is outside allowed workspace roots")
                if not os.path.isdir(run_cwd):
                    raise FileNotFoundError(f"working directory not found: {raw_cwd}")
                timeout = max(1, min(int(args.get("timeout_sec") or 120), 300))
                res = subprocess.run(
                    cmd,
                    shell=True,
                    cwd=run_cwd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    creationflags=_NO_WINDOW,
                )
                combined = (res.stdout or "") + (("\n[stderr]\n" + res.stderr) if res.stderr else "")
                if len(combined) > 16000:
                    combined = combined[:16000] + "\n…（输出已截断）"
                payload = {"ok": res.returncode == 0, "exit_code": res.returncode, "output": combined}
                return json.dumps(payload, ensure_ascii=False), {
                    "is_error": res.returncode != 0,
                    "exit_code": res.returncode,
                }
            return json.dumps({"ok": False, "error": f"Unknown tool: {name}"}, ensure_ascii=False), {"is_error": True}
        except (Refused, PermissionError, FileNotFoundError, ValueError, OSError, subprocess.SubprocessError) as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), {"is_error": True}


def _system_prompt(access: str, cwd: str, receipt_schema_path: str) -> str:
    mode_note = (
        "当前权限为只读（read-only）：只能调用只读工具查看工程，不能改文件或运行命令。"
        if access not in _WRITE_ACCESS
        else "当前具备本地文件读写与命令执行权限，请优先使用精确的 read_file / edit_file / write_file / run_command。"
    )
    parts = [
        f"你正在 AmeHarness 工作区 `{cwd}` 中协作执行任务。",
        mode_note,
    ]
    if receipt_schema_path:
        p = Path(receipt_schema_path)
        if p.is_file():
            with suppress(OSError):
                schema = p.read_text(encoding="utf-8").strip()
                if schema:
                    parts.append("当回复需要 JSON 回执时，请确保最终输出严格符合提示词与以下 schema：\n" + schema[:4000])
    return "\n\n".join(parts)


# ==============================================================================
# Provider 1: Gemini AI Studio (v1beta)
# ==============================================================================
def _gemini_models(rt: dict) -> list[dict]:
    base = rt["base_url"] or "https://generativelanguage.googleapis.com/v1beta"
    url = f"{base}/models?pageSize=100"
    data = _http_request("GET", url, {"x-goog-api-key": rt["api_key"]}, api_key=rt["api_key"], timeout=12.0)
    out = []
    for m in data.get("models") or []:
        if not isinstance(m, dict):
            continue
        methods = m.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        raw_name = str(m.get("name") or "")
        mid = raw_name[7:] if raw_name.startswith("models/") else raw_name
        if not mid:
            continue
        item = {"id": mid, "label": str(m.get("displayName") or mid)}
        if isinstance(m.get("inputTokenLimit"), int) and m["inputTokenLimit"] > 0:
            item["ctx_window"] = m["inputTokenLimit"]
        if m.get("thinking") or "gemini-2.5" in mid or "gemini-3" in mid:
            item["efforts"] = ["low", "medium", "high"]
        if m.get("description"):
            item["desc"] = str(m["description"])[:140]
        out.append(item)
    return out


def _gemini_schema(node):
    if isinstance(node, dict):
        cleaned = {}
        for k, v in node.items():
            if k == "additionalProperties":
                continue
            cleaned[k] = _gemini_schema(v)
        return cleaned
    if isinstance(node, list):
        return [_gemini_schema(x) for x in node]
    return node


def _gemini_contents(messages: list[dict]) -> list[dict]:
    contents = []
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            parts = []
            if msg.get("text"):
                parts.append({"text": msg["text"]})
            for img in msg.get("images") or []:
                encoded = _encode_image(img)
                if encoded:
                    parts.append({"inlineData": {"mimeType": encoded[0], "data": encoded[1]}})
            if parts:
                contents.append({"role": "user", "parts": parts})
        elif role == "assistant":
            parts = []
            if msg.get("text"):
                parts.append({"text": msg["text"]})
            for tc in msg.get("tool_calls") or []:
                part: dict = {
                    "functionCall": {"name": tc["name"], "args": tc.get("arguments") or {}},
                }
                if tc.get("thought_signature"):
                    part["thoughtSignature"] = tc["thought_signature"]
                parts.append(part)
            if parts:
                contents.append({"role": "model", "parts": parts})
        elif role == "tool":
            resp_part = {
                "functionResponse": {
                    "name": msg.get("tool_name") or "tool",
                    "response": {"content": msg.get("content") or ""},
                }
            }
            if contents and contents[-1]["role"] == "user" and all(
                "functionResponse" in p for p in contents[-1]["parts"]
            ):
                contents[-1]["parts"].append(resp_part)
            else:
                contents.append({"role": "user", "parts": [resp_part]})
    return contents


def _gemini_call(rt: dict, model: str, messages: list[dict], tools: list[dict], system: str, effort: str, on_delta):
    base = rt["base_url"] or "https://generativelanguage.googleapis.com/v1beta"
    url = f"{base}/models/{urllib.parse.quote(model, safe='')}:streamGenerateContent?alt=sse"
    headers = {"x-goog-api-key": rt["api_key"], "content-type": "application/json"}

    def build_body(include_thinking: bool) -> dict:
        body: dict = {
            "contents": _gemini_contents(messages),
            "systemInstruction": {"parts": [{"text": system}]},
        }
        if tools:
            body["tools"] = [{
                "functionDeclarations": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": _gemini_schema(t["parameters"]),
                    }
                    for t in tools
                ]
            }]
        if include_thinking and effort:
            budget = _THINKING_BUDGETS.get(effort.lower(), 8192)
            body["generationConfig"] = {"thinkingConfig": {"includeThoughts": True, "thinkingBudget": budget}}
        return body

    try:
        resp = _http_request("POST", url, headers, build_body(bool(effort)), api_key=rt["api_key"], stream=True)
    except DriverError as exc:
        if exc.status_code == 400 and effort and "thinking" in str(exc).lower():
            resp = _http_request("POST", url, headers, build_body(False), api_key=rt["api_key"], stream=True)
        else:
            raise

    text_parts: list[str] = []
    thinking_parts: list[str] = []
    tool_calls: list[dict] = []
    usage = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}
    last_thought_sig = None

    for _, raw in _iter_sse(resp, rt["api_key"]):
        if not raw or raw == "[DONE]":
            continue
        with suppress(ValueError, TypeError):
            chunk = json.loads(raw)
            um = chunk.get("usageMetadata")
            if isinstance(um, dict):
                prompt_tok = int(um.get("promptTokenCount") or 0)
                cached_tok = int(um.get("cachedContentTokenCount") or 0)
                usage = {
                    "input_tokens": max(0, prompt_tok - cached_tok),
                    "cache_read_tokens": cached_tok,
                    "cache_write_tokens": 0,
                    "output_tokens": int(um.get("candidatesTokenCount") or 0),
                    "thinking_tokens": int(um.get("thoughtsTokenCount") or 0),
                }
            for cand in chunk.get("candidates") or []:
                content = cand.get("content") or {}
                for part in content.get("parts") or []:
                    if not isinstance(part, dict):
                        continue
                    sig = part.get("thoughtSignature") or part.get("thought_signature")
                    if sig:
                        last_thought_sig = sig
                    if part.get("thought") and isinstance(part.get("text"), str):
                        thinking_parts.append(part["text"])
                        on_delta("thinking_delta", part["text"])
                    elif isinstance(part.get("text"), str) and part["text"]:
                        text_parts.append(part["text"])
                        on_delta("text_delta", part["text"])
                    if isinstance(part.get("functionCall"), dict):
                        fc = part["functionCall"]
                        call_item = {
                            "id": f"call_{uuid4().hex[:12]}",
                            "name": str(fc.get("name") or ""),
                            "arguments": fc.get("args") if isinstance(fc.get("args"), dict) else {},
                        }
                        call_sig = sig or last_thought_sig
                        if call_sig:
                            call_item["thought_signature"] = call_sig
                        tool_calls.append(call_item)
    return "".join(text_parts), "".join(thinking_parts), tool_calls, usage


# ==============================================================================
# Provider 2: Anthropic Messages API
# ==============================================================================
def _anthropic_root(base_url: str) -> str:
    root = (base_url or "https://api.anthropic.com").rstrip("/")
    return root[:-3] if root.endswith("/v1") else root


def _anthropic_models(rt: dict) -> list[dict]:
    root = _anthropic_root(rt["base_url"])
    url = f"{root}/v1/models?limit=100"
    headers = {"x-api-key": rt["api_key"], "anthropic-version": "2023-06-01"}
    data = _http_request("GET", url, headers, api_key=rt["api_key"], timeout=12.0)
    out = []
    for m in data.get("data") or []:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        mid = str(m["id"])
        out.append({
            "id": mid,
            "label": str(m.get("display_name") or mid),
            "ctx_window": 200000,
            "efforts": ["low", "medium", "high"],
        })
    return out


def _anthropic_messages(messages: list[dict]) -> list[dict]:
    out = []
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            blocks = []
            for img in msg.get("images") or []:
                encoded = _encode_image(img)
                if encoded:
                    blocks.append({
                        "type": "image",
                        "source": {"type": "base64", "media_type": encoded[0], "data": encoded[1]},
                    })
            if msg.get("text"):
                blocks.append({"type": "text", "text": msg["text"]})
            if blocks:
                out.append({"role": "user", "content": blocks})
        elif role == "assistant":
            blocks = []
            if msg.get("text"):
                blocks.append({"type": "text", "text": msg["text"]})
            for tc in msg.get("tool_calls") or []:
                blocks.append({
                    "type": "tool_use",
                    "id": tc["id"],
                    "name": tc["name"],
                    "input": tc.get("arguments") or {},
                })
            if blocks:
                out.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id") or "",
                "content": msg.get("content") or "",
            }
            if out and out[-1]["role"] == "user" and all(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in out[-1]["content"]
            ):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
    if len(out) >= 2 and isinstance(out[-2].get("content"), list) and out[-2]["content"]:
        last_block = dict(out[-2]["content"][-1])
        last_block["cache_control"] = {"type": "ephemeral"}
        out[-2]["content"][-1] = last_block
    return out


def _anthropic_call(rt: dict, model: str, messages: list[dict], tools: list[dict], system: str, effort: str, on_delta):
    root = _anthropic_root(rt["base_url"])
    url = f"{root}/v1/messages"
    headers = {
        "x-api-key": rt["api_key"],
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }

    def build_body(include_thinking: bool) -> dict:
        ant_tools = [
            {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
            for t in tools
        ]
        if ant_tools:
            ant_tools[-1] = {**ant_tools[-1], "cache_control": {"type": "ephemeral"}}
        max_tokens = 16384
        body: dict = {
            "model": model,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": _anthropic_messages(messages),
            "stream": True,
        }
        if ant_tools:
            body["tools"] = ant_tools
        if include_thinking and effort:
            budget = _ANTHROPIC_BUDGETS.get(effort.lower(), 8192)
            max_tokens = max(16384, budget + 8192)
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
        body["max_tokens"] = max_tokens
        return body

    try:
        resp = _http_request("POST", url, headers, build_body(bool(effort)), api_key=rt["api_key"], stream=True)
    except DriverError as exc:
        if exc.status_code == 400 and effort and "thinking" in str(exc).lower():
            resp = _http_request("POST", url, headers, build_body(False), api_key=rt["api_key"], stream=True)
        else:
            raise

    text_parts: list[str] = []
    thinking_parts: list[str] = []
    blocks: dict[int, dict] = {}
    usage = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}

    for ev_name, raw in _iter_sse(resp, rt["api_key"]):
        if not raw or raw == "[DONE]":
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        kind = data.get("type") or ev_name
        if kind == "error":
            err = data.get("error") or {}
            raise DriverError(redact(err.get("message") or raw, rt["api_key"]))
        if kind == "message_start":
            u = (data.get("message") or {}).get("usage") or {}
            if isinstance(u, dict):
                usage["input_tokens"] = int(u.get("input_tokens") or 0)
                usage["cache_read_tokens"] = int(u.get("cache_read_input_tokens") or 0)
                usage["cache_write_tokens"] = int(u.get("cache_creation_input_tokens") or 0)
                usage["output_tokens"] = int(u.get("output_tokens") or 0)
        elif kind == "message_delta":
            u = data.get("usage") or {}
            if isinstance(u, dict) and u.get("output_tokens") is not None:
                usage["output_tokens"] = int(u.get("output_tokens") or 0)
        elif kind == "content_block_start":
            idx = int(data.get("index") or 0)
            blk = data.get("content_block") or {}
            blocks[idx] = {"type": blk.get("type"), "id": blk.get("id"), "name": blk.get("name"), "json_parts": []}
        elif kind == "content_block_delta":
            idx = int(data.get("index") or 0)
            delta = data.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta" and isinstance(delta.get("text"), str):
                text_parts.append(delta["text"])
                on_delta("text_delta", delta["text"])
            elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
                thinking_parts.append(delta["thinking"])
                on_delta("thinking_delta", delta["thinking"])
            elif dtype == "input_json_delta" and isinstance(delta.get("partial_json"), str):
                if idx in blocks:
                    blocks[idx]["json_parts"].append(delta["partial_json"])

    tool_calls = []
    for idx in sorted(blocks):
        blk = blocks[idx]
        if blk.get("type") == "tool_use":
            raw_args = "".join(blk.get("json_parts") or [])
            parsed = {}
            if raw_args.strip():
                with suppress(ValueError, TypeError):
                    obj = json.loads(raw_args)
                    if isinstance(obj, dict):
                        parsed = obj
            tool_calls.append({
                "id": str(blk.get("id") or f"call_{uuid4().hex[:12]}"),
                "name": str(blk.get("name") or ""),
                "arguments": parsed,
            })
    return "".join(text_parts), "".join(thinking_parts), tool_calls, usage


# ==============================================================================
# Provider 3: OpenAI & OpenAI-Compatible (Chat Completions + Responses API)
# ==============================================================================
def _openai_models(rt: dict) -> list[dict]:
    base = rt["base_url"] or "https://api.openai.com/v1"
    url = f"{base}/models"
    data = _http_request("GET", url, {"Authorization": f"Bearer {rt['api_key']}"}, api_key=rt["api_key"], timeout=12.0)
    raw = data.get("data") or []
    out = []
    seen = set()
    for m in raw:
        mid = str(m.get("id") or "") if isinstance(m, dict) else ""
        if not mid or mid in seen:
            continue
        low = mid.lower()
        if any(tok in low for tok in _EXCLUDED_OPENAI_MODEL_TOKENS):
            continue
        seen.add(mid)
        created = int(m.get("created") or 0) if isinstance(m.get("created"), (int, float)) else 0
        item: dict = {"id": mid, "label": mid, "_created": created}
        if low.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6")) or "codex" in low or "reasoning" in low:
            item["efforts"] = ["low", "medium", "high"]
        out.append(item)
    out.sort(key=lambda item: (-item.pop("_created", 0), item["id"]))
    return out


def _openai_use_responses(rt: dict, model: str) -> bool:
    mode = (rt.get("wire_mode") or "auto").lower()
    if mode == "responses":
        return True
    if mode == "chat":
        return False
    host = urllib.parse.urlparse(rt.get("base_url") or "").netloc.lower()
    low = (model or "").lower()
    return host.endswith("api.openai.com") and ("codex" in low or low.startswith(("gpt-5", "gpt-6")))


def _openai_chat_messages(messages: list[dict], system: str) -> list[dict]:
    out: list[dict] = [{"role": "system", "content": system}]
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            images = msg.get("images") or []
            if images:
                parts = []
                if msg.get("text"):
                    parts.append({"type": "text", "text": msg["text"]})
                for img in images:
                    encoded = _encode_image(img)
                    if encoded:
                        parts.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:{encoded[0]};base64,{encoded[1]}"},
                        })
                out.append({"role": "user", "content": parts})
            else:
                out.append({"role": "user", "content": msg.get("text") or ""})
        elif role == "assistant":
            item: dict = {"role": "assistant", "content": msg.get("text") or None}
            if msg.get("tool_calls"):
                item["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {"name": tc["name"], "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False)},
                    }
                    for tc in msg["tool_calls"]
                ]
            out.append(item)
        elif role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": msg.get("tool_call_id") or "",
                "content": msg.get("content") or "",
            })
    return out


def _openai_chat_call(rt: dict, model: str, messages: list[dict], tools: list[dict], system: str, effort: str, on_delta):
    base = rt["base_url"] or "https://api.openai.com/v1"
    url = f"{base}/chat/completions"
    headers = {"Authorization": f"Bearer {rt['api_key']}", "content-type": "application/json"}

    def build_body(include_stream_opts: bool, include_effort: bool) -> dict:
        body: dict = {
            "model": model,
            "messages": _openai_chat_messages(messages, system),
            "stream": True,
        }
        if include_stream_opts:
            body["stream_options"] = {"include_usage": True}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]},
                }
                for t in tools
            ]
        if include_effort and effort:
            body["reasoning_effort"] = effort
        return body

    use_opts, use_eff = True, bool(effort)
    while True:
        try:
            resp = _http_request("POST", url, headers, build_body(use_opts, use_eff), api_key=rt["api_key"], stream=True)
            break
        except DriverError as exc:
            low = str(exc).lower()
            if exc.status_code == 400 and use_opts and "stream_options" in low:
                use_opts = False
                continue
            if exc.status_code == 400 and use_eff and "reasoning" in low:
                use_eff = False
                continue
            raise

    text_parts: list[str] = []
    thinking_parts: list[str] = []
    calls_by_idx: dict[int, dict] = {}
    usage = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}

    for _, raw in _iter_sse(resp, rt["api_key"]):
        if not raw or raw == "[DONE]":
            continue
        try:
            chunk = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(chunk.get("error"), dict):
            raise DriverError(redact(chunk["error"].get("message") or raw, rt["api_key"]))
        u = chunk.get("usage")
        if isinstance(u, dict):
            prompt_tok = int(u.get("prompt_tokens") or 0)
            cached_tok = int(((u.get("prompt_tokens_details") or {}) if isinstance(u.get("prompt_tokens_details"), dict) else {}).get("cached_tokens") or 0)
            reasoning_tok = int(((u.get("completion_tokens_details") or {}) if isinstance(u.get("completion_tokens_details"), dict) else {}).get("reasoning_tokens") or 0)
            usage = {
                "input_tokens": max(0, prompt_tok - cached_tok),
                "cache_read_tokens": cached_tok,
                "cache_write_tokens": 0,
                "output_tokens": int(u.get("completion_tokens") or 0),
                "thinking_tokens": reasoning_tok,
            }
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            r_text = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(r_text, str) and r_text:
                thinking_parts.append(r_text)
                on_delta("thinking_delta", r_text)
            if isinstance(delta.get("content"), str) and delta["content"]:
                text_parts.append(delta["content"])
                on_delta("text_delta", delta["content"])
            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index") or 0)
                slot = calls_by_idx.setdefault(idx, {"id": "", "name": "", "arg_parts": []})
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] += str(fn["name"])
                if isinstance(fn.get("arguments"), str):
                    slot["arg_parts"].append(fn["arguments"])

    tool_calls = []
    for idx in sorted(calls_by_idx):
        slot = calls_by_idx[idx]
        raw_args = "".join(slot["arg_parts"])
        parsed = {}
        if raw_args.strip():
            with suppress(ValueError, TypeError):
                obj = json.loads(raw_args)
                if isinstance(obj, dict):
                    parsed = obj
        tool_calls.append({
            "id": slot["id"] or f"call_{uuid4().hex[:12]}",
            "name": slot["name"],
            "arguments": parsed,
        })
    return "".join(text_parts), "".join(thinking_parts), tool_calls, usage


def _openai_responses_input(messages: list[dict]) -> list[dict]:
    items = []
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            content = []
            if msg.get("text"):
                content.append({"type": "input_text", "text": msg["text"]})
            for img in msg.get("images") or []:
                encoded = _encode_image(img)
                if encoded:
                    content.append({
                        "type": "input_image",
                        "image_url": f"data:{encoded[0]};base64,{encoded[1]}",
                    })
            if content:
                items.append({"role": "user", "content": content})
        elif role == "assistant":
            if msg.get("text"):
                items.append({"role": "assistant", "content": [{"type": "output_text", "text": msg["text"]}]})
            for tc in msg.get("tool_calls") or []:
                items.append({
                    "type": "function_call",
                    "call_id": tc["id"],
                    "name": tc["name"],
                    "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                })
        elif role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": msg.get("tool_call_id") or "",
                "output": msg.get("content") or "",
            })
    return items


def _openai_responses_call(rt: dict, model: str, messages: list[dict], tools: list[dict], system: str, effort: str, on_delta):
    base = rt["base_url"] or "https://api.openai.com/v1"
    url = f"{base}/responses"
    headers = {"Authorization": f"Bearer {rt['api_key']}", "content-type": "application/json"}

    def build_body(include_effort: bool) -> dict:
        body: dict = {
            "model": model,
            "instructions": system,
            "input": _openai_responses_input(messages),
            "stream": True,
        }
        if tools:
            body["tools"] = [
                {"type": "function", "name": t["name"], "description": t["description"], "parameters": t["parameters"]}
                for t in tools
            ]
        if include_effort and effort:
            body["reasoning"] = {"effort": effort}
        return body

    try:
        resp = _http_request("POST", url, headers, build_body(bool(effort)), api_key=rt["api_key"], stream=True)
    except DriverError as exc:
        if exc.status_code == 400 and effort and "reasoning" in str(exc).lower():
            resp = _http_request("POST", url, headers, build_body(False), api_key=rt["api_key"], stream=True)
        else:
            raise

    text_parts: list[str] = []
    thinking_parts: list[str] = []
    calls_by_item: dict[str, dict] = {}
    order: list[str] = []
    usage = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}

    for ev_name, raw in _iter_sse(resp, rt["api_key"]):
        if not raw or raw == "[DONE]":
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        kind = data.get("type") or ev_name
        if kind == "error":
            err = data.get("error") or {}
            raise DriverError(redact(err.get("message") or raw, rt["api_key"]))
        if kind == "response.output_text.delta" and isinstance(data.get("delta"), str):
            text_parts.append(data["delta"])
            on_delta("text_delta", data["delta"])
        elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta") and isinstance(data.get("delta"), str):
            thinking_parts.append(data["delta"])
            on_delta("thinking_delta", data["delta"])
        elif kind == "response.output_item.added":
            item = data.get("item") or {}
            if item.get("type") == "function_call":
                iid = str(item.get("id") or item.get("call_id") or len(order))
                if iid not in calls_by_item:
                    order.append(iid)
                calls_by_item[iid] = {
                    "id": str(item.get("call_id") or iid),
                    "name": str(item.get("name") or ""),
                    "arg_parts": [item["arguments"]] if isinstance(item.get("arguments"), str) and item["arguments"] else [],
                }
        elif kind == "response.function_call_arguments.delta":
            iid = str(data.get("item_id") or "")
            if iid in calls_by_item and isinstance(data.get("delta"), str):
                calls_by_item[iid]["arg_parts"].append(data["delta"])
        elif kind == "response.output_item.done":
            item = data.get("item") or {}
            if item.get("type") == "function_call":
                iid = str(item.get("id") or item.get("call_id") or "")
                slot = calls_by_item.setdefault(iid, {"id": str(item.get("call_id") or iid), "name": str(item.get("name") or ""), "arg_parts": []})
                if iid not in order:
                    order.append(iid)
                if item.get("name"):
                    slot["name"] = str(item["name"])
                if item.get("call_id"):
                    slot["id"] = str(item["call_id"])
                if isinstance(item.get("arguments"), str) and item["arguments"] and not "".join(slot["arg_parts"]):
                    slot["arg_parts"] = [item["arguments"]]
        elif kind == "response.completed":
            resp_obj = data.get("response") or {}
            u = resp_obj.get("usage") or {}
            if isinstance(u, dict):
                inp = int(u.get("input_tokens") or 0)
                cached = int(((u.get("input_tokens_details") or {}) if isinstance(u.get("input_tokens_details"), dict) else {}).get("cached_tokens") or 0)
                reasoning = int(((u.get("output_tokens_details") or {}) if isinstance(u.get("output_tokens_details"), dict) else {}).get("reasoning_tokens") or 0)
                usage = {
                    "input_tokens": max(0, inp - cached),
                    "cache_read_tokens": cached,
                    "cache_write_tokens": 0,
                    "output_tokens": int(u.get("output_tokens") or 0),
                    "thinking_tokens": reasoning,
                }

    tool_calls = []
    for iid in order:
        slot = calls_by_item[iid]
        raw_args = "".join(slot["arg_parts"])
        parsed = {}
        if raw_args.strip():
            with suppress(ValueError, TypeError):
                obj = json.loads(raw_args)
                if isinstance(obj, dict):
                    parsed = obj
        tool_calls.append({
            "id": slot["id"] or f"call_{uuid4().hex[:12]}",
            "name": slot["name"],
            "arguments": parsed,
        })
    return "".join(text_parts), "".join(thinking_parts), tool_calls, usage


def _openai_call(rt: dict, model: str, messages: list[dict], tools: list[dict], system: str, effort: str, on_delta):
    if _openai_use_responses(rt, model):
        try:
            return _openai_responses_call(rt, model, messages, tools, system, effort, on_delta)
        except DriverError as exc:
            if (rt.get("wire_mode") or "auto").lower() == "auto" and exc.status_code in (404, 405):
                return _openai_chat_call(rt, model, messages, tools, system, effort, on_delta)
            raise
    return _openai_chat_call(rt, model, messages, tools, system, effort, on_delta)


_PROVIDERS = {
    "gemini": (_gemini_models, _gemini_call),
    "anthropic": (_anthropic_models, _anthropic_call),
    "openai": (_openai_models, _openai_call),
}


def _missing_key_message(args, ad: dict, rt: dict) -> str:
    label = str(ad.get("label") or args.provider or rt["protocol"])
    envs = " / ".join(str(k) for k in ((ad.get("api_provider") or {}).get("env_keys") or []) if k)
    hint = f"（请在「API 密钥」窗口填写，或设置环境变量 {envs}）" if envs else "（请在「API 密钥」窗口填写）"
    return f"尚未配置 {label} 的 API Key {hint}"


def _run_list_models(args, ad: dict, rt: dict) -> int:
    if not rt["api_key"]:
        print(json.dumps({"models": []}, ensure_ascii=False))
        return 0
    fn = _PROVIDERS.get(rt["protocol"], (None, None))[0]
    if not fn:
        print(json.dumps({"models": []}, ensure_ascii=False))
        return 0
    try:
        models = fn(rt)
    except DriverError:
        models = []
    print(json.dumps({"models": models}, ensure_ascii=False))
    return 0


def _run_test_connection(args, ad: dict, rt: dict) -> int:
    if not rt["api_key"]:
        print(json.dumps({
            "ok": True,
            "reachable": False,
            "latency_ms": None,
            "models": [],
            "model_count": 0,
            "error": _missing_key_message(args, ad, rt),
        }, ensure_ascii=False))
        return 0
    fn = _PROVIDERS.get(rt["protocol"], (None, None))[0]
    if not fn:
        print(json.dumps({
            "ok": True,
            "reachable": False,
            "latency_ms": None,
            "models": [],
            "model_count": 0,
            "error": f"不支持的 API 协议：{rt['protocol']}",
        }, ensure_ascii=False))
        return 0
    t0 = time.monotonic()
    try:
        models = fn(rt)
        latency_ms = int((time.monotonic() - t0) * 1000)
        print(json.dumps({
            "ok": True,
            "reachable": True,
            "latency_ms": latency_ms,
            "models": models,
            "model_count": len(models),
            "message": f"连接成功，已获取 {len(models)} 个可用模型",
            "error": "",
        }, ensure_ascii=False))
    except DriverError as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        print(json.dumps({
            "ok": True,
            "reachable": False,
            "latency_ms": latency_ms,
            "models": [],
            "model_count": 0,
            "error": redact(exc, rt["api_key"]),
        }, ensure_ascii=False))
    return 0


def _fail_turn(msg: str) -> int:
    emit({"event": "result", "result": {"status": "ERROR", "error": msg}})
    return 1


def _run_turn(args, ad: dict, rt: dict) -> int:
    if not rt["api_key"]:
        return _fail_turn(_missing_key_message(args, ad, rt))
    call_fn = _PROVIDERS.get(rt["protocol"], (None, None))[1]
    if not call_fn:
        return _fail_turn(f"不支持的 API 协议：{rt['protocol']}")

    prompt_text = sys.stdin.read()
    if not prompt_text.strip() and not args.image:
        return _fail_turn("未收到输入提示词")

    hub_dir = config.hub()
    model = (args.model or ad.get("default_model") or "").strip()
    if not model:
        cat = ad.get("model_catalog") or []
        if cat and isinstance(cat[0], dict):
            model = str(cat[0].get("id") or "")
    if not model:
        return _fail_turn("未指定模型 ID")

    try:
        if args.conversation:
            handle = args.conversation.strip()
            messages = _load_conversation(hub_dir, handle)
        elif args.fork_from:
            messages = _load_conversation(hub_dir, args.fork_from.strip())
            handle = f"api-{uuid4().hex[:16]}"
        else:
            messages = []
            handle = f"api-{uuid4().hex[:16]}"
    except DriverError as exc:
        return _fail_turn(str(exc))

    emit({"event": "init", "conversation_id": handle})

    access = (args.access or ad.get("default_access") or "read").strip().lower()
    cwd = os.path.realpath(args.cwd or os.getcwd())
    toolset = LocalToolset(cwd, args.root or [], access)
    tools = _tool_specs(access)
    system = _system_prompt(access, cwd, args.receipt_schema or "")
    user_images = [str(Path(p)) for p in (args.image or []) if p]
    messages.append({"role": "user", "text": prompt_text, "images": user_images})

    step_idx = 0
    total_usage = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}
    final_text = ""

    try:
        for _ in range(max(1, int(args.max_steps or 32))):
            step_idx += 1
            resp_step = step_idx

            def on_delta(field: str, chunk: str, sidx: int = resp_step) -> None:
                emit({
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": handle,
                        "step_index": sidx,
                        "step_type": "agent_response",
                        "state": "RUNNING",
                        field: chunk,
                    },
                })

            text, thinking, tool_calls, call_usage = call_fn(
                rt, model, messages, tools, system, (args.effort or "").strip(), on_delta
            )
            for k in total_usage:
                total_usage[k] += int(call_usage.get(k) or 0)
            emit({
                "event": "step_update",
                "step_update": {
                    "conversation_id": handle,
                    "step_index": resp_step,
                    "step_type": "agent_response",
                    "state": "DONE",
                    "usage": call_usage,
                },
            })

            assistant_msg: dict = {"role": "assistant", "text": text}
            if thinking:
                assistant_msg["thinking"] = thinking
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            messages.append(assistant_msg)
            if text:
                final_text = text

            if not tool_calls:
                _save_conversation(hub_dir, handle, args.provider or rt["protocol"], model, messages)
                emit({
                    "event": "result",
                    "result": {"status": "SUCCESS", "response": final_text, "usage": total_usage},
                })
                return 0

            for tc in tool_calls:
                step_idx += 1
                t_step = step_idx
                t_name = str(tc.get("name") or "")
                t_args = tc.get("arguments") or {}
                emit({
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": handle,
                        "step_index": t_step,
                        "step_type": t_name,
                        "tool_name": t_name,
                        "state": "RUNNING",
                        "arguments": t_args,
                    },
                })
                result_str, meta = toolset.execute(t_name, t_args)
                end_body: dict = {
                    "conversation_id": handle,
                    "step_index": t_step,
                    "step_type": t_name,
                    "tool_name": t_name,
                    "state": "ERROR" if meta.get("is_error") else "DONE",
                    "is_error": bool(meta.get("is_error")),
                }
                if meta.get("path"):
                    end_body["path"] = meta["path"]
                if "exit_code" in meta:
                    end_body["exit_code"] = meta["exit_code"]
                emit({"event": "step_update", "step_update": end_body})
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "tool_name": t_name,
                    "content": result_str,
                })
            _save_conversation(hub_dir, handle, args.provider or rt["protocol"], model, messages)

        _save_conversation(hub_dir, handle, args.provider or rt["protocol"], model, messages)
        return _fail_turn(f"工具调用超过最大步数上限（{args.max_steps} 步）")
    except DriverError as exc:
        _save_conversation(hub_dir, handle, args.provider or rt["protocol"], model, messages)
        return _fail_turn(redact(exc, rt["api_key"]))


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Multi-provider HTTP API driver for AmeHarness")
    parser.add_argument("--provider", default="")
    parser.add_argument("--protocol", default="", choices=("", "gemini", "anthropic", "openai"))
    parser.add_argument("--model", default="")
    parser.add_argument("--effort", default="")
    parser.add_argument("--access", default="read")
    parser.add_argument("--cwd", default="")
    parser.add_argument("--root", action="append", default=[])
    parser.add_argument("--image", action="append", default=[])
    parser.add_argument("--conversation", default="")
    parser.add_argument("--fork-from", default="")
    parser.add_argument("--receipt-schema", default="")
    parser.add_argument("--max-steps", type=int, default=32)
    parser.add_argument("--list-models", action="store_true")
    parser.add_argument("--test-connection", action="store_true")
    args, _ = parser.parse_known_args(argv)
    return args


def main(argv=None) -> int:
    _reconfigure_stdio()
    args = _parse_args(argv)
    ad, rt = _resolve_driver_runtime(args)
    if args.list_models:
        return _run_list_models(args, ad, rt)
    if args.test_connection:
        return _run_test_connection(args, ad, rt)
    return _run_turn(args, ad, rt)


if __name__ == "__main__":
    raise SystemExit(main())
