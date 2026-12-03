#!/usr/bin/env python3
"""The Gemini web app (gemini.google.com, the person's own signed-in subscription) as a Harness seat.

Harness runs it like any other CLI (kit/adapters.json "gemini-web"): the prompt comes on stdin, the answer goes to
stdout in the agy stream format the kernel already reads (init with the conversation id, text deltas, one result).
The driver uses the Hub's managed browser over CDP, with BrowserOS MCP available as a fallback.

    python gemini_web.py [--model hydrogen|neon|carbon|auto] [--effort low|medium|high] [--mode task|chat]
                         [--conversation ID] < prompt

- A fresh conversation per new lease; resuming opens the conversation's own page again, so the web app keeps its
  memory of the thread.
- Background tab only: nothing takes the person's focus. A background tab does not paint, and the web app finishes
  an answer only when it paints, so every poll takes a tiny screenshot (that makes the page render one frame).
- When Google asks for a person (sign-in, unusual traffic, a robot check) or says the quota is used up, the driver
  stops, says so, and leaves the tab open for the person. It never tries to get past such a page.
- Every selector and every word it looks for is data: drivers/gemini_web.json.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from contextlib import closing, nullcontext
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tool_proxy import ToolProxy, run_loop  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ameharness import browser as hub_browser, config, store  # noqa: E402
from ameharness.browser import BrowserPaused, automation_guard  # noqa: E402
from ameharness.contracts import BoardError  # noqa: E402

CFG = json.loads(Path(__file__).with_name('gemini_web.json').read_text(encoding='utf-8'))
MARKERS = re.compile(r'^\[(?:END_)?UNTRUSTED_PAGE_CONTENT[^\]]*\].*$', re.M)


def _act_commands():
    """The board commands a lead may write in a reply (kit/defaults.json act.commands), for restore_hb_blocks."""
    try:
        d = json.loads((Path(__file__).resolve().parent.parent / 'kit' / 'defaults.json').read_text(encoding='utf-8'))
        return [str(x) for x in (d.get('act') or {}).get('commands') or []]
    except (OSError, ValueError):
        return []


ACT_COMMANDS = _act_commands()


class Unavailable(Exception):
    pass


class NeedsPerson(Exception):
    pass


class InputNotReady(RuntimeError):
    pass


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\n')
    sys.stdout.flush()


def fail(message, code=1):
    emit({'event': 'result', 'result': {'status': 'ERROR', 'error': message}})
    sys.exit(code)


class Browser:
    """BrowserOS MCP over plain HTTP (JSON-RPC). Keeps the browser session it is handed, so the tab stays its own."""

    def __init__(self, url):
        self.url, self.n, self.session = url, 0, None
        self.hub_dir = os.environ.get('HARNESS_HUB_DIR') or os.environ.get('HARNESS_BOARD_HUB')

    def call(self, name, args, timeout=90, *, before_call=None):
        guard = automation_guard(self.hub_dir) if self.hub_dir else nullcontext()
        with guard:
            if before_call:
                before_call()
            return self._call(name, args, timeout)

    def _call(self, name, args, timeout):
        self.n += 1
        args = dict(args)
        if self.session:
            args['session'] = self.session
        body = json.dumps({'jsonrpc': '2.0', 'id': self.n, 'method': 'tools/call',
                           'params': {'name': name, 'arguments': args}}).encode('utf-8')
        req = urllib.request.Request(self.url, data=body, method='POST',
                                     headers={'Content-Type': 'application/json',
                                              'Accept': 'application/json, text/event-stream'})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw, ctype = r.read().decode('utf-8', 'replace'), r.headers.get('Content-Type', '')
        except TimeoutError:
            self.log(name, t0, 'timeout')
            raise RuntimeError(f'{name}: BrowserOS 没在 {timeout} 秒内答复') from None
        except urllib.error.URLError as ex:
            self.log(name, t0, repr(ex.reason))
            if isinstance(ex.reason, TimeoutError):
                raise RuntimeError(f'{name}: BrowserOS 没在 {timeout} 秒内答复') from None
            raise Unavailable(str(ex)) from None
        except ConnectionError as ex:
            self.log(name, t0, repr(ex))
            raise Unavailable(str(ex)) from None
        self.log(name, t0)
        if 'event-stream' in ctype:
            raw = [line[5:].strip() for line in raw.splitlines() if line.startswith('data:')][-1]
        msg = json.loads(raw)
        if msg.get('error'):
            raise RuntimeError(f"{name}: {msg['error'].get('message')}")
        res = msg.get('result') or {}
        self.session = (res.get('_meta') or {}).get('com.browseros/session') or self.session
        text = ''.join(c.get('text', '') for c in res.get('content') or [] if c.get('type') == 'text')
        if res.get('isError'):
            raise RuntimeError(f'{name}: {text[:300]}')
        return text

    @staticmethod
    def log(name, t0, error=None):
        if os.environ.get('HB_GEMINI_DEBUG'):
            sys.stderr.write(f'[gemini-web] {name} {time.time() - t0:.1f}s{" " + error if error else ""}\n')
            sys.stderr.flush()

    def js(self, page, code, timeout_ms=25000):
        out = MARKERS.sub('', self.call('evaluate', {'page': page, 'code': code, 'timeout': timeout_ms,
                                                       'maxChars': 200000})).strip()
        try:
            return json.loads(out)
        except ValueError:
            return out

    def click(self, page, x, y, *, before_click=None):
        self.call('act', {'page': page, 'kind': 'click_at', 'x': x, 'y': y, 'diff': 'none'}, before_call=before_click)

    def pump(self, page):
        """One tiny screenshot: makes a background tab render a frame (see the module note)."""
        p = CFG.get('pump') or {}
        try:  # best effort: a frame that does not come now comes with the next poll
            self.call('screenshot', {'page': page, 'format': 'jpeg', 'quality': int(p.get('quality', 10)),
                                     'size': {'width': int(p.get('width', 160)), 'height': int(p.get('height', 120))}},
                      timeout=15)
        except (BrowserPaused, RuntimeError):
            pass


class CDPBrowser:
    """Use the Hub's managed browser directly, with driver-local page numbers."""

    _keys = {
        'Escape': 27, 'Enter': 13, 'Tab': 9,
        'ArrowDown': 40, 'ArrowUp': 38, 'Backspace': 8,
    }

    def __init__(self, hub_dir):
        self.hub_dir = hub_dir
        self.manager = hub_browser.BrowserManager(hub_dir)
        self._pages = {}
        self._next_page = 1
        self.instance_id = None
        self.cdp_port = None

    def available(self):
        if self.manager.detect_exe_info() is None:
            return False
        with automation_guard(self.hub_dir):
            inst = self.manager.active_instance()
            if inst is None or inst['owned']:
                return True
            # An external registration can expose page targets for MCP binding
            # without the browser endpoint needed to manage tabs directly.
            try:
                version = hub_browser._cdp_json(inst['cdp_port'], '/json/version')
            except hub_browser._CDP_ERRORS:
                return False
            return isinstance(version, dict) and bool(version.get('webSocketDebuggerUrl'))

    def _ensure_instance(self):
        try:
            inst = self.manager.active_instance() or self.manager.start()
        except BoardError as ex:
            if isinstance(ex, BrowserPaused) or ex.status == 404:
                raise
            raise Unavailable(str(ex)) from ex
        except OSError as ex:
            raise Unavailable(str(ex)) from ex
        if self.instance_id != inst['id']:
            self._pages.clear()
        self.instance_id, self.cdp_port = inst['id'], inst['cdp_port']

    def target_id(self, page):
        return self._pages.get(page)

    def _targets(self):
        return hub_browser._cdp_json(self.cdp_port, '/json/list')

    def _tab_info(self, page):
        target_id = self.target_id(page)
        if target_id:
            for target in self._targets():
                if target.get('type') == 'page' and target.get('id') == target_id:
                    return target
        raise BoardError('browser tab not found', 404)

    def _tab_cdp(self, page, timeout):
        return closing(hub_browser._CDP(self._tab_info(page)['webSocketDebuggerUrl'], self.cdp_port, timeout=timeout))

    def _remember(self, target_id):
        page = self._next_page
        self._next_page += 1
        self._pages[page] = target_id
        return page

    def _tabs(self, args):
        action = args.get('action')
        if action == 'list':
            targets = self._targets()
            pages = {target_id: page for page, target_id in self._pages.items()}
            self._pages.clear()
            listing = []
            for target in targets:
                target_id, url = target.get('id'), target.get('url') or ''
                if not target_id or target.get('type') != 'page' or url.startswith(hub_browser._HIDDEN_TAB_PREFIXES):
                    continue
                page = pages.get(target_id) or self._remember(target_id)
                self._pages[page] = target_id
                listing.append(f'{page}: {url}')
            return '\n'.join(listing)
        if action == 'new':
            tab = self.manager.open_tab(args.get('url') or CFG['url'], headless=True)
            target_id = tab['target_id']
            # The manager can reuse the initial about:blank tab.
            self._pages = {page: tid for page, tid in self._pages.items() if tid != target_id}
            return str(self._remember(target_id))
        if action == 'close':
            target_id = self.target_id(args['page'])
            if target_id:
                try:
                    self.manager.close_tab(target_id)
                except BrowserPaused:
                    raise
                except (*hub_browser._CDP_ERRORS, RuntimeError):
                    pass
                self._pages.pop(args['page'])
        return ''

    def call(self, name, args, timeout=90, *, before_call=None):
        # BrowserManager.start takes the same lock as automation_guard.
        if name == 'tabs' and args.get('action') in ('list', 'new'):
            self._ensure_instance()
        with automation_guard(self.hub_dir):
            if before_call:
                before_call()
            if name == 'tabs':
                return self._tabs(args)
            if name == 'act' and args.get('kind') == 'click_at':
                with self._tab_cdp(args['page'], min(timeout, 30)) as cdp:
                    pos = {'x': args['x'], 'y': args['y']}
                    cdp.call('Input.dispatchMouseEvent', type='mouseMoved', **pos)
                    cdp.call('Input.dispatchMouseEvent', type='mousePressed', button='left', buttons=1,
                             clickCount=1, **pos)
                    cdp.call('Input.dispatchMouseEvent', type='mouseReleased', button='left', clickCount=1, **pos)
            elif name == 'act' and args.get('kind') == 'press' and (key := args.get('key')) in self._keys:
                with self._tab_cdp(args['page'], min(timeout, 30)) as cdp:
                    for event in ('rawKeyDown', 'keyUp'):
                        cdp.call('Input.dispatchKeyEvent', type=event, key=key, code=key,
                                 windowsVirtualKeyCode=self._keys[key])
        return ''

    def js(self, page, code, timeout_ms=25000):
        with automation_guard(self.hub_dir):
            try:
                with self._tab_cdp(page, max(5.0, timeout_ms / 1000.0)) as cdp:
                    result = cdp.call('Runtime.evaluate', expression=f'(async () => {{\n{code}\n}})()',
                                      awaitPromise=True, returnByValue=True)
            except BoardError as ex:
                if ex.status != 502:  # A navigation can destroy the execution context during evaluation.
                    raise
                raise RuntimeError(str(ex)) from ex
            except TimeoutError as ex:
                raise RuntimeError(str(ex)) from ex
            if 'exceptionDetails' in result:
                details = result['exceptionDetails']
                raise RuntimeError((details.get('exception') or {}).get('description') or details.get('text', ''))
            return result.get('result', {}).get('value')

    def click(self, page, x, y, *, before_click=None):
        self.call('act', {'page': page, 'kind': 'click_at', 'x': x, 'y': y}, before_call=before_click)

    def pump(self, page):
        try:
            with automation_guard(self.hub_dir), self._tab_cdp(page, 15) as cdp:
                cdp.call('Page.captureScreenshot', format='jpeg', quality=int((CFG.get('pump') or {}).get('quality', 10)),
                         fromSurface=True)
        except (*hub_browser._CDP_ERRORS, RuntimeError):
            pass


class HubSubmission:
    """Bind the browser tab in the Hub and journal each send for the current job."""

    def __init__(self, browser, prompt, conversation):
        self.browser = browser
        self.binding = None
        self.ordinal = 0
        self.manager = None
        self.instances = []
        session, seat = os.getenv('HARNESS_SESSION'), os.getenv('HARNESS_SEAT')
        explicit = bool(session and seat)
        self.session = session or os.getenv('HARNESS_BOARD_SESSION')
        self.seat = seat or os.getenv('HARNESS_BOARD_SEAT')
        if not (browser.hub_dir and self.session and self.seat):
            return
        direct = isinstance(browser, CDPBrowser)
        self.manager = browser.manager if direct else hub_browser.BrowserManager(browser.hub_dir)
        root = self.manager.hub_dir
        self.job = (os.getenv('HARNESS_JOB_ID') or os.getenv('HARNESS_TURN_ID') or os.getenv('HARNESS_TURN')
                    or os.getenv('HARNESS_BOARD_TURN')
                    or hashlib.sha256(json.dumps([conversation, prompt]).encode('utf-8')).hexdigest())
        cdp_port = None if direct else os.getenv('HB_BROWSEROS_CDP_PORT')
        with closing(store.connect(root)) as db:
            hub_browser._require_automation(db)
            prior = db.execute(
                'SELECT 1 FROM browser_bindings WHERE session_id=? AND seat_id=? AND job_id=? AND message_ordinal>0',
                (self.session, self.seat, self.job),
            ).fetchone()
            if not direct:
                self.instances = [dict(row) for row in db.execute(
                    "SELECT * FROM browser_instances WHERE hub_id=? AND status='running' AND cdp_port IS NOT NULL",
                    (self.manager.hub_id,),
                )]
        if prior:
            raise NeedsPerson('Hub 已记录此任务的发送，请先核对原标签页')
        if direct:
            return
        if cdp_port:
            try:
                port = hub_browser._port(int(cdp_port))
            except (ValueError, BoardError) as ex:
                raise BoardError('invalid HB_BROWSEROS_CDP_PORT') from ex
            if not any(instance['cdp_port'] == port for instance in self.instances):
                self.instances.append(self.manager.register_external(port, instance_id=f'gemini-web-cdp-{port}'))
        if not self.instances and explicit:
            instance = self.manager.active_instance()
            if not instance or not instance.get('cdp_port'):
                raise NeedsPerson('Hub 找不到用于绑定 Gemini 标签页的 BrowserOS CDP 端口')
            self.instances.append(instance)

    def bind(self, page, conversation):
        if self.manager is None:
            return
        if isinstance(self.browser, CDPBrowser):
            with automation_guard(self.manager.hub_dir):
                url = self.browser._tab_info(page)['url']
                for attempt in range(2):
                    try:
                        self.binding = hub_browser.bind_target(
                            self.manager.hub_dir, instance_id=self.browser.instance_id, session_id=self.session,
                            seat_id=self.seat, target_id=self.browser.target_id(page), url=url,
                            conversation_id=conversation,
                        )
                        return
                    except BoardError as ex:
                        if attempt or conversation is not None or isinstance(ex, BrowserPaused) or ex.status != 409:
                            raise
                        # A login redirect may land between reading and verifying the initial URL.
                        observed = self.browser._tab_info(page)['url']
                        if not observed or observed == url:
                            raise
                        url = observed
        if not self.instances:
            return
        # MCP page numbers are not CDP target IDs. A per-page marker verifies
        # identity even if several seats have the same Gemini URL open.
        marker = J(f'data-hb-target-{uuid4().hex}')
        url = self.browser.js(page, f'document.documentElement.setAttribute({marker}, "1"); return location.href;')
        try:
            with automation_guard(self.manager.hub_dir):
                for instance in self.instances:
                    port = instance['cdp_port']
                    try:
                        targets = hub_browser._cdp_json(port, '/json/list')
                    except hub_browser._CDP_ERRORS:
                        continue
                    for target in targets:
                        if (target.get('type') != 'page' or target.get('url') != url
                                or not target.get('webSocketDebuggerUrl')):
                            continue
                        try:
                            with closing(hub_browser._CDP(target['webSocketDebuggerUrl'], port)) as cdp:
                                found = cdp.call('Runtime.evaluate', returnByValue=True,
                                                 expression=f'document.documentElement?.hasAttribute({marker})')
                        except hub_browser._CDP_ERRORS:
                            continue
                        if found.get('result', {}).get('value') is True:
                            self.binding = hub_browser.bind_target(
                                self.manager.hub_dir, instance_id=instance['id'], session_id=self.session,
                                seat_id=self.seat, target_id=target['id'], url=url,
                                conversation_id=conversation,
                            )
                            return
            raise NeedsPerson('Hub 无法验证 Gemini 标签页的 CDP 目标')
        finally:
            try:
                self.browser.js(page, f'document.documentElement.removeAttribute({marker}); return true;')
            except (BrowserPaused, Unavailable, RuntimeError):
                pass

    def start(self):
        if self.binding:
            self.ordinal += 1
            row = self.manager.record_submission(self.binding['id'], self.job, self.ordinal,
                                                 submission_state='sending')
            if not row['should_send']:
                raise NeedsPerson('Hub 已记录此任务的发送，请先核对原标签页')

    def acknowledge(self, observed):
        if self.binding:
            self.refresh(observed)
            self.manager.confirm_submission(self.binding['id'], self.job, self.ordinal)

    def refresh(self, observed):
        if self.binding:
            conversation, url = tab_conversation(observed), observed['url']
            if self.binding['conversation_id'] not in (None, conversation):
                raise NeedsPerson('Gemini 标签页的对话已变化')
            if (url, conversation) != (self.binding['page_url'], self.binding['conversation_id']):
                self.binding = hub_browser.bind_target(
                    self.manager.hub_dir, instance_id=self.binding['instance_id'], session_id=self.session,
                    seat_id=self.seat, target_id=self.binding['cdp_target_id'], url=url,
                    conversation_id=conversation,
                )


J = json.dumps
# Which reply is this turn's. A long-lived conversation page can hold the same exchanges two or three times over, in
# no particular order (2026-11-30: 30 replies on the page, 10 distinct, the newest in the middle), so neither "the
# last reply on the page" nor a count of replies can be trusted. Every exchange sits in its own container with a
# stable id: the exchange ids seen before sending are SEEN; this turn's reply is in a container with a new id, and of
# its copies the one with the longest text is the live one. SEEN null = the plain last reply (nothing sent yet).
PICK_JS = '''
const C = %(cfg)s;
const SEEN = %(seen)s;
const resp = [...document.querySelectorAll(C.response)];
const exIds = [...new Set([...document.querySelectorAll(C.exchange)].map(c => c.id).filter(Boolean))];
let last = null;
if (SEEN === null) {
  last = resp[resp.length - 1] || null;
} else {
  let best = -1;
  for (const c of document.querySelectorAll(C.exchange)) {
    if (!c.id || SEEN.includes(c.id)) continue;
    const r = c.querySelector(C.response);
    const n = r ? ((r.querySelector(C.response_text) || {}).innerText || '').length : -1;
    if (r && n > best) { best = n; last = r; }
  }
}
'''
STATE_JS = PICK_JS + '''
const low = (s) => String(s || '').toLowerCase();
const labelled = (rx) => [...document.querySelectorAll('button')].find(b => new RegExp(rx, 'i').test(b.getAttribute('aria-label') || ''));
const editor = document.querySelector(C.editor);
const textEl = last && last.querySelector(C.response_text);
const dialogs = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"], snack-bar-container, .mat-mdc-snack-bar-container')].map(d => d.innerText).join('\\n');
const pageText = editor ? dialogs : document.body?.innerText;
const hit = (words, text) => (words || []).find(w => low(text).includes(low(w))) || null;
// the line that says it, so the person reads when it comes back ("Tasks will be available again on Dec 1 at 5:26 AM")
const said = (words, text) => { const w = hit(words, text); if (!w) return null;
  const lines = String(text || '').split('\n').map(x => x.trim()).filter(Boolean);
  const i = lines.findIndex(x => low(x).includes(low(w)));
  return lines.slice(i, i + 2).join(' ').slice(0, 200) || w; };
const m = location.pathname.match(new RegExp('^(?:' + C.conversation_rx + ')$'));
return {host: location.host, url: location.href, convo: m ? m[1] : null, editor: !!editor,
        loaded: document.readyState === 'complete',
        blocked: C.signin_hosts.includes(location.host) ? 'sign-in' : hit(C.blocked, pageText),
        // a quota notice is a dialog, or a short reply that already stopped; a reply that only talks about limits
        // ("已达到上限" while reviewing this driver) is not one (cloud review, 2026-12-01)
        // with the input box gone, a usage-limit banner under the conversation is the reason (2026-12-01: Task
        // mode's allowance ran out, the box went grey and the model button fell back to Hydrogen)
        limit: said(C.limit, dialogs) || (!editor ? said(C.limit, pageText) : null) || (last && !labelled(C.stop_label_rx) && (textEl ? textEl.innerText : '').length < (C.limit_reply_chars || 200)
               ? hit(C.limit, last.innerText.slice(0, 400)) : null),
        responses: resp.length, queries: document.querySelectorAll(C.user_query).length, ids: exIds, fresh: !!last,
        stop: !!labelled(C.stop_label_rx), animating: !!(last && last.querySelector(C.animating)),
        task_end: !!(last && C.task_end && last.querySelector(C.task_end)),
        footer: last ? last.querySelectorAll('button').length : 0,
        text_length: textEl ? textEl.innerText.length : 0,
        text: textEl ? textEl.innerText.slice(0, 16000) : '',
        thinking: last && C.thinking && last.querySelector(C.thinking) ? last.querySelector(C.thinking).innerText : ''};
'''


def state(b, page, seen=None):
    s = b.js(page, STATE_JS % {'cfg': J(CFG), 'seen': J(seen)})
    if not isinstance(s, dict):
        raise RuntimeError(f'page state unreadable: {str(s)[:200]}')
    return s


def tab_problem(event, s, reason, binding_id):
    diagnostic = {'event': event, 'url': s.get('url'), 'reason': reason}
    if binding_id is not None:
        diagnostic['binding_id'] = binding_id
    emit(diagnostic)


def tab_conversation(s):
    """Conversation ID derived by STATE_JS from the requested tab's own URL."""
    if s.get('host') != urllib.parse.urlsplit(CFG['url']).netloc:
        raise NeedsPerson('Gemini 标签页已离开预期网站')
    conversation = s.get('convo')
    if isinstance(conversation, str):
        path = urllib.parse.urlsplit(CFG['conversation_url'].format(id=conversation)).path
        match = re.fullmatch(CFG['conversation_rx'], path)
        if match and match[1] == conversation:
            return conversation
    return None


def check_tab(s, expected, *, binding_id=None, readiness=False, allow_new=True):
    """Validate the current page before trusting its editor, receipt, or reply."""
    host, url = s.get('host'), s.get('url')
    if readiness and (host in CFG['signin_hosts'] or s.get('blocked') == 'sign-in'):
        tab_problem('auth_or_captcha_needed', s, 'sign-in', binding_id)
        raise NeedsPerson('Gemini 需要登录：请点击右上角「浏览器」面板完成登录（支持直接操作或弹窗登录），完成后重试')
    blocked = s.get('blocked') or ('sign-in' if host in CFG['signin_hosts'] else None)
    if blocked:
        tab_problem('auth_or_captcha_needed', s, blocked, binding_id)
        raise NeedsPerson(f'Gemini 网页要人来处理（{blocked}），标签页留着，处理好再重试')
    if readiness and not host and url in (None, '', 'about:blank'):
        return None  # BrowserOS can expose the initial blank document before navigation.
    home = urllib.parse.urlsplit(CFG['url'])
    if host != home.netloc:
        tab_problem('tab_navigated', s, 'unexpected_host', binding_id)
        raise NeedsPerson('Gemini 标签页已离开预期网站')
    actual = tab_conversation(s)
    if url and actual is None and urllib.parse.urlsplit(url).path.rstrip('/') != home.path.rstrip('/'):
        tab_problem('tab_navigated', s, 'unexpected_path', binding_id)
        raise NeedsPerson('Gemini 标签页已离开预期页面')
    if readiness and expected and actual is None:
        if s.get('editor') or s.get('loaded'):
            tab_problem('tab_navigated', s, 'conversation_not_found', binding_id)
            raise BoardError(f'打不开原来的对话 {expected}', 404)
        return None  # The conversation URL can arrive before the editor is ready.
    if (expected is not None and actual != expected) or (expected is None and actual and not allow_new):
        tab_problem('tab_navigated', s, 'conversation_changed', binding_id)
        raise NeedsPerson('Gemini 标签页的对话已变化')
    return actual


def rect(b, page, code):
    """Centre of the element the code finds (CSS pixels of the viewport), or None."""
    r = b.js(page, 'const el = (() => { %s })(); if (!el) return null; el.scrollIntoView({block: "nearest"}); '
                   'const r = el.getBoundingClientRect(); return {x: Math.round(r.left + r.width / 2), '
                   'y: Math.round(r.top + r.height / 2)};' % code)
    return r if isinstance(r, dict) else None


def wait_ready(b, page, conversation=None):
    timeout = float(CFG.get('ready_timeout_sec', 45))
    verified = False
    seen = {}  # the last page state that could be read: what the failure message reports
    for _ in range(2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            b.pump(page)
            try:
                s = state(b, page)
            except RuntimeError:
                s = {}
            if s:
                seen = s
                actual = check_tab(s, conversation, readiness=True, allow_new=False)
                verified |= bool(conversation and actual == conversation)
                if s.get('editor') and (not conversation or actual == conversation):
                    return s
                if s.get('limit'):  # the box is grey because the allowance is used up: say so now, not after the timeout
                    raise RuntimeError(f'Gemini 网页额度用完了：{s["limit"]}')
            time.sleep(1)
        if not verified:
            break
    # say what was on the page, not only that time ran out: the person has to know what to go and look at
    if not seen:
        found = '一直读不到页面（浏览器没有回应，看看它是不是卡住或被关了）'
    elif not seen.get('loaded'):
        found = f'页面 {seen.get("url") or "（空白页）"} 一直没加载完（多半是网络）'
    else:
        found = f'页面 {seen.get("url") or "（空白页）"} 加载完了，但上面没有输入框（可能弹了窗口挡着，或页面改版了）'
    raise InputNotReady(f'Gemini 网页等了 {timeout:.0f} 秒输入框还没准备好：{found}')


def choose(b, page, word, verify=True):
    """Open the mode menu and click the entry that shows `word` (a model or a thinking level). Returns None when the
    page is on it, or a note when it could not be picked: the turn then goes on with whatever the page shows (a menu
    that renders late in a background tab, or an entry missing for a while, used to throw the whole turn away,
    2026-12-01)."""
    if not word:
        return None
    want = word.lower()
    current = lambda: str(b.js(page, f'const e = document.querySelector({J(CFG["mode_button"])});'
                                     f'return e ? (e.innerText || "") : "";') or '').strip()
    find_item = (f'return [...document.querySelectorAll({J(CFG["menu_items"])})]'
                 f'.find(e => (e.innerText || "").toLowerCase().includes({J(want)}));')
    for attempt in range(3):
        btn = None
        for _ in range(15):  # the button renders a little after the input box, slower still in a background tab
            btn = rect(b, page, f'return document.querySelector({J(CFG["mode_button"])});')
            if btn:
                break
            time.sleep(1)
            b.pump(page)
        if not btn:
            return f'找不到切换模型的按钮，按网页现在的设置发'
        if verify and want in current().lower():
            return None  # already on it: opening the menu could only change something
        b.click(page, btn['x'], btn['y'])
        item = None
        for _ in range(12):  # the menu items render after the click; give a background tab time
            time.sleep(0.5)
            b.pump(page)
            item = rect(b, page, find_item)
            if item:
                break
        if item:
            b.click(page, item['x'], item['y'])
            time.sleep(0.6)
            b.pump(page)
        if b.js(page, f'return !!document.querySelector({J(CFG["menu_items"])})') is True:
            b.call('act', {'page': page, 'kind': 'press', 'key': 'Escape', 'diff': 'none'})
        if item and (not verify or want in current().lower()):  # the button shows the model, not the level
            return None
        time.sleep(1 + attempt)
        b.pump(page)
    now = current()
    sys.stderr.write(f'[gemini-web] 模型菜单里选不到「{word}」，按网页现在的「{now}」发\n')
    return f'没选到 {word}，按网页现在的 {now or "设置"} 发'


def work_mode(b, page, mode):
    """Flip the Chat | Task switch of a new chat to `mode`. Clicked from page script: the switch ignores a trusted
    click at its centre (2026-11-30). Not fatal: without the switch the turn goes on in the page's own mode."""
    wm = CFG.get('work_mode') or {}
    word = (wm.get('labels') or {}).get(mode or '')
    if not word:
        return
    find = (f'const bs = [...document.querySelectorAll({J(wm["button"])})];'
            f'const want = bs.find(x => (x.innerText || "").trim().toLowerCase() === {J(word.lower())});')
    pressed = f'want.getAttribute({J(wm.get("pressed_attr", "aria-pressed"))}) === "true"'
    for _ in range(10):
        r = b.js(page, find + f'if (!want) return "none"; if ({pressed}) return "on"; want.click();'
                       f'await new Promise(r => setTimeout(r, 400)); return {pressed} ? "on" : "off";')
        if r == 'on':
            return
        time.sleep(1)
        b.pump(page)
    sys.stderr.write(f'[gemini-web] 没切到 {word} 模式（{"找不到切换按钮" if r == "none" else "点了没反应"}），按网页现在的模式发\n')


CONTENT_RX = re.compile(r'[\s\-*#>`|]')
QUOTED_RX = re.compile(r'`([^`\n]+)`|"([^"\n]+)"|「([^」\n]+)」')
TOKEN_RX = re.compile(r'(?:[A-Za-z]:[\\/])?[\w.\-\\/一-鿿]*\.[A-Za-z0-9]{1,8}')
TRIM = '，。；：！？、）)】」,.;:!?\'"'


def mentions(prompt):
    """File paths written in the message: anything in backticks or quotes, and space-free path-like words."""
    found = [next(g for g in m.groups() if g) for m in QUOTED_RX.finditer(prompt)]
    found += TOKEN_RX.findall(prompt)
    return [x.strip().rstrip(TRIM).split(' @ ')[0].strip() for x in found if x.strip()]


def _under(path, root):
    a, b = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(root))
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:  # another drive
        return False


def collect_files(prompt, explicit, roots, cfg=CFG):
    """(files to upload, [(name, why not)]). Only files the message names, inside the seat's folders, never a data
    table, within the size and count limits (drivers/gemini_web.json `attach`)."""
    att = cfg.get('attach') or {}
    deny = {str(x).lower() for x in att.get('deny_ext') or []}
    each, cap = float(att.get('max_mb_each', 10)) * 2 ** 20, float(att.get('max_mb_total', 20)) * 2 ** 20
    cands = [(p, True) for p in explicit or []]
    if att.get('mention', True):
        cands += [(p, False) for p in mentions(prompt)]
    seen, files, skipped, total = set(), [], [], 0
    for raw, named in cands:
        p = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(os.getcwd(), raw))
        key = os.path.normcase(p)
        if key in seen or not os.path.isfile(p):
            if named and key not in seen:
                skipped.append((raw, '找不到这个文件'))
            seen.add(key)
            continue
        seen.add(key)
        size = os.path.getsize(p)
        if os.path.splitext(p)[1].lower() in deny:
            skipped.append((raw, '数据表和密钥类文件不上传'))
        elif not any(_under(p, r) for r in roots if r):
            skipped.append((raw, '不在这个席位的工作目录里'))
        elif size > each:
            skipped.append((raw, f'超过单个文件上限 {att.get("max_mb_each", 10)} MB'))
        elif total + size > cap or len(files) >= int(att.get('max_files', 10)):
            skipped.append((raw, '超过这一条消息的附件上限'))
        else:
            files.append(p)
            total += size
    return files, skipped


ATTACH_JS = '''
const A = __ATT__, F = __FILES__, WANT_MEDIA = __MEDIA__;
const pick = () => [...document.querySelectorAll(A.file_input)].find(i => new RegExp(A.media_accept_rx, 'i').test(i.accept || '') === WANT_MEDIA);
if (!pick()) {
  const btn = [...document.querySelectorAll('button')].find(b => new RegExp(A.upload_button_rx, 'i').test(b.getAttribute('aria-label') || ''));
  if (!btn) return 'no upload button';
  btn.click();
  for (let i = 0; i < 40 && !pick(); i++) await new Promise(r => setTimeout(r, 200));
}
const input = pick();
if (!input) return 'no file input';
const dt = new DataTransfer();
for (const f of F) {
  // a big file came ahead in pieces (window.__hbUp[ref]): one call carrying 15 MB broke the link to BrowserOS
  const b64 = f.ref ? (window.__hbUp || {})[f.ref] || '' : f.b64;
  if (f.ref) delete window.__hbUp[f.ref];
  const bin = atob(b64), u = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
  dt.items.add(new File([u], f.name, {type: f.type}));
}
input.files = dt.files;
input.dispatchEvent(new Event('change', {bubbles: true}));
return 'ok';
'''
SETTLED_JS = '''
const A = __ATT__, names = __NAMES__;
const box = document.querySelector('input-container') || document.body;
const text = box.textContent || '';
// a document's chip shows its name without the extension ("hb-message-1" for hb-message-1.md, 2026-11-30)
return {shown: names.filter(n => text.includes(n) || text.includes(n.replace(/\\.[^.]+$/, ''))).length, busy: !!box.querySelector(A.busy),
        menu: !!document.querySelector('.cdk-overlay-pane')};
'''


MANIFEST = '_hb_workspace.json'


def bundle_git(root, *args):
    try:
        return subprocess.run(['git', '--no-optional-locks', '-C', str(root), *args],
                              capture_output=True, timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def make_bundle(root, cfg=CFG, out_dir=None):
    """The seat's workspace as one zip for the web app's cloud machine (it runs code there, without network, 2026-11-30):
    the files git knows about (tracked and untracked-not-ignored; every file when it is not a repository), minus data
    tables and keys (attach.deny_ext), the skip globs and oversized files, plus the local copy of the packages listed
    in bundle.vendor under _hb_vendor/ (pytest is not installed there and cannot be). -> (path, files, MB, skipped)."""
    import fnmatch
    import importlib.util
    bc = cfg.get('bundle') or {}
    deny = {str(x).lower() for x in (cfg.get('attach') or {}).get('deny_ext') or []}
    skip_globs = bc.get('skip_globs') or []
    max_file = float(bc.get('skip_file_mb', 3)) * 2 ** 20
    root = Path(root).resolve()
    raw = bundle_git(root, 'ls-files', '-co', '--exclude-standard', '-z', '--', '.')
    if raw is None:
        if any((parent / '.git').exists() for parent in (root, *root.parents)):
            raise RuntimeError('无法读取 Git 文件清单，已停止打包')
        listed = [str(p.relative_to(root)).replace(os.sep, '/') for p in root.rglob('*')
                  if p.is_file() and not ({'.git', 'node_modules', '__pycache__', '.venv'} & set(p.parts))]
    else:
        listed = raw.decode('utf-8', 'strict').split('\0')
    head = bundle_git(root, 'rev-parse', '--verify', 'HEAD') if raw is not None else None
    dirty = bundle_git(root, 'status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all', '--', '.') if raw is not None else None
    changes = {}
    for entry in (dirty or b'').split(b'\0'):
        if entry:
            code = entry[:2].decode('ascii').strip()
            changes[code] = changes.get(code, 0) + 1
    zp = Path(out_dir or tempfile.mkdtemp(prefix='hb-bundle-')) / str(bc.get('name') or 'workspace.zip')
    n, skipped = 0, 0
    with zipfile.ZipFile(zp, 'w', zipfile.ZIP_DEFLATED) as z:
        for rel in sorted(set(filter(None, listed))):
            p = root / rel
            if rel.casefold() == MANIFEST.casefold():
                raise RuntimeError(f'工作区文件与打包清单重名：{rel}')
            if (not p.is_file() or p.is_symlink() or not p.resolve().is_relative_to(root) or os.path.splitext(rel)[1].lower() in deny
                    or any(fnmatch.fnmatch(rel, g) for g in skip_globs) or p.stat().st_size > max_file):
                skipped += 1
                continue
            if rel in (bc.get('executable') or []):
                info = zipfile.ZipInfo(rel, date_time=time.localtime(p.stat().st_mtime)[:6])
                info.external_attr = 0o100755 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, p.read_bytes())
            else:
                z.write(p, rel)
            n += 1
        for name in bc.get('vendor') or []:
            spec = importlib.util.find_spec(name)
            if not spec or not spec.origin:
                continue
            src = Path(spec.origin)
            if src.name == '__init__.py':
                for f in src.parent.rglob('*'):
                    if f.is_file() and '__pycache__' not in f.parts:
                        z.write(f, '_hb_vendor/' + name + '/' + str(f.relative_to(src.parent)).replace(os.sep, '/'))
            else:
                z.write(src, '_hb_vendor/' + src.name)
        manifest = {'workspace': root.name, 'head': head.decode('ascii').strip() if head else None,
                    'changes': changes if dirty is not None else None, 'included': n, 'skipped': skipped}
        z.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False))
    mb = zp.stat().st_size / 2 ** 20
    if mb > float(bc.get('max_mb', 25)):
        raise RuntimeError(f'工作区打包后 {mb:.1f} MB，超过 {bc.get("max_mb", 25)} MB，没有上传')
    return zp, n, mb, skipped


def verified_bundle_reply(text, digest):
    marker = 'HB-BUNDLE-SHA256 ' + digest
    body = text.strip()
    before, _, tail = body.rpartition('\n')
    footer_matches = tail.strip() == marker and bool(before.strip())
    if footer_matches:
        body = before.rstrip()
    fenced = re.fullmatch(r'```(?:json)?\s*\n(.*)\n```', body.strip(), re.S)
    try:
        receipt = json.loads(fenced.group(1) if fenced else body)
    except ValueError:
        receipt = None
    if isinstance(receipt, dict) and isinstance(receipt.get('completed'), list):
        if marker in receipt['completed'] or footer_matches:
            if marker not in receipt['completed']:
                receipt['completed'].append(marker)
            return json.dumps(receipt, ensure_ascii=False)
    elif footer_matches:
        return body + '\n' + marker
    raise RuntimeError('云端回执缺少本轮附件的正确 SHA-256，验收未通过')


def attach(b, page, files):
    """Upload the files into the message being written (pictures and video through the media input, the rest
    through the document input), then wait until the page shows each of them and has finished uploading."""
    import base64
    import mimetypes
    att = CFG.get('attach') or {}
    groups = {True: [], False: []}
    piece = int(att.get('chunk_chars', 1_500_000))
    for i, p in enumerate(files):
        kind = mimetypes.guess_type(p)[0] or 'application/octet-stream'
        data = base64.b64encode(Path(p).read_bytes()).decode()
        item = {'name': os.path.basename(p), 'type': kind}
        if len(data) > piece:  # sent ahead in pieces, put together in the page
            ref = f'f{i}'
            b.js(page, f'window.__hbUp = window.__hbUp || {{}}; window.__hbUp[{J(ref)}] = ""; return true;')
            for k in range(0, len(data), piece):
                b.js(page, f'window.__hbUp[{J(ref)}] += {J(data[k:k + piece])}; return window.__hbUp[{J(ref)}].length;', 60000)
            item['ref'] = ref
        else:
            item['b64'] = data
        groups[kind.startswith(('image/', 'video/'))].append(item)
    for media, payload in groups.items():
        if not payload:
            continue
        out = b.js(page, ATTACH_JS.replace('__ATT__', J(att)).replace('__FILES__', J(payload))
                   .replace('__MEDIA__', 'true' if media else 'false'), 60000)
        if out != 'ok':
            raise RuntimeError(f'上传附件失败：{out}')
        b.pump(page)
    names = [os.path.basename(p) for p in files]
    end = time.time() + float(att.get('settle_timeout_sec', 90))
    while time.time() < end:
        time.sleep(1)
        b.pump(page)
        s = b.js(page, SETTLED_JS.replace('__ATT__', J(att)).replace('__NAMES__', J(names)))
        if isinstance(s, dict) and s.get('menu'):
            b.call('act', {'page': page, 'kind': 'press', 'key': 'Escape', 'diff': 'none'})
        if isinstance(s, dict) and s.get('shown', 0) >= len(names) and not s.get('busy'):
            return
    sys.stderr.write('[gemini-web] 附件没有在规定时间内传完，照常发送\n')  # a stuck upload must not fail the turn


def send(b, page, prompt, before, *, before_click=None, binding_id=None):
    # Pasted, not typed: in this editor a typed line break is Enter, and Enter sends — the first paragraph alone
    # would go out (seen 2026-11-30). A paste keeps every line; the editor turns markdown lists into its own lists.
    want = len(CONTENT_RX.sub('', prompt))
    got = 0
    for attempt in range(3):  # the input box can be gone for a moment (a Task reply still settling, 2026-12-01 t-50)
        wait_ready(b, page, before.get('convo'))
        filled = b.js(page, f'const ed = document.querySelector({J(CFG["editor"])}); if (!ed) return null; ed.focus();'
                            'document.execCommand("selectAll", false, null); document.execCommand("delete", false, null);'
                            f'const dt = new DataTransfer(); dt.setData("text/plain", {J(prompt)});'
                            'ed.dispatchEvent(new ClipboardEvent("paste", {clipboardData: dt, bubbles: true, cancelable: true}));'
                            'await new Promise(r => setTimeout(r, 600)); return ed.innerText;', 60000)
        got = len(CONTENT_RX.sub('', filled)) if isinstance(filled, str) else 0
        if got >= 0.95 * want:
            break
        time.sleep(2 + 2 * attempt)
        b.pump(page)
    if got < 0.95 * want:
        raise RuntimeError(f'输入框没收全（{got} / {want} 字）')
    time.sleep(0.5)
    b.pump(page)
    btn = rect(b, page, f'return [...document.querySelectorAll("button")].find(x => new RegExp({J(CFG["send_label_rx"])}, "i")'
                        f'.test(x.getAttribute("aria-label") || ""));')
    if not btn:
        raise RuntimeError('找不到发送按钮')
    b.click(page, btn['x'], btn['y'], before_click=before_click)
    for _ in range(15):
        time.sleep(1)
        b.pump(page)
        s = state(b, page)
        check_tab(s, before.get('convo'), binding_id=binding_id)
        if s['queries'] > before['queries'] or set(s.get('ids') or []) - set(before.get('ids') or []):
            return s
    raise RuntimeError('点了发送，但网页没有收到这条消息')


def tidy(md, cfg=CFG, commands=None):
    """The web app labels code blocks with a line of their own ("Python") just above the fence: fold it in.
    A language it does not know ("hb") becomes "Code snippet" and is lost; with restore_hb_blocks, such a block whose
    first line is a board command (`run --seat …`, the lead's dispatch) gets its hb back, or the board never runs it."""
    labels = {str(x).lower(): str(x) for x in cfg.get('code_labels') or []}
    commands = ACT_COMMANDS if commands is None else commands
    lines, out, i = md.split('\n'), [], 0
    while i < len(lines):
        cur = lines[i].strip()
        j = i + 1
        while j < len(lines) and not lines[j].strip():  # the page puts a blank line between the label and the fence
            j += 1
        if cur.lower() in labels and j < len(lines) and lines[j].strip() == '```':
            lang = cur.lower().replace(' ', '-') if cur.lower() != 'code snippet' else ''
            k = j + 1
            while k < len(lines) and not lines[k].strip():
                k += 1
            first = lines[k].split() if k < len(lines) and lines[k].strip() != '```' else []
            if not lang and cfg.get('restore_hb_blocks') and first and first[0] in commands:
                lang = 'hb'
            out.append('```' + lang)
            i = j + 1
            continue
        out.append(lines[i])
        i += 1
    return '\n'.join(out).strip()


def full_dom_reply(b, page):
    # Size each result below the transport cap even after JSON escaping.
    # Keep the snapshot in the DOM so separate evaluate calls see the same text.
    parts, offset = [], 0
    while True:
        result = b.js(page, r'''
const el = document.querySelector('[data-hb-read="1"]');
if (!el) return null;
const offset = %d;
if (offset === 0) {
  const raw = el.innerText;
  let end = 0, text = '';
  for (const pre of el.querySelectorAll('pre')) {
    const body = pre.innerText;
    const start = body.trim() ? raw.indexOf(body, end) : -1;
    if (start < 0) continue;
    const code = pre.querySelector('code');
    const language = (code?.className || '').match(/(?:^|\s)language-([\w-]+)/)?.[1] || '';
    text += raw.slice(end, start) + '\n```' + language + '\n' + body.trimEnd() + '\n```\n';
    end = start + body.length;
  }
  el.setAttribute('data-hb-full', text + raw.slice(end));
}
const text = el.getAttribute('data-hb-full');
if (text === null) return null;
const chunk = text.slice(offset, offset + 512);
const done = offset + 512 >= text.length;
if (done) el.removeAttribute('data-hb-full');
return {chunk, done};
''' % offset)
        if not isinstance(result, dict) or not isinstance(result.get('chunk'), str):
            return None
        parts.append(result['chunk'])
        if result.get('done'):
            # Join a surrogate pair if it straddled two JS UTF-16 chunks.
            return ''.join(parts).encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'replace')
        if not result['chunk']:
            raise RuntimeError('Gemini 网页的回答无法完整读出')
        offset += 512


def final_markdown(b, page, seen=None):
    length = b.js(page, PICK_JS % {'cfg': J(CFG), 'seen': J(seen)} +
               'document.querySelectorAll("[data-hb-read]").forEach(e => e.removeAttribute("data-hb-read"));'
               'const el = last && last.querySelector(C.response_text);'
               'if (!el) return false;'
               # a line break inside a paragraph is only a soft break: the markdown read joins the lines, and three
               # [hb] lines become one broken command (2026-11-30). Make them hard breaks; code keeps its own.
               'const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, {acceptNode: (n) =>'
               ' n.parentElement.closest("pre, code-block, code") ? NodeFilter.FILTER_REJECT'
               ' : (n.nodeValue.includes("\\n") && n.nodeValue.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP)});'
               'const hits = []; while (w.nextNode()) hits.push(w.currentNode);'
               'for (const n of hits) { const f = document.createDocumentFragment();'
               ' n.nodeValue.split("\\n").forEach((p, i) => { if (i) f.append(document.createElement("br")); f.append(p); });'
               ' n.replaceWith(f); }'
               'el.setAttribute("data-hb-read", "1"); return {length: el.innerText.length};')
    long_reply = isinstance(length, dict) and length.get('length', 0) > 5000
    direct = isinstance(b, CDPBrowser)
    if direct or long_reply:
        full = full_dom_reply(b, page)
        if full is not None:
            return tidy(full)
        if direct:
            raise RuntimeError('Gemini 网页的回答无法完整读出')
    raw = b.call('read', {'page': page, 'format': 'markdown', 'selector': '[data-hb-read="1"]'})
    cut = TRUNCATED_RX.search(raw)
    if not long_reply and (cut or len(MARKERS.sub('', raw).strip()) >= 5000):
        full = full_dom_reply(b, page)
        if full is not None:
            return tidy(full)
    if cut:
        full = Path(cut.group(2).strip())
        if not full.is_file():
            raise RuntimeError(f'回答只读到前一部分（共 {cut.group(1)} 字），全文文件找不到：{full}')
        raw = full.read_text(encoding='utf-8', errors='replace')
    elif long_reply and len(MARKERS.sub('', raw).strip()) <= 5000:
        raise RuntimeError('Gemini 网页的回答无法完整读出')
    md = MARKERS.sub('', TRUNCATED_RX.sub('', raw)).strip()
    return tidy(md)


TRUNCATED_RX = re.compile(r'Content truncated at \d+ chars\. Full content \((\d+) chars\) saved to: *(\S[^\r\n]*)')


def answer(b, page, before, handle, *, stream_text=True, binding_id=None, acknowledged_conversation=None):
    poll, need = float(CFG.get('poll_sec', 2)), int(CFG.get('stable_polls', 2))
    end = time.time() + float(CFG.get('answer_timeout_sec', 1800))
    shown, last_len, stable = '', -1, 0
    handle_deadline = None
    labels = {str(x).strip().lower() for x in CFG.get('code_labels') or []}
    th = CFG.get('thinking_steps') or {}
    skip = re.compile(th['skip_rx'], re.I) if th.get('skip_rx') else None
    seen_steps = set()
    while time.time() < end:
        time.sleep(poll)
        b.pump(page)
        s = state(b, page, before.get('ids'))
        conversation = check_tab(s, handle['id'] or acknowledged_conversation, binding_id=binding_id)
        if os.environ.get('HB_GEMINI_DEBUG'):
            sys.stderr.write('[gemini-web] state ' + J({k: s.get(k) for k in ('responses', 'queries', 'stop', 'animating',
                                                                           'footer', 'convo')}) + f' len={len(s.get("text") or "")}\n')
        if s.get('limit'):
            raise RuntimeError(f'Gemini 网页额度用完了（{s["limit"]}）')
        if conversation and not handle['sent']:
            emit({'event': 'init', 'conversation_id': conversation})
            handle.update(sent=True, id=conversation)
        if not s.get('fresh') if before.get('ids') is not None else s['responses'] <= before['responses']:
            continue
        # Task mode thinks for tens of seconds before it writes: its step titles go to the live feed as they appear,
        # like tool calls, so the bubble is not still all that time (2026-11-30)
        for line in (s.get('thinking') or '').split('\n'):
            line = line.strip()
            if line and line not in seen_steps and not (skip and skip.search(line)):
                seen_steps.add(line)
                label = str(th.get('label') or '{text}').format(text=line[:int(th.get('chars', 60))])
                for st in ('ACTIVE', 'DONE'):
                    emit({'event': 'step_update', 'step_update': {'step_index': 200 + len(seen_steps), 'step_type': label,
                                                                  'state': st}})
        # the page's text has a code block's language on a line of its own ("Code snippet"): not part of the answer
        text = '\n'.join(x for x in (s['text'] or '').split('\n') if x.strip().lower() not in labels)
        if stream_text and text.startswith(shown) and len(text) > len(shown):
            emit({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'ACTIVE',
                                                          'text_delta': text[len(shown):]}})
            shown = text
        # Chat: the reply stops animating and grows its row of buttons. Task: the first paragraph keeps its animating
        # class and there are no buttons; the reply ends with a status line (done, or waiting for the person) instead.
        done = not s['stop'] and (s.get('task_end') or (not s['animating'] and s['footer'] > 0))
        text_len = s.get('text_length', len(text))
        stable = stable + 1 if done and text_len == last_len else 0
        last_len = text_len
        if done and stable >= need - 1:
            if handle['sent']:
                return
            # A freshly completed reply can paint before the tab updates its URL.
            handle_deadline = handle_deadline or min(end, time.time() + 4 * poll)
            if time.time() + poll >= handle_deadline:
                return
    raise RuntimeError('等 Gemini 网页回答超时')


def primer(proxy, cfg_tools):
    """The instruction that opens a turn's first message when the local tools are on (drivers/<prompt file>)."""
    tpl = Path(__file__).with_name(cfg_tools.get('prompt') or 'tool_proxy.prompt.md').read_text(encoding='utf-8')
    roots = '、'.join(['.（' + os.path.basename(proxy.base) + '）'] + [proxy.show(r) for r in proxy.roots[1:]])
    return tpl.format(roots=roots, **proxy.lim)


def tool_round(n, requests, cfg_tools):
    """One round of local tools, shown in the live feed like a tool call."""
    counts = {}
    for r in requests:
        counts[r[0]] = counts.get(r[0], 0) + 1
    summary = '、'.join(f'{k} ×{v}' for k, v in counts.items())
    label = str(cfg_tools.get('round_label') or '{summary}').format(round=n, summary=summary)
    for st in ('ACTIVE', 'DONE'):
        emit({'event': 'step_update', 'step_update': {'step_index': 100 + n, 'step_type': label, 'state': st}})


def main():
    for stream in (sys.stdout, sys.stderr):  # the kernel reads UTF-8, whatever this machine's code page is
        stream.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--model')
    ap.add_argument('--effort')
    ap.add_argument('--conversation')
    ap.add_argument('--mode', choices=sorted((CFG.get('work_mode') or {}).get('labels') or {}) or None,
                    help='Chat or Task for a new conversation (default: data)')
    ap.add_argument('--file', action='append', default=[], help='a file to attach (repeatable)')
    ap.add_argument('--root', action='append', default=[], help='a folder files may come from, besides the cwd')
    ap.add_argument('--tools', dest='tools', action='store_true', default=None, help='read-only local tools (default: data)')
    ap.add_argument('--no-tools', dest='tools', action='store_false')
    ap.add_argument('--bundle', action='store_true',
                    help="send the workspace as a zip for the web app's cloud machine (tests, scripts; data tables never)")
    ap.add_argument('--expect-workspace', help='require this checkout directory name before uploading a bundle')
    a = ap.parse_args()
    if a.expect_workspace and (not a.bundle or Path.cwd().name != a.expect_workspace):
        fail(f'工作区不匹配：期望 {a.expect_workspace}，当前 {Path.cwd().name}')
    prompt = sys.stdin.buffer.read().decode('utf-8', 'replace').strip()
    if not prompt:
        fail('没有收到要发的内容')
    files, skipped = collect_files(prompt, a.file, [os.getcwd(), *a.root])
    mcp = os.environ.get('HB_BROWSEROS_MCP')
    hub_dir = os.environ.get('HARNESS_HUB_DIR') or os.environ.get('HARNESS_BOARD_HUB')
    b = None
    try:
        if not mcp and hub_dir:
            direct = CDPBrowser(hub_dir)
            if direct.available():
                b = direct
        if b is None:
            b = Browser(mcp or CFG['mcp'])
        submission = HubSubmission(b, prompt, a.conversation)
        b.call('tabs', {'action': 'list'})
        url = CFG['conversation_url'].format(id=a.conversation) if a.conversation else CFG['url']
        page = int(re.search(r'\d+', b.call('tabs', {'action': 'new', 'url': url, 'background': True})).group())
    except (BrowserPaused, NeedsPerson) as ex:
        fail(str(ex), 4)
    except Unavailable as ex:
        fail(str(ex) if isinstance(b, CDPBrowser) else '连不上 BrowserOS（要先打开 BrowserOS 浏览器）', 2)
    except BoardError as ex:
        fail(str(ex), 3 if isinstance(b, CDPBrowser) and ex.status == 404 else 1)
    except (*hub_browser._CDP_ERRORS, RuntimeError) as ex:
        fail(str(ex))
    keep = False
    try:
        if isinstance(b, CDPBrowser):
            submission.bind(page, None)
        before = wait_ready(b, page, a.conversation)
        initial_conversation = tab_conversation(before)
        submission.bind(page, initial_conversation)
        if not a.conversation:  # the switch is only on a new chat; a conversation keeps the mode it started in
            work_mode(b, page, a.mode or (CFG.get('work_mode') or {}).get('default'))
        notes = [choose(b, page, (CFG.get('models') or {}).get(a.model or '', a.model if a.model and a.model != 'auto' else None)),
                 choose(b, page, (CFG.get('efforts') or {}).get(a.effort or '', None), verify=False)]
        for i, note in enumerate(n for n in notes if n):  # shown in the live feed instead of failing the turn
            emit({'event': 'step_update', 'step_update': {'step_index': 5 + i, 'step_type': note, 'state': 'DONE'}})
        handle = {'sent': False, 'id': a.conversation}
        if a.conversation:
            emit({'event': 'init', 'conversation_id': a.conversation})
            handle['sent'] = True
        if files or skipped:  # shown in the live feed; the reasons also go to the turn's stderr
            label = f'附件 {len(files)} 个' + (f'（没传 {len(skipped)} 个）' if skipped else '')
            emit({'event': 'step_update', 'step_update': {'step_index': 1, 'step_type': label, 'state': 'ACTIVE'}})
            for name, why in skipped:
                sys.stderr.write(f'[gemini-web] 没传 {name}：{why}\n')
            if files:
                attach(b, page, files)
            emit({'event': 'step_update', 'step_update': {'step_index': 1, 'step_type': label, 'state': 'DONE'}})
        if a.bundle:  # the workspace goes up as a zip; the note in front of the message says how to use it
            bc = CFG.get('bundle') or {}
            emit({'event': 'step_update', 'step_update': {'step_index': 2, 'step_type': '打包工作区', 'state': 'ACTIVE'}})
            with tempfile.TemporaryDirectory(prefix='hb-cloud-') as out_dir:
                zp, n, mb, left_out = make_bundle(os.getcwd(), out_dir=out_dir)
                digest = hashlib.sha256(zp.read_bytes()).hexdigest()
                with zipfile.ZipFile(zp) as archive:
                    identity = json.loads(archive.read(MANIFEST))
                attach(b, page, [str(zp)])
            label = str(bc.get('label') or '{files}').format(files=n, mb=f'{mb:.1f}', skipped=left_out)
            label += ' ' + json.dumps(identity, ensure_ascii=False, separators=(',', ':')) + ' SHA-256 ' + digest
            emit({'event': 'step_update', 'step_update': {'step_index': 2, 'step_type': label, 'state': 'DONE'}})
            prompt = (str(bc.get('note') or '').format(name=zp.name, files=n)
                      + f'读取包内 {MANIFEST} 核对工作区与 HEAD。对本轮附件 {zp.name} 原文件计算 SHA-256。'
                      + '给出命令和退出码。将 HB-BUNDLE-SHA256 加空格和完整小写摘要作为一条凭据：'
                      + 'JSON 回执写入 completed 数组，普通答复写在最后单独一行。\n\n' + prompt)
        long_dir = []

        def ask(message):
            nonlocal keep
            # the page's input box takes about 137 000 characters (2026-11-30: 13 whole files in one round of the
            # read-only tools came to 204 845 and the paste fell short): a longer message goes as an attached file,
            # with a short note in the box. The file lives in a temp folder, never in the project.
            limit = int(CFG.get('paste_max_chars') or 0)
            if limit and len(message) > limit:
                if not long_dir:
                    long_dir.append(Path(tempfile.mkdtemp(prefix='hb-gemini-')))
                p = long_dir[0] / f'hb-message-{len(list(long_dir[0].iterdir())) + 1}.md'
                p.write_bytes(message.encode('utf-8'))
                attach(b, page, [str(p)])
                message = str(CFG.get('long_message') or '{name}').format(
                    name=p.name, chars=len(message), head=message[:int(CFG.get('long_message_head', 1500))])
            pre = state(b, page)
            binding_id = submission.binding['id'] if submission.binding else None
            expected = handle['id']
            check_tab(pre, expected, binding_id=binding_id, allow_new=False)

            def record_intent():
                nonlocal keep
                submission.refresh(pre)
                submission.start()
                keep = True

            ack = send(b, page, message, pre, before_click=record_intent, binding_id=binding_id)
            submission.acknowledge(ack)
            # The kernel can recover a reply from streamed text if the driver exits early.
            # Only a bundle reply whose digest matched may reach that channel.
            answer(b, page, pre, handle, stream_text=not a.bundle, binding_id=binding_id,
                   acknowledged_conversation=tab_conversation(ack))
            if submission.binding:
                observed = state(b, page)
                check_tab(observed, handle['id'], binding_id=binding_id)
                submission.refresh(observed)
            reply = final_markdown(b, page, pre.get('ids'))
            keep = not handle['sent']
            return reply

        cfg_tools = CFG.get('tools') or {}
        use_tools = cfg_tools.get('enabled', True) if a.tools is None else a.tools
        if use_tools:
            proxy = ToolProxy([os.getcwd(), *a.root], deny_ext=(CFG.get('attach') or {}).get('deny_ext'),
                              limits=cfg_tools.get('limits'))
            text = run_loop(ask, primer(proxy, cfg_tools) + prompt, proxy, on_round=lambda n, req: tool_round(n, req, cfg_tools))
        else:
            text = ask(prompt)
        if not text:
            fail('Gemini 网页的回答读出来是空的')
        if a.bundle:
            text = verified_bundle_reply(text, digest)
            emit({'event': 'step_update', 'step_update': {'step_index': 3, 'step_type': 'SHA-256 ' + digest, 'state': 'DONE'}})
        if keep:
            sys.stderr.write('[gemini-web] 对话地址尚未确认，保留原标签页\n')
        emit({'event': 'result', 'result': {'status': 'SUCCESS', 'response': text}})
    except (NeedsPerson, InputNotReady) as ex:
        keep = True
        if not submission.binding:
            try:
                submission.bind(page, None)
            except (*hub_browser._CDP_ERRORS, NeedsPerson, Unavailable, RuntimeError):
                pass
        fail(str(ex), 4 if isinstance(ex, NeedsPerson) else 1)
    except BrowserPaused as ex:
        keep = True
        fail(str(ex), 4)
    except Unavailable as ex:
        fail(str(ex) if isinstance(b, CDPBrowser) else 'BrowserOS 中途断开了', 2)
    except BoardError as ex:
        fail(str(ex), 3 if ex.status == 404 else 1)
    except (*hub_browser._CDP_ERRORS, RuntimeError) as ex:
        fail(str(ex))
    finally:
        if not keep:
            try:
                b.call('tabs', {'action': 'close', 'page': page})
            except Exception:  # noqa: BLE001 - closing is best effort
                pass


if __name__ == '__main__':
    main()
