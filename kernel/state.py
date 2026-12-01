# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def list_turns(d: Path, limit=200) -> list:
    tdir = d / 'turns'
    if not tdir.is_dir():
        return []
    names = sorted((n for n in os.listdir(tdir) if n.startswith('t-')), key=lambda n: int(n[2:]) if n[2:].isdigit() else 0)
    out = []
    for n in names[-limit:]:
        t = read_json(tdir / n / 'turn.json')
        if isinstance(t, dict):
            out.append(t)
    return out


def steps_head(d: Path):
    """n of the last step without parsing the file (a baseline step can be megabytes long)."""
    try:
        with open(d / 'steps.jsonl', 'rb') as f:
            f.seek(0, 2)
            end = f.tell()
            pos, buf = end, b''
            while pos > 0:
                k = min(65536, pos)
                pos -= k
                f.seek(pos)
                buf = f.read(k) + buf
                cut = buf.rstrip(b'\n').rfind(b'\n')
                if cut >= 0:
                    buf = buf[cut + 1:]
                    break
            m = re.match(rb'\s*\{"n":\s*(\d+)', buf)
            if m:
                return int(m.group(1))
    except OSError:
        return None
    steps = read_jsonl(d / 'steps.jsonl')
    return steps[-1]['n'] if steps else None


def turn_delivery_status(turn):
    """Report the delivery outcome separately from the older process status."""
    if turn.get('status') != 'done':
        return turn.get('status')
    if 'no_reply' in (turn.get('signals') or []):
        return 'no_reply'
    return turn.get('delivery_status') or 'done'


def get_state(sid, reclaim=False) -> dict:
    """Read session facts. An explicit legacy reclaim request invokes maintenance first."""
    d = sdir(sid)
    if reclaim:
        recover(sid, throttle=3)
    sess = load_session(sid)
    rows = load_entries(d)
    st, pst = reduce_entries(rows, sess.get('trust') or [HUMAN])
    adapters = load_adapters()

    def pick(pred):
        return [with_state(e, st, pst) for e in rows if pred(e)]
    specs = marker_specs(sess, include_acts=True)
    seats, turns = load_seats(d), list_turns(d)
    inflight = _inflight_turns(d)
    history_by_turn = {t['id']: t for t in turns}
    history_by_turn.update((t['id'], t) for t in inflight)
    turns = sorted(history_by_turn.values(), key=lambda t: int(t['id'][2:]) if t['id'][2:].isdigit() else 0)
    history = dispatch_history(turns, rows, seats)
    return {'session': sess, 'seq': rows[-1]['seq'] if rows else 0, 'last_ts': rows[-1]['ts'] if rows else None,
            'seats': [seat_view(d, s, adapters, history) for s in seats],
            'pins': pick(lambda e: e.get('kind') == 'pin'), 'asks': pick(lambda e: e.get('kind') == 'ask'),
            'worklog': pick(lambda e: e.get('kind') == 'worklog'), 'proposals': pick(has_propose),
            'notes': pick(lambda e: e.get('kind') == 'note'), 'turns': turns,
            'inflight_turns': [t['id'] for t in inflight],
            'steps_head': steps_head(d), 'lenses_rev': lenses_scan(sid)[0],
            'markers': sorted(n for n, spec in specs.items() if spec.get('act') is not True),
            'act_markers': sorted(n for n, spec in specs.items() if spec.get('act') is True),
            'board_voice': act_policy(sess).get('sender') or None,
            'words': board_words(sess),
            'transitions': {kind: {op: {'from': list(rule[0]), 'to': rule[1]} for op, rule in ops.items()}
                            for kind, ops in TRANSITIONS.items()}}


def save_state(sid) -> None:
    d = sdir(sid)
    # Serialize writers so an older snapshot never overwrites a newer one.
    with file_lock(d / '.log.lock'):
        write_json_atomic(d / 'state.json', get_state(sid))


def get_log(sid, after=0, limit=None) -> list:
    d = sdir(sid)
    rows = load_entries(d)
    st, pst = reduce_entries(rows, load_session(sid).get('trust') or [HUMAN])
    out = [with_state(e, st, pst) for e in rows if e['seq'] > int(after or 0)]
    return out[:int(limit)] if limit else out


def session_auto(sess) -> dict:
    return {**(dflt('auto', fallback={}) or {}), **(sess.get('auto') or {})}


def topology(sid) -> dict:
    """Read-only reduction of seats, turns, log and steps into nodes / edges / artifacts (§8.9)."""
    d = sdir(sid)
    sess = load_session(sid)
    rows = load_entries(d)
    st, _ = reduce_entries(rows, sess.get('trust') or [HUMAN])
    seats = load_seats(d)
    adapters = load_adapters()
    turns = list_turns(d, limit=5000)
    inflight = {t['id'] for t in _inflight_turns(d)}
    history = dispatch_history(turns, rows, seats)
    nodes = []
    for s in seats:
        v = seat_view(d, s, adapters, history)
        leases = [{**p, 'current': False} for p in s.get('past_leases') or []]
        lease = s.get('lease') or {}
        if lease.get('handle'):
            leases.append({'handle': lease['handle'], 'born': lease.get('born'), 'turns': lease.get('turns', 0),
                           'current': True})
        mine = [e for e in rows if e.get('from') == s['id']]
        nodes.append({'id': s['id'], 'label': s.get('label') or s['id'], 'harness': s.get('harness'),
                      'model': s.get('model'), 'parent_seat': s.get('parent_seat'), 'created_by': s.get('created_by'),
                      'spawned_by_seq': s.get('spawned_by_seq'), 'forked_from': s.get('forked_from'),
                      'status': v['status'], 'running_turn': s.get('running_turn') if v['status'] != 'idle' else None,
                      'waiting_on': v['waiting_on'], 'queue': [q.get('seq') for q in s.get('queue') or []],
                      'leases': leases,
                      'open_asks': [e['seq'] for e in mine if e.get('kind') == 'ask' and st.get(e['seq']) == 'open'],
                      'worklog_open': [e['seq'] for e in mine
                                       if e.get('kind') == 'worklog' and st.get(e['seq']) == 'open']})
    edges = {}

    def edge(kind, frm, to, seq=None, turn=None, ts=None, live=False, held=False, relay_delivery=None):
        e = edges.setdefault((kind, frm, to), {'kind': kind, 'from': frm, 'to': to, 'count': 0, 'seq': None,
                                               'turn': None, 'last_ts': None, 'live': False, 'held': False})
        e['count'] += 1
        if e['last_ts'] is None or (ts and str(ts) >= str(e['last_ts'])):
            e.update(seq=seq, turn=turn, last_ts=ts, held=held)
            if relay_delivery:
                e['relay_delivery'] = relay_delivery
            else:
                e.pop('relay_delivery', None)
        e['live'] = e['live'] or live

    by_seat, queues = {}, {s['id']: s.get('queue') or [] for s in seats}
    for t in turns:
        by_seat.setdefault(t['seat'], []).append(t)

    def received(to, seq):
        def accepted(turn):
            before = (turn.get('lease_before') or {}).get('cursor') or 0
            after = (turn.get('lease_after') or {}).get('cursor') or 0
            return turn.get('trigger') == seq or seq in (turn.get('drained') or []) or before < seq <= after
        return any(accepted(t) for t in by_seat.get(to, ())) or any(q.get('seq') == seq for q in queues.get(to, ()))

    for s in seats:
        if s.get('parent_seat'):
            edge('spawn', s['parent_seat'], s['id'], s.get('spawned_by_seq'), None, s.get('created'))
        ff = s.get('forked_from') or {}
        if ff.get('seat'):
            edge('fork', ff['seat'], s['id'], ff.get('seq'), None, s.get('created'))
    for t in turns:
        busy = t['id'] in inflight
        if not t.get('relay'):
            edge('dispatch', t.get('trigger_from') or HUMAN, t['seat'], t.get('trigger'), t['id'], t.get('started'),
                 live=busy)
        if t.get('reply_seq'):
            sig = t.get('signals') or []
            held = any(x == 'relay_held' or str(x).startswith('relay_paused') for x in sig)
            for to in t.get('reply_to') or [t.get('trigger_from') or HUMAN]:
                delivery = t.get('relay_delivery') or {}
                edge('reply', t['seat'], to, t['reply_seq'], t['id'], t.get('ended'),
                     held=held and not received(to, t['reply_seq']),
                     relay_delivery=delivery if delivery.get('seat') == to else None)
    for s in seats:
        for q in s.get('queue') or []:
            edge('dispatch', q.get('from') or HUMAN, s['id'], q.get('seq'), None, q.get('ts'), live=True)
    running = {t['id'] for t in turns if t.get('status') == 'running'}
    shown = rail_filter(d)
    by_turn = {t['id']: t for t in turns}
    text_of = {e['seq']: e.get('text') for e in rows}
    arts, tasks = {}, {}

    def art(path):
        return arts.setdefault(path, {'path': path, 'name': path.rsplit('/', 1)[-1], 'last_step': None,
                                      'last_ts': None, 'seats': {}, 'live_turn': None, 'turn': None})

    def task(tid, seat, label=''):
        """Files grouped by the piece of work that made them: one per turn (§8.19); changes no turn made share one."""
        k = tasks.get(tid or '')
        if k is None:
            t = by_turn.get(tid) or {}
            title = task_title(text_of.get(t.get('trigger'))) if tid else str(dflt('rail', 'untracked_title', '') or '')
            k = tasks[tid or ''] = {'turn': tid, 'seat': t.get('seat') or seat, 'status': t.get('status'),
                                   'started': t.get('started'), 'ended': t.get('ended'), 'from': t.get('trigger_from'),
                                   'trigger': t.get('trigger'), 'title': title, 'label': label, 'files': {},
                                   'last_step': None, 'last_ts': None, 'live': tid in running}
        return k

    for s in load_steps(d):
        if s.get('baseline'):
            continue
        for f in s.get('files') or []:
            if not shown(f['path']):
                continue
            a = art(f['path'])
            a['last_step'], a['last_ts'] = s['n'], s.get('ts')
            if s.get('provenance'):
                a.update(turn=s.get('turn'), provenance=s['provenance'])
                if s['provenance'] == 'unknown':
                    a['live_turn'] = None
            else:
                a['turn'] = s.get('turn') or a['turn']
                a.pop('provenance', None)
            if s.get('seat'):
                x = a['seats'].setdefault(s['seat'], {'seat': s['seat'], 'steps': 0, 'last_step': None})
                x['steps'] += 1
                x['last_step'] = s['n']
            if s.get('turn') in running:
                a['live_turn'] = s['turn']
            k = task(s.get('turn'), s.get('seat'), s.get('label') or '')
            k['files'][f['path']] = s['n']
            k['last_step'], k['last_ts'] = s['n'], s.get('ts')
    depth = int(dflt('rail', 'out_depth', 0) or 0)
    for t in turns:  # what a turn put in its own out/ that no probe has seen yet still belongs to that turn
        od = d / 'turns' / t['id'] / 'out'
        if not od.is_dir():
            continue
        for p, _size, _ in scan_shallow(od, depth):
            if not shown(p):
                continue
            a = art(p)
            if a.get('provenance') == 'unknown':
                continue
            a['turn'] = a['turn'] or t['id']
            a['seats'].setdefault(t['seat'], {'seat': t['seat'], 'steps': 0, 'last_step': None})
            if t['id'] in running:
                a['live_turn'] = t['id']
            k = task(t['id'], t['seat'])
            k['files'].setdefault(p, None)
            k['last_ts'] = k['last_ts'] or t.get('ended') or t.get('started')
    artifacts = sorted(({**a, 'seats': list(a['seats'].values())} for a in arts.values()),
                       key=lambda a: (-(a['last_step'] or 0), a['path']))
    task_list = sorted(({**k, 'files': list(k['files'])} for k in tasks.values() if k['files']),
                       key=lambda k: (str(k['last_ts'] or k['started'] or ''), k['last_step'] or 0), reverse=True)
    return {'root': sess.get('lead'), 'auto': session_auto(sess), 'seats': nodes,
            'edges': sorted(edges.values(), key=lambda e: (str(e['last_ts'] or ''), e['kind'])),
            'artifacts': artifacts, 'tasks': task_list}


# ----------------------------------------------------------------------------------------------------------------------
# entry-level actions

