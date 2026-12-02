#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Loopback HTTP and SSE facade over the SQLite board."""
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
from uuid import uuid4

from ameharness import adapters, browser, config, engine, facade as B, files, inbox, mcp_bridge, providers, runner, store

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


class Handler(BaseHTTPRequestHandler):
    server_version = 'ameharness'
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
                                   self.server.token.encode('utf-8'))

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
            value = json.loads(raw.decode('utf-8-sig'))
            if not isinstance(value, dict):
                raise B.BoardError('body must be a JSON object')
            return value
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
            if method in WRITE_METHODS:
                with B.HUB_GATE, B.hub_pinned():
                    self._route(method)
            else:
                with B.hub_pinned():
                    self._route(method)
        except B.BoardError as ex:
            self._json({'ok': False, 'error': str(ex), **ex.extra}, ex.status)
        except (TypeError, ValueError) as ex:
            self._json({'ok': False, 'error': str(ex)}, 400)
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
                include_drives = str(q.get('drives', '1')).lower() not in ('0', 'false', 'no')
                return self._json({'ok': True, **B.hub_info(include_drives=include_drives)})
            if method == 'POST':
                b = self._body()
                res = B.set_hub_dir(b.get('hub_dir'), bool(b.get('migrate')))
                old_hub, new_hub = Path(res['previous']), Path(res['hub'])
                if B.path_key(old_hub) != B.path_key(new_hub):
                    with B.hub_pinned(new_hub):
                        self.server.token = _load_token()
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
        if path == '/api/quota' and method == 'GET':
            return self._json({'ok': True, 'quotas': B.quotas(q.get('refresh') == '1')})
        mcp = re.fullmatch(r'/api/mcp/([A-Za-z0-9_-]+)', path)
        if mcp and method == 'POST':
            response = mcp_bridge.handle_http_rpc(B.hub(), mcp[1], self._raw())
            return self._json(response) if response is not None else self._send(204, b'', 'application/json')
        if path.startswith('/api/browser/'):
            return self._browser(method, path.removeprefix('/api/browser/'), q)
        if path == '/api/kit' and method == 'GET':
            return self._json({'ok': True, **B.kit_list()})
        if path == '/api/sessions':
            if method == 'GET':
                return self._json({'ok': True, 'sessions': B.list_sessions()})
            if method == 'POST':
                b = self._body()
                sid = b.get('id')
                cwd = b.get('cwd')
                if not str(cwd or '').strip():
                    sid = config.path_component(sid or f's-{uuid4().hex[:16]}')
                    ws = config.session_dir(B.hub(), sid) / 'workspace'
                    config.native_path(ws).mkdir(parents=True, exist_ok=True)
                    cwd = str(ws)
                return self._json({'ok': True, 'session': B.create_session(b.get('title') or '', cwd,
                                                                            b.get('roots'), sid,
                                                                            background=True)})
        m = re.match(r'^/api/sessions/([^/]+)(/.*)?$', path)
        if m:
            return self._session(method, m.group(1), m.group(2) or '', q)
        if path == '/api/adapters' and method == 'GET':
            refresh = str(q.get('refresh') or '').lower() in ('1', 'true', 'yes')
            return self._json({'ok': True, 'adapters': adapters.adapters_public(
                refresh=refresh, hub_dir=B.hub(), non_blocking=not refresh)})
        if path == '/api/providers' and method == 'GET':
            return self._json({'ok': True, 'providers': providers.list_providers(B.hub())})
        prov = re.fullmatch(r'/api/providers/([^/]+)(?:/(test))?', path)
        if prov:
            pid = config.path_component(unquote(prov[1]))
            if prov[2] == 'test' and method == 'POST':
                return self._json({'ok': True, **providers.test_provider(B.hub(), pid, self._body())})
            if prov[2] is None:
                if method == 'PUT':
                    return self._json({
                        'ok': True,
                        'provider': providers.save_provider(B.hub(), pid, self._body()),
                        'adapters': adapters.adapters_public(hub_dir=B.hub(), non_blocking=True),
                    })
                if method == 'DELETE':
                    return self._json({
                        'ok': True,
                        'provider': providers.clear_provider(B.hub(), pid),
                        'adapters': adapters.adapters_public(hub_dir=B.hub(), non_blocking=True),
                    })
        if path == '/api/lenses' and method == 'GET':
            rev, lenses = files.lenses_scan(q.get('session') or None)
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
            src = files.fs_locate(sid, step, p)
            return self._file(src, name=p, cache='no-cache' if step == 'live' else 'private, max-age=86400')
        if path.startswith('/lenses/') and method == 'GET':
            return self._file(files.lens_locate(path[len('/lenses/'):]))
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
            tag = f'<meta name="{TOKEN_META}" content="{self.server.token}">'.encode('utf-8')
            html = html.replace(b'<head>', b'<head>\n' + tag, 1)
        self._send(200, html, 'text/html; charset=utf-8')

    def _session(self, method, sid, rest, q):
        B.sdir(sid)
        J = self._json
        if rest in ('', '/') and method == 'DELETE':
            return J({'ok': True, **B.delete_session(sid, q.get('confirm'))})
        rest = rest if rest not in ('', '/') else '/state'
        if ((rest in ('/run', '/fork', '/release') and method == 'POST') or
                (rest == '/queue' and method == 'DELETE')):
            seat = config.path_component(q.get('seat') or self._body().get('seat'))
            rest = f'/seats/{seat}{rest}'
        if rest == '/events/external' or rest.split('/')[1] in (
                'projects', 'continuations', 'health-hooks', 'heartbeat', 'meta', 'approvals', 'subtasks'):
            return self._v2_session(method, sid, rest, q)
        if rest == '/wakes':
            if method == 'GET':
                return J({'ok': True, 'wakes': B.list_wakes(sid)})
            if method == 'POST':
                body = self._body()
                result = B.cancel_wake(sid, int(body['cancel'])) if 'cancel' in body else B.schedule_wake(sid, body)
                return J({'ok': True, **result})
        wake = re.fullmatch(r'/wakes/(\d+)', rest)
        if wake and method == 'DELETE':
            return J({'ok': True, **B.cancel_wake(sid, int(wake[1]))})
        file_route = re.fullmatch(r'/fs/([^/]+)/(.+)', rest)
        if file_route and method == 'GET':
            step, path = file_route.groups()
            source = files.fs_locate(sid, step, path)
            return self._file(source, name=path, cache='no-cache' if step == 'live' else 'private, max-age=86400')
        if rest == '/archive' and method == 'POST':
            return J({'ok': True, 'session': B.archive_session(sid, bool(self._body().get('stop')))})
        if rest == '/unarchive' and method == 'POST':
            return J({'ok': True, 'session': B.unarchive_session(sid)})
        if rest in ('/stop', '/stop_all') and method == 'POST':
            body = self._body()
            if rest == '/stop' and (body.get('seat') or body.get('turn')):
                return J({'ok': True, **B.stop(sid, body.get('seat'), body.get('turn'))})
            return J({'ok': True, **B.stop_all(sid, bool(body.get('clear_queues')))})
        if rest == '/topology' and method == 'GET':
            return J({'ok': True, **B.topology(sid)})
        if rest == '/uploads' and method == 'POST':
            return J({'ok': True, **files.upload(sid, q.get('name') or 'upload', self._raw())})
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
                force = q.get('force') in ('1', 'true')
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
                    t = B.start_turn(sid, seat, text=b.get('text'), model=b.get('model'), effort=b.get('effort'),
                                     fresh=bool(b.get('fresh')), refs=b.get('refs'), detach=True,
                                     timeout=b.get('timeout_sec'), re_=b.get('re'), trigger=trigger,
                                     allow_prose=bool(b.get('allow_prose')), project_id=b.get('project_id'),
                                     attempt_id=b.get('attempt_id'), separate=bool(b.get('separate')),
                                     delivery_id=b.get('delivery_id'))
                    if t.get('queued') or t.get('approval_pending'):
                        return J({'ok': True, **t, 'turn': None})
                    return J({'ok': True, 'turn': t})
                if act == 'fork':
                    return J({'ok': True, 'seat': B.fork_seat(sid, seat, b)})
                if act == 'stop':
                    return J({'ok': True, **B.stop(sid, seat, b.get('turn'))})
                if act == 'release':
                    return J({'ok': True, 'seat': B.release(sid, seat, b.get('reason') or 'manual')})
        if rest == '/steps':
            if method == 'GET':
                after = int(q.get('after') if q.get('after') not in (None, '') else -1)
                return J({'ok': True, 'steps': files.load_steps(sid, after)})
            if method == 'POST':
                return J({'ok': True, 'step': files.manual_step(sid, self._body().get('label') or '')})
        m = re.match(r'^/steps/(\d+)/restore$', rest)
        if m and method == 'POST':
            return J({'ok': True, **files.restore(sid, int(m.group(1)), self._body().get('paths'))})
        if rest == '/targets' and method == 'GET':
            return J({'ok': True, **files.targets(sid, all_=q.get('all') in ('1', 'true'), q=q.get('q'),
                                              limit=q.get('limit'))})
        if rest == '/resolve' and method == 'GET':
            return J({'ok': True, **files.resolve(sid, q.get('path') or '', q.get('step') or 'live')})
        if rest == '/turns' and method == 'GET':
            return J({'ok': True, 'turns': B.list_turns(sid)})
        m = re.match(r'^/turns/([^/]+)(/live)?$', rest)
        if m and method == 'GET':
            if m.group(2):
                return J({'ok': True, 'events': B.turn_live(sid, m.group(1), q.get('after') or 0)})
            return J({'ok': True, 'turn': B.get_turn(sid, m.group(1))})
        raise B.BoardError('not found', 404)


    def _v2_session(self, method, sid, rest, q):
        def send(**result):
            return self._json({'ok': True, **result})

        def select(*keys):
            return {key: q[key] for key in keys if key in q}

        parts = rest.strip('/').split('/')
        resource = parts[0]
        if resource == 'projects':
            if len(parts) == 1:
                if method == 'GET':
                    return send(projects=B.list_projects(sid))
                if method == 'POST':
                    return send(project=B.project_action(sid, 'create', body=self._body()))
            if len(parts) == 2 and method == 'GET':
                return send(project=B.project_action(sid, 'show', parts[1]))
            if parts[2:] == ['gate', 'run'] and method == 'POST':
                body = self._body()
                if 'inputs' in body and 'input_paths' not in body:
                    body['input_paths'] = body.pop('inputs')
                return send(evidence=B.project_action(sid, 'gate-run', parts[1], body))
            if len(parts) == 3:
                _, pid, action = parts
                if action == 'continuations' and method == 'GET':
                    return send(continuations=B.project_action(sid, action, pid, select('status')))
                if action == 'continuations' and method == 'POST':
                    return send(continuation=engine.register_continuation(
                        B.hub(), pid, session_id=sid, **self._body()))
                if action == 'close' and method == 'POST':
                    return send(**B.project_action(sid, action, pid, self._body()))
                if method == 'POST' and action in ('pause', 'resume', 'checkpoint', 'gate'):
                    result = B.project_action(sid, action, pid, self._body())
                    return send(**{'evidence' if action == 'gate' else 'project': result})
        elif resource == 'continuations' and len(parts) == 3 and parts[2] == 'cancel' and method == 'POST':
            return send(continuation=B.project_action(sid, 'cancel-continuation', body={'continuation_id': parts[1]}))
        elif parts == ['events', 'external'] and method == 'POST':
            body = self._body()
            return send(**B.project_action(sid, 'event', body.pop('project_id', None), body))
        elif parts == ['health-hooks'] and method in ('GET', 'POST'):
            return send(**B.health_hooks(sid, self._body() if method == 'POST' else None))
        elif resource == 'heartbeat':
            if parts == ['heartbeat'] and method == 'GET':
                return send(**B.heartbeat_status(sid))
            if parts == ['heartbeat', 'once'] and method == 'POST':
                return send(**B.heartbeat_once(sid))
        elif resource == 'meta' and len(parts) == 2 and method == 'POST':
            return send(**B.run_meta(sid, parts[1]))
        elif resource == 'approvals':
            if len(parts) == 1 and method == 'GET':
                return send(approvals=B.list_approvals(sid, q.get('status')))
            if len(parts) == 3 and parts[2] == 'decide' and method == 'POST':
                return send(**B.decide_approval(sid, parts[1], self._body().get('decision')))
        elif resource == 'subtasks':
            if len(parts) == 1 and method == 'GET':
                return send(**B.subtask_action(sid, 'list', select('task_id', 'parent_turn_id', 'project_id')))
            if len(parts) == 2 and parts[1] == 'events' and method == 'GET':
                return send(**B.subtask_action(sid, 'replay', {
                    'after_hub_seq': int(q.get('after_hub_seq') or q.get('after') or 0), **select('task_id')}))
            if parts == ['subtasks', 'conflicts'] and method == 'GET':
                return send(**B.subtask_action(sid, 'conflicts', select('parent_turn_id')))
            action = {('subtasks',): 'register', ('subtasks', 'events'): 'event',
                      ('subtasks', 'import'): 'import'}.get(tuple(parts))
            if action and method == 'POST':
                return send(**B.subtask_action(sid, action, self._body()))
        raise B.BoardError('not found', 404)

    def _browser(self, method, action, q):
        manager = self.server.browser_manager()
        if action == 'status' and method == 'GET':
            tabs = []
            with contextlib.suppress(*browser._CDP_ERRORS):
                tabs = manager.list_tabs()
            with store._read_snapshot(B.hub()) as db:
                instances = store._select_all(db, 'SELECT * FROM browser_instances WHERE hub_id=? ORDER BY created_at',
                                              manager.hub_id)
                bindings = store._select_all(db, 'SELECT b.* FROM browser_bindings b JOIN browser_instances i '
                                             'ON b.instance_id=i.id WHERE i.hub_id=? ORDER BY b.updated_at', manager.hub_id)
            return self._json({'ok': True, 'instances': instances, 'bindings': bindings,
                               'takeover_active': any(binding['takeover_active'] for binding in bindings),
                               'tabs': tabs, 'visible': manager.is_visible(), 'exe': manager.detect_exe_info()})
        if action == 'tabs' and method == 'GET':
            return self._json({'ok': True, 'tabs': manager.list_tabs()})
        if action == 'login-status' and method == 'GET':
            return self._json({'ok': True, **manager.login_status(q.get('target_id'))})
        if action == 'view/frame' and method == 'GET':
            frame = manager.preview_frame(q.get('target_id'), binding_id=q.get('binding_id'),
                                          quality=int(q.get('quality', 65)))
            return self._json({'ok': True, 'frame': frame})
        if action == 'view/stream' and method == 'GET':
            if not q.get('target_id'):
                raise B.BoardError('target_id is required')
            return self._browser_stream(manager, q['target_id'], quality=int(q.get('quality', 60)),
                                        max_width=int(q.get('max_width', 1280)), max_height=int(q.get('max_height', 840)))
        if action == 'frame' and method == 'GET':
            binding = q.get('binding_id')
            if not binding:
                raise B.BoardError('binding_id is required')
            frame = manager.capture_frame(binding)
            return self._json({'ok': True, 'frame': frame})
        if method == 'POST':
            body = self._body()
            if action == 'bind':
                return self._json({'ok': True, 'binding': B.bind_browser(**body)})
            if action == 'takeover/abandon':
                return self._json({'ok': True, **browser.abandon_takeover(B.hub(), **body)})
            if action == 'start':
                options = {}
                if 'headless' in body:
                    options['headless'] = bool(body['headless'])
                if 'url' in body:
                    options['initial_url'] = body['url'] or 'about:blank'
                return self._json({'ok': True, 'instance': manager.start(**options)})
            if action == 'visibility':
                if 'visible' not in body:
                    raise B.BoardError('visible is required')
                instance = manager.switch_visibility(bool(body['visible']), initial_url=body.get('url'))
                return self._json({'ok': True, 'instance': instance, 'visible': manager.is_visible()})
            if action == 'tabs/open':
                tab = manager.open_tab(body.get('url') or browser._GEMINI_URL, headless=bool(body.get('headless', True)))
                return self._json({'ok': True, 'tab': tab})
            if action in ('tabs/close', 'tabs/navigate', 'view/input'):
                target = body.get('target_id')
                if not target:
                    raise B.BoardError('target_id is required')
                if action == 'tabs/close':
                    return self._json({'ok': True, **manager.close_tab(target)})
                if action == 'tabs/navigate':
                    tab = manager.navigate_tab(target, url=body.get('url'), action=body.get('action'))
                    return self._json({'ok': True, 'tab': tab})
                result = manager.dispatch_view_input(target, body.get('kind'), **(body.get('params') or {}))
                return self._json({'ok': True, 'result': result})
            if action == 'stop':
                if not body.get('instance_id'):
                    raise B.BoardError('instance_id is required')
                return self._json({'ok': True, 'stopped': manager.stop(body['instance_id'])})
            if action in ('input', 'takeover/begin', 'takeover/end'):
                binding = body.get('binding_id')
                if not binding:
                    raise B.BoardError('binding_id is required')
                if action == 'input':
                    result = manager.send_input(binding, body.get('kind'), human=bool(body.get('human', True)),
                                                **(body.get('params') or {}))
                    return self._json({'ok': True, 'result': result})
                change = manager.begin_takeover if action.endswith('/begin') else manager.end_takeover
                return self._json({'ok': True, 'binding': change(binding)})
        raise B.BoardError('not found', 404)

    def _browser_stream(self, manager, target_id, **options):
        epoch = self.server.hub_epoch

        def stopped():
            return self.server.stopping or self.server.hub_epoch != epoch

        self.close_connection = True
        try:
            self.connection.settimeout(BODY_TIMEOUT)
            self.send_response(200)
            self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=ameframe')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.end_headers()
            with contextlib.closing(manager.stream_frames(target_id, stop_check=stopped, **options)) as frames:
                for frame in frames:
                    if stopped():
                        break
                    header = f'--ameframe\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n'
                    self.wfile.write(header.encode('ascii') + frame + b'\r\n')
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            pass

    def _sse(self, sid, after):
        root, epoch = B.hub(), self.server.hub_epoch

        def revisions(db, session):
            view = B._session_view(session)
            fields = ('id', 'title', 'lead_seat', 'auto', 'relay', 'archived', 'status', 'archived_at')
            approvals = store._select_all(db, 'SELECT * FROM approvals WHERE session_id=? ORDER BY created_at,id', sid)
            subtasks = store._select_all(db, 'SELECT * FROM subtasks WHERE session_id=? ORDER BY task_id,attempt', sid)
            projects = store._select_all(db, 'SELECT * FROM projects WHERE session_id=? ORDER BY created_at,id', sid)
            browsers = store._select_all(db, 'SELECT * FROM browser_bindings WHERE session_id=? ORDER BY id', sid)
            return ({key: view.get(key) for key in fields}, {row['id']: row for row in approvals},
                    {(row['task_id'], row['attempt']): row for row in subtasks},
                    {row['id']: row for row in projects}, {row['id']: row for row in browsers})

        with store._read_snapshot(root) as db:
            head = db.execute('SELECT COALESCE(MAX(seq),0) FROM entries WHERE session_id=?', (sid,)).fetchone()[0]
            live = db.execute('SELECT COALESCE(MAX(id),0) FROM turn_live_events WHERE session_id=?', (sid,)).fetchone()[0]
            step = db.execute('SELECT COALESCE(MAX(n),-1) FROM steps WHERE session_id=?', (sid,)).fetchone()[0]
            subtask_seq = db.execute('SELECT COALESCE(MAX(hub_seq),0) FROM subtask_events WHERE session_id=?',
                                     (sid,)).fetchone()[0]
            session_sig, approvals_sig, subtasks_sig, projects_sig, browsers_sig = revisions(db, B._session(db, sid))
        session_rev = 0
        seq = int(after) if after not in (None, '') else head
        lens_every = float(config.dflt('server', 'lens_scan_sec', 10, hub_dir=root) or 10)
        lens_rev = files.lenses_scan(sid)[0]

        def seat_snapshot():
            seats = B.get_state(sid)['seats']
            signature = [{key: value for key, value in seat.items() if key != 'idle_sec'} for seat in seats]
            return seats, signature

        def emit(event, data, id_):
            raw = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
            self.wfile.write(f'event: {event}\nid: {id_}\ndata: {raw}\n\n'.encode('utf-8'))

        _, seats_sig = seat_snapshot()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('X-Accel-Buffering', 'no')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        if self.command == 'HEAD':
            return
        last_ping = last_seats = last_lens = 0.0
        try:
            self.wfile.write(b'retry: 2000\n\n')
            while not self.server.stopping and self.server.hub_epoch == epoch:
                with store._read_snapshot(root) as db:
                    session = store._select_one(db, 'SELECT * FROM sessions WHERE id=?', sid)
                    if not session:
                        break
                    entries = store.get_log(root, sid, seq, conn=db)
                    events = store._select_all(db, 'SELECT * FROM turn_live_events WHERE session_id=? AND id>? '
                                              'ORDER BY id', sid, live)
                    updated, approvals, subtasks, projects, browsers = revisions(db, session)
                    subtask_events = store._select_all(db, 'SELECT * FROM subtask_events WHERE session_id=? '
                                                       'AND hub_seq>? ORDER BY hub_seq', sid, subtask_seq)
                for entry in entries:
                    seq = entry['seq']
                    emit('entry', entry, seq)
                for row in events:
                    live = row['id']
                    data = {key: row[key] for key in ('i', 'ts', 'ev', 'text', 'data')}
                    emit('turn', {**data, 'turn': row['turn_id'], 'seat': row['seat_id']}, seq)
                if updated != session_sig:
                    session_sig = updated
                    session_rev += 1
                    emit('session', {'rev': session_rev, 'session': updated}, seq)
                for key, row in approvals.items():
                    if approvals_sig.get(key) != row:
                        emit('approval', row, seq)
                for key, row in projects.items():
                    if projects_sig.get(key) != row:
                        emit('project', row, seq)
                for key, row in browsers.items():
                    if browsers_sig.get(key) != row:
                        emit('browser', row, seq)
                for key in browsers_sig.keys() - browsers.keys():
                    emit('browser', {'id': key, 'removed': True}, seq)
                changed_tasks = set()
                for row in subtask_events:
                    subtask_seq = row['hub_seq']
                    key = row['task_id'], row['attempt']
                    changed_tasks.add(key)
                    emit('subtask', {**row, 'subtask': subtasks.get(key)}, seq)
                for key, row in subtasks.items():
                    if key not in changed_tasks and subtasks_sig.get(key) != row:
                        emit('subtask', row, seq)
                approvals_sig, subtasks_sig, projects_sig, browsers_sig = approvals, subtasks, projects, browsers
                for item in files.load_steps(sid, step):
                    step = item['n']
                    emit('step', item, seq)
                now = time.monotonic()
                if now - last_seats >= 1:
                    last_seats = now
                    seats, signature = seat_snapshot()
                    if signature != seats_sig:
                        seats_sig = signature
                        emit('seats', {'seats': seats}, seq)
                if now - last_lens >= lens_every:
                    last_lens = now
                    rev, lenses = files.lenses_scan(sid)
                    if rev != lens_rev:
                        lens_rev = rev
                        emit('lenses', {'rev': rev, 'lenses': lenses}, seq)
                if now - last_ping >= 15:
                    last_ping = now
                    emit('ping', {'ts': B.now_iso(), 'seq': seq}, seq)
                self.wfile.flush()
                time.sleep(0.25)
        except (OSError, B.BoardError):
            pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    stopping = False
    hub_epoch = 0

    def shutdown(self):
        self.stopping = True
        super().shutdown()

    def browser_manager(self):
        root = B.hub()
        with self.browser_lock:
            if root not in self.browsers:
                self.browsers[root] = browser.BrowserManager(root)
            return self.browsers[root]


def _background(srv):
    """Recover and run scheduled work after opening the listening socket."""
    next_sweep, next_quota = 0, 0
    heartbeat_at = {}

    def run(label, action, *args):
        try:
            return action(*args)
        except Exception as error:
            print(f'[hub] {label}: {error!r}', file=sys.stderr)
            return None

    def warm_caches(root):
        with B.hub_pinned(root):
            run('drive cache warm-up', lambda: B.hub_info(include_drives=True))
            run('adapter cache warm-up', lambda: adapters.adapters_public(
                refresh=False, hub_dir=root, non_blocking=False))

    while not srv.stopping:
        epoch = srv.hub_epoch
        with B.hub_pinned():
            root = B.hub()
            if getattr(srv, 'maintenance_epoch', None) != epoch:
                srv.maintenance_epoch = epoch
                next_sweep, next_quota = 0, 0
                heartbeat_at.clear()
                threading.Thread(target=warm_caches, args=(root,), daemon=True).start()
            now = time.monotonic()
            observed_at = time.time()
            sweep = now >= next_sweep
            if sweep:
                next_sweep = now + float(B.wake_policy().get('sweep_sec', 10))
                # Heartbeat collection reads the persisted tick and results for this hub.
                run('health hooks', lambda: engine.run_hub_health_hooks(root, now=observed_at))
            heartbeat = config.dflt('heartbeat', fallback={}, hub_dir=root)
            sessions = run('list sessions', B.list_sessions) or []
            for session in sessions:
                if srv.stopping:
                    break
                sid = session['id']
                if session['status'] != 'active':
                    continue
                if sweep:
                    run(f'recover {sid}', B.recover, sid)
                    fired = run(f'continuations {sid}', engine.fire_due_continuations, root, sid)
                    for admission in fired or []:
                        run(f'launch continuation {sid}', runner.spawn_admitted, root, sid, admission)
                    run(f'wake {sid}', B.fire_due_wakes, sid)
                if inbox.inbox_has_work(config.session_dir(root, sid)):
                    run(f'inbox {sid}', inbox.ingest_inbox, root, sid)
                interval = float(heartbeat.get('interval_sec', 60))
                if heartbeat.get('enabled', True) and interval > 0 and now >= heartbeat_at.get(sid, 0):
                    heartbeat_at[sid] = now + interval
                    run(f'heartbeat {sid}', B.heartbeat_once, sid, observed_at)
            if now >= next_quota:
                next_quota = now + 900
                run('quota', lambda: B.quotas(collect=True))
        time.sleep(0.4)


def make_server(port=47800):
    srv = Server(('127.0.0.1', int(port)), Handler)
    srv.token = _load_token()
    srv.browsers = {}
    srv.browser_lock = threading.Lock()
    return srv


def serve(port=47800):
    try:
        srv = make_server(port)
    except OSError as error:
        print(json.dumps({'ok': False, 'error': f'cannot bind 127.0.0.1:{port}: {error}'}), flush=True)
        return 1
    port = srv.server_address[1]
    url = f'http://127.0.0.1:{port}'
    print(json.dumps({'ok': True, 'port': port, 'url': url, 'pid': os.getpid()}), flush=True)
    info = {'port': port, 'pid': os.getpid(), 'pid_ctime': B.process_create_time(os.getpid()), 'url': url,
            'started': B.now_iso()}
    B.write_json_atomic(B.hub() / 'server.json', info)
    thread = threading.Thread(target=_background, args=(srv,), daemon=True)
    thread.start()
    try:
        srv.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stopping = True
        srv.server_close()
        path = B.hub() / 'server.json'
        if (B.read_json(path, {}) or {}).get('pid') == os.getpid():
            with contextlib.suppress(OSError):
                path.unlink()
    return 0


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=47800)
    sys.exit(serve(parser.parse_args().port))
