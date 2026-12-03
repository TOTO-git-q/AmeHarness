#!/usr/bin/env python3
"""Google AI Studio Web Playground driver for AmeHarness (`aistudio-web`).

Uses the Hub's browser to submit questions and read AI Studio's network responses.
Reports answers and thoughts in `agy-stream` JSONL.
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
from contextlib import closing, contextmanager, suppress
import errno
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

from ameharness import browser as hub_browser, config, store  # noqa: E402
from ameharness.browser import BrowserPaused, automation_guard  # noqa: E402
from ameharness.contracts import BoardError  # noqa: E402
from gemini_web import CFG as GEMINI_CFG  # noqa: E402
from gemini_web import (  # noqa: E402
    CDPBrowser, HubSubmission, InputNotReady, NeedsPerson, Unavailable, collect_files, primer, tool_round,
)
from tool_proxy import ToolProxy, run_loop  # noqa: E402


def _reconfigure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with suppress(OSError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")


def load_cfg() -> dict:
    return json.loads(Path(__file__).with_name("aistudio_web.json").read_text(encoding="utf-8"))


def emit(obj: dict | list) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def fail(message: str, code: int = 1) -> None:
    emit({"event": "result", "result": {"status": "ERROR", "error": message}})
    sys.exit(code)


def extract_conversation_id(url: str, cfg: dict) -> str | None:
    m = re.search(cfg["conversation_rx"], str(url or ""))
    return m.group(1) if m else None


def build_start_url(cfg: dict, model: str = "") -> str:
    base = cfg["url"]
    model = (model or "").strip()
    if model and model != "auto":
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}model={urllib.parse.quote(model, safe='')}"
    return base


def inspect_page(browser, page, cfg: dict) -> dict:
    payload = json.dumps({key: cfg[key] for key in (
        "editor_selectors", "signin_hosts", "signin_selectors", "signin_control_selector",
        "signin_words", "blocked", "limit", "status_text_limit", "not_found_rx", "paid_key_selector",
    )}, ensure_ascii=False)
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
  for (const btn of document.querySelectorAll(cfg.signin_control_selector)) {{
    if (!vis(btn)) continue;
    const t = (btn.innerText || btn.getAttribute('aria-label') || '').trim().toLowerCase();
    if (cfg.signin_words.includes(t)) {{ signIn = true; break; }}
  }}
}}
const bodyText = String(document.body?.innerText || '').slice(0, cfg.status_text_limit).toLowerCase();
const blockedHit = cfg.blocked.find((w) => bodyText.includes(String(w).toLowerCase())) || '';
const limitHit = cfg.limit.find((w) => bodyText.includes(String(w).toLowerCase())) || '';
const editorEl = firstMatch(cfg.editor_selectors);
const notFound = url.includes('404') || new RegExp(cfg.not_found_rx, 'i').test(bodyText);
return {{
  url,
  host,
  needs_login: !!signIn,
  blocked: blockedHit,
  limit: limitHit,
  not_found: notFound,
  has_editor: !!editorEl,
  paid_key: !!document.querySelector(cfg.paid_key_selector),
}};
"""
    val = browser.js(page, js, timeout_ms=int(cfg["cdp_timeout_sec"] * 1000))
    return val if isinstance(val, dict) else {}


def _raise_if_human_needed(info: dict, cfg: dict) -> None:
    if info.get("needs_login"):
        raise NeedsPerson(cfg["words"]["signin"])
    if info.get("blocked"):
        raise NeedsPerson(cfg["words"]["blocked"].format(blocked=info["blocked"]))


def wait_ready(browser, page, cfg: dict, *, resuming_drive_id: str | None = None) -> dict:
    deadline = time.monotonic() + cfg["ready_timeout_sec"]
    poll = cfg["poll_sec"]
    info = {}
    while time.monotonic() < deadline:
        # Navigating can replace the JavaScript execution context before it is ready.
        try:
            info = inspect_page(browser, page, cfg)
        except RuntimeError:
            time.sleep(poll)
            continue
        _raise_if_human_needed(info, cfg)
        if info.get("not_found") and resuming_drive_id:
            raise BoardError(f"conversation not found: {resuming_drive_id}")
        if resuming_drive_id and urllib.parse.urlsplit(info.get("url") or "").path == urllib.parse.urlsplit(cfg["url"]).path:
            raise BoardError(f"conversation not found: {resuming_drive_id}")
        if info.get("has_editor"):
            return info
        time.sleep(poll)
    # say what was on the page, not only that time ran out: the person has to know what to go and look at
    words = cfg["words"]
    if not info:
        found = words["no_page"]
    elif info.get("limit"):
        found = words["page_limit"].format(limit=info["limit"])
    else:
        found = words["no_editor"].format(url=info.get("url") or words["blank_page"])
    raise InputNotReady(words["not_ready"].format(found=found))


@contextmanager
def turn_lock(hub_dir, cfg):
    """The OS releases the file lock when the process exits, including after a crash."""
    root = config.hub(hub_dir)
    path = config.native_path(root / "aistudio-web.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            def acquire():
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        waiting = False
        while True:
            try:
                acquire()
                break
            except OSError as ex:
                if ex.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
            if not waiting:
                emit_step(0, text_delta=cfg["words"]["queue"] + "\n")
                waiting = True
            time.sleep(cfg["poll_sec"])
        yield


def emit_step(index, **fields):
    emit({"event": "step_update", "step_update": {
        "step_index": index, "step_type": "agent_response", "state": "RUNNING", **fields,
    }})


class TabEvents:
    """Keep the same CDP connection from domain enable through body retrieval."""

    def __init__(self, browser, cdp, cfg):
        self.browser = browser
        self.cdp = cdp
        self.cfg = cfg
        # Calls also receive events before their replies. Preserve those events for the next poll.
        cdp.events = deque()

    def call(self, method, **params):
        with automation_guard(self.browser.hub_dir):
            self.cdp.deadline = time.monotonic() + self.cfg["cdp_timeout_sec"]
            return self.cdp.call(method, **params)

    def js(self, code):
        result = self.call("Runtime.evaluate", expression=f"(async () => {{\n{code}\n}})()",
                           awaitPromise=True, returnByValue=True, userGesture=True)
        if details := result.get("exceptionDetails"):
            raise RuntimeError((details.get("exception") or {}).get("description") or details.get("text", ""))
        return result.get("result", {}).get("value")

    def events_until(self, deadline):
        while True:
            if self.cdp.events:
                event = self.cdp.events.popleft()
            else:
                if time.monotonic() >= deadline:
                    return
                with automation_guard(self.browser.hub_dir):
                    self.cdp.deadline = deadline
                    try:
                        event = self.cdp._message()
                    except TimeoutError:
                        return
            yield event.get("method"), event.get("params", {})


class ResponseCapture:
    def __init__(self, tab, url_rx, after=0):
        self.tab = tab
        self.url_rx = re.compile(url_rx)
        self.after = after
        self.requests = set()
        self.started = False

    def bodies_until(self, deadline):
        for method, event in self.tab.events_until(deadline):
            request_id = event.get("requestId")
            if method == "Network.requestWillBeSent":
                request = event["request"]
                if (request["method"] == "POST" and self.url_rx.search(request["url"])
                        and event["wallTime"] >= self.after):
                    self.requests.add(request_id)
                    self.started = True
            elif request_id in self.requests and method == "Network.loadingFailed":
                raise Unavailable(self.tab.cfg["words"]["network_failed"].format(errorText=event["errorText"]))
            elif request_id in self.requests and method == "Network.loadingFinished":
                self.requests.remove(request_id)
                result = self.tab.call("Network.getResponseBody", requestId=request_id)
                body = result["body"]
                yield base64.b64decode(body).decode("utf-8") if result.get("base64Encoded") else body


def parse_answer(body, cfg):
    shape = cfg["network"]["part"]
    null_index, text_index, thought_index = shape["null_index"], shape["text_index"], shape["thought_index"]
    try:
        stack = [json.loads(body)]
    except ValueError:
        return "", ""
    answer, thoughts = [], []
    while stack:
        value = stack.pop()
        if not isinstance(value, list):
            continue
        if (len(value) > max(null_index, text_index) and value[null_index] is None
                and isinstance(value[text_index], str)):
            thought = (len(value) > thought_index and type(value[thought_index]) is int
                       and value[thought_index] == shape["thought_value"])
            (thoughts if thought else answer).append(value[text_index])
        else:
            stack.extend(reversed(value))
    return "".join(answer), "".join(thoughts)


# These functions touch only input controls. The network capture never reads a rendered reply.
_INPUT_JS = """
const findEditor = () => args.editor_selectors.map(s => document.querySelector(s)).find(e => e?.getClientRects().length);
const findRun = () => args.run_selectors.map(s => document.querySelector(s)).find(e => e?.getClientRects().length)
  || [...document.querySelectorAll(args.button_selector)].find(
    b => new RegExp(args.run_text_rx).test((b.textContent || '').trim()) && b.getClientRects().length);
"""


def input_control(tab, cfg, code):
    args = {"editor_selectors": cfg["editor_selectors"], "run_selectors": cfg["run_button_selectors"],
            "run_text_rx": cfg["run_button_text_rx"], "button_selector": cfg["button_selector"]}
    return tab.js(f"const args = {json.dumps(args)};\n" + _INPUT_JS + code)


def ask_once(browser, page, tab, cfg, text):
    info = inspect_page(browser, page, cfg)
    _raise_if_human_needed(info, cfg)
    if info.get("paid_key"):
        raise NeedsPerson(cfg["words"]["paid_key"])
    if not input_control(tab, cfg, "const ed = findEditor(); ed?.focus(); return !!ed;"):
        raise InputNotReady(cfg["words"]["missing_editor"])
    tab.call("Input.insertText", text=text)

    capture = ResponseCapture(tab, cfg["network"]["generate_url_rx"], after=float("inf"))
    answer, thoughts = [], []
    saw_body = False
    deadline = time.monotonic() + cfg["answer_timeout_sec"]
    next_press = time.monotonic()
    attempts = 0
    while time.monotonic() < deadline:
        if not capture.started and attempts < cfg["run_attempts"] and time.monotonic() >= next_press:
            press = input_control(tab, cfg, """
const editor = findEditor();
const run = findRun();
if (!run) return {reason: 'nobtn'};
if (!editor || !(editor.value ?? editor.textContent) || run.disabled
    || run.getAttribute('aria-disabled') === 'true') return {reason: 'disabled'};
const pressedAt = Date.now() / 1000;
run.click();
return {pressedAt};
""")
            if "pressedAt" in press:
                capture.after = min(capture.after, press["pressedAt"])
            attempts += 1
            if attempts == cfg["run_attempts"] and capture.after == float("inf"):
                raise InputNotReady(cfg["words"]["run_not_sent"].format(attempts=attempts, reason=press["reason"]))
            next_press = time.monotonic() + cfg["run_retry_sec"]

        for body in capture.bodies_until(min(deadline, time.monotonic() + cfg["poll_sec"])):
            saw_body |= bool(body)
            reply, thought = parse_answer(body, cfg)
            answer.append(reply)
            thoughts.append(thought)
        info = inspect_page(browser, page, cfg)
        _raise_if_human_needed(info, cfg)
        if any(answer):
            return "".join(answer), "".join(thoughts), info
        if info.get("limit") and saw_body:
            raise Unavailable(cfg["words"]["answer_limit"].format(limit=info["limit"]))

    raise Unavailable(cfg["words"]["empty_answer" if saw_body else "no_body"])


def upload_files(browser, page, tab, cfg, files):
    a = cfg["upload"]
    words = cfg["words"]
    args = json.dumps(a, ensure_ascii=False)
    tab.call("Page.setInterceptFileChooserDialog", enabled=True)
    try:
        if not tab.js(f"""const a = {args};
const button = document.querySelector(a.insert_selector);
button?.click();
return !!button;
"""):
            raise InputNotReady(words["missing_insert"])
        time.sleep(a["menu_wait_sec"])
        if not tab.js(f"""const a = {args};
const item = [...document.querySelectorAll(a.menu_selector)].find(
  el => new RegExp(a.menu_text_rx, 'i').test(el.textContent));
item?.click();
return !!item;
"""):
            raise InputNotReady(words["missing_upload"])
        deadline = time.monotonic() + a["chooser_timeout_sec"]
        chooser = None
        while chooser is None and time.monotonic() < deadline:
            chooser = next((event for method, event in tab.events_until(
                min(deadline, time.monotonic() + a["chooser_poll_sec"]))
                if method == "Page.fileChooserOpened"), None)
            if browser.js(page, f"return !!document.querySelector({json.dumps(a['copyright_selector'])});"):
                raise NeedsPerson(words["upload_copyright"])
        if chooser is None:
            raise InputNotReady(words["missing_chooser"])
        tab.call("DOM.setFileInputFiles", files=files, backendNodeId=chooser["backendNodeId"])
    finally:
        tab.call("Page.setInterceptFileChooserDialog", enabled=False)

    names = json.dumps([Path(file).name for file in files], ensure_ascii=False)
    deadline = time.monotonic() + a["settle_timeout_sec"]
    state = {"seen": 0, "busy": 0}
    while time.monotonic() < deadline:
        time.sleep(a["settle_poll_sec"])
        _raise_if_human_needed(inspect_page(browser, page, cfg), cfg)
        state = browser.js(page, f"""
const a = {args}, names = {names};
const text = (document.querySelector(a.prompt_box_selector) || document.body).textContent.replace(/\\s+/g, ' ');
return {{
  seen: names.filter(name => {{
    const at = text.lastIndexOf(name);
    return at >= 0 && new RegExp(a.token_rx, 'i').test(text.slice(at + name.length));
  }}).length,
  busy: document.querySelectorAll(a.busy_selector).length,
  error: [...document.querySelectorAll(a.error_selector)].map(x => x.textContent.trim()).filter(Boolean).join(' / '),
}};
""")
        if re.search(a["error_rx"], state["error"], re.I):
            raise Unavailable(words["upload_failed"].format(error=state["error"]))
        if state["seen"] == len(files) and not state["busy"]:
            time.sleep(a["menu_wait_sec"])
            return
    raise Unavailable(words["upload_timeout"].format(total=len(files), **state))


def parse_models(body, rules):
    data = json.loads(body)
    items = []
    for row in data[0]:
        if not isinstance(row, list) or len(row) <= max(rules["fields"].values()):
            continue
        item = {key: row[index] for key, index in rules["fields"].items()}
        name = item["id"]
        if not isinstance(name, str) or not name.startswith(rules["id_prefix"]):
            continue
        model_id = name.removeprefix(rules["id_prefix"])
        if model_id.startswith(tuple(rules["keep_prefixes"])) and not any(
                word in model_id for word in rules["drop_words"]):
            items.append({**item, "id": model_id})
    return items


def list_models(browser, page, tab, cfg):
    capture = ResponseCapture(tab, cfg["network"]["models_url_rx"])
    tab.call("Page.navigate", url=cfg["url"])
    deadline = time.monotonic() + cfg["models"]["timeout_sec"]
    while time.monotonic() < deadline:
        for body in capture.bodies_until(min(deadline, time.monotonic() + cfg["poll_sec"])):
            if body:
                return parse_models(body, cfg["models"])
        try:
            info = inspect_page(browser, page, cfg)
        except RuntimeError:
            continue
        _raise_if_human_needed(info, cfg)
    raise Unavailable(cfg["words"]["empty_answer"])


def open_background_tab(browser):
    browser._ensure_instance()
    with automation_guard(browser.hub_dir):
        endpoint = browser.manager._browser_cdp_ws({"cdp_port": browser.cdp_port})
        with closing(hub_browser._CDP(endpoint, browser.cdp_port)) as cdp:
            target = cdp.call("Target.createTarget", url="about:blank", background=True)
    return browser._remember(target["targetId"])


def turn_files(prompt, args, hub_dir, roots):
    # The kernel's prompt also contains history, instructions and mounts. Only the triggering
    # messages can name uploads, including when older rows contribute images to the CLI arguments.
    sid, tid = os.getenv("HARNESS_BOARD_SESSION"), os.getenv("HARNESS_BOARD_TURN")
    explicit = args.file
    if sid and tid:
        with store._read_snapshot(hub_dir) as db:
            turn = store.get_turn(hub_dir, sid, tid, conn=db)
            wanted = {turn["trigger_seq"], *(turn.get("drained") or [])} - {None}
            if not wanted:
                return [], []
            rows = [row for row in store.get_log(hub_dir, sid, min(wanted) - 1, conn=db)
                    if row["seq"] in wanted]
        prompt = "\n".join(row.get("text") or "" for row in rows)
        explicit = [path for row in rows for ref in row.get("refs") or [] if isinstance(ref, dict)
                    for path in (ref.get("path"), ref.get("image")) if isinstance(path, str) and path]
    attach_cfg = {"attach": {**GEMINI_CFG["attach"], "mention": True}}
    return collect_files(prompt, explicit, roots, attach_cfg, cwd=roots[0])


def _open_or_resume_tab(browser, cfg, args):
    conv = args.conversation.strip()
    if conv.startswith("tab:"):
        wanted_tid = conv[4:]
        browser._ensure_instance()
        host = urllib.parse.urlsplit(cfg["url"]).hostname
        matched = next(
            (t for t in browser._targets() if t.get("type") == "page" and t.get("id") == wanted_tid
             and urllib.parse.urlsplit(t.get("url") or "").hostname == host),
            None,
        )
        if not matched:
            raise BoardError(f"conversation not found: {conv}")
        return browser._remember(wanted_tid), None, None

    url = cfg["conversation_url"].format(id=conv) if conv else build_start_url(cfg, args.model)
    return open_background_tab(browser), url, conv or None


def run_turn(browser, cfg, args, prompt, hub_dir):
    page, url, resuming_drive = _open_or_resume_tab(browser, cfg, args)
    keep = not url  # A tab-only lease has no Drive URL to reopen.
    submission = None
    try:
        submission = HubSubmission(browser, prompt, args.conversation or None)
        with browser._tab_cdp(page, cfg["cdp_timeout_sec"]) as cdp:
            tab = TabEvents(browser, cdp, cfg)
            tab.call("Network.enable")
            tab.call("Page.enable")
            tab.call("DOM.enable")
            if url:
                tab.call("Page.navigate", url=url)
            wait_ready(browser, page, cfg, resuming_drive_id=resuming_drive)
            submission.bind(page, resuming_drive)
            time.sleep(cfg["ready_settle_sec"])
            info = inspect_page(browser, page, cfg)
            _raise_if_human_needed(info, cfg)
            if info.get("paid_key"):
                raise NeedsPerson(cfg["words"]["paid_key"])

            roots = [os.path.realpath(args.cwd or os.getcwd()), *args.root]
            files, skipped = turn_files(prompt, args, hub_dir, roots)
            if files or skipped:
                words = cfg["words"]
                label = words["attachments"].format(count=len(files))
                if skipped:
                    label += words["attachments_skipped"].format(count=len(skipped))
                emit({"event": "step_update", "step_update": {"step_index": 1, "step_type": label, "state": "ACTIVE"}})
                for name, why in skipped:
                    sys.stderr.write(words["attachment_stderr"].format(name=name, reason=why) + "\n")
                if files:
                    upload_files(browser, page, tab, cfg, files)
                emit({"event": "step_update", "step_update": {"step_index": 1, "step_type": label, "state": "DONE"}})

            handle = args.conversation
            if handle:
                emit({"event": "init", "conversation_id": handle})
            step = 1

            def ask(message):
                nonlocal handle, keep, step
                step += 1
                answer, thoughts, info = ask_once(browser, page, tab, cfg, message)
                if not handle:
                    drive_id = extract_conversation_id(info.get("url") or "", cfg)
                    handle = drive_id or f"tab:{browser.target_id(page)}"
                    keep = not drive_id
                    if drive_id:
                        with suppress(BoardError, RuntimeError):
                            submission.bind(page, drive_id)
                    emit({"event": "init", "conversation_id": handle})
                if thoughts:
                    emit_step(step, conversation_id=handle, thinking_delta=thoughts)
                return answer

            if args.tools:
                tools_cfg = cfg["tools"]
                limits = dict(tools_cfg["limits"])
                if args.max_rounds is not None:
                    limits["max_rounds"] = max(0, args.max_rounds)
                proxy = ToolProxy(roots, deny_ext=GEMINI_CFG["attach"]["deny_ext"], limits=limits)
                text = run_loop(ask, primer(proxy, tools_cfg) + prompt, proxy,
                                on_round=lambda n, requests: tool_round(n, requests, tools_cfg))
            else:
                text = ask(prompt)
            emit_step(step, conversation_id=handle, text_delta=text)
            emit({"event": "result", "result": {"status": "SUCCESS", "response": text}})
    except (BrowserPaused, NeedsPerson, InputNotReady):
        keep = True
        if submission is not None and not submission.binding:
            with suppress(*hub_browser._CDP_ERRORS, RuntimeError):
                submission.bind(page, None)
        raise
    finally:
        if not keep:
            with suppress(*hub_browser._CDP_ERRORS, RuntimeError):
                browser.call("tabs", {"action": "close", "page": page})


def main(argv=None) -> int:
    _reconfigure_stdio()
    cfg = load_cfg()
    ap = argparse.ArgumentParser(description="Google AI Studio Web Playground driver for AmeHarness")
    ap.add_argument("--model", default="")
    ap.add_argument("--effort", default="")
    ap.add_argument("--cwd", default="")
    ap.add_argument("--root", action="append", default=[])
    ap.add_argument("--file", action="append", default=[])
    ap.add_argument("--conversation", default="")
    ap.add_argument("--tools", action="store_true")
    ap.add_argument("--max-rounds", type=int)
    ap.add_argument("--list-models", action="store_true")
    args, _ = ap.parse_known_args(argv)

    words = cfg["words"]
    prompt = ""
    if not args.list_models:
        prompt = sys.stdin.buffer.read().decode("utf-8", "replace").strip()
        if not prompt:
            fail(words["missing_prompt"])
    hub_dir = os.environ.get("HARNESS_HUB_DIR") or os.environ.get("HARNESS_BOARD_HUB")
    if not hub_dir and args.list_models:
        hub_dir = str(config.hub())
    if not hub_dir:
        fail(words["missing_hub"])

    def stop(error, code):
        if args.list_models:
            print(error, file=sys.stderr)
            return code
        fail(str(error), code)

    try:
        browser = CDPBrowser(hub_dir)
        if not browser.available():
            raise Unavailable(words["missing_browser"])
        if args.list_models:
            page = open_background_tab(browser)
            try:
                with browser._tab_cdp(page, cfg["cdp_timeout_sec"]) as cdp:
                    tab = TabEvents(browser, cdp, cfg)
                    tab.call("Network.enable")
                    models = list_models(browser, page, tab, cfg)
            finally:
                with suppress(*hub_browser._CDP_ERRORS, RuntimeError):
                    browser.call("tabs", {"action": "close", "page": page})
            emit(models)
        else:
            with turn_lock(hub_dir, cfg):
                run_turn(browser, cfg, args, prompt, hub_dir)
        return 0
    except (BrowserPaused, NeedsPerson) as ex:
        return stop(ex, 4)
    except InputNotReady as ex:
        return stop(ex, 1)
    except Unavailable as ex:
        return stop(ex, 2)
    except BoardError as ex:
        return stop(ex, 3 if ex.status == 404 else 1)
    except (*hub_browser._CDP_ERRORS, RuntimeError) as ex:
        return stop(ex, 1)


if __name__ == "__main__":
    raise SystemExit(main())
