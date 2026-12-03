#!/usr/bin/env python3
"""Google AI Studio Web Playground driver for AmeHarness (`aistudio-web`).

Drives `https://aistudio.google.com/prompts/new_chat` through the Hub's managed
Chrome/Edge CDP browser, streams thinking/answer deltas in `agy-stream` JSONL,
supports Drive prompt (`/prompts/<id>`) or live tab (`tab:<target_id>`) resume,
and runs full local tools (`drivers/web_tools.py` + `LocalToolset`) respecting
the seat's access level (`read`/`coord`/`write`/`full`).
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.parse

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for _p in (str(_HERE), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ameharness import browser as hub_browser  # noqa: E402
from ameharness.browser import BrowserPaused  # noqa: E402
from ameharness.contracts import BoardError  # noqa: E402
from gemini_web import CDPBrowser, HubSubmission, InputNotReady, NeedsPerson, Unavailable  # noqa: E402
from llm_api import LocalToolset  # noqa: E402
from web_tools import run_web_tool_loop  # noqa: E402


def _reconfigure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with suppress(OSError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")


def load_cfg() -> dict:
    return json.loads(Path(__file__).with_name("aistudio_web.json").read_text(encoding="utf-8"))


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def fail(message: str, code: int = 1) -> None:
    emit({"event": "result", "result": {"status": "ERROR", "error": message}})
    sys.exit(code)


def extract_conversation_id(url: str, cfg: dict) -> str | None:
    rx = re.compile(str(cfg.get("conversation_rx") or r"/prompts/(?!new_chat\b)([A-Za-z0-9_-]{8,})"))
    m = rx.search(str(url or ""))
    return m.group(1) if m else None


def build_start_url(cfg: dict, model: str = "") -> str:
    base = str(cfg.get("url") or "https://aistudio.google.com/prompts/new_chat")
    model = (model or "").strip()
    if model and model != "auto":
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}model={urllib.parse.quote(model)}"
    return base


def inspect_page(browser, page, cfg: dict) -> dict:
    payload = json.dumps({
        "editor_selectors": cfg.get("editor_selectors") or [],
        "run_selectors": cfg.get("run_button_selectors") or [],
        "stop_selectors": cfg.get("stop_button_selectors") or [],
        "turn_selectors": cfg.get("model_turn_selectors") or [],
        "thought_selectors": cfg.get("thought_selectors") or [],
        "signin_hosts": cfg.get("signin_hosts") or [],
        "signin_selectors": cfg.get("signin_selectors") or [],
        "blocked": cfg.get("blocked") or [],
        "limit": cfg.get("limit") or [],
    }, ensure_ascii=False)
    js = f"""
const cfg = {payload};
const url = String(location.href || '');
const host = String(location.hostname || '').toLowerCase();
const vis = (el) => {{
  if (!el) return false;
  const r = el.getBoundingClientRect();
  const s = getComputedStyle(el);
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
}};
const firstMatch = (sels) => {{
  for (const s of sels) {{
    try {{
      const list = document.querySelectorAll(s);
      for (const el of list) if (vis(el)) return el;
    }} catch {{}}
  }}
  return null;
}};
let signIn = cfg.signin_hosts.some((h) => host === h || host.endsWith('.' + h));
if (!signIn) {{
  for (const s of cfg.signin_selectors) {{
    try {{
      const el = document.querySelector(s);
      if (vis(el)) {{ signIn = true; break; }}
    }} catch {{}}
  }}
}}
if (!signIn) {{
  for (const btn of document.querySelectorAll('a, button')) {{
    if (!vis(btn)) continue;
    const t = (btn.innerText || btn.getAttribute('aria-label') || '').trim().toLowerCase();
    if (t === 'sign in' || t === '登录' || t === 'sign in to google') {{ signIn = true; break; }}
  }}
}}
const bodyText = String(document.body?.innerText || '').slice(0, 12000).toLowerCase();
const blockedHit = cfg.blocked.find((w) => bodyText.includes(String(w).toLowerCase())) || '';
const limitHit = cfg.limit.find((w) => bodyText.includes(String(w).toLowerCase())) || '';
const editorEl = firstMatch(cfg.editor_selectors);
const stopEl = firstMatch(cfg.stop_selectors);
let turns = [];
for (const s of cfg.turn_selectors) {{
  try {{
    const found = [...document.querySelectorAll(s)];
    if (found.length) {{ turns = found; break; }}
  }} catch {{}}
}}
let latestThought = '';
let latestAnswer = '';
if (turns.length) {{
  const last = turns[turns.length - 1];
  const thList = [];
  for (const ts of cfg.thought_selectors) {{
    try {{
      for (const node of last.querySelectorAll(ts)) {{
        const tx = (node.innerText || node.textContent || '').trim();
        if (tx) thList.push(tx);
      }}
    }} catch {{}}
  }}
  latestThought = thList.join('\\n');
  const clone = last.cloneNode(true);
  for (const ts of cfg.thought_selectors) {{
    try {{ for (const n of clone.querySelectorAll(ts)) n.remove(); }} catch {{}}
  }}
  latestAnswer = String(clone.innerText ?? clone.textContent ?? '').trim();
}}
const notFound = !!(
  url.includes('404') ||
  /prompt not found|unable to load prompt|无法加载此提示|找不到提示/i.test(bodyText)
);
return {{
  url,
  host,
  needs_login: !!signIn,
  blocked: blockedHit,
  limit: limitHit,
  not_found: notFound,
  has_editor: !!editorEl,
  is_running: !!stopEl,
  model_turns: turns.length,
  latest_thought: latestThought,
  latest_answer: latestAnswer,
}};
"""
    val = browser.js(page, js, timeout_ms=20000)
    return val if isinstance(val, dict) else {}


def _raise_if_human_needed(info: dict, cfg: dict) -> None:
    if info.get("needs_login"):
        raise NeedsPerson("检测到 Google AI Studio 需要登录账号，请打开右侧浏览器点击「弹窗登录」完成登录后重试")
    if info.get("blocked"):
        raise NeedsPerson(f"Google AI Studio 触发安全验证（{info['blocked']}），请打开右侧浏览器人工确认后重试")


def wait_ready(browser, page, cfg: dict, *, resuming_drive_id: str | None = None) -> dict:
    deadline = time.monotonic() + float(cfg.get("ready_timeout_sec") or 120)
    poll = float(cfg.get("poll_sec") or 0.8)
    info = {}
    while time.monotonic() < deadline:
        browser.pump(page)
        info = inspect_page(browser, page, cfg)
        _raise_if_human_needed(info, cfg)
        if info.get("not_found") and resuming_drive_id:
            raise BoardError(f"conversation not found: {resuming_drive_id}")
        if resuming_drive_id and str(info.get("url") or "").rstrip("/").endswith("/prompts/new_chat"):
            raise BoardError(f"conversation not found: {resuming_drive_id}")
        if info.get("has_editor"):
            return info
        time.sleep(poll)
    # say what was on the page, not only that time ran out: the person has to know what to go and look at
    if not info:
        found = "一直读不到页面（浏览器没有回应，看看它是不是卡住或被关了）"
    elif info.get("limit"):
        found = f"页面提示额度用完了：{info['limit']}"
    else:
        found = f"页面 {info.get('url') or '（空白页）'} 上没有输入框（可能还没加载完、弹了窗口挡着，或页面改版了）"
    raise InputNotReady(f"AI Studio 网页输入框没有准备好：{found}。可以打开右侧浏览器看一眼")


def send_prompt(browser, page, cfg: dict, text: str, before_click=None) -> None:
    if before_click:
        before_click()
    sels = json.dumps({
        "editor_selectors": cfg.get("editor_selectors") or [],
        "run_selectors": cfg.get("run_button_selectors") or [],
        "text": text,
    }, ensure_ascii=False)
    js = f"""
const args = {sels};
const vis = (el) => {{
  if (!el) return false;
  const r = el.getBoundingClientRect();
  const s = getComputedStyle(el);
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
}};
let ed = null;
for (const s of args.editor_selectors) {{
  try {{
    for (const el of document.querySelectorAll(s)) if (vis(el)) {{ ed = el; break; }}
  }} catch {{}}
  if (ed) break;
}}
if (!ed) return {{ ok: false, reason: 'no_editor' }};
ed.focus();
if (ed.tagName === 'TEXTAREA' || ed.tagName === 'INPUT') {{
  const proto = ed.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  if (setter) setter.call(ed, args.text);
  else ed.value = args.text;
  ed.dispatchEvent(new InputEvent('input', {{ bubbles: true, inputType: 'insertText', data: args.text }}));
  ed.dispatchEvent(new Event('change', {{ bubbles: true }}));
}} else {{
  ed.textContent = '';
  document.execCommand('insertText', false, args.text);
  ed.dispatchEvent(new InputEvent('input', {{ bubbles: true }}));
}}
let clicked = false;
for (const s of args.run_selectors) {{
  try {{
    for (const btn of document.querySelectorAll(s)) {{
      if (vis(btn) && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {{
        btn.click();
        clicked = true;
        break;
      }}
    }}
  }} catch {{}}
  if (clicked) break;
}}
return {{ ok: true, clicked }};
"""
    res = browser.js(page, js, timeout_ms=20000)
    if not isinstance(res, dict) or not res.get("ok"):
        raise InputNotReady("找不到 AI Studio 输入框")
    if not res.get("clicked"):
        # Fallback to Ctrl+Enter shortcut via CDP when Run button selector does not match
        with suppress(Exception):
            if hasattr(browser, "_tab_cdp"):
                with browser._tab_cdp(page, 10) as cdp:
                    for ev in ("rawKeyDown", "keyUp"):
                        cdp.call("Input.dispatchKeyEvent", type=ev, key="Enter", code="Enter",
                                 windowsVirtualKeyCode=13, modifiers=2)


def ask_once(
    browser,
    page,
    cfg: dict,
    text: str,
    handle_state: dict,
    step_counter: list[int],
    submission: HubSubmission,
) -> str:
    before = inspect_page(browser, page, cfg)
    _raise_if_human_needed(before, cfg)
    before_turns = int(before.get("model_turns") or 0)
    before_answer = str(before.get("latest_answer") or "")

    def on_send():
        handle_state["keep"] = True

    send_prompt(browser, page, cfg, text, before_click=on_send)

    deadline = time.monotonic() + float(cfg.get("answer_timeout_sec") or 1800)
    poll = float(cfg.get("poll_sec") or 0.8)
    stable_need = int(cfg.get("stable_polls") or 3)

    step_counter[0] += 1
    resp_step = step_counter[0]
    sent_thought = ""
    sent_answer = ""
    last_seen_answer = ""
    stable = 0

    while time.monotonic() < deadline:
        time.sleep(poll)
        browser.pump(page)
        info = inspect_page(browser, page, cfg)
        _raise_if_human_needed(info, cfg)
        if info.get("limit"):
            raise RuntimeError(f"AI Studio 用量受限：{info['limit']}")

        # Update conversation handle once Drive URL appears
        if not handle_state["sent"]:
            drive_id = extract_conversation_id(info.get("url") or "", cfg)
            tid = browser.target_id(page) if hasattr(browser, "target_id") else None
            chosen = drive_id or (f"tab:{tid}" if tid else "tab:active")
            handle_state["id"] = chosen
            handle_state["sent"] = True
            if drive_id:
                with suppress(BoardError, RuntimeError):
                    submission.bind(page, drive_id)
            else:
                handle_state["keep"] = True
            emit({"event": "init", "conversation_id": chosen})

        thought = str(info.get("latest_thought") or "")
        if len(thought) > len(sent_thought) and thought.startswith(sent_thought):
            delta = thought[len(sent_thought):]
            sent_thought = thought
            emit({
                "event": "step_update",
                "step_update": {
                    "conversation_id": handle_state["id"],
                    "step_index": resp_step,
                    "step_type": "agent_response",
                    "state": "RUNNING",
                    "thinking_delta": delta,
                },
            })

        turns = int(info.get("model_turns") or 0)
        answer = str(info.get("latest_answer") or "")
        has_new = bool(answer) and (turns > before_turns or answer != before_answer)
        if has_new:
            if len(answer) > len(sent_answer) and answer.startswith(sent_answer):
                delta = answer[len(sent_answer):]
                sent_answer = answer
                emit({
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": handle_state["id"],
                        "step_index": resp_step,
                        "step_type": "agent_response",
                        "state": "RUNNING",
                        "text_delta": delta,
                    },
                })
            if not info.get("is_running"):
                if answer == last_seen_answer:
                    stable += 1
                    if stable >= stable_need:
                        if not sent_answer and answer:
                            emit({
                                "event": "step_update",
                                "step_update": {
                                    "conversation_id": handle_state["id"],
                                    "step_index": resp_step,
                                    "step_type": "agent_response",
                                    "state": "RUNNING",
                                    "text_delta": answer,
                                },
                            })
                        return answer
                else:
                    last_seen_answer = answer
                    stable = 0
            else:
                last_seen_answer = answer
                stable = 0

    raise RuntimeError("AI Studio 网页回复超时")


def _open_or_resume_tab(browser, cfg: dict, args) -> tuple[int | str, str | None]:
    conv = (args.conversation or "").strip()
    if conv.startswith("tab:"):
        wanted_tid = conv[4:]
        browser._ensure_instance()
        targets = browser._targets()
        matched = next(
            (t for t in targets if t.get("type") == "page" and t.get("id") == wanted_tid
             and "aistudio.google.com" in str(t.get("url") or "").lower()),
            None,
        )
        if not matched:
            raise BoardError(f"conversation not found: {conv}")
        page = browser._remember(wanted_tid)
        return page, None

    if conv:
        url = str(cfg.get("conversation_url") or "https://aistudio.google.com/prompts/{id}").format(id=conv)
        raw = browser.call("tabs", {"action": "new", "url": url, "background": True})
        page = int(re.search(r"\d+", raw).group())
        return page, conv

    url = build_start_url(cfg, args.model)
    raw = browser.call("tabs", {"action": "new", "url": url, "background": True})
    page = int(re.search(r"\d+", raw).group())
    return page, None


def main(argv=None) -> int:
    _reconfigure_stdio()
    cfg = load_cfg()
    ap = argparse.ArgumentParser(description="Google AI Studio Web Playground driver for AmeHarness")
    ap.add_argument("--model", default="")
    ap.add_argument("--effort", default="")
    ap.add_argument("--access", default="read")
    ap.add_argument("--cwd", default="")
    ap.add_argument("--root", action="append", default=[])
    ap.add_argument("--file", action="append", default=[])
    ap.add_argument("--conversation", default="")
    ap.add_argument("--no-tools", action="store_true")
    ap.add_argument("--max-rounds", type=int, default=24)
    args, _ = ap.parse_known_args(argv)

    prompt = sys.stdin.buffer.read().decode("utf-8", "replace").strip()
    if not prompt:
        fail("没有收到要发的内容")

    hub_dir = os.environ.get("HARNESS_HUB_DIR") or os.environ.get("HARNESS_BOARD_HUB")
    if not hub_dir:
        fail("缺少 HARNESS_HUB_DIR，无法连接托管浏览器")

    browser = CDPBrowser(hub_dir)
    if not browser.available():
        fail("未检测到可用的 Chrome / Edge 托管浏览器", 2)

    submission = HubSubmission(browser, prompt, args.conversation or None)
    page = None
    handle_state = {"sent": False, "id": args.conversation or "", "keep": False}

    try:
        page, resuming_drive = _open_or_resume_tab(browser, cfg, args)
        submission.bind(page, resuming_drive)
        wait_ready(browser, page, cfg, resuming_drive_id=resuming_drive)

        if args.conversation:
            handle_state["sent"] = True
            handle_state["id"] = args.conversation
            if args.conversation.startswith("tab:"):
                handle_state["keep"] = True
            emit({"event": "init", "conversation_id": args.conversation})

        step_counter = [0]
        cwd = os.path.realpath(args.cwd or os.getcwd())
        access = (args.access or "read").strip().lower()
        toolset = LocalToolset(cwd, args.root or [], access)
        active_tool_steps: dict[str, int] = {}

        def ask(msg: str) -> str:
            return ask_once(browser, page, cfg, msg, handle_state, step_counter, submission)

        def on_tool_start(name: str, t_args: dict) -> None:
            step_counter[0] += 1
            t_step = step_counter[0]
            active_tool_steps[name] = t_step
            emit({
                "event": "step_update",
                "step_update": {
                    "conversation_id": handle_state["id"],
                    "step_index": t_step,
                    "step_type": name,
                    "tool_name": name,
                    "state": "RUNNING",
                    "arguments": t_args,
                },
            })

        def on_tool_end(name: str, meta: dict) -> None:
            t_step = active_tool_steps.pop(name, step_counter[0])
            body: dict = {
                "conversation_id": handle_state["id"],
                "step_index": t_step,
                "step_type": name,
                "tool_name": name,
                "state": "ERROR" if meta.get("is_error") else "DONE",
                "is_error": bool(meta.get("is_error")),
            }
            if meta.get("path"):
                body["path"] = meta["path"]
            if "exit_code" in meta:
                body["exit_code"] = meta["exit_code"]
            emit({"event": "step_update", "step_update": body})

        if args.no_tools:
            text = ask(prompt)
        else:
            text = run_web_tool_loop(
                ask,
                prompt,
                toolset,
                access=access,
                on_tool_start=on_tool_start,
                on_tool_end=on_tool_end,
                max_rounds=args.max_rounds,
                min_gap_sec=float(cfg.get("min_gap_sec") or 3.0),
            )

        if not text:
            fail("AI Studio 网页的回答读出来是空的")
        emit({"event": "result", "result": {"status": "SUCCESS", "response": text}})
        return 0
    except (BrowserPaused, NeedsPerson) as ex:
        handle_state["keep"] = True
        if page is not None and not submission.binding:
            with suppress(*hub_browser._CDP_ERRORS, RuntimeError):
                submission.bind(page, None)
        fail(str(ex), 4)
    except InputNotReady as ex:
        handle_state["keep"] = True
        fail(str(ex), 1)
    except Unavailable as ex:
        fail(str(ex), 2)
    except BoardError as ex:
        fail(str(ex), 3 if ex.status == 404 else 1)
    except (*hub_browser._CDP_ERRORS, RuntimeError) as ex:
        fail(str(ex), 1)
    finally:
        if page is not None and not handle_state["keep"]:
            with suppress(Exception):
                browser.call("tabs", {"action": "close", "page": page})


if __name__ == "__main__":
    raise SystemExit(main())
