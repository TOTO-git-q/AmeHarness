# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def _u(input_=0, cache_read=0, cache_write=0, output=0, scope='turn', **extra):
    d = {'input': int(input_ or 0), 'cache_read': int(cache_read or 0), 'cache_write': int(cache_write or 0),
         'output': int(output or 0), 'scope': scope}
    d.update(extra)
    return d


class TextParser:
    json_lines = False

    def __init__(self, ad=None):
        self.lines = []

    def feed_line(self, line):
        self.lines.append(line)
        return [('text', line, {'line': True})]

    def finish(self):
        return [('final', '\n'.join(self.lines).strip('\n'), {})]


class _JsonParser:
    json_lines = True

    def feed_line(self, line):
        if not line.strip():
            return []
        try:
            ev = json.loads(line)
        except ValueError:
            return [('text', line, {'raw': True})]
        return self.feed(ev) if isinstance(ev, dict) else []

    def finish(self):
        return []


class MessageStream(_JsonParser):
    def __init__(self, ad=None):
        self.tools = {}
        self.file_tools = set((ad or {}).get('file_tools') or [])
        self._streamed = {}   # (stream index, kind) -> text streamed so far for that block of the current message

    def _take_streamed(self, kind, text):
        """True when this block of an assistant payload was already shown as deltas. Matched by kind and text, not
        by index: the CLI sends each finished block as its own payload numbered from 0, while the stream numbers the
        blocks within the whole message (a thinking block first puts the text at 1), so index matching repeated the
        whole reply in the live view."""
        for k in [k for k in self._streamed if k[1] == kind]:
            if self._streamed[k].strip() == (text or '').strip():
                del self._streamed[k]
                return True
        return False

    def feed(self, ev):
        t, out = ev.get('type'), []
        if t == 'system':
            if ev.get('subtype') == 'init' and ev.get('session_id'):
                out.append(('handle', ev['session_id'], {}))
            elif ev.get('subtype') == 'compact_boundary':
                out.append(('compact', '', ev.get('compact_metadata') or {}))
        elif t == 'stream_event':
            body = ev.get('event') or {}
            event = body.get('type')
            block, kind = {}, None
            if event == 'message_start':
                self._streamed.clear()
            elif event == 'content_block_start':
                block = body.get('content_block') or {}
                kind = block.get('type')
            elif event == 'content_block_delta':
                delta = body.get('delta') or {}
                if delta.get('type') in ('text_delta', 'thinking_delta'):
                    block, kind = delta, delta['type'].removesuffix('_delta')
            # A block stop leaves the streamed text recorded until the assistant payload for it arrives.
            if kind in ('text', 'thinking') and block.get(kind):
                out.append((kind, block[kind], {'delta': True}))
                key = (body.get('index'), kind)
                self._streamed[key] = self._streamed.get(key, '') + block[kind]
        elif t == 'assistant':
            msg = ev.get('message') or {}
            for b in msg.get('content') or []:
                bt = b.get('type')
                if bt in ('text', 'thinking'):
                    if not self._take_streamed(bt, b.get(bt, '')):
                        out.append((bt, b.get(bt, ''), {}))
                elif bt == 'tool_use':
                    name, inp = b.get('name', ''), b.get('input') or {}
                    target = inp.get('file_path') or inp.get('notebook_path') or ''
                    detail = target or inp.get('command') or inp.get('pattern') or inp.get('path') or ''
                    self.tools[b.get('id')] = (name, target)
                    out.append(('tool', f'{name} {detail}'.strip(), {'tool': name, 'id': b.get('id')}))
            self._streamed.clear()
            u = msg.get('usage')
            if isinstance(u, dict):
                out.append(('usage', '', self._usage(u, 'call')))
        elif t == 'user':
            content = (ev.get('message') or {}).get('content')
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get('type') == 'tool_result':
                    name, target = self.tools.get(b.get('tool_use_id'), ('', ''))
                    err = bool(b.get('is_error'))
                    out.append(('tool_end', name + (' error' if err else ' ok'),
                                {'tool': name, 'id': b.get('tool_use_id'), 'is_error': err}))
                    if name in self.file_tools and target and not err:
                        out.append(('file', target, {'tool': name}))
        elif t == 'result':
            self._streamed.clear()
            if ev.get('subtype') == 'success':
                out.append(('final', ev.get('result') or '', {}))
            if ev.get('is_error') or ev.get('subtype') != 'success':
                out.append(('error', str(ev.get('result') or ev.get('subtype') or 'error'), {'terminal': True}))
            if isinstance(ev.get('usage'), dict):
                out.append(('usage', '', self._usage(ev['usage'], 'turn', cost_usd=ev.get('total_cost_usd'))))
            if ev.get('session_id'):
                out.append(('handle', ev['session_id'], {}))
        return out

    @staticmethod
    def _usage(u, scope, **extra):
        return _u(u.get('input_tokens'), u.get('cache_read_input_tokens'), u.get('cache_creation_input_tokens'),
                  u.get('output_tokens'), scope, **{k: v for k, v in extra.items() if v is not None})


class ThreadJsonl(_JsonParser):
    def __init__(self, ad=None):
        self.last = None

    def feed(self, ev):
        t, item, out = ev.get('type', ''), ev.get('item') or {}, []
        it = item.get('type', '')
        if t == 'thread.started' and ev.get('thread_id'):
            out.append(('handle', ev['thread_id'], {}))
        elif t == 'item.started' and it not in ('agent_message', 'reasoning'):
            out.append(('tool', item.get('command') or it, {'tool': it, 'id': item.get('id')}))
        elif t == 'item.completed':
            if it == 'agent_message':
                self.last = item.get('text', '')
                out.append(('text', self.last, {}))
            elif it == 'reasoning':
                out.append(('thinking', item.get('text', ''), {}))
            elif it == 'error':
                out.append(('error', str(item.get('message', '')), {}))
            else:
                data = {'tool': it, 'id': item.get('id')}
                if 'exit_code' in item:
                    data['exit_code'] = item.get('exit_code')
                out.append(('tool_end', item.get('command') or it, data))
                if it == 'file_change' and item.get('status') in (None, 'completed'):
                    for c in item.get('changes') or []:
                        if isinstance(c, dict) and c.get('path'):
                            out.append(('file', c['path'], {'kind': c.get('kind')}))
        elif t == 'turn.completed' and isinstance(ev.get('usage'), dict):
            u = ev['usage']
            cached, wrote = int(u.get('cached_input_tokens') or 0), int(u.get('cache_write_input_tokens') or 0)
            # OpenAI counts cached (and cache-write) tokens inside input_tokens; split them so nothing double counts
            out.append(('usage', '', _u(max(0, int(u.get('input_tokens') or 0) - cached - wrote), cached, wrote,
                                        u.get('output_tokens'), 'turn',
                                        reasoning=int(u.get('reasoning_output_tokens') or 0))))
        elif t in ('turn.failed', 'error'):
            err = ev.get('error')
            message = err.get('message') if isinstance(err, dict) else err
            out.append(('error', str(message or ev.get('message') or t), {'terminal': True}))
        return out

    def finish(self):
        return [('final', self.last, {})] if self.last is not None else []


class StepStream(_JsonParser):
    def __init__(self, ad=None):
        self.started = set()

    def feed(self, ev):
        name, out = ev.get('event'), []
        body = ev.get(name) if isinstance(ev.get(name), dict) else {}
        if name == 'init' and ev.get('conversation_id'):
            out.append(('handle', ev['conversation_id'], {}))
        elif name == 'step_update':
            stype, state, idx = body.get('step_type', ''), body.get('state', ''), body.get('step_index')
            if body.get('thinking_delta'):
                out.append(('thinking', body['thinking_delta'], {}))
            if stype == 'agent_response':
                if body.get('text_delta'):
                    out.append(('text', body['text_delta'], {'delta': True}))
            elif stype and stype != 'user_input':
                if idx not in self.started:
                    self.started.add(idx)
                    out.append(('tool', stype, {'tool': stype, 'id': idx}))
                if state == 'DONE':
                    out.append(('tool_end', stype, {'tool': stype, 'id': idx}))
            if isinstance(body.get('usage'), dict):
                out.append(('usage', '', self._usage(body['usage'], 'call')))
        elif name == 'result':
            denied = body.get('denied_actions')
            if isinstance(denied, list) and denied:
                names = '、'.join(str(item.get('display_name') or item.get('action') or '')
                                 for item in denied if isinstance(item, dict))
                out.append(('error', _KIT_KERNEL['step_denial_error'].format(names=names), {'terminal': True, 'signal': 'denied'}))
                if body.get('response'):
                    out.append(('final', body['response'], {}))
            elif body.get('status') == 'SUCCESS':
                out.append(('final', body.get('response') or '', {}))
            else:
                out.append(('error', str(body.get('error') or body.get('status') or name), {'terminal': True}))
            if isinstance(body.get('usage'), dict):
                out.append(('usage', '', self._usage(body['usage'], 'turn')))
        return out

    @staticmethod
    def _usage(u, scope):
        return _u(u.get('input_tokens'), u.get('cache_read_tokens'), 0, u.get('output_tokens'), scope,
                  thinking=int(u.get('thinking_tokens') or 0))


_KIT_KERNEL = read_json(ROOT / 'kit' / 'adapters.json', strict=True)['_kernel']
_STREAM_PARSERS = {parser.__name__: parser for parser in (MessageStream, ThreadJsonl, StepStream)}
PARSERS = {'text': TextParser, **{name: _STREAM_PARSERS[parser] for name, parser in _KIT_KERNEL['stream_parsers'].items()}}


def __getattr__(name):
    parser = _KIT_KERNEL['parser_exports'].get(name)
    if parser is not None:
        return _STREAM_PARSERS[parser]
    raise AttributeError(name)


def make_parser(ad):
    return PARSERS.get(ad.get('parser') or 'text', TextParser)(ad)


# ----------------------------------------------------------------------------------------------------------------------
# reply markers: "[name] body" lines -> entries.  The names and what each becomes are data (defaults.markers or
# session.markers). Fenced/indented code is skipped except for act blocks collected from the final reply.

