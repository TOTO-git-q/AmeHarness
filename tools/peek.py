"""Progress peek for dispatched workers: python tools/peek.py [A B C] -> tool-call counts and last actions."""
import json, sys, os, time
root = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.dispatch')
for name in (sys.argv[1:] or ['A', 'B', 'C']):
    p = os.path.join(root, name + '.events.jsonl')
    if not os.path.exists(p):
        print(name, 'no events'); continue
    tools, last, done, denied = 0, [], None, 0
    for line in open(p, encoding='utf-8', errors='replace'):
        try: ev = json.loads(line)
        except Exception: continue
        if ev.get('type') == 'assistant':
            for b in (ev.get('message') or {}).get('content') or []:
                if b.get('type') == 'tool_use':
                    tools += 1
                    i = b.get('input') or {}
                    d = i.get('file_path') or i.get('command') or i.get('pattern') or ''
                    last.append('%s %s' % (b.get('name'), str(d).replace('\n', ' ')[:110]))
                elif b.get('type') == 'text' and b.get('text', '').strip():
                    last.append('SAY ' + b['text'].strip().replace('\n', ' ')[:160])
        elif ev.get('type') == 'user':
            c = (ev.get('message') or {}).get('content')
            for b in c if isinstance(c, list) else []:
                if isinstance(b, dict) and b.get('is_error') and 'permission' in json.dumps(b.get('content', ''))[:400].lower():
                    denied += 1
        elif ev.get('type') == 'result':
            done = ev
    age = int(time.time() - os.path.getmtime(p))
    print('== %s tools=%d denied=%d last_event=%ds ago done=%s' % (name, tools, denied, age, bool(done)))
    for l in last[-int(os.environ.get('PEEK_N', '6')):]:
        print('   ', l)
