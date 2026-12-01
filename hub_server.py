#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_server.py — thin HTTP + SSE facade over board.py (ARCHITECTURE.md §4).  No business logic lives here:
every route translates to one board.* call.  Bound to 127.0.0.1 only; Host must be loopback; writes with a
foreign Origin are refused, and a write that carries an Origin at all (= it comes from a browser page) must also
carry this process's handshake token, which only the top-level workbench document is ever given."""
from __future__ import annotations

import contextlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import board as B

LOOPBACK = {'127.0.0.1', 'localhost', '::1', '[::1]'}
WRITE_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}
def _load_token() -> str:
    """One handshake token per data folder, kept across restarts (HUB/.hb_token), so a workbench window left open
    keeps working when the server is restarted. Keeping it is no weaker than minting one per start: local callers
    never need it (they send no Origin) and a page from another origin cannot read the file."""
    with contextlib.suppress(OSError):
        p = B.hub() / '.hb_token'
        old = p.read_text(encoding='ascii').strip() if p.is_file() else ''
        if len(old) >= 32:
            return old
        tok = secrets.token_urlsafe(32)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(tok, encoding='ascii')
        return tok
    return secrets.token_urlsafe(32)


TOKEN = _load_token()  # handed out only inside the top-level index page
TOKEN_HEADER = 'X-HB-Token'
TOKEN_META = 'hb-token'
BODY_LIMIT = 4 << 20        # JSON bodies
UPLOAD_LIMIT = 128 << 20    # raw bytes of POST …/uploads
BODY_TIMEOUT = 30.0         # seconds a client gets to deliver the body it announced
MIME = {
    '.html': 'text/html; charset=utf-8', '.htm': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
    '.mjs': 'text/javascript; charset=utf-8', '.cjs': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8', '.json': 'application/json; charset=utf-8', '.map': 'application/json',
    '.wasm': 'application/wasm', '.svg': 'image/svg+xml', '.png': 'image/png', '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp', '.avif': 'image/avif', '.ico': 'image/x-icon',
    '.bmp': 'image/bmp', '.glb': 'model/gltf-binary', '.gltf': 'model/gltf+json', '.obj': 'text/plain; charset=utf-8',
    '.stl': 'model/stl', '.pdf': 'application/pdf', '.csv': 'text/csv; charset=utf-8',
    '.tsv': 'text/tab-separated-values; charset=utf-8', '.txt': 'text/plain; charset=utf-8',
    '.md': 'text/markdown; charset=utf-8', '.py': 'text/plain; charset=utf-8', '.r': 'text/plain; charset=utf-8',
    '.log': 'text/plain; charset=utf-8', '.xml': 'application/xml', '.woff': 'font/woff', '.woff2': 'font/woff2',
    '.ttf': 'font/ttf', '.otf': 'font/otf', '.mp4': 'video/mp4', '.webm': 'video/webm', '.mp3': 'audio/mpeg',
    '.wav': 'audio/wav', '.ogg': 'audio/ogg',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.zip': 'application/zip', '.bcmap': 'application/octet-stream', '.pfb': 'application/octet-stream',
}


def mime_for(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    return MIME.get(ext) or mimetypes.guess_type(name)[0] or 'application/octet-stream'


_ADAPTER_CACHE = (None, None)
_ADAPTER_LOCK = threading.Lock()


def _adapters_cached():
    global _ADAPTER_CACHE
    with _ADAPTER_LOCK:
        signature = []
        for root in (B.ROOT / 'kit', B.hub()):
            for name in ('adapters.json', 'defaults.json'):
                path = root / name
                try:
                    stamp = path.stat().st_mtime_ns
                except OSError:
                    stamp = None
                signature.append((path, stamp))
        if _ADAPTER_CACHE[0] != signature:
            _ADAPTER_CACHE = signature, B.load_adapters()
        return _ADAPTER_CACHE[1]


class Handler(BaseHTTPRequestHandler):
    server_version = 'harness-board'
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):  # quiet: stdout's first line is the machine-readable handshake
        pass

    # ---- plumbing
    def _host_ok(self) -> bool:
        # DNS-rebinding guard: a page on evil.example resolving to 127.0.0.1 still sends Host: evil.example
        host = (self.headers.get('Host') or '').strip().lower()
        name = host.split(']')[0] + ']' if host.startswith('[') else host.split(':')[0]
        return name in LOOPBACK

    def _origin_ok(self) -> bool:
        origin = self.headers.get('Origin')
        if origin is None:
            return True
        port = self.server.server_address[1]
        return origin in {f'http://{h}:{port}' for h in ('127.0.0.1', 'localhost', '[::1]')}

    def _token_ok(self) -> bool:
        """A request that carries an Origin was made by a page in a browser: it must present the handshake token.
        Local callers that send no Origin (CLI, scripts, other tools) are not asked for one."""
        if self.headers.get('Origin') is None:
            return True
        return hmac.compare_digest((self.headers.get(TOKEN_HEADER) or '').encode('utf-8', 'replace'),
                                   TOKEN.encode('utf-8'))

    def _send(self, code, body: bytes, ctype, extra=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        if self.close_connection:
            self.send_header('Connection', 'close')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

    def _read_body(self, limit=None) -> None:
        """Consume the whole request body before routing.  A route that ignores its body (e.g. POST /unarchive
        with `{}`) must not leave those bytes on a keep-alive connection: they would prefix the next request line
        (`{}GET /api/sessions …` -> 501).  A body we cannot frame, that is larger than the route allows, or that
        stops short of its announced length is an error (411 / 400 / 413 / 408) and closes the connection — the
        request is never routed with an empty body in its place."""
        self._body_bytes = b''

        def refuse(msg, status):
            self.close_connection = True
            raise B.BoardError(msg, status)

        if (self.headers.get('Transfer-Encoding') or '').strip().lower() not in ('', 'identity'):
            refuse('Content-Length required (chunked request bodies are not supported)', 411)
        lens = {v.strip() for v in self.headers.get_all('Content-Length') or []}
        if not lens:
            return
        if len(lens) > 1:
            refuse('conflicting Content-Length headers', 400)
        raw = lens.pop()
        if not raw.isdigit():
            refuse('bad Content-Length', 400)
        n = int(raw)
        if limit is None:
            limit = UPLOAD_LIMIT if urlsplit(self.path).path.endswith('/uploads') else BODY_LIMIT
        if n > limit:
            refuse(f'request body too large ({n} > {limit} bytes)', 413)
        if n > 0:
            self.connection.settimeout(BODY_TIMEOUT)
            try:
                data = self.rfile.read(n)
            except OSError:  # timed out or reset mid-body
                refuse('request body was not delivered in time', 408)
            finally:
                with contextlib.suppress(OSError):
                    self.connection.settimeout(None)
            if len(data) < n:
                refuse('truncated request body', 400)
            self._body_bytes = data

    def _discard_body(self) -> None:
        """Before refusing a request unread: swallow a small body so the connection stays usable, else close it."""
        try:
            self._read_body(limit=65536)
        except B.BoardError:
            self.close_connection = True
        self._body_bytes = b''

    def _raw(self) -> bytes:
        return getattr(self, '_body_bytes', b'')

    def _body(self):
        raw = self._raw()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode('utf-8-sig'))
        except ValueError:
            if (self.headers.get('Content-Type') or '').startswith('text/'):
                return {'text': raw.decode('utf-8', 'replace')}
            raise B.BoardError('body is not JSON')

    def _file(self, path: str, name: str = None, cache='no-cache'):
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        m = re.match(r'^bytes=(\d*)-(\d*)$', (self.headers.get('Range') or '').strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{size}')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header('Content-Type', mime_for(name or path))
        self.send_header('Content-Length', str(end - start + 1 if size else 0))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', cache)
        if code == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.end_headers()
        if self.command == 'HEAD' or not size:
            return
        with open(path, 'rb') as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def _static(self, base: Path, rel: str):
        p = (base / (rel or 'index.html')).resolve()
        if not B.under(p, base) or not p.is_file():
            raise B.BoardError('not found', 404)
        self._file(str(p))

    # ---- verbs
    def do_GET(self):
        self._dispatch('GET')

    def do_HEAD(self):
        self._dispatch('GET')

    def do_POST(self):
        self._dispatch('POST')

    def do_PUT(self):
        self._dispatch('PUT')

    def do_PATCH(self):
        self._dispatch('PATCH')

    def do_DELETE(self):
        self._dispatch('DELETE')

    def _dispatch(self, method):
        try:
            # who is asking is settled from the headers alone, before a single body byte is read
            refusal = None
            if not self._host_ok():
                refusal = 'host not allowed'
            elif method in WRITE_METHODS and not self._origin_ok():
                refusal = 'cross-origin write refused'
            elif method in WRITE_METHODS and not self._token_ok():
                refusal = 'missing or wrong handshake token'
            if refusal:
                self._discard_body()
                raise B.BoardError(refusal, 403)
            self._read_body()
            with B.hub_pinned():  # one data root for the whole request, whatever a hub switch does meanwhile
                if method in WRITE_METHODS and urlsplit(self.path).path != '/api/hub':
                    with B.HUB_GATE.shared():
                        self._route(method)
                else:
                    self._route(method)
        except B.BoardError as ex:
            self._json({'ok': False, 'error': str(ex), **ex.extra}, ex.status)
        except (ConnectionError, BrokenPipeError):
            self.close_connection = True
        except Exception as ex:  # report, keep serving
            try:
                self._json({'ok': False, 'error': repr(ex)}, 500)
            except OSError:
                self.close_connection = True

    def _route(self, method):
        u = urlsplit(self.path)
        raw, q = u.path, {k: v[-1] for k, v in parse_qs(u.query).items()}
        path = unquote(raw)
        if path == '/api/health':
            return self._json({'ok': True, 'pid': os.getpid(), 'hub': str(B.hub()),
                               'hub_epoch': self.server.hub_epoch, 'port': self.server.server_address[1]})
        if path == '/api/hub':
            if method == 'GET':
                return self._json({'ok': True, **B.hub_info()})
            if method == 'POST':
                b = self._body()
                res = B.set_hub_dir(b.get('hub_dir'), bool(b.get('migrate')))
                old_hub, new_hub = Path(res['previous']), Path(res['hub'])
                if B.path_key(old_hub) != B.path_key(new_hub):
                    # every event stream still reading the old root ends now; its client reconnects onto the new one
                    self.server.hub_epoch += 1
                    cur = B.read_json(old_hub / 'server.json', {}) or {}
                    if cur.get('pid') == os.getpid():
                        B.write_json_atomic(new_hub / 'server.json', cur)
                        try:
                            os.remove(old_hub / 'server.json')
                        except OSError:
                            pass
                return self._json({'ok': True, **res})
        if path == '/api/kit' and method == 'GET':
            return self._json({'ok': True, **B.kit_list()})
        if path == '/api/sessions':
            if method == 'GET':
                return self._json({'ok': True, 'sessions': B.list_sessions()})
            if method == 'POST':
                b = self._body()
                return self._json({'ok': True, 'session': B.create_session(b.get('title') or '', b.get('cwd'),
                                                                            b.get('roots'), b.get('id'),
                                                                            background=True)})
        m = re.match(r'^/api/sessions/([^/]+)(/.*)?$', path)
        if m:
            return self._session(method, m.group(1), m.group(2) or '', q)
        if path == '/api/adapters' and method == 'GET':
            refresh = str(q.get('refresh') or '').lower() in ('1', 'true', 'yes')
            return self._json({'ok': True, 'adapters': B.adapters_public(refresh=refresh)})
        if path == '/api/lenses' and method == 'GET':
            rev, lenses = B.lenses_scan(q.get('session') or None)
            return self._json({'ok': True, 'rev': rev, 'lenses': lenses})
        m = re.match(r'^/(?:api/)?kit/([^/]+)$', path)
        if m:
            if method == 'GET':
                return self._json({'ok': True, **B.kit_read(m.group(1))})
            if method == 'PUT' and path.startswith('/api/'):
                b = self._body()
                return self._json({'ok': True, **B.kit_write(m.group(1), b.get('text', ''))})
        m = re.match(r'^/fs/([^/]+)/([^/]+)/(.+)$', raw)
        if m and method == 'GET':
            sid, step, p = unquote(m.group(1)), unquote(m.group(2)), unquote(m.group(3))
            src = B.fs_locate(sid, step, p)
            return self._file(src, name=p, cache='no-cache' if step == 'live' else 'private, max-age=86400')
        if path.startswith('/lenses/') and method == 'GET':
            return self._file(B.lens_locate(path[len('/lenses/'):]))
        if method == 'GET' and path in ('/', '/index.html'):
            return self._index()
        if method == 'GET' and path.startswith('/ui/'):
            return self._static(B.ROOT / 'ui', path[4:])
        raise B.BoardError('not found', 404)

    def _index(self):
        """The workbench page.  Only a top-level document navigation gets the handshake token written into it; a
        script fetch or a frame load of the same URL (which is how embedded content could ask) gets the plain page.
        Nothing under /fs/ or /lenses/ ever carries it."""
        html = (B.ROOT / 'ui' / 'index.html').read_bytes()
        dest = (self.headers.get('Sec-Fetch-Dest') or '').strip().lower()
        if dest in ('', 'document'):
            tag = f'<meta name="{TOKEN_META}" content="{TOKEN}">'.encode('utf-8')
            html = html.replace(b'<head>', b'<head>\n' + tag, 1)
        self._send(200, html, 'text/html; charset=utf-8')

    def _session(self, method, sid, rest, q):
        B.sdir(sid)
        J = self._json
        if rest in ('', '/') and method == 'DELETE':
            return J({'ok': True, **B.delete_session(sid, q.get('confirm'))})
        rest = rest if rest not in ('', '/') else '/state'
        if rest == '/archive' and method == 'POST':
            return J({'ok': True, 'session': B.archive_session(sid, bool(self._body().get('stop')))})
        if rest == '/unarchive' and method == 'POST':
            return J({'ok': True, 'session': B.unarchive_session(sid)})
        if rest == '/stop' and method == 'POST':
            return J({'ok': True, **B.stop_all(sid, bool(self._body().get('clear_queues')))})
        if rest == '/topology' and method == 'GET':
            return J({'ok': True, **B.topology(sid)})
        if rest == '/uploads' and method == 'POST':
            return J({'ok': True, **B.upload(sid, q.get('name') or 'upload', self._raw())})
        if rest == '/events' and method == 'GET':
            return self._sse(sid, q.get('after') or self.headers.get('Last-Event-ID'))
        if rest == '/state' and method == 'GET':
            return J({'ok': True, **B.get_state(sid)})
        if rest == '/session':
            if method == 'GET':
                return J({'ok': True, 'session': B.load_session(sid)})
            if method == 'PATCH':
                return J({'ok': True, 'session': B.patch_session(sid, self._body())})
        if rest == '/log' and method == 'GET':
            return J({'ok': True, 'entries': B.get_log(sid, q.get('after') or 0, q.get('limit'))})
        if method == 'POST' and rest in ('/entries', '/say', '/mark'):
            b = self._body()
            if rest == '/entries':
                return J({'ok': True, 'entry': B.post_entry(sid, b)})
            if rest == '/say':
                return J({'ok': True, **B.say(sid, {**b, 'detach': True})})
            return J({'ok': True, **B.mark(sid, {**b, 'detach': True})})
        if rest == '/seats':
            if method == 'GET':
                return J({'ok': True, 'seats': B.get_state(sid)['seats']})
            if method == 'POST':
                body = self._body()
                if not isinstance(body, dict):
                    raise B.BoardError('seat body must be a JSON object')
                return J({'ok': True, 'seat': B.add_seat(sid, body)})
        m = re.match(r'^/seats/([^/]+)(?:/(run|stop|release|preview|fork|queue|worktree(?:/merge)?))?$', rest)
        if m:
            seat, act = m.group(1), m.group(2)
            if act == 'queue' and method == 'DELETE':
                return J({'ok': True, **B.clear_queue(sid, seat)})
            if act is None and method == 'PATCH':
                return J({'ok': True, 'seat': B.patch_seat(sid, seat, self._body())})
            if act is None and method == 'DELETE':
                force = q.get('force') in ('1', 'true') if q.get('safe') in ('1', 'true') \
                    else q.get('force') not in ('0', 'false')
                return J({'ok': True, **B.delete_seat(sid, seat, force=force)})
            if act is None and method == 'GET':
                return J({'ok': True, 'seat': B.get_seat(sid, seat)})
            if act == 'worktree' and method == 'GET':
                return J({'ok': True, **B.worktree_status(sid, seat)})
            if act == 'preview' and method == 'GET':
                return J({'ok': True, **B.preview(sid, seat, q.get('text'), q.get('fresh') in ('1', 'true'))})
            if method == 'POST':
                b = self._body()
                if act == 'worktree/merge':
                    return J({'ok': True, **B.worktree_merge(sid, seat)})
                if act == 'run':
                    trigger = b.get('trigger')
                    if trigger is not None and (type(trigger) is not int or not any(
                            e['seq'] == trigger and seat in (e.get('to') or []) for e in B.load_entries(sid))):
                        raise B.BoardError('trigger must address this seat', 400)
                    t = B.start_turn(sid, seat, text=b.get('text'), model=b.get('model'), effort=b.get('effort'),
                                     fresh=bool(b.get('fresh')), refs=b.get('refs'), detach=True,
                                     timeout=b.get('timeout_sec'), re_=b.get('re'), trigger=trigger,
                                     allow_prose=bool(b.get('allow_prose')))
                    return J({'ok': True, **t, 'turn': None} if t.get('queued') else {'ok': True, 'turn': t})
                if act == 'fork':
                    return J({'ok': True, 'seat': B.fork_seat(sid, seat, b)})
                if act == 'stop':
                    return J({'ok': True, **B.stop(sid, seat, b.get('turn'))})
                if act == 'release':
                    return J({'ok': True, 'seat': B.release(sid, seat, b.get('reason') or 'manual')})
        if rest == '/steps':
            if method == 'GET':
                after = int(q.get('after') if q.get('after') not in (None, '') else -1)
                return J({'ok': True, 'steps': [s for s in B.load_steps(B.sdir(sid)) if s['n'] > after]})
            if method == 'POST':
                return J({'ok': True, 'step': B.manual_step(sid, self._body().get('label') or '')})
        m = re.match(r'^/steps/(\d+)/restore$', rest)
        if m and method == 'POST':
            return J({'ok': True, **B.restore(sid, int(m.group(1)), self._body().get('paths'))})
        if rest == '/targets' and method == 'GET':
            return J({'ok': True, **B.targets(sid, all_=q.get('all') in ('1', 'true'), q=q.get('q'),
                                              limit=q.get('limit'))})
        if rest == '/resolve' and method == 'GET':
            return J({'ok': True, **B.resolve(sid, q.get('path') or '', q.get('step') or 'live')})
        if rest == '/turns' and method == 'GET':
            return J({'ok': True, 'turns': B.list_turns(B.sdir(sid))})
        m = re.match(r'^/turns/([^/]+)(/live)?$', rest)
        if m and method == 'GET':
            if m.group(2):
                return J({'ok': True, 'events': B.turn_live(sid, m.group(1), q.get('after') or 0)})
            return J({'ok': True, 'turn': B.get_turn(sid, m.group(1))})
        raise B.BoardError('not found', 404)

    # ---- SSE: polls the session's files, so turns run by any process (CLI, inbox, other facades) stream live
    def _sse(self, sid, after):
        d = B.sdir(sid)
        epoch = self.server.hub_epoch  # this stream belongs to the data root it was opened on
        rows = B.load_entries(d)
        head = rows[-1]['seq'] if rows else 0
        seq = int(after) if after not in (None, '') else head

        def emit(event, data, id_=None):
            msg = f'event: {event}\n' + (f'id: {id_}\n' if id_ is not None else '')
            msg += 'data: ' + json.dumps(data, ensure_ascii=False).replace('\n', '\\n') + '\n\n'
            self.wfile.write(msg.encode('utf-8'))

        tdir = d / 'turns'

        def directories():
            return set(os.listdir(tdir)) if tdir.is_dir() else set()

        known = directories()
        offs = {}
        finished = set()
        for tid in B.inflight_turn_ids(d):
            if tid not in known:
                offs[tid] = 0
                continue
            rows, offset = B.read_jsonl_from(tdir / tid / 'live.jsonl', 0)
            if any(row['ev'] == 'end' for row in rows):
                finished.add(tid)
            else:
                offs[tid] = offset
        lens_every = float(B.dflt('server', 'lens_scan_sec', 10) or 10)
        step_off = (d / 'steps.jsonl').stat().st_size if (d / 'steps.jsonl').exists() else 0
        seats_sig, lens_rev = None, B.lenses_scan(sid)[0]
        last_ping = last_slow = last_lens = 0.0
        # Baselines are taken before the headers go out: anything the client does after connecting is a change.
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(b'retry: 2000\n\n')
            while not self.server.stopping and self.server.hub_epoch == epoch:
                if not (d / 'session.json').exists():  # destroyed
                    break
                if B.load_entries(d) and B.load_entries(d)[-1]['seq'] > seq:
                    for e in B.get_log(sid, seq):
                        emit('entry', e, e['seq'])
                        seq = e['seq']
                now = time.time()
                candidates = set(B.inflight_turn_ids(d))
                if now - last_slow >= 1.0:
                    names = directories()
                    candidates.update(names - known)
                    known = names
                for n in candidates - finished:
                    offs.setdefault(n, 0)
                for n in list(offs):
                    evs, offs[n] = B.read_jsonl_from(tdir / n / 'live.jsonl', offs[n])
                    for ev in evs:
                        emit('turn', ev, seq)
                        if ev['ev'] == 'end':
                            finished.add(n)
                            del offs[n]
                            break
                evs, step_off = B.read_jsonl_from(d / 'steps.jsonl', step_off)
                for s in evs:
                    emit('step', s, seq)
                if now - last_slow >= 1.0:
                    last_slow = now
                    ad = _adapters_cached()
                    seats = [B.seat_view(d, s, ad) for s in B.load_seats(d)]
                    for s in seats:
                        s.pop('idle_sec', None)  # changes every second; not a reason to push
                    sig = json.dumps(seats, sort_keys=True, ensure_ascii=False)
                    if sig != seats_sig:
                        if seats_sig is not None:
                            emit('seats', {'seats': [B.seat_view(d, s, ad) for s in B.load_seats(d)]}, seq)
                        seats_sig = sig
                if now - last_lens >= lens_every:
                    last_lens = now
                    rev, lenses = B.lenses_scan(sid)
                    if rev != lens_rev:
                        lens_rev = rev
                        emit('lenses', {'rev': rev, 'lenses': lenses}, seq)
                if now - last_ping >= 15:
                    last_ping = now
                    emit('ping', {'ts': B.now_iso(), 'seq': seq}, seq)
                self.wfile.flush()
                time.sleep(0.25)
        except (ConnectionError, BrokenPipeError, OSError, B.BoardError):  # client gone, or session destroyed
            pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    stopping = False
    hub_epoch = 0  # bumped by every hub switch; event streams opened before it end


def _background(srv: Server):
    """Maintain sessions and deliver alarms and inbox requests on the pinned data root."""
    last_wake = 0.0
    while not srv.stopping:
        try:
            with B.hub_pinned(), B.HUB_GATE.shared(timeout=5):
                base = B.sessions_dir()
                if time.time() - last_wake >= float(B.wake_policy().get('sweep_sec', 10)):
                    last_wake = time.time()
                    for d in (sorted(base.iterdir()) if base.is_dir() else []):  # alarms seats set (8.22)
                        if not (d / 'session.json').is_file():
                            continue
                        try:
                            B.recover(d.name, throttle=3)
                        except Exception as ex:
                            sys.stderr.write(f'[hub] recover {d.name}: {ex!r}\n')
                        try:
                            B.fire_due_wakes(d.name)
                        except Exception as ex:
                            sys.stderr.write(f'[hub] wake {d.name}: {ex!r}\n')
                for d in (sorted(base.iterdir()) if base.is_dir() else []):
                    if not B.inbox_has_work(d):
                        continue
                    try:
                        B.ingest_inbox(d.name)
                    except Exception as ex:
                        sys.stderr.write(f'[hub] inbox {d.name}: {ex!r}\n')
        except B.BoardError:
            pass  # a switch is in progress: next sweep
        time.sleep(0.4)


def make_server(port=47800) -> Server:
    srv = Server(('127.0.0.1', int(port)), Handler)
    return srv


def serve(port=47800) -> int:
    try:
        srv = make_server(port)
    except OSError as ex:
        sys.stdout.write(json.dumps({'ok': False, 'error': f'cannot bind 127.0.0.1:{port}: {ex}'}) + '\n')
        sys.stdout.flush()
        return 1
    port = srv.server_address[1]
    url = f'http://127.0.0.1:{port}'
    for s in B.list_sessions():  # reclaim turns orphaned by a crash before we start serving
        try:
            B.recover(s['id'])
        except Exception as ex:
            sys.stderr.write(f'[hub] recover {s["id"]}: {ex!r}\n')
    info = {'port': port, 'pid': os.getpid(), 'pid_ctime': B.process_create_time(os.getpid()), 'url': url,
            'started': B.now_iso()}
    B.hub().mkdir(parents=True, exist_ok=True)
    B.write_json_atomic(B.hub() / 'server.json', info)
    sys.stdout.write(json.dumps({'ok': True, 'port': port, 'url': url, 'pid': os.getpid()}) + '\n')
    sys.stdout.flush()
    threading.Thread(target=_background, args=(srv,), daemon=True).start()
    try:
        srv.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stopping = True
        cur = B.read_json(B.hub() / 'server.json', {}) or {}
        if cur.get('pid') == os.getpid():
            try:
                os.remove(B.hub() / 'server.json')
            except OSError:
                pass
    return 0


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=47800)
    sys.exit(serve(ap.parse_args().port))
