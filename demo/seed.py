#!/usr/bin/env python3
"""Seed demo sessions through the kernel's PUBLIC interfaces only (HTTP + the blackboard CLI used from inside turns).

    python demo/seed.py --scene orchestra|web|docx|xlsx|pptx|three|media|selftest|all --url http://127.0.0.1:N
    (honours HARNESS_HUB_DIR; without --url it reads HUB/server.json)

Real: sessions, entries, marks, seats, leases, lineage, forks, queues, locks, turns, probes, steps, blobs — all produced
by the kernel as in live use. Staged: the seats are driven by demo/actor.py (scripted, no model calls). To make the
roster read like a live one, the harness names are pointed at the actor *inside the hub being seeded only*
(HUB/adapters.json). It refuses to seed a hub that already holds non-demo sessions unless --force.

Kernel capabilities that are missing are probed and skipped; the last stdout line reports them:
    {"session": "<sid>", "query": "open=…", "sessions": {...}, "skipped": ["fork", ...], "caps": {...}}
All demo copy (titles, seat names, dialogue, decisions) lives in the data section below — never in the UI.
"""
import argparse
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ameharness import config, facade
from ameharness.contracts import BoardError, INFLIGHT

S = ROOT / 'samples'
ACTOR = [sys.executable, str(ROOT / 'demo' / 'actor.py')]
SKIPPED = []
CAPS = {}


def skip(what, why=''):
    if what not in SKIPPED:
        SKIPPED.append(what)
        print(f'seed: skipped {what}{": " + why if why else ""}', file=sys.stderr)


# ======================================================================================================================
# HTTP
class Http:
    def __init__(self, url):
        self.url = url.rstrip('/')

    def req(self, method, path, body=None, ok404=False):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
        r = urllib.request.Request(self.url + path, data=data, method=method,
                                   headers={'Content-Type': 'application/json'} if data is not None else {})
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8') or 'null')
        except urllib.error.HTTPError as e:
            try:
                j = json.loads(e.read().decode('utf-8') or 'null')
            except ValueError:
                j = None
            if ok404 or e.code in (404, 405, 409):
                return e.code, j
            raise SystemExit(f'seed: {method} {path} -> {e.code} {j}')

    def get(self, p, **k): return self.req('GET', p, **k)
    def post(self, p, b=None, **k): return self.req('POST', p, b if b is not None else {}, **k)
    def patch(self, p, b, **k): return self.req('PATCH', p, b, **k)


H = None


def sp(sid, path=''):
    return f'/api/sessions/{urllib.parse.quote(sid)}{path}'


def state(sid):
    return H.get(sp(sid, '/state'))[1]


def wait_idle(sid, timeout=120, allow_running=()):
    """Wait for turns to settle, except on seats listed in allow_running."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = state(sid)
        busy = [t for t in st.get('turns') or [] if t.get('status') in INFLIGHT and t.get('seat') not in allow_running]
        queued = [s['id'] for s in st.get('seats') or [] if (s.get('queue') or []) and s['id'] not in allow_running]
        if not busy and not queued:
            return st
        time.sleep(0.35)
    raise SystemExit(f'seed: {sid} did not go idle in {timeout}s')


def wait_turn(sid, seat, status=('running',), timeout=40, after=0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for t in state(sid).get('turns') or []:
            if t.get('seat') == seat and t.get('status') in status and int(str(t['id'])[2:] or 0) > after:
                return t
        time.sleep(0.25)
    return None


def wait_entry(sid, pred, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for e in H.get(sp(sid, '/log?after=0'))[1].get('entries') or []:
            if pred(e):
                return e
        time.sleep(0.3)
    return None


def find(sid, needle, kind=None):
    for e in reversed(H.get(sp(sid, '/log?after=0'))[1].get('entries') or []):
        if needle in (e.get('text') or '') and e.get('kind') != 'mark' and (kind is None or e.get('kind') == kind):
            return e
    raise SystemExit(f'seed: no entry containing {needle!r}')


def last_turn_no(sid):
    ts = state(sid).get('turns') or []
    return max([int(str(t['id'])[2:]) for t in ts] or [0])


# ======================================================================================================================
# hub preparation
def actor_adapters():
    new = [['--model', '{model}'], ['--effort', '{effort}'], '--session-id', '{new_handle}']
    resume = [['--model', '{model}'], ['--effort', '{effort}'], '--resume', '{handle}', '--fork-session', '--session-id', '{new_handle}']
    fork = [['--model', '{model}'], ['--effort', '{effort}'], '--resume', '{handle}', '--fork-session', '--session-id', '{new_handle}']
    access = {'read': {'args': [], 'lock': 'shared'}, 'write': {'args': []}, 'full': {'args': []}}
    one = {'exe': [ACTOR], 'new': new, 'resume': resume, 'fork': fork, 'access': access, 'handle': 'uuid', 'parser': 'claude-stream',
           'dispatch': {'access': {'read': ['local-read'], 'coord': ['local-read'], 'write': ['local-read', 'local-write'], 'full': ['local-read', 'local-write']}},
           'clear_env': [], 'timeout_sec': 900, 'model_discovery': None,
           # HUB/adapters.json merges over the kit's entry key by key: what only a real CLI does (read stdin while it
           # works, keep a session record, report running totals, be nudged after a denial) is switched off here, or
           # the scripted actor would inherit it — it reads its whole stdin before it starts, so open input would stall it
           'stdin_json': None, 'live_input': None, 'resume_partial': None, 'usage_cumulative': None,
           'session_log': None, 'denied_retry': None}
    # The lead seat's profile, as in kit/adapters.json: reads and calls the blackboard CLI, writes no workspace file,
    # so it takes no write lock. (HUB/adapters.json replaces `access` whole, so it has to be spelled out here — without
    # it the lead would run under an unknown profile, i.e. hold the exclusive lock its own workers are waiting for.)
    lead_access = {**access, 'coord': {'args': [], 'lock': 'shared'}}
    return {'claude': {**one, 'access': lead_access, 'cache_ttl_sec': 3600, 'ctx_window': 200000, 'models': ['fable', 'opus', 'sonnet'], 'efforts': ['low', 'medium', 'high', 'max']},
            'codex': {**one, 'cache_ttl_sec': 300, 'ctx_window': 400000, 'models': ['gpt-6.2-sol', 'gpt-6.2-astra'], 'efforts': ['low', 'medium', 'high']},
            'agy': {**one, 'cache_ttl_sec': 300, 'models': ['gemini-4-neon-high']}}


def hub_dir():
    return config.hub()


def write_scripts(sid, scripts, work):
    d = hub_dir() / 'demo' / sid
    d.mkdir(parents=True, exist_ok=True)
    for seat, calls in scripts.items():
        for call in calls:  # sample sources are absolute; destinations are workspace-relative
            for act in call.get('acts') or []:
                act['copy'] = [[str(S / a), str(work / b)] for a, b in act.get('copy') or []]
        (d / f'{seat}.json').write_text(json.dumps(calls, ensure_ascii=False), encoding='utf-8')


def make_session(sid, title, files):
    hub = hub_dir()
    work = hub.parent / f'{sid}-{uuid4().hex[:10]}'
    work.mkdir()

    def populate(directory):
        for src, dst in files:
            source, target = S / src, directory / dst
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copyfile(source, target)

    try:
        with facade.hub_pinned(hub):
            facade.create_session(title, work, sid=sid, populate=populate)
    except BoardError as error:
        if error.status == 409 and not any(work.iterdir()):
            work.rmdir()
        raise SystemExit(f'seed: create session {sid}: {error}') from error
    return sid, work


def add_seat(sid, seat):
    st, r = H.post(sp(sid, '/seats'), seat)
    if st >= 400:
        raise SystemExit(f'seed: add seat {seat["id"]}: {r}')


def say(sid, frm, to, text, **kw):
    st, r = H.post(sp(sid, '/say'), {'from': frm, 'to': to if isinstance(to, list) else [to], 'text': text, **kw})
    if st >= 400:
        raise SystemExit(f'seed: say {to}: {r}')
    return r


def pin(sid, text, frm='you'):
    H.post(sp(sid, '/entries'), {'kind': 'pin', 'from': frm, 'to': ['*'], 'text': text})


def mark(sid, needle, op, text='', kind=None, run=False):
    e = find(sid, needle, kind)
    H.post(sp(sid, '/mark'), {'re': e['seq'], 'op': op, 'text': text, 'run': run})


def U(i, cr, cw, o):
    return {'input': i, 'cache_read': cr, 'cache_write': cw, 'output': o}


def probe_caps(sid):
    st, _ = H.get(sp(sid, '/topology'), ok404=True)
    CAPS['topology'] = st == 200
    sess = (H.get(sp(sid, '/session'))[1] or {}).get('session', {})
    CAPS['auto'] = 'auto' in sess
    lst = H.get('/api/sessions')[1].get('sessions') or []
    CAPS['lifecycle'] = any('status' in s for s in lst)


# why a seat's lease was handed over (data: shown on the shift chain in the seat window)
RELEASE_REASONS = ['上下文快满，换新班', '说明书定稿，清空重来']

SEATS = {
    'fable': dict(label='Fable', harness='claude', model='fable', effort='high', scope='all', access='coord', mounts=['kit/lead.md', 'kit/harnesses.md']),
    'opus': dict(label='Opus', harness='claude', model='opus', effort='high'),
    'sol': dict(label='Sol', harness='codex', model='gpt-6.2-sol', effort='high'),
    'astra': dict(label='Astra', harness='codex', model='gpt-6.2-astra', effort='high', access='read'),
    'neon': dict(label='Neon', harness='agy', model='gemini-4-neon-high', effort='high', access='read'),
}


# ======================================================================================================================
# orchestra: one root (Fable) and its workers, with real lineage, a fork, a read-only reviewer, rotated leases,
# a held relay, a running turn streaming at capture time, a queue and a lock wait.
ORCH_TITLE = '导出向导改版 · 编排总台'
ORCH = {
    'fable': [
        dict(when={'text': '导出向导'}, think='页面归 Sol，文案说明书归 Opus；Sol 的方案再分叉一份做对照。',
             acts=[dict(tool='Bash', say='board seat sol', cli=['seat', 'sol', '--harness', 'codex', '--model', 'gpt-6.2-sol', '--effort', 'high', '--label', 'Sol']),
                   dict(tool='Bash', say='board run --seat sol', cli=['run', '--seat', 'sol', '--detach', '--text', '把导出向导的页面改成像素风：12 格进度条、状态行、可见值你定并逐条记 worklog。'])],
             text=['收到。页面交给 Sol，说明书交给 Opus；我先把 Sol 派出去了。'],
             reply='收到。页面交给 Sol，说明书交给 Opus；我先把 Sol 派出去了。\n\n'
                   '[ask] 进度条要不要显示剩余时间？现在只有格数。\n'
                   '[propose] 让 Opus 同步改说明书 => @opus: 按 Sol 定下的可见值，同步更新 report.docx 的操作步骤一节。',
             usage=U(1840, 0, 9120, 310)),
        dict(when={'from': 'sol', 'or_text': 'Sol 第一版好了'}, think='Sol 的第一版落地了。另开一个分叉做对照，再派只读席位复核。',
             acts=[dict(tool='Bash', say='board seat fork --seat sol --id astra', cli=['seat', 'fork', '--seat', 'sol', '--id', 'astra', '--label', 'Astra', '--model', 'gpt-6.2-astra'],
                        or_cli=['seat', 'astra', '--harness', 'codex', '--model', 'gpt-6.2-astra', '--effort', 'high', '--label', 'Astra']),
                   dict(tool='Bash', say='board run --seat astra', cli=['run', '--seat', 'astra', '--detach', '--text', '从 Sol 的方案分叉：做一版连续进度条的对照稿，放到 variant/。']),
                   dict(tool='Bash', say='board seat neon', cli=['seat', 'neon', '--harness', 'agy', '--model', 'gemini-4-neon-high', '--effort', 'high', '--label', 'Neon', '--access', 'read']),
                   dict(tool='Bash', say='board run --seat neon', cli=['run', '--seat', 'neon', '--detach', '--text', '只读复核 site/ 的按钮状态流转，列出走得到的非法状态。'])],
             reply='Sol 的第一版收到。Astra 从它分叉做连续进度条的对照稿，Neon 只读复核状态流转。',
             usage=U(420, 9900, 300, 260)),
        dict(when={'from': 'astra'}, reply='对照稿收到，两版并排放在舞台上了。', usage=U(380, 10200, 0, 120)),
        dict(when={'from': 'neon'}, reply='Neon 的复核收到，非法状态交给 Sol 一起修。', usage=U(380, 10300, 0, 110)),
        dict(when={'from': 'opus'}, reply='说明书第二版收到。', usage=U(360, 10400, 0, 90)),
        dict(when={'text': '再把完成态'}, think='完成态交给 Sol 接着做；说明书那边等它落地。',
             acts=[dict(tool='Bash', say='board run --seat sol', cli=['run', '--seat', 'sol', '--detach', '--text', '接上完成态：导出跑完后「完成」可用，日志区列出每一块的写入结果。'])],
             text=['好，完成态我让 Sol 接着做。', '它正在改 site/，改完我再请 Neon 复核一遍。'],
             hold=600, reply='好，完成态我让 Sol 接着做，它正在改 site/，改完我再请 Neon 复核一遍。', usage=U(510, 11800, 0, 300)),
    ],
    'sol': [
        dict(when={'text': '像素风'}, think='进度用 12 格块状，状态行放进度条下面。',
             acts=[dict(tool='Edit', say='site/style.css', copy=[['web/v2/style.css', 'site/style.css']]),
                   dict(tool='Edit', say='site/index.html', copy=[['web/v2/index.html', 'site/index.html'], ['web/v2/app.js', 'site/app.js']],
                        post=dict(kind='worklog', text='进度条用 12 格块状而不是连续条——老系统的安装向导都是一格一格跳的。',
                                  refs=[{'path': '@work/site/index.html', 'lens': 'desktop-web', 'locator': 'css:.progress', 'anchor': {'selector': '.progress', 'ox': 0.5, 'oy': 0.5}, 'excerpt': '进度'}]))],
             post=[], reply='进度条和状态行已落到页面上，第 2 版在舞台上。\n\n'
                             '[worklog] 「下一步」在最后一页改叫「导出」，免得以为后面还有一页。\n'
                             '[worklog] 状态行文案定为「正在写入第 N / 12 块…」，没用百分比。',
             usage=U(2210, 0, 14200, 890)),
        dict(when={'text': '完成态'}, think='完成按钮在导出跑完前保持灰色。',
             acts=[dict(tool='Edit', say='site/app.js', copy=[['web/v3/app.js', 'site/app.js']]),
                   dict(tool='Edit', say='site/index.html', copy=[['web/v3/index.html', 'site/index.html'], ['web/v3/style.css', 'site/style.css']],
                        post=dict(kind='worklog', text='「完成」在导出跑完之前保持灰色；规格没写快捷键，我给弹窗绑了 Esc。',
                                  refs=[{'path': '@work/site/index.html', 'lens': 'desktop-web', 'locator': 'css:#finish-btn', 'anchor': {'selector': '#finish-btn', 'ox': 0.5, 'oy': 0.5}, 'excerpt': '完成'}]))],
             hold=600, reply='完成态已接好。', usage=U(640, 15100, 0, 700)),
    ],
    'astra': [
        dict(think='同一个页面，换连续进度条做对照。',
             acts=[dict(tool='Edit', say='variant/index.html', copy=[['web/v2/index.html', 'variant/index.html'], ['web/v2/style.css', 'variant/style.css'], ['web/v2/app.js', 'variant/app.js']]),
                   dict(tool='Edit', say='variant/style.css', copy=[['web/v3/style.css', 'variant/style.css'], ['web/v3/index.html', 'variant/index.html']])],
             reply='对照稿在 variant/：连续进度条 + 百分比。\n\n[worklog] 对照稿保留百分比，方便和 12 格方案并排比较可读性。',
             usage=U(400, 12100, 0, 520)),
    ],
    'neon': [
        dict(reply='只读复核完毕：按钮状态能走到「导出中」时点「上一步」的非法状态。\n\n'
                   '[worklog] 我按页面实际可点的按钮推状态图，没有读规格里的流程图。\n'
                   '[pin] 导出进行中禁用「上一步」',
             acts=[dict(tool='Read', say='site/app.js'), dict(tool='Read', say='site/index.html',
                                                             post=dict(kind='ask', to=['you'], text='导出进行中按 Esc 要不要允许取消？现在是直接关窗。'))],
             usage=U(3320, 9870, 0, 420)),
        dict(when={'text': '再扫一眼'}, acts=[dict(tool='Read', say='site/index.html')],
             reply='完成按钮在导出跑完前仍可点，需要 Sol 修。\n\n[worklog] 只看了 index.html 的 disabled 属性，没跑脚本。', usage=U(500, 10100, 0, 200)),
    ],
    'opus': [
        dict(acts=[dict(tool='Bash', say='python build_doc.py --section steps', copy=[['docx/manuscript_v2.docx', 'report.docx']])],
             reply='说明书的操作步骤一节已按新的可见值改写。\n\n[worklog] 截图位留成灰框，等页面定稿再补，免得反复替换。',
             usage=U(620, 0, 14380, 1260)),
        dict(acts=[dict(tool='Bash', say='python build_doc.py --renumber')],
             reply='步骤编号统一成 1. 2. 3. 了。', usage=U(410, 15200, 0, 160)),
        dict(acts=[dict(tool='Bash', say='python build_doc.py --table steps', copy=[['docx/manuscript_v3.docx', 'report.docx']])],
             reply='步骤表改成三线表。\n\n[worklog] 删掉了旧版「期中分析」一段：和本说明书无关。',
             usage=U(480, 18340, 620, 410)),
        dict(when={'text': '页面定稿后'}, acts=[dict(tool='Bash', say='python build_doc.py --screens')], hold=600,
             reply='截图位已补。', usage=U(300, 9000, 0, 200)),
    ],
}


def seed_orchestra():
    sid, work = make_session('demo-orchestra', ORCH_TITLE, [('web/v1', 'site'), ('docx/manuscript_v1.docx', 'report.docx')])
    probe_caps(sid)
    # refs inside scripts point at the workspace
    for calls in ORCH.values():
        for c in calls:
            for a in c.get('acts') or []:
                for r in (a.get('post') or {}).get('refs') or []:
                    r['path'] = r['path'].replace('@work', str(work).replace('\\', '/'))
    write_scripts(sid, json.loads(json.dumps(ORCH)), work)
    add_seat(sid, {'id': 'fable', **SEATS['fable']})
    H.patch(sp(sid, '/session'), {'lead': 'fable', **({'auto': {'relay': True, 'max_hops': 8}} if CAPS['auto'] else {})})
    add_seat(sid, {'id': 'opus', **SEATS['opus']})
    pin(sid, '像素风复古窗口：方角、2px 紫线、硬投影')
    pin(sid, '可见文案由 Sol 定，Opus 的说明书跟着页面走')

    # 1) you -> fable; fable creates Sol with the CLI and dispatches it from inside its own turn (real lineage)
    say(sid, 'you', 'fable', '导出向导要改版：像素风、12 格进度条。页面和说明书一起动，你来分派。')
    wait_idle(sid, 120)
    if not CAPS['auto'] or not any(t.get('seat') == 'fable' and t.get('trigger_from') == 'sol' for t in state(sid).get('turns') or []):
        skip('relay', 'no automatic relay back to the dispatcher')
        # without §8.2 nobody wakes the root when Sol is done; the root's follow-up runs on the human's nudge
        H.post(sp(sid, '/seats/fable/run'), {'text': 'Sol 第一版好了，继续分派。'})
        wait_idle(sid, 120)
    wait_idle(sid, 120)
    if not any(s['id'] == 'astra' and s.get('forked_from') for s in state(sid).get('seats') or []):
        skip('fork', 'astra created without forked_from')

    # 2) Opus: two turns on the docx with lease rotations around them (history of shifts)
    say(sid, 'you', 'opus', '按 Sol 定下的可见值，同步更新 report.docx 的操作步骤一节。')
    wait_idle(sid, 90)
    say(sid, 'you', 'opus', '步骤编号统一成 1. 2. 3.')
    wait_idle(sid, 90)
    H.post(sp(sid, '/seats/opus/release'), {'reason': RELEASE_REASONS[0]})
    say(sid, 'you', 'opus', '步骤表改成三线表。')
    wait_idle(sid, 90)
    H.post(sp(sid, '/seats/opus/release'), {'reason': RELEASE_REASONS[1]})

    # 3) decisions: pin one, veto one (no redo here), leave the rest open
    mark(sid, '12 格块状', 'pin', kind='worklog')
    mark(sid, '截图位留成灰框', 'veto', text='截图位直接用当前页面截，不要灰框。', kind='worklog')

    # 5) live part: you -> fable (streams in chat, dispatches Sol live), Sol holds the workspace write lock while it
    #    edits; Opus is asked meanwhile (waits on the lock); two more notes to Sol queue up as envelopes.
    n0 = last_turn_no(sid)
    say(sid, 'you', 'fable', '再把完成态接上，日志区要列出每一块的写入结果。')
    if not wait_turn(sid, 'sol', ('running',), 30, after=n0):
        skip('live_dispatch', 'sol did not start')
    time.sleep(1.0)
    wait_entry(sid, lambda e: e.get('kind') == 'worklog' and '保持灰色' in (e.get('text') or ''), 25)
    say(sid, 'you', 'opus', '页面定稿后把说明书里的截图位补上。')
    if not wait_turn(sid, 'opus', ('queued', 'waiting_workspace'), 12, after=n0):
        skip('lock_wait', 'opus turn never showed queued or waiting_workspace')
    for text in ('顺手把日志区的字号调到 12px。', '完成后在状态行里写一句「已导出」。'):
        say(sid, 'you', 'sol', text)
    time.sleep(0.6)
    sol = next((s for s in state(sid).get('seats') or [] if s['id'] == 'sol'), {})
    if len(sol.get('queue') or []) < 2:
        skip('queue', 'sol.queue did not fill')
    # 6) a held relay while the root is still busy: pause auto relay, Neon (read-only, no lock) answers the root, the
    #    answer parks on its line; relay back on. The root has not run since, so the relay stays visibly parked.
    if CAPS['auto']:
        H.patch(sp(sid, '/session'), {'auto': {'relay': False, 'max_hops': 8}})
        n1 = last_turn_no(sid)
        say(sid, 'fable', 'neon', '页面定稿前再扫一眼完成按钮。')
        t0 = time.time()
        while time.time() - t0 < 60:
            ts = [t for t in state(sid).get('turns') or [] if t.get('seat') == 'neon' and int(str(t['id'])[2:]) > n1]
            if ts and all(t.get('status') not in INFLIGHT for t in ts):
                break
            time.sleep(0.3)
        H.patch(sp(sid, '/session'), {'auto': {'relay': True, 'max_hops': 8}})
        if not any('relay_held' in (t.get('signals') or []) for t in state(sid).get('turns') or []):
            skip('relay_held', 'no relay_held signal')
    else:
        skip('relay_held')
    time.sleep(0.8)
    return sid, {'open': str(work / 'site' / 'index.html').replace('\\', '/')}


def seed_side_sessions():
    """An ordinary active session and an archived one, so the cabinet has all three zones."""
    sid, work = make_session('demo-notes', '周报整理 · 表格清洗', [('xlsx/subgroup_v1.xlsx', 'weekly.xlsx')])
    write_scripts(sid, {'sol': [dict(acts=[dict(tool='Bash', say='python clean.py', copy=[['xlsx/subgroup_v2.xlsx', 'weekly.xlsx']])], reply='清洗完成。\n\n[worklog] 空值统一留空，不填 0。', usage=U(900, 0, 5000, 300))]}, work)
    add_seat(sid, {'id': 'fable', **SEATS['fable']})
    add_seat(sid, {'id': 'sol', **SEATS['sol']})
    H.patch(sp(sid, '/session'), {'lead': 'fable'})
    say(sid, 'you', 'sol', '把周报表格清洗一下。')
    wait_idle(sid, 60)
    sid2, work2 = make_session('demo-archive', '季度汇报 · 已交付', [('pptx/deck_v1.pptx', 'deck.pptx')])
    write_scripts(sid2, {'opus': [dict(acts=[dict(tool='Bash', say='python build_deck.py', copy=[['pptx/deck_v2.pptx', 'deck.pptx']])], reply='交付版已出。', usage=U(800, 0, 6000, 300))]}, work2)
    add_seat(sid2, {'id': 'fable', **SEATS['fable']})
    add_seat(sid2, {'id': 'opus', **SEATS['opus']})
    H.patch(sp(sid2, '/session'), {'lead': 'fable'})
    say(sid2, 'you', 'opus', '出交付版。')
    wait_idle(sid2, 60)
    st, r = H.post(f'/api/sessions/{sid2}/archive', {}, ok404=True)
    if st >= 400:
        skip('archive', f'{st}')


# ======================================================================================================================
# six artefact scenes (one per lens family). Beats: ('say', frm, to, text) · ('mark', needle, op) · ('note', to, text, ref)
SCENES = {
    'web': dict(
        report={"opus": "Opus 把进度条和状态行落到页面上了：12 格块状、最后一页按钮叫「导出」。", "sol": "Sol 接好了完成态，还绑了 Esc；它问失败时重试还是回滚，我来定。"},
        title='导出向导 · 复古桌面弹窗', files=[('web/v1', 'site')], open='site/index.html', seats=['fable', 'opus', 'sol'],
        pins=['像素风复古窗口：1px 硬边、无圆角', '所有可见文案由 Opus 定'],
        script={'fable': [dict(reply='Opus 先定进度条视觉，Sol 再接按钮状态。\n\n[propose] 完成后让 Sol 接完成态 => @sol: 接上完成态。', usage=U(1840, 0, 9120, 310))],
                'opus': [dict(acts=[dict(tool='Edit', say='site/style.css', copy=[['web/v2/style.css', 'site/style.css']]), dict(tool='Edit', say='site/index.html', copy=[['web/v2/index.html', 'site/index.html'], ['web/v2/app.js', 'site/app.js']])],
                              reply='进度条和状态行已经落到页面上。\n\n[worklog] 进度条用 12 格块状。\n[worklog] 「下一步」在最后一页改叫「导出」。', usage=U(620, 0, 14380, 1260))],
                'sol': [dict(acts=[dict(tool='Edit', say='site/app.js', copy=[['web/v3/app.js', 'site/app.js']]), dict(tool='Edit', say='site/index.html', copy=[['web/v3/index.html', 'site/index.html'], ['web/v3/style.css', 'site/style.css']])],
                             reply='完成态已接好。\n\n[worklog] 给弹窗绑了 Esc。\n[ask] 导出失败时停在当前块重试，还是整体回滚？', usage=U(2210, 11648, 0, 890))]},
        beats=[('say', 'you', 'fable', '做个复古桌面风的导出向导弹窗，要有进度条。'), ('say', 'fable', 'opus', '给导出向导加进度条和状态行。'),
               ('say', 'fable', 'sol', '接「下一步 → 导出 → 完成」的按钮状态。'), ('mark', '12 格块状', 'pin')]),
    'docx': dict(
        report={"sol": "Sol 重跑完了：摘要与 Results 已更新，敏感性分析剔了 37 例，竞争风险用 Fine–Gray。"},
        title='HFpEF 亚组分析稿件 · Results 更新', files=[('docx/manuscript_v1.docx', 'manuscript.docx')], open='manuscript.docx', seats=['fable', 'sol', 'astra'],
        pins=['HR 与 95% CI 保留两位小数，P 值三位有效数字'],
        script={'fable': [dict(reply='Sol 重跑模型并改摘要与 Results。', usage=U(2010, 0, 9480, 280))],
                'sol': [dict(acts=[dict(tool='Bash', say='python update_manuscript.py --sections abstract,results', copy=[['docx/manuscript_v2.docx', 'manuscript.docx']])],
                             reply='摘要和 Results 已更新。\n\n[worklog] 敏感性分析剔除随访不足 30 天的 37 例。\n[worklog] 竞争风险用 Fine–Gray 模型。', usage=U(2630, 0, 16210, 1540)),
                        dict(acts=[dict(tool='Bash', say='python update_manuscript.py --table1 three-line', copy=[['docx/manuscript_v3.docx', 'manuscript.docx']])],
                             reply='表 1 已重排为三线表。\n\n[worklog] 删除了 1.2 节末尾的期中分析一段。', usage=U(480, 18340, 620, 410))]},
        beats=[('say', 'you', 'fable', '数据库截止日更新了，重跑后更新稿件。'), ('say', 'fable', 'sol', '重跑并回写摘要与 Results。'), ('mark', 'Fine–Gray', 'pin'), ('say', 'you', 'sol', '表 1 改成三线表。')]),
    'xlsx': dict(
        report={"sol": "质疑单处理完：更正 4 格、补录 1 例；汇总公式已重算。", "astra": "Astra 核对过：各亚组 N 之和与原始数据一致。"},
        title='亚组汇总工作簿 · 数据清洗', files=[('xlsx/subgroup_v1.xlsx', 'subgroup.xlsx')], open='subgroup.xlsx', seats=['fable', 'sol', 'astra'],
        pins=['汇总表里的数字必须是公式'],
        script={'fable': [dict(reply='Sol 按质疑单更正，Astra 随后只读核对。', usage=U(1920, 0, 9310, 260))],
                'sol': [dict(acts=[dict(tool='Bash', say='python clean.py --queries DQ-2026-11.csv', copy=[['xlsx/subgroup_v2.xlsx', 'subgroup.xlsx']])], reply='质疑单已处理。\n\n[worklog] 第 61 行的 NT-proBNP 清空而不是改值。', usage=U(2380, 0, 15120, 760)),
                        dict(acts=[dict(tool='Bash', say='python sensitivity.py', copy=[['xlsx/subgroup_v3.xlsx', 'subgroup.xlsx']])], reply='已新增敏感性分析 Sheet。\n\n[worklog] 敏感性分析单独放一个新 Sheet。', usage=U(510, 17880, 540, 380))],
                'astra': [dict(reply='只读核对完毕：N 之和一致。\n\n[worklog] 按不含表头的数据行计数。', usage=U(3320, 9870, 0, 420))]},
        beats=[('say', 'you', 'fable', '按 11 月质疑单更正原始数据。'), ('say', 'fable', 'sol', '按质疑单更正。'), ('say', 'fable', 'astra', '只读核对 N 之和。'), ('say', 'you', 'sol', '加一张敏感性分析的表。')]),
    'pptx': dict(
        report={"opus": "要点页压到 3 条，亚组表只强调糖尿病一行。", "sol": "事件率页已加，数字从工作簿读。"},
        title='中期汇报幻灯片 · 指导委员会版', files=[('pptx/deck_v1.pptx', 'deck.pptx')], open='deck.pptx', seats=['fable', 'opus', 'sol'],
        pins=['每页一个结论，标题就是结论'],
        script={'fable': [dict(reply='Opus 改叙事，Sol 补事件率页。', usage=U(1760, 0, 9050, 240))],
                'opus': [dict(acts=[dict(tool='Bash', say='python build_deck.py --revise', copy=[['pptx/deck_v2.pptx', 'deck.pptx']])], reply='要点页和亚组页已改。\n\n[worklog] 要点页从 5 条压到 3 条。', usage=U(590, 0, 13940, 980))],
                'sol': [dict(acts=[dict(tool='Bash', say='python build_deck.py --add event-rates', copy=[['pptx/deck_v3.pptx', 'deck.pptx']])], reply='已新增事件率页。\n\n[worklog] 事件率保留一位小数。', usage=U(2140, 10230, 0, 520))]},
        beats=[('say', 'you', 'fable', '改成给指导委员会看的版本。'), ('say', 'fable', 'opus', '每页标题就是结论。'), ('say', 'fable', 'sol', '加一页事件率。')]),
    'three': dict(
        report={"sol": "家具摆好了，沙发靠背朝里墙。", "opus": "灯光材质定了：暖色落地灯 + 冷色平行光。"},
        title='客厅场景 · 低多边形搭建', files=[('three/room_v1.scene.js', 'room.scene.js'), ('three/chair.glb', 'assets/chair.glb'), ('three/vase.obj', 'assets/vase.obj')],
        open='room.scene.js', seats=['fable', 'opus', 'sol'], pins=['低多边形卡通风，纯色不贴图'],
        script={'fable': [dict(reply='分四步搭，Sol 管几何，Opus 管灯光材质。', usage=U(1690, 0, 8970, 190))],
                'sol': [dict(acts=[dict(tool='Edit', say='room.scene.js', copy=[['three/room_v2.scene.js', 'room.scene.js']])], reply='家具已摆进去。\n\n[worklog] 沙发靠背朝里墙摆。', usage=U(2260, 0, 14870, 830))],
                'opus': [dict(acts=[dict(tool='Edit', say='room.scene.js', copy=[['three/room_v3.scene.js', 'room.scene.js']]), dict(tool='Edit', say='room.scene.js', copy=[['three/room_v4.scene.js', 'room.scene.js']])],
                              reply='灯光和材质定了。\n\n[worklog] 落地灯用暖色点光。', usage=U(640, 15210, 880, 1120))]},
        beats=[('say', 'you', 'fable', '搭一个低多边形的客厅。'), ('say', 'fable', 'sol', '摆家具。'), ('say', 'fable', 'opus', '定灯光和材质。')]),
    'media': dict(
        report={"sol": "森林图和统计表已由新脚本重出，配色换成青绿 / 橙褐。"},
        title='森林图与分析脚本 · 审稿意见修改', files=[('media/forest_v1.png', 'figures/forest.png'), ('media/cox_subgroups_v1.py', 'cox_subgroups.py'), ('media/interim_tables_v1.pdf', 'tables/interim_tables.pdf')],
        open='figures/forest.png', seats=['fable', 'sol'], pins=['配色须色盲友好'],
        script={'fable': [dict(reply='Sol 先改脚本，再由脚本重出森林图。', usage=U(1810, 0, 9200, 210))],
                'sol': [dict(acts=[dict(tool='Edit', say='cox_subgroups.py', copy=[['media/cox_subgroups_v2.py', 'cox_subgroups.py']]), dict(tool='Bash', say='python cox_subgroups.py --plot', copy=[['media/forest_v2.png', 'figures/forest.png']]),
                                   dict(tool='Bash', say='python cox_subgroups.py --tables', copy=[['media/interim_tables_v2.pdf', 'tables/interim_tables.pdf']])],
                             reply='森林图与统计表已重出。\n\n[worklog] 亚组用青绿色、总体效应用橙褐色。\n[ask] 图标题里的「（中期）」要不要去掉？', usage=U(2470, 0, 15640, 1010))]},
        beats=[('say', 'you', 'fable', '森林图加交互作用 P 值，配色改成色盲友好的。'), ('say', 'fable', 'sol', '改脚本并重出图表。')]),
}


def seed_scene(name):
    sc = SCENES[name]
    sid, work = make_session(f'demo-{name}', sc['title'], sc['files'])
    script = json.loads(json.dumps(sc['script']))
    # a worker's reply relays back to the root; the kernel addresses that relay turn's reply to whoever asked the root
    for worker, text in (sc.get('report') or {}).items():
        script.setdefault(sc['seats'][0], []).append(dict(when={'from': worker}, reply=text, usage=U(300, 9000, 0, 60)))
    write_scripts(sid, script, work)
    for seat in sc['seats']:
        add_seat(sid, {'id': seat, **SEATS[seat]})
    H.patch(sp(sid, '/session'), {'lead': sc['seats'][0]})
    for text in sc['pins']:
        pin(sid, text)
    for beat in sc['beats']:
        if beat[0] == 'say':
            _, frm, to, text = beat
            say(sid, frm, to, text)
            wait_idle(sid, 120)
        elif beat[0] == 'mark':
            mark(sid, beat[1], beat[2], kind='worklog')
    return sid, {'open': str(work / sc['open']).replace('\\', '/')}


def seed_selftest():
    sid, work = make_session('demo-selftest', '自测会话', [('web/v1', 'site')])
    write_scripts(sid, {
        'fable': [dict(when={'text': 'selftest one'}, acts=[dict(tool='Bash', say='board post', post=dict(kind='worklog', text='自测：回合中途冒出的决策。'))],
                       text=['正在处理，', '马上好。'], hold=6, reply='处理完毕。', usage=U(500, 0, 3000, 100)),
                  dict(acts=[dict(tool='Read', say='site/index.html')], hold=2, reply='第二条也处理了。', usage=U(300, 3000, 0, 80)),
                  dict(when={'text': 'selftest relay'}, acts=[dict(tool='Bash', say='board run --seat sol', cli=['run', '--seat', 'sol', '--detach', '--text', '接力自测：把标题改一下。'])],
                       reply='已派给 Sol。', usage=U(300, 3000, 0, 60)),
                  dict(reply='好的。', usage=U(300, 3000, 0, 50)), dict(reply='好的。', usage=U(300, 3000, 0, 50)), dict(reply='好的。', usage=U(300, 3000, 0, 50))],
        'sol': [dict(acts=[dict(tool='Edit', say='site/index.html', copy=[['web/v2/index.html', 'site/index.html']])], reply='改好了。', usage=U(500, 0, 3000, 100)),
                dict(when={'text': '接力自测'}, reply='标题改好了。', usage=U(300, 3000, 0, 60))],
    }, work)
    add_seat(sid, {'id': 'fable', **SEATS['fable']})
    add_seat(sid, {'id': 'sol', **SEATS['sol']})
    # this board exercises decisions that wait for someone (the mid-turn badge, setting one as consensus), so no seat
    # acts for the session here: the lead's own decisions are not settled for it (session `act`, kit defaults `act`)
    H.patch(sp(sid, '/session'), {'lead': 'fable', 'act': {'seats': []}})
    say(sid, 'you', 'sol', '先改一版页面。')
    wait_idle(sid, 60)
    sid2, _ = make_session('demo-selftest-b', '待销毁的会话', [('web/v1', 'site')])
    add_seat(sid2, {'id': 'fable', **SEATS['fable']})
    return sid, {'open': str(work / 'site' / 'index.html').replace('\\', '/')}


def main():
    global H
    sys.stdout.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--scene', default='all')
    ap.add_argument('--url')
    ap.add_argument('--force', action='store_true')
    a = ap.parse_args()
    url = a.url
    if not url:
        info = json.loads((hub_dir() / 'server.json').read_text(encoding='utf-8'))
        url = info.get('url') or f'http://127.0.0.1:{info["port"]}'
    H = Http(url)
    status, health = H.get('/api/health')
    hub = hub_dir()
    remote_hub = health.get('hub') if status == 200 and isinstance(health, dict) and health.get('ok') else None
    if not isinstance(remote_hub, str) or not remote_hub or facade.path_key(remote_hub) != facade.path_key(hub):
        raise SystemExit(f'seed: hub mismatch (server {remote_hub!r}, local {str(hub)!r})')
    if not os.environ.get('HARNESS_HUB_DIR') and not a.force:
        raise SystemExit('seed: set HARNESS_HUB_DIR to a scratch hub (or --force)')
    with facade.hub_pinned(hub):
        real = [s['id'] for s in facade.list_sessions() if not s['id'].startswith('demo-')]
    if real and not a.force:
        raise SystemExit(f'seed: refusing to stage demo adapters next to real sessions: {real[:5]}')
    hub.mkdir(parents=True, exist_ok=True)
    (hub / 'adapters.json').write_text(json.dumps(actor_adapters(), ensure_ascii=False, indent=1), encoding='utf-8')
    os.environ.setdefault('DEMO_PACE', '0.9')
    # the scripted actor speaks prose for every seat: no seat of a demo hub reports by receipt (ARCHITECTURE 8.20)
    demo_defaults = {'receipt': {'harnesses': []}}
    (hub / 'defaults.json').write_text(json.dumps(demo_defaults), encoding='utf-8')
    names = ['orchestra', *SCENES] if a.scene == 'all' else [a.scene]
    done = {}
    for n in names:
        if n == 'orchestra':
            seed_side_sessions()
            sid, q = seed_orchestra()
        elif n == 'selftest':
            # keep no inline copy of files over 1 KB in this scratch hub, so the page's baseline is genuinely not
            # stored and reviewing that step must show the "nothing kept" picture (HUB/defaults.json deep-merges)
            (hub / 'defaults.json').write_text(json.dumps({**demo_defaults, 'probe': {'inline_bytes': 1000}}),
                                               encoding='utf-8')
            sid, q = seed_selftest()
        elif n in SCENES:
            sid, q = seed_scene(n)
        else:
            raise SystemExit(f'seed: unknown scene {n!r}')
        done[n] = {'session': sid, 'query': urllib.parse.urlencode(q)}
        print(f'seeded {n}: {sid}', file=sys.stderr)
    first = done[names[0]]
    notes = []
    for f in (hub / 'demo').glob('*/notes.txt'):
        notes += f.read_text(encoding='utf-8').splitlines()
    print(json.dumps({'session': first['session'], 'query': first['query'], 'sessions': done, 'skipped': SKIPPED, 'caps': CAPS, 'actor_notes': notes[-20:]}, ensure_ascii=False))


if __name__ == '__main__':
    main()
