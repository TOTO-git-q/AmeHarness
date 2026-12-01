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
                          fresh=bool(body.get('fresh')), detach=True, refs=body.get('refs'), re_=body.get('re'),
                          timeout=body.get('timeout_sec'), allow_prose=bool(body.get('allow_prose')))
    if action == 'stop':
        effect = _SETTLE_EFFECT.get()
        if getattr(effect, 'delivery_id', None):
            return _stop_from_inbox(sid, seat, body.get('turn'), effect)
        return stop(sid, seat, body.get('turn'))
    if action == 'release':
        return release(sid, seat, body.get('reason') or 'manual')
    if action == 'step':
        return manual_step(sid, body.get('label') or '')
    raise BoardError(f'unknown action {action!r}')


def ingest_inbox(sid) -> list:
    with hub_pinned():  # the files claimed here and the actions they trigger land in the same data root
        return _ingest_inbox(sid)


def _inbox_inputs(path):
    return sorted(p for p in path.glob('*.json') if p.is_file())


def _inbox_result_path(done, request):
    return done / (request.stem + '.result.json')


def _unresolved_legacy_inbox(done):
    return [p for p in _inbox_inputs(done) if not p.name.endswith('.result.json')
            and not _inbox_result_path(done, p).is_file()]


def inbox_has_work(d):
    ib = d / 'inbox'
    done = ib / 'done'
    return any(ib.glob('*.json')) or any((ib / '.pending').glob('*.json')) or bool(_unresolved_legacy_inbox(done))


class _InboxEffect(_SettlementEffect):
    """Reuse the log's existing sequence reservations with a file request as their owner."""
    def __init__(self, sid, path, request_id, values):
        self.sid = sid
        self.path = path
        self.delivery_id = f'inbox:{request_id}'
        self.values = values
        self.ordinal = 0

    def remember(self, key, value):
        self.values[key] = value
        write_json_atomic(self.path, self.values)
        return value


def _inbox_uncertain(action):
    evidence = {'release': 'the seat lease and lease history', 'step': 'the session steps'}.get(action, 'the session')
    return {'ok': False, 'uncertain': True,
            'error': f'inbox {action or "action"} was interrupted; check {evidence} before submitting a new request'}


def _stop_from_inbox(sid, seat_id, tid, effect):
    d = sdir(sid)
    planned = effect.values.get('stop')
    if planned is None:
        with file_lock(d / '.seats.lock'):
            tid = tid or get_seat(sid, seat_id).get('running_turn')
            t = get_turn(sid, tid) if tid else {}
            planned = effect.remember('stop', {'target': tid, 'inflight': bool(tid and _turn_inflight(d, t))})
    tid = planned['target']
    if not tid:
        return {'stopped': []}
    result = stop(sid, seat_id, tid)
    if not result['stopped'] and planned['inflight'] and _settlement_stopped(d / 'turns' / tid):
        # The target persisted the stop before the file receipt. Its old kill return value is unavailable.
        return {'stopped': [tid], 'killed': None, 'turn': get_turn(sid, tid)}
    return result


def _finish_inbox_request(sid, paths, request, raw, body, legacy=False):
    done, receipts = paths
    request_id = hashlib.sha256(os.path.normcase(request.name).encode('utf-8') + b'\0' + raw).hexdigest()
    saved = receipts / f'{request_id}.json'
    values = read_json(saved, {}, strict=True)
    effect = _InboxEffect(sid, saved, request_id, values)
    result = values.get('result')
    if result is None:
        archived = done / request.name
        prior = _inbox_result_path(done, request)
        if legacy:
            result = _inbox_uncertain(body.get('action') if isinstance(body, dict) else None)
        elif archived.is_file() and prior.is_file() and archived.read_bytes() == raw and not values:
            result = read_json(prior, strict=True)  # same-named replay accepted by an older release
        if result is None:
            result = _apply_inbox_request(sid, effect, body)
        effect.remember('result', result)
    if not legacy:
        archived = done / request.name
        temporary = done / f'.{request_id}.tmp'
        temporary.write_bytes(raw)
        os.replace(temporary, archived)
    write_json_atomic(_inbox_result_path(done, request), result)
    if not legacy:
        request.unlink()


def _apply_inbox_request(sid, effect, body):
    if not isinstance(body, dict):
        return {'ok': False, 'error': 'inbox file is not a JSON object'}
    action = body.get('action')
    if action in ('release', 'step'):
        if effect.values.get('started'):
            return _inbox_uncertain(action)
        effect.remember('started', True)
    token = _SETTLE_EFFECT.set(effect)
    try:
        return {'ok': True, 'result': do_action(sid, action, body)}
    except BoardError as ex:
        if ex.status >= 500:
            raise
        return {'ok': False, 'error': str(ex)}
    except (TypeError, ValueError) as ex:
        return {'ok': False, 'error': repr(ex)}
    finally:
        _SETTLE_EFFECT.reset(token)


def _read_inbox_body(raw):
    try:
        return json.loads(raw.decode('utf-8-sig'))
    except (UnicodeError, ValueError):
        return None


def _ingest_inbox(sid) -> list:
    ib = sdir(sid) / 'inbox'
    if not inbox_has_work(ib.parent):
        return []
    done_dir = ib / 'done'
    pending = ib / '.pending'
    receipts = done_dir / '.receipts'
    out = []
    errors = []
    with file_lock(ib / '.scan.lock'):
        pending.mkdir(exist_ok=True)
        receipts.mkdir(parents=True, exist_ok=True)
        paths = (done_dir, receipts)

        def finish(request, raw, body, legacy=False):
            try:
                _finish_inbox_request(sid, paths, request, raw, body, legacy=legacy)
            except Exception as ex:  # leave pending for the next scan and report the error
                errors.append(ex)
            else:
                out.append(request.name)

        for f in _unresolved_legacy_inbox(done_dir):
            if (pending / f.name).is_file():
                continue
            raw = f.read_bytes()
            finish(f, raw, _read_inbox_body(raw), legacy=True)
        for f in _inbox_inputs(pending):
            raw = f.read_bytes()
            finish(f, raw, _read_inbox_body(raw))
        for f in _inbox_inputs(ib):
            claimed = pending / f.name
            if claimed.exists():
                continue
            try:
                age = time.time() - f.stat().st_mtime
                raw = f.read_bytes()
                body = _read_inbox_body(raw)
                if age < 0.2 or (body is None and age < 10):
                    continue  # probably still being written
                os.replace(f, claimed)
                raw = claimed.read_bytes()
            except OSError:
                continue
            finish(claimed, raw, _read_inbox_body(raw))
    if errors:
        raise errors[0]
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

