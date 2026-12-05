#!/usr/bin/env python3
"""Fake harness for tests.  Speaks claude-stream / codex-jsonl / agy-stream / plain text.

Behaviour is steered by a directive line inside the prompt:  @@fake {"reply": "...", "sleep": 1, ...}
  reply        reply text (default "fake reply")
  sleep        seconds to sleep before replying
  exit         exit code (default 0)
  write        {"path": abs, "content": str}  -> writes the file and emits a file-tool event
  spawn_child  true -> starts a sleeping grandchild, its PID goes to fake_store/calls/<turn>/child.pid
  usage        {"input":..,"cache_read":..,"cache_write":..,"output":..}
  new_handle   (agy dialect) report this conversation id even when resuming
  artifact     {"name": str, "content": str} -> written into $HARNESS_BOARD_OUT
  mcp          [{"tool": name, "arguments": {...}}, ...] -> calls $HB_MCP_URL and records each JSON result
  cli          [[args…], …] -> each runs as `$HARNESS_BOARD_CLI args…` (stdout appended to calls/<turn>/cli.jsonl)
  chunks       ["text", …] -> emitted as separate text blocks (agy: deltas, text dialect: lines), chunk_sleep apart;
               the reply defaults to their concatenation
  chunk_sleep  seconds between chunks
  hold         name -> after write/sleep, block until $HARNESS_BOARD_HUB/fake_store/release/<name> exists (max 120 s);
               with chunks, the block sits before chunk `hold_before_chunk` (default 0).  Tests release it when
               they have checked what must hold while the turn runs — a condition, not a timing guess.
  log          [obj, …] -> appended as JSON lines to fake_store/logs/<handle>.jsonl (the CLI's own session record)
  absorb       (agy dialect, live input) messages that arrived on stdin before the reply are folded into it, one
               result (the way one CLI reads them into the running turn); without it each one gets its own result
               after the first, in the same process (the way another CLI answers them).  A message's own directive
               supplies its reply.
The argv the harness received is recorded too, so tests can assert on -i / --add-dir expansion.
Every call is recorded to $HARNESS_BOARD_HUB/fake_store/calls/<turn>/fake_call.json and $HARNESS_BOARD_HUB/fake_store/calls.jsonl.
Handles are valid only if $HARNESS_BOARD_HUB/fake_store/<handle> exists (created on a new session).
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.request import Request, urlopen


def arg(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def main():
    argv = sys.argv[1:]
    dialect = arg(argv, '--dialect') or 'text'
    later, later_lock = [], threading.Lock()  # agy dialect: lines that arrive after the first (live input)
    reader = None
    if dialect == 'agy':
        prompt = json.loads(sys.stdin.buffer.readline().decode('utf-8'))['message']['content']

        def read_rest():
            for raw_line in iter(sys.stdin.buffer.readline, b''):
                if raw_line.strip():
                    with later_lock:
                        later.append(json.loads(raw_line.decode('utf-8'))['message']['content'])
        reader = threading.Thread(target=read_rest, daemon=True)
        reader.start()
    else:
        prompt = sys.stdin.buffer.read().decode('utf-8')
    hub = Path(os.environ.get('HARNESS_BOARD_HUB') or '.')
    store = hub / 'fake_store'
    store.mkdir(parents=True, exist_ok=True)
    out = store / 'calls' / (os.environ.get('HARNESS_BOARD_TURN') or 'none')  # not $HARNESS_BOARD_OUT: that is probed
    directive = {}
    for m in re.finditer(r'@@fake (\{.*\})', prompt):
        directive = json.loads(m.group(1))
    rec = {'argv': argv, 'prompt': prompt, 'cwd': os.getcwd(), 'pid': os.getpid(),
           'env': {k: os.environ.get(k) for k in ('CLAUDECODE', 'HARNESS_BOARD_SESSION', 'HARNESS_BOARD_SEAT',
                                                  'HARNESS_BOARD_TURN', 'HARNESS_BOARD_OUT', 'FAKE_SEAT_ENV')}}
    out.mkdir(parents=True, exist_ok=True)
    (out / 'fake_call.json').write_text(json.dumps(rec), encoding='utf-8')
    with open(store / 'calls.jsonl', 'a', encoding='utf-8') as f:
        f.write(json.dumps(rec) + '\n')

    def emit(obj):
        sys.stdout.write(json.dumps(obj) + '\n')
        sys.stdout.flush()

    # handle bookkeeping
    if dialect == 'claude':
        old, new = arg(argv, '--resume'), arg(argv, '--session-id')
        if old and not (store / old).exists():
            sys.stderr.write(f'No conversation found with session ID: {old}\n')
            return 1
        handle = new
    elif dialect == 'codex':
        if 'resume' in argv:
            handle = argv[argv.index('resume') + 1]
            if not (store / handle).exists():
                sys.stderr.write(f'Error: thread/resume: thread/resume failed: no rollout found for thread id {handle}\n')
                return 1
        else:
            handle = str(uuid.uuid4())
    elif dialect == 'agy':
        old = arg(argv, '--conversation')
        handle = old if old and (store / old).exists() else str(uuid.uuid4())
        handle = directive.get('new_handle') or handle
    else:
        handle = None
    if handle:
        (store / handle).touch()
    if handle and directive.get('log'):  # the CLI's own record of the conversation (adapter session_log)
        (store / 'logs').mkdir(parents=True, exist_ok=True)
        with open(store / 'logs' / f'{handle}.jsonl', 'a', encoding='utf-8') as f:
            for row in directive['log']:
                f.write(json.dumps(row) + '\n')

    if dialect == 'claude':
        emit({'type': 'system', 'subtype': 'init', 'session_id': handle})
    elif dialect == 'codex':
        emit({'type': 'thread.started', 'thread_id': handle})
        emit({'type': 'turn.started'})
    elif dialect == 'agy':
        emit({'event': 'init', 'conversation_id': handle, 'init': {'model': arg(argv, '--model')}})

    if directive.get('spawn_child'):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])
        (out / 'child.pid').write_text(str(child.pid))

    art = directive.get('artifact')
    if art:
        Path(os.environ['HARNESS_BOARD_OUT'], art['name']).write_bytes(art['content'].encode('utf-8'))

    for args in directive.get('cli') or []:
        cli = [x for x in re.findall(r'"([^"]*)"', os.environ['HARNESS_BOARD_CLI'])]
        r = subprocess.run(cli + [str(a) for a in args], capture_output=True, timeout=120)
        with open(out / 'cli.jsonl', 'a', encoding='utf-8') as f:
            f.write(json.dumps({'args': args, 'rc': r.returncode, 'out': r.stdout.decode('utf-8', 'replace'),
                                'err': r.stderr.decode('utf-8', 'replace')[-2000:]}) + chr(10))

    w = directive.get('write')
    if w:
        Path(w['path']).parent.mkdir(parents=True, exist_ok=True)
        Path(w['path']).write_bytes(w['content'].encode('utf-8'))
        if dialect == 'claude':
            emit({'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 'tu1', 'name': 'Write', 'input': {'file_path': w['path']}}]}})
            emit({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'tu1'}]}})
        elif dialect == 'codex':
            emit({'type': 'item.completed', 'item': {'id': 'i1', 'type': 'file_change',
                                                     'changes': [{'path': w['path'], 'kind': 'update'}]}})
        elif dialect == 'agy':
            emit({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'DONE',
                                                          'step_type': 'write_to_file'}})
        else:
            print(f'wrote {w["path"]}', flush=True)

    end = time.time() + float(directive.get('sleep') or 0)
    while time.time() < end:
        time.sleep(0.05)

    def hold():
        flag = store / 'release' / str(directive['hold'])
        limit = time.time() + 120
        while not flag.exists() and time.time() < limit:
            time.sleep(0.05)

    chunks = directive.get('chunks') or []
    hold_at = int(directive.get('hold_before_chunk') or 0) if chunks else None
    if directive.get('hold') and hold_at in (None, 0):
        hold()
    for request_id, call in enumerate(directive.get('mcp') or [], 1):
        payload = {'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
                   'params': {'name': call['tool'], 'arguments': call.get('arguments', {})}}
        request = Request(os.environ['HB_MCP_URL'], json.dumps(payload).encode('utf-8'),
                          {'Content-Type': 'application/json'})
        with urlopen(request, timeout=30) as response:
            result = json.load(response)
        with (out / 'mcp.jsonl').open('a', encoding='utf-8') as log:
            log.write(json.dumps(result) + '\n')
    for i, ch in enumerate(chunks):
        if i:
            time.sleep(float(directive.get('chunk_sleep') or 0))
            if directive.get('hold') and i == hold_at:
                hold()
        if dialect == 'claude':
            emit({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': ch}]}})
        elif dialect == 'codex':
            emit({'type': 'item.completed', 'item': {'id': f'c{i}', 'type': 'agent_message', 'text': ch}})
        elif dialect == 'agy':
            emit({'event': 'step_update', 'step_update': {'step_index': 2, 'state': 'ACTIVE',
                                                          'step_type': 'agent_response', 'text_delta': ch}})
        else:
            sys.stdout.write(ch)
            sys.stdout.flush()

    reply = directive.get('reply', ''.join(chunks) if chunks else 'fake reply')
    u = directive.get('usage') or {'input': 11, 'cache_read': 200, 'cache_write': 30, 'output': 7}
    if dialect == 'claude':
        cu = {'input_tokens': u['input'], 'cache_read_input_tokens': u['cache_read'],
              'cache_creation_input_tokens': u['cache_write'], 'output_tokens': u['output']}
        if not chunks:
            emit({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': reply}], 'usage': cu}})
        emit({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': reply, 'session_id': handle,
              'usage': cu})
    elif dialect == 'codex':
        if not chunks:
            emit({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': reply}})
        emit({'type': 'turn.completed', 'usage': {'input_tokens': u['input'] + u['cache_read'],
                                                  'cached_input_tokens': u['cache_read'],
                                                  'output_tokens': u['output']}})
    elif dialect == 'agy':
        def own_reply(text):
            found = re.findall(r'@@fake (\{.*\})', text)
            return json.loads(found[-1]).get('reply', 'fake reply') if found else 'fake reply'

        def result(text, denied=()):
            emit({'event': 'result', 'result': {'conversation_id': handle, 'status': 'SUCCESS', 'response': text,
                                                'denied_actions': list(denied),
                                                'usage': {'input_tokens': u['input'], 'output_tokens': u['output'],
                                                          'cache_read_tokens': u['cache_read']}}})
        answered = 0
        if directive.get('absorb'):
            with later_lock:
                answered = len(later)
                reply = chr(10).join([reply] + [own_reply(x) for x in later[:answered]])
        if not chunks:
            emit({'event': 'step_update', 'step_update': {'step_index': 2, 'state': 'ACTIVE',
                                                          'step_type': 'agent_response', 'text_delta': reply}})
        result(reply, directive.get('denied_actions', []))
        reader.join(timeout=120)  # live input: the kernel closes stdin once it has seen the result
        for text in later[answered:]:
            result(own_reply(text))
    elif not chunks:
        sys.stdout.write(reply)
        sys.stdout.flush()
    return int(directive.get('exit') or 0)


if __name__ == '__main__':
    sys.exit(main())
