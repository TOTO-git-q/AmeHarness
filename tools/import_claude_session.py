"""Bring a Claude Code session into a board session as plain history.

Each question the person asked and the reply it got become board entries (you -> <name>, <name> -> you), in order,
so the lead reads them as earlier discussion and the person sees them in the conversation. Nothing is run: the
entries are addressed to a name that is not a seat, so no turn starts. Images the person pasted (a
"[Image: source: <path>]" line) are uploaded and attached when the file still exists.

  python tools/import_claude_session.py --session <sid> --transcript <path.jsonl> [--name <sender>]
                                        [--url http://127.0.0.1:47800] [--dry-run]

Talks to a running facade over HTTP (stdlib only), so the open workbench updates live.
"""
import argparse
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

IMAGE_RX = re.compile(r'\[Image: source: ([^\]\r\n]+)\]')
# wrappers the app adds around a person's words: the words are kept, the tags dropped
PASTE_RX = re.compile(r'</?pasted_content[^>]*>')
# whole blocks that are the app talking, not the person
NOISE_PREFIXES = ('<system-reminder', '<command-name', '<command-message', '<command-args', '<local-command',
                  '<task-notification', '<user-prompt-submit-hook')


def turns(path: Path):
    """[(role, text, images, ts)] — the person's messages and, for each, the last text Claude wrote before the next."""
    out, reply = [], None

    def flush():
        nonlocal reply
        if reply:
            out.append(reply)
        reply = None

    for line in path.read_text(encoding='utf-8').splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get('isSidechain'):
            continue
        msg = d.get('message') or {}
        content = msg.get('content')
        items = [{'type': 'text', 'text': content}] if isinstance(content, str) else (content or [])
        if d.get('isMeta'):
            # the app's own follow-up to a message, e.g. the pasted screenshot: its images belong to that message
            found = [p for i in items if i.get('type') == 'text' for p in IMAGE_RX.findall(i.get('text', ''))]
            if found and out and out[-1][0] == 'you':
                out[-1][2].extend(found)
            continue
        if d.get('type') == 'user':
            texts = [i.get('text', '') for i in items if i.get('type') == 'text']
            texts = [t for t in texts if t.strip() and not t.lstrip().startswith(NOISE_PREFIXES)]
            if not texts:
                continue    # a tool result, not something the person said
            flush()
            text = PASTE_RX.sub('', '\n'.join(texts))
            images = IMAGE_RX.findall(text)
            text = IMAGE_RX.sub('', text).strip()
            out.append(('you', text, images, d.get('timestamp')))
        elif d.get('type') == 'assistant':
            for i in items:
                if i.get('type') == 'text' and i.get('text', '').strip():
                    reply = ('them', i['text'].strip(), [], d.get('timestamp'))
    flush()
    return out


def call(base, method, path, body=None, raw=None, ctype='application/json'):
    data = raw if raw is not None else (json.dumps(body).encode('utf-8') if body is not None else None)
    req = urllib.request.Request(base + path, data=data, method=method, headers={'Content-Type': ctype})
    with urllib.request.urlopen(req, timeout=120) as r:
        res = json.loads(r.read().decode('utf-8'))
    if res.get('ok') is False:
        raise SystemExit(f'{method} {path}: {res.get("error")}')
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--session', required=True)
    ap.add_argument('--transcript', required=True, type=Path)
    ap.add_argument('--name', help='who the replies are shown as (default: the transcript file name)')
    ap.add_argument('--url', default='http://127.0.0.1:47800')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()
    name = a.name or a.transcript.stem
    rows = turns(a.transcript)
    base = a.url.rstrip('/')
    api = f'/api/sessions/{urllib.parse.quote(a.session)}'
    if a.dry_run:
        for role, text, images, ts in rows:
            print(f'{ts} {role}: {text[:80]!r} images={len(images)}')
        return
    call(base, 'GET', api + '/session')
    source = {'from': 'claude-code', 'transcript': str(a.transcript)}
    for role, text, images, ts in rows:
        refs = []
        for p in images:
            f = Path(p.strip())
            if f.is_file():
                up = call(base, 'POST', f'{api}/uploads?name={urllib.parse.quote(f.name)}', raw=f.read_bytes(),
                          ctype='application/octet-stream')
                refs.append({'path': up['path'], 'image_url': up['url']})
        me = role == 'you'
        call(base, 'POST', api + '/entries', {
            'kind': 'msg', 'from': 'you' if me else name, 'to': [name] if me else ['you'], 'text': text,
            'refs': refs, 'data': {'imported': {**source, 'ts': ts}}})
    print(f'imported {len(rows)} entries into {a.session} as "{name}"')


if __name__ == '__main__':
    main()
