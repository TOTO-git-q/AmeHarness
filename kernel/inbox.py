# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def do_action(sid, action, body: dict):
    body = dict(body or {})
    body.pop('action', None)
    if action == 'entry':
        return post_entry(sid, body)
    if action == 'say':
        return say(sid, body)
    if action == 'mark':
        return mark(sid, body)
    seat = body.pop('seat', None)
    if action == 'run':
        return start_turn(sid, seat, text=body.get('text'), model=body.get('model'), effort=body.get('effort'),
                          fresh=bool(body.get('fresh')), detach=True, refs=body.get('refs'))
    if action == 'stop':
        return stop(sid, seat, body.get('turn'))
    if action == 'release':
        return release(sid, seat, body.get('reason') or 'manual')
    if action == 'step':
        return manual_step(sid, body.get('label') or '')
    raise BoardError(f'unknown action {action!r}')


def ingest_inbox(sid) -> list:
    with hub_pinned():  # the files claimed here and the actions they trigger land in the same data root
        return _ingest_inbox(sid)


def _ingest_inbox(sid) -> list:
    ib = sdir(sid) / 'inbox'
    if not ib.is_dir():
        return []
    done_dir = ib / 'done'
    out = []
    for f in sorted(ib.glob('*.json')):
        try:
            age = time.time() - f.stat().st_mtime
        except OSError:
            continue
        if age < 0.2:  # probably still being written
            continue
        try:
            body = json.loads(f.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            if age < 10:
                continue
            body = None
        done_dir.mkdir(exist_ok=True)
        claimed = done_dir / f.name
        try:
            os.replace(f, claimed)  # claim first so two facades never run the same file
        except OSError:
            continue
        try:
            if not isinstance(body, dict):
                raise BoardError('inbox file is not a JSON object')
            result = {'ok': True, 'result': do_action(sid, body.get('action'), body)}
        except BoardError as ex:
            result = {'ok': False, 'error': str(ex)}
        except Exception as ex:  # one bad file must not stop the inbox
            result = {'ok': False, 'error': repr(ex)}
        write_json_atomic(done_dir / (f.stem + '.result.json'), result)
        out.append(f.name)
    return out


# ----------------------------------------------------------------------------------------------------------------------
# kit text (left-column editor)

def kit_path(name) -> Path:
    if not re.match(r'^[A-Za-z0-9_.-]+$', name or '') or name.startswith('.'):
        raise BoardError('bad kit name', 400)
    return ROOT / 'kit' / name


def kit_read(name) -> dict:
    p = kit_path(name)
    if not p.is_file():
        raise BoardError('not found', 404)
    return {'name': name, 'text': p.read_text(encoding='utf-8-sig')}


def kit_list() -> dict:
    files = sorted(p.name for p in (ROOT / 'kit').iterdir() if p.is_file() and not p.name.startswith('.'))
    dfl = load_defaults()
    preset = dfl.get('lead_seat') if isinstance(dfl.get('lead_seat'), dict) else {}
    return {'files': files, 'lead_mounts': list(dfl.get('lead_mounts') or []), 'lead_seat': preset}


def kit_write(name, text) -> dict:
    write_text_atomic(kit_path(name), str(text or ''))
    return {'name': name, 'bytes': len(str(text or '').encode('utf-8'))}


# ----------------------------------------------------------------------------------------------------------------------
# CLI

