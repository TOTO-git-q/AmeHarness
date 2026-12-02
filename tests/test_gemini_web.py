"""The Gemini web app as a seat (drivers/gemini_web.py, adapter "gemini-web"), against a fake BrowserOS.

The person (2026-11-30): 我朋友说可以开个mcp终端去薅网页版的gemini，因为额度是分开的 … 整合到这个harness里. The real
page is driven through BrowserOS's MCP endpoint; here a small HTTP server plays that endpoint and a page that answers,
so the driver's whole flow, its refusals and a full Harness turn run offline."""
import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

import board as B

ROOT = Path(__file__).resolve().parent.parent
DRIVER = ROOT / 'drivers' / 'gemini_web.py'
sys.path.insert(0, str(ROOT / 'drivers'))
import gemini_web as G  # noqa: E402

WRAP = '[UNTRUSTED_PAGE_CONTENT nonce=1 origin=https://gemini.google.com/app] Untrusted page content follows.\n{}\n' \
       '[END_UNTRUSTED_PAGE_CONTENT nonce=1]'


CODE = 'Python\n```\nprint(1)\n```\n'


class FakePage:
    """A Gemini page in a background tab: each message sent gets the next scripted answer, which appears over a few
    polls before the page settles."""

    def __init__(self, answer='好的，收到。', convo='abc123def456', blocked=None, limit=None, history=0, answers=None,
                 read_prefix=CODE):
        self.answers = answers or [answer]
        self.convo, self.blocked, self.limit, self.base, self.read_prefix = convo, blocked, limit, history, read_prefix
        self.n = 0  # messages sent on this page
        self.polls_after = 0
        self.messages = []
        self.opened = []
        self.closed = []
        self.typed = ''
        self.clicks = 0
        self.uploads = []
        self.chunks = {}
        self.loaded = None  # the conversation whose own page was opened (its address carries the id from the start)
        self.menu_open = False
        self.model_label, self.pending = 'Auto', None  # what the mode button shows; the entry under the pointer
        self.missing = None  # a menu entry the page does not offer right now
        self.mode = 'chat'  # a new chat starts on Chat; the driver flips the switch
        self.has_switch = True
        self.switched = []
        self.dup = self.dup_after = 1  # copies of the conversation on the page, before and after sending
        self.thinking = ''  # Task mode's step titles under the reply
        self.cut_at, self.saved = 0, None  # BrowserOS read truncation

    @property
    def answer(self):
        return self.answers[min(self.n, len(self.answers)) - 1] if self.n else ''

    def state(self, seen=None):
        if self.n:
            self.polls_after += 1
        growing = bool(self.n) and self.polls_after < 3
        text = self.answer[: max(1, len(self.answer) * self.polls_after // 3)] if self.n else ''
        task = self.mode == 'task'  # a Task reply keeps its animating class, has no buttons, and ends on a status line
        return {'host': 'gemini.google.com', 'convo': self.loaded or (self.convo if self.n and self.polls_after > 1 else None),
                'editor': True, 'blocked': self.blocked, 'limit': self.limit,
                # each exchange has a container id; the page may hold old ones twice and out of order (2026-11-30)
                'ids': [f'x{i}' for i in reversed(range(self.base + self.n))],
                'fresh': seen is None or any(f'x{i}' not in seen for i in range(self.base + self.n)),
                'responses': (self.dup_after if self.n else self.dup) * (self.base + self.n),
                'queries': (self.dup_after if self.n else self.dup) * (self.base + self.n),
                'stop': growing, 'animating': growing or (task and bool(self.n)),
                'footer': 0 if growing or task else 5, 'task_end': task and bool(self.n) and not growing, 'text': text,
                'thinking': self.thinking if self.n else '',
                'links': ['/app/' + self.convo] if self.n else []}

    def tool(self, name, args):
        if name == 'tabs':
            if args.get('action') == 'new':
                self.opened.append(args.get('url'))
                self.loaded = args['url'].rsplit('/app/', 1)[1] if '/app/' in args['url'] else None
                return 'opened page 7'
            if args.get('action') == 'close':
                self.closed.append(args.get('page'))
                return 'closed page 7'
            return '[7] https://gemini.google.com/app'
        if name == 'screenshot':
            return ''
        if name == 'act':
            if args.get('kind') == 'press' and args.get('key') == 'Escape':
                self.menu_open = False
            if args.get('kind') == 'click_at':
                self.clicks += 1
                if self.menu_open:
                    self.menu_open = False
                    if args.get('y') != 50 and self.pending in ('auto', 'hydrogen', 'neon', 'carbon'):  # a model entry
                        self.model_label = self.pending.title()
                elif args.get('y') == 50:  # the mode button
                    self.menu_open = True
                elif self.typed:  # the send button: the message goes, the next answer starts
                    self.messages.append(self.typed)
                    self.typed = ''
                    self.n += 1
                    self.polls_after = 0
            return 'ok'
        if name == 'read':
            full = self.read_prefix + self.answer
            if self.cut_at and len(full) > self.cut_at:  # what BrowserOS does with a long read
                self.saved.write_text(full, encoding='utf-8')
                return WRAP.format(full[:self.cut_at] + f'\n\nContent truncated at {self.cut_at} chars. '
                                   f'Full content ({len(full)} chars) saved to: {self.saved}')
            return WRAP.format(full)
        if name == 'evaluate':
            code = args['code']
            if 'const C =' in code and 'return {host' in code:
                seen = json.loads(code.split('const SEEN = ', 1)[1].split(';', 1)[0])
                return WRAP.format(json.dumps(self.state(seen), ensure_ascii=False))
            if 'ClipboardEvent' in code:  # the driver pastes (a typed line break would send early)
                self.typed = json.loads(code.split('setData("text/plain", ', 1)[1].split(');ed.dispatchEvent', 1)[0])
                return WRAP.format(json.dumps(self.typed, ensure_ascii=False))
            if 'gem-segmented-button' in code and 'toLowerCase() === ' in code:  # the Chat | Task switch of a new chat
                if not self.has_switch or self.loaded:
                    return WRAP.format('"none"')
                self.mode = json.loads(code.split('toLowerCase() === ', 1)[1].split(');', 1)[0])
                self.switched.append(self.mode)
                return WRAP.format('"on"')
            if 'WANT_MEDIA' in code:  # an upload: remember what went into which input
                files = json.loads(code.split('F = ', 1)[1].split(', WANT_MEDIA', 1)[0])
                self.uploads.append([f['name'] for f in files])
                for item in files:
                    if item['name'] == 'workspace.zip':
                        data = item.get('b64') or self.chunks[item['ref']]
                        digest = hashlib.sha256(base64.b64decode(data)).hexdigest()
                        self.answers = [v.replace('{zip_hash}', digest) for v in self.answers]
                return WRAP.format('"ok"')
            if 'window.__hbUp[' in code:
                import re
                key, op, value = re.search(r'window\.__hbUp\[(".*?")\] (\+?=) ("[^"]*");', code).groups()
                key, value = json.loads(key), json.loads(value)
                self.chunks[key] = self.chunks.get(key, '') + value if op == '+=' else value
                return WRAP.format('true')
            if 'names.filter' in code:
                names = json.loads(code.split('names = ', 1)[1].split(';', 1)[0])
                return WRAP.format(json.dumps({'shown': len(names), 'busy': False, 'menu': False}))
            if code.startswith('return !!document.querySelector(') and 'menuitem' in code:  # is the menu still open
                return WRAP.format(json.dumps(self.menu_open))
            if 'bard-mode-menu-button' in code and 'getBoundingClientRect' not in code:  # the button's own words
                return WRAP.format(json.dumps(self.model_label))
            if 'getBoundingClientRect' in code:
                if '.includes(' in code:
                    self.pending = json.loads(code.split('.includes(', 1)[1].split('))', 1)[0])
                    if self.pending == self.missing:
                        return WRAP.format('null')
                if 'bard-mode-menu-button' in code:
                    return WRAP.format(json.dumps({'x': 10, 'y': 50}))
                return WRAP.format(json.dumps({'x': 10, 'y': 90}))
            if 'data-hb-read' in code:
                return WRAP.format('true')
            return WRAP.format('false')
        raise ValueError(name)


def serve(page):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            params = msg.get('params') or {}
            text = page.tool(params.get('name'), params.get('arguments') or {})
            body = json.dumps({'jsonrpc': '2.0', 'id': msg.get('id'),
                               'result': {'_meta': {'com.browseros/session': 's1'},
                                          'content': [{'type': 'text', 'text': text}]}}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.server_address[1]}/mcp'


def run_driver(url, prompt, *args, cwd=None):
    env = {**os.environ, 'HB_BROWSEROS_MCP': url}  # no PYTHONIOENCODING: the kernel does not set one either
    cfg = json.loads((ROOT / 'drivers' / 'gemini_web.json').read_text(encoding='utf-8'))
    assert cfg['poll_sec'] >= 0.5  # the real pace; the fake page settles in three polls
    p = subprocess.run([sys.executable, str(DRIVER), *args], input=prompt.encode('utf-8'), capture_output=True,
                       env=env, timeout=120, cwd=cwd)
    return p.returncode, [json.loads(x) for x in p.stdout.decode('utf-8').splitlines() if x.strip()]


def test_a_new_conversation_streams_reports_its_id_and_closes_the_tab():
    page = FakePage()
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '你好', '--model', 'neon', '--effort', 'high')
    finally:
        srv.shutdown()
    assert rc == 0
    assert out[-1] == {'event': 'result', 'result': {'status': 'SUCCESS',
                                                     'response': '```python\nprint(1)\n```\n好的，收到。'}}
    assert {'event': 'init', 'conversation_id': 'abc123def456'} in out
    assert ''.join(e['step_update']['text_delta'] for e in out if e['event'] == 'step_update') == '好的，收到。'
    assert page.messages[0].endswith('你好') and 'hb-tools' in page.messages[0]  # the tool primer, then the question
    assert page.opened == ['https://gemini.google.com/app'] and page.closed == [7]
    assert page.switched == ['task']  # a new conversation goes to Task by default and finishes on its status line


def test_a_model_missing_from_the_menu_does_not_fail_the_turn():
    # 2026-12-01: the menu once came up without Carbon for a moment and the lead's whole turn was thrown away
    page = FakePage()
    page.missing = 'carbon'
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '你好', '--model', 'carbon', '--no-tools')
    finally:
        srv.shutdown()
    assert rc == 0 and out[-1]['result']['status'] == 'SUCCESS'
    assert any('没选到 Carbon' in (e.get('step_update') or {}).get('step_type', '') for e in out)


def test_chat_mode_can_be_asked_for_and_a_page_without_the_switch_still_answers():
    page = FakePage()
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '你好', '--mode', 'chat', '--no-tools')
        assert rc == 0 and page.switched == ['chat']
        bare = FakePage()
        bare.has_switch = False
        srv2, url2 = serve(bare)
        try:
            rc2, out2 = run_driver(url2, '你好', '--no-tools')
        finally:
            srv2.shutdown()
    finally:
        srv.shutdown()
    assert rc2 == 0 and out2[-1]['result']['status'] == 'SUCCESS' and bare.mode == 'chat'


def test_a_page_that_shows_the_conversation_twice_still_finds_the_new_reply():
    # the page held old exchanges two or three times over: counts dropped below the starting count and the turn never
    # ended (ChroMAI, 2026-11-30); the new reply is found by its exchange id instead
    page = FakePage(convo='feedbeef0002', history=4)
    page.dup, page.dup_after = 3, 1  # 12 replies counted at load, 5 after the page re-renders
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '接着说', '--conversation', 'feedbeef0002', '--no-tools')
    finally:
        srv.shutdown()
    assert rc == 0 and out[-1]['result']['status'] == 'SUCCESS'


def test_thinking_steps_stream_as_steps_and_code_labels_stay_out_of_the_text():
    page = FakePage(answer='看这一段：\nCode snippet\nprint(1)')
    page.thinking = 'Thinking it through…\n分析需求\n写出结论'
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '你好', '--no-tools')
    finally:
        srv.shutdown()
    assert rc == 0
    steps = [e['step_update']['step_type'] for e in out if e['event'] == 'step_update' and 'text_delta' not in e['step_update']]
    assert '思考：分析需求' in steps and '思考：写出结论' in steps and not any('Thinking it through' in s for s in steps)
    live = ''.join(e['step_update']['text_delta'] for e in out if e['event'] == 'step_update' and 'text_delta' in e['step_update'])
    assert 'Code snippet' not in live and 'print(1)' in live


def test_resuming_opens_the_same_conversation():
    page = FakePage(convo='feedbeef0001', history=2)
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '接着说', '--conversation', 'feedbeef0001')
    finally:
        srv.shutdown()
    assert page.opened == ['https://gemini.google.com/app/feedbeef0001']
    assert rc == 0 and out[0] == {'event': 'init', 'conversation_id': 'feedbeef0001'}
    assert [e['conversation_id'] for e in out if e['event'] == 'init'] == ['feedbeef0001']  # the same thread, once
    assert page.switched == []  # a conversation keeps the mode it started in


def test_a_page_that_wants_a_person_stops_the_turn_and_keeps_the_tab():
    page = FakePage(blocked='unusual traffic')
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '你好')
    finally:
        srv.shutdown()
    assert rc == 4 and out[-1]['result']['status'] == 'ERROR' and '要人来处理' in out[-1]['result']['error']
    assert page.closed == [] and page.messages == []  # nothing sent, the tab is left for the person


def test_no_browser_is_a_plain_failure():
    rc, out = run_driver('http://127.0.0.1:9/mcp', '你好')
    assert rc == 2 and 'BrowserOS' in out[-1]['result']['error']


def test_a_dispatch_block_with_a_blank_first_line_still_gets_its_hb_back():
    md = 'Code snippet\n```\n\nrun --seat sol\n做事\n```'
    assert G.tidy(md, commands=['run']).startswith('```hb\n')


def test_code_labels_fold_into_the_fence():
    md = 'Python\n```\nx = 1\n```\nCode snippet\n```\ny\n```\nPython 很好\n```\nz\n```'
    assert G.tidy(md) == '```python\nx = 1\n```\n```\ny\n```\nPython 很好\n```\nz\n```'


def test_a_dispatch_block_gets_its_hb_back():
    # the page shows an unknown language as "Code snippet"; the lead's ```hb dispatch was then never run (2026-11-30)
    md = '好的。\n\nCode snippet\n\n```\nrun --seat sol\n只读这个文件。\n```\nCode snippet\n```\nls src\n```'
    assert G.tidy(md, commands=['seat', 'run', 'mark']) == \
        '好的。\n\n```hb\nrun --seat sol\n只读这个文件。\n```\n```\nls src\n```'
    off = {**G.CFG, 'restore_hb_blocks': False}
    assert G.tidy(md, off, commands=['run']).count('```hb') == 0
    assert 'run' in G.ACT_COMMANDS  # read from the kernel's own data, not a second list


def test_the_adapter_resolves_through_the_kernels_own_python_and_folder(hub):
    ad = B.load_adapters()['gemini-web']
    same = lambda xs: [os.path.normcase(os.path.normpath(x)) for x in xs]  # noqa: E731
    assert same(B.resolve_exe('gemini-web', ad)) == same([sys.executable, str(ROOT / 'drivers' / 'gemini_web.py')])
    pub = B.adapters_public()['gemini-web']
    assert pub['available'] is True and pub['models'] == ['auto', 'hydrogen', 'neon', 'carbon']
    vars_ = {'model': 'neon', 'effort': 'high', 'handle': 'abc', 'access_args': [], 'extra_args': [],
             'image': [], 'add_dir': [], 'image_dir': []}
    assert B.expand_args(ad['resume'], vars_) == ['--model', 'neon', '--effort', 'high', '--conversation', 'abc']
    vars_.update(image=['E:/w/a.png'], add_dir=['E:/w/out'], image_dir=['E:/w'])
    assert B.expand_args(ad['new'], vars_) == ['--model', 'neon', '--effort', 'high', '--file', 'E:/w/a.png',
                                               '--root', 'E:/w/out', '--root', 'E:/w']


def test_a_harness_turn_on_the_web_seat(hub, sess, monkeypatch):
    page = FakePage(answer='分析如下：一切正常。', convo='0011223344aa')
    srv, url = serve(page)
    monkeypatch.setenv('HB_BROWSEROS_MCP', url)
    try:
        sid = sess['id']
        B.add_seat(sid, {'id': 'gw', 'harness': 'gemini-web', 'model': 'neon', 'effort': 'low', 'access': 'read'})
        t = B.start_turn(sid, 'gw', text='帮我看看这个方案')
        assert t['status'] == 'done', t
        reply = next(e for e in B.get_log(sid, 0) if e['seq'] == t['reply_seq'])
        assert reply['text'].endswith('分析如下：一切正常。')
        assert B.get_seat(sid, 'gw')['lease']['handle'] == '0011223344aa'
        assert '帮我看看这个方案' in page.messages[0]
        t2 = B.start_turn(sid, 'gw', text='再说一句')
        assert t2['status'] == 'done' and t2['mode'] == 'resume', t2
        assert page.opened[-1].endswith('/app/0011223344aa')
    finally:
        srv.shutdown()


def test_only_named_files_inside_the_seats_folders_and_never_data_tables(tmp_path, monkeypatch):
    work, other = tmp_path / 'work', tmp_path / 'other'
    (work / 'docs').mkdir(parents=True)
    other.mkdir()
    (work / 'docs' / 'plan.md').write_text('plan', encoding='utf-8')
    (work / 'patients.csv').write_text('id,age', encoding='utf-8')
    (work / 'big.pdf').write_bytes(b'0' * (11 * 2 ** 20))
    (work / 'fig 1.png').write_bytes(b'png')
    (other / 'secret.md').write_text('x', encoding='utf-8')
    (work / 'unnamed.md').write_text('never mentioned', encoding='utf-8')
    monkeypatch.chdir(work)
    prompt = (f'请看 docs/plan.md，图在 `fig 1.png`，数据在 patients.csv，另外 {other / "secret.md"} 和 big.pdf。'
              '格式参考 a.docx @ p[14]。')
    on = {**G.CFG, 'attach': {**G.CFG['attach'], 'mention': True}}  # path scanning is off by default; the rules hold when on
    assert G.collect_files(prompt, [], [str(work)])[0] == []
    files, skipped = G.collect_files(prompt, [], [str(work)], on)
    assert sorted(os.path.basename(f) for f in files) == ['fig 1.png', 'plan.md']  # unnamed.md is never sent
    why = dict((os.path.basename(n), w) for n, w in skipped)
    assert why['patients.csv'].startswith('数据表') and why['secret.md'].startswith('不在')
    assert why['big.pdf'].startswith('超过单个文件上限') and 'a.docx' not in why  # an example path, not a file: silent
    files, _ = G.collect_files('看 ../other/secret.md', [], [str(work), str(other)], on)  # an added folder may be read
    assert [os.path.basename(f) for f in files] == ['secret.md']
    files, skipped = G.collect_files('', [str(work / 'missing.png')], [str(work)])
    assert files == [] and skipped[0][1] == '找不到这个文件'  # what Harness attaches must exist


def test_a_named_file_is_uploaded_before_the_message_goes(tmp_path):
    (tmp_path / 'notes.md').write_text('# 笔记', encoding='utf-8')
    (tmp_path / 'shot.png').write_bytes(b'png')
    page = FakePage()
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '读一下 notes.md 和这张图', '--file', 'shot.png', '--file', 'notes.md', '--file', 'rows.csv',
                             cwd=str(tmp_path))
    finally:
        srv.shutdown()
    assert rc == 0, out
    assert sorted(page.uploads) == [['notes.md'], ['shot.png']]  # documents and pictures through their own inputs
    assert any(e['event'] == 'step_update' and e['step_update']['step_type'] == '附件 2 个（没传 1 个）' for e in out)


def test_the_web_model_reads_local_files_through_the_tool_loop(tmp_path):
    (tmp_path / 'notes.md').write_text('# 笔记标题\n第二行', encoding='utf-8')
    (tmp_path / 'rows.csv').write_text('id,age', encoding='utf-8')
    first = '我先看看。\n\nhb-tools\n\n```\nread notes.md\nread rows.csv\nls .\n```'
    page = FakePage(answers=[first, '最终答复：标题是「笔记标题」。'], read_prefix='')
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '笔记的标题是什么？', cwd=str(tmp_path))
    finally:
        srv.shutdown()
    assert rc == 0, out
    assert out[-1]['result']['response'] == '最终答复：标题是「笔记标题」。'
    assert len(page.messages) == 2 and page.uploads == []
    back = page.messages[1]  # the results go back into the same conversation
    assert back.startswith('【本地工具结果 第 1 轮】') and '1| # 笔记标题' in back  # no cap on rounds for the web seat
    assert '最多' not in page.messages[0].split('---')[0]  # and the primer promises none
    assert '数据表和密钥类文件不读' in back and 'rows.csv' in back
    assert any('本地工具 第 1 轮' in e['step_update']['step_type'] for e in out if e['event'] == 'step_update')


def test_a_round_too_long_for_the_input_box_goes_as_an_attachment(tmp_path):
    # unlimited reads: 13 whole files came to 204 845 characters and the box took 136 998 (2026-11-30)
    (tmp_path / 'big.py').write_text('x = 1\n' * 20000, encoding='utf-8')
    page = FakePage(answers=['```hb-tools\nread big.py\n```', '读完了。'])
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '读一下 big.py', cwd=str(tmp_path))
    finally:
        srv.shutdown()
    assert rc == 0 and out[-1]['result']['response'].endswith('读完了。')
    assert page.uploads == [['hb-message-1.md']]  # the round's results went as a file
    assert len(page.messages[1]) < 5000 and 'hb-message-1.md' in page.messages[1]


def test_the_workspace_goes_to_the_cloud_machine_as_a_zip_without_data_tables(tmp_path):
    import zipfile
    (tmp_path / 'app.py').write_text('print(1)\n', encoding='utf-8')
    (tmp_path / 'rows.csv').write_text('id,age\n1,80\n', encoding='utf-8')  # data tables never leave
    (tmp_path / 'shots').mkdir()
    (tmp_path / 'shots' / 'a.png').write_bytes(b'\x89PNG' + b'0' * 100)
    zp, n, mb, skipped = G.make_bundle(tmp_path)
    names = zipfile.ZipFile(zp).namelist()
    assert 'app.py' in names and 'rows.csv' not in names and 'shots/a.png' not in names
    assert any(x.startswith('_hb_vendor/pytest/') for x in names)  # pytest goes along: the cloud machine has no network
    with zipfile.ZipFile(zp) as archive:
        assert json.loads(archive.read(G.MANIFEST))['workspace'] == tmp_path.name
    page = FakePage(answer='10 passed\nHB-BUNDLE-SHA256 {zip_hash}')
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '跑一下测试', '--bundle', '--no-tools', cwd=str(tmp_path))
    finally:
        srv.shutdown()
    assert rc == 0 and page.uploads == [['workspace.zip']]
    assert page.messages[0].startswith('【云端工作区】') and page.messages[0].endswith('跑一下测试')
    assert out[-1]['result']['response'].endswith(page.answers[0])


def test_stale_bundle_is_rejected_and_schema_receipt_survives_verification():
    import pytest
    digest = '1' * 64
    with pytest.raises(RuntimeError, match='SHA-256'):
        G.verified_bundle_reply('passed\nHB-BUNDLE-SHA256 ' + '2' * 64, digest)
    receipt = G.verified_bundle_reply('{"completed":[]}\nHB-BUNDLE-SHA256 ' + digest, digest)
    assert json.loads(receipt)['completed'] == ['HB-BUNDLE-SHA256 ' + digest]
    assert G.verified_bundle_reply(receipt, digest) == receipt


def test_expected_checkout_is_checked_before_opening_the_browser(tmp_path):
    rc, events = run_driver('http://127.0.0.1:1', 'check', '--bundle', '--expect-workspace', 'other', cwd=tmp_path)
    assert rc and '工作区不匹配' in events[-1]['result']['error']


def test_wrong_bundle_never_publishes_a_success_receipt(sess, monkeypatch):
    rec = {'status': 'done', 'completed': ['HB-BUNDLE-SHA256 ' + '0' * 64], 'artifacts': [],
           'metrics': [], 'commands': [], 'blocker': ''}
    page = FakePage(answer=json.dumps(rec), read_prefix='')
    server, url = serve(page)
    monkeypatch.setenv('HB_BROWSEROS_MCP', url)
    sid = sess['id']
    try:
        B.add_seat(sid, {'id': 'linux', 'harness': 'gemini-web', 'preset': 'web-linux'})
        turn = B.start_turn(sid, 'linux', text='verify the sample')
        assert turn['status'] == 'failed'
        reply = next(e for e in B.get_log(sid, 0) if e['seq'] == turn['reply_seq'])
        assert reply['data']['receipt']['status'] == 'no_receipt'
    finally:
        server.shutdown()


def test_a_long_reply_is_read_whole_from_the_file_browseros_keeps(tmp_path):
    # BrowserOS cut a 5077-character reply at 5000: the end of its ```hb block was lost and the dispatch never ran
    tail = '\n```hb\nrun --seat sol\n做 T2。\n```'
    page = FakePage(answer='长' * 6000 + tail, read_prefix='')
    page.cut_at, page.saved = 5000, tmp_path / 'read-full.md'
    srv, url = serve(page)
    try:
        rc, out = run_driver(url, '你好', '--no-tools')
    finally:
        srv.shutdown()
    assert rc == 0 and out[-1]['result']['response'].endswith('做 T2。\n```')


def test_tools_can_be_switched_off_per_seat():
    page = FakePage()
    srv, url = serve(page)
    try:
        rc, _ = run_driver(url, '你好', '--no-tools')
    finally:
        srv.shutdown()
    assert rc == 0 and page.messages == ['你好']


@pytest.fixture
def fake_cdp(hub, monkeypatch):
    port = 9222
    base = f'ws://127.0.0.1:{port}/devtools'
    calls, targets = [], {}

    def add_target(target_id, url, kind='page'):
        targets[target_id] = {'id': target_id, 'url': url, 'type': kind,
                              'webSocketDebuggerUrl': f'{base}/page/{target_id}'}

    add_target('existing', 'https://example.test/')
    add_target('worker', G.CFG['url'], 'service_worker')
    fake = SimpleNamespace(calls=calls, targets=targets, evaluate=lambda: {'result': {'value': True}})

    def cdp_json(port_arg, path):
        if (port_arg, path) == (port, '/json/list'):
            return list(targets.values())
        if (port_arg, path) == (port, '/json/version'):
            return {'webSocketDebuggerUrl': f'{base}/browser/root'}
        raise AssertionError((port_arg, path))

    class FakeCDP:
        def __init__(self, ws, port_arg, timeout=3):
            if port_arg != port or not ws.startswith(base):
                raise AssertionError((ws, port_arg))
            self.target = ws.rsplit('/', 1)[-1]
            calls.append(('connect', self.target, timeout))

        def call(self, method, **params):
            calls.append((self.target, method, params))
            if method == 'Target.createTarget':
                add_target('new', params['url'])
                return {'targetId': 'new'}
            if method == 'Target.closeTarget':
                return {'success': bool(targets.pop(params['targetId']))}
            if method == 'Runtime.evaluate':
                return fake.evaluate()
            return {}

        def close(self):
            calls.append(('close', self.target))

    # Keep the real manager methods and locking, substituting only process launch and CDP I/O.
    monkeypatch.setattr(G.hub_browser.BrowserManager, '_start',
                        lambda self, **kwargs: self.register_external(port, instance_id='instance'))
    monkeypatch.setattr(G.hub_browser, '_cdp_json', cdp_json)
    monkeypatch.setattr(G.hub_browser, '_CDP', FakeCDP)
    return fake


def test_cdp_browser_tracks_page_ids_across_tab_operations(hub, fake_cdp):
    b = G.CDPBrowser(hub)
    assert b.call('tabs', {'action': 'list'}) == '1: https://example.test/'
    page = int(b.call('tabs', {'action': 'new'}))
    assert b.target_id(page) == 'new'
    assert b.call('tabs', {'action': 'list'}).splitlines() == [
        '1: https://example.test/', f'{page}: {G.CFG["url"]}',
    ]
    b.call('tabs', {'action': 'close', 'page': page})
    assert b.target_id(page) is None
    assert 'new' not in fake_cdp.targets
    assert b.call('tabs', {'action': 'list'}) == '1: https://example.test/'


def test_cdp_browser_evaluates_async_code_and_reports_exceptions(hub, fake_cdp):
    b = G.CDPBrowser(hub)
    page = int(b.call('tabs', {'action': 'new'}))
    fake_cdp.calls.clear()
    code = 'return await Promise.resolve({ready: true});'
    fake_cdp.evaluate = lambda: {'result': {'value': {'ready': True}}}
    assert b.js(page, code, timeout_ms=12000) == {'ready': True}
    assert fake_cdp.calls == [
        ('connect', 'new', 12.0),
        ('new', 'Runtime.evaluate', {'expression': f'(async () => {{\n{code}\n}})()',
                                     'awaitPromise': True, 'returnByValue': True}),
        ('close', 'new'),
    ]
    fake_cdp.evaluate = lambda: {'exceptionDetails': {'text': 'Uncaught',
                                                      'exception': {'description': 'Error: failed'}}}
    with pytest.raises(RuntimeError, match='Error: failed'):
        b.js(page, 'throw new Error("failed");')


def test_cdp_browser_dispatches_input_and_pumps_a_frame(hub, fake_cdp):
    b = G.CDPBrowser(hub)
    page = int(b.call('tabs', {'action': 'new'}))
    fake_cdp.calls.clear()
    b.click(page, 21, 37, before_click=lambda: fake_cdp.calls.append(('before click',)))
    b.call('act', {'page': page, 'kind': 'press', 'key': 'Escape'})
    b.pump(page)
    mouse, key = 'Input.dispatchMouseEvent', 'Input.dispatchKeyEvent'
    pos = {'x': 21, 'y': 37}
    escape = {'key': 'Escape', 'code': 'Escape', 'windowsVirtualKeyCode': 27}
    assert fake_cdp.calls == [
        ('before click',),
        ('connect', 'new', 30),
        ('new', mouse, {'type': 'mouseMoved', **pos}),
        ('new', mouse, {'type': 'mousePressed', 'button': 'left', 'buttons': 1, 'clickCount': 1, **pos}),
        ('new', mouse, {'type': 'mouseReleased', 'button': 'left', 'clickCount': 1, **pos}),
        ('close', 'new'),
        ('connect', 'new', 30),
        ('new', key, {'type': 'rawKeyDown', **escape}),
        ('new', key, {'type': 'keyUp', **escape}),
        ('close', 'new'),
        ('connect', 'new', 15),
        ('new', 'Page.captureScreenshot', {'format': 'jpeg', 'quality': G.CFG['pump']['quality'],
                                           'fromSurface': True}),
        ('close', 'new'),
    ]


def test_cdp_browser_reads_the_final_reply_without_an_mcp_read_tool(hub, fake_cdp):
    b = G.CDPBrowser(hub)
    page = int(b.call('tabs', {'action': 'new'}))
    reply = 'Done.\n\n```python\nprint(1)\n```'
    values = iter([{'length': len(reply)}, {'chunk': reply, 'done': True}])
    fake_cdp.evaluate = lambda: {'result': {'value': next(values)}}
    assert G.final_markdown(b, page) == reply


def test_hub_binds_cdp_target_and_updates_its_conversation(hub, fake_cdp, monkeypatch):
    monkeypatch.setenv('HARNESS_SESSION', 'session')
    monkeypatch.setenv('HARNESS_SEAT', 'gemini')
    b = G.CDPBrowser(hub)
    submission = G.HubSubmission(b, 'prompt', None)
    page = int(b.call('tabs', {'action': 'new'}))
    fake_cdp.calls.clear()
    signin = 'https://accounts.google.com/ServiceLogin'
    bind_target = G.hub_browser.bind_target

    def bind_after_redirect(root, **kwargs):
        if kwargs['conversation_id'] is None:
            fake_cdp.targets['new']['url'] = signin
        return bind_target(root, **kwargs)

    monkeypatch.setattr(G.hub_browser, 'bind_target', bind_after_redirect)
    submission.bind(page, None)
    initial = submission.binding
    assert (initial['instance_id'], initial['session_id'], initial['seat_id'], initial['cdp_target_id'],
            initial['page_url'], initial['conversation_id']) == ('instance', 'session', 'gemini', 'new', signin, None)
    conversation = '0123456789ab'
    url = G.CFG['conversation_url'].format(id=conversation)
    fake_cdp.targets['new']['url'] = url
    submission.bind(page, conversation)
    with closing(G.store.connect(hub)) as db:
        rows = db.execute('SELECT id, page_url, conversation_id FROM browser_bindings').fetchall()
        assert [tuple(row) for row in rows] == [(initial['id'], url, conversation)]
    assert fake_cdp.calls == []  # binding never connects to the page to inject a marker


@pytest.mark.parametrize('paused', [False, True])
def test_main_defaults_to_cdp_and_keeps_the_bound_tab_for_human_help(hub, fake_cdp, monkeypatch, capsys, paused):
    monkeypatch.setenv('HARNESS_SESSION', 'session')
    monkeypatch.setenv('HARNESS_SEAT', 'gemini')
    monkeypatch.delenv('HB_BROWSEROS_MCP', raising=False)
    monkeypatch.setattr(G.hub_browser.BrowserManager, 'detect_exe_info', lambda self: {'kind': 'chrome'})
    monkeypatch.setattr(sys, 'argv', [str(DRIVER)])
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(buffer=BytesIO(b'prompt')))
    signin = 'https://accounts.google.com/ServiceLogin'

    def evaluate():
        with closing(G.store.connect(hub)) as db:
            binding = db.execute('SELECT cdp_target_id, conversation_id FROM browser_bindings').fetchone()
            assert tuple(binding) == ('new', None)  # the page was bound before readiness was polled
        if paused:
            raise G.BrowserPaused()
        fake_cdp.targets['new']['url'] = signin
        return {'result': {'value': {'host': 'accounts.google.com', 'url': signin, 'blocked': 'sign-in'}}}

    fake_cdp.evaluate = evaluate
    with pytest.raises(SystemExit) as stop:
        G.main()
    assert stop.value.code == 4
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    if paused:
        assert events[-1]['result']['error'] == str(G.BrowserPaused())
    else:
        assert events[-1]['result']['error'] == (
            'Gemini 需要登录：请点击右上角「浏览器」面板完成登录（支持直接操作或弹窗登录），完成后重试'
        )
        assert events[0]['event'] == 'auth_or_captcha_needed'
        assert events[0]['url'] == signin
    assert 'new' in fake_cdp.targets


@pytest.mark.parametrize('override', [None, 'http://127.0.0.1:9876/mcp'])
def test_main_uses_mcp_without_a_local_executable_or_with_an_explicit_override(hub, monkeypatch, override):
    monkeypatch.delenv('HARNESS_SESSION', raising=False)
    monkeypatch.delenv('HARNESS_SEAT', raising=False)
    if override:
        monkeypatch.setenv('HB_BROWSEROS_MCP', override)
    else:
        monkeypatch.delenv('HB_BROWSEROS_MCP', raising=False)
    monkeypatch.setattr(G.hub_browser.BrowserManager, 'detect_exe_info',
                        lambda self: {'kind': 'chrome'} if override else None)
    monkeypatch.setattr(sys, 'argv', [str(DRIVER)])
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(buffer=BytesIO(b'prompt')))
    calls = []

    def call(self, name, args, timeout):
        calls.append((self.url, name, args))
        raise G.Unavailable('MCP is offline')

    monkeypatch.setattr(G.Browser, '_call', call)
    with pytest.raises(SystemExit) as stop:
        G.main()
    assert stop.value.code == 2
    assert calls == [(override or G.CFG['mcp'], 'tabs', {'action': 'list'})]
