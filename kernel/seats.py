# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
SEAT_SHELL = {'label': None, 'harness': None, 'model': None, 'effort': None, 'cwd': None, 'access': None,
              'add_dirs': [], 'mounts': [], 'scope': None, 'extra_args': [], 'env': {}, 'lease_policy': None,
              'worktree': False, 'lease': None, 'metrics': {}, 'past_leases': [], 'queue': []}
# facts the kernel maintains; never taken from a create/patch body (parent_seat only at creation)
SEAT_FACTS = ('id', 'lease', 'metrics', 'past_leases', 'running_turn', 'queue', 'created', 'created_by',
              'spawned_by_seq', 'forked_from', 'worktree_dir', 'worktree_base', 'worktree_repo', 'last_merged_tree',
              'parent_seat', 'handoff', 'handoff_seen')
READONLY_SEAT_FIELDS = SEAT_FACTS
SEAT_PRESET_FIELDS = ('access', 'receipt', 'capabilities', 'mcp_tools', 'auto_policy', 'prefer_harnesses')


def _apply_seat_preset(defaults, name, fields, ad):
    presets = {**(defaults.get('seat_presets') or {}), **(ad.get('seat_presets') or {})}
    if not isinstance(name, str) or name not in presets:
        words = (defaults.get('words') or {}).get('seat') or {}
        raise BoardError(str(words.get('unknown_preset') or '{preset}').format(preset=repr(name)), 400)
    template = {key: value for key, value in presets[name].items() if key in SEAT_PRESET_FIELDS}
    expanded = {**template, **fields, 'preset': name}
    if isinstance(template.get('auto_policy'), dict) and isinstance(fields.get('auto_policy'), dict):
        expanded['auto_policy'] = {**template['auto_policy'], **fields['auto_policy']}
    return expanded


def load_seats(d: Path, strict: bool = False) -> list:
    """strict (transactions): a seats.json that exists but cannot be read or is not the expected shape raises —
    it is never taken for an empty table and written back."""
    data = read_json(d / 'seats.json', {}, strict=strict)
    if strict and not (isinstance(data, dict) and isinstance(data.get('seats', []), list)):
        raise BoardError('seats.json is damaged (unexpected shape); left untouched', 500)
    data = data if isinstance(data, dict) else {}
    return list(data.get('seats') or [])


def _save_seats(d: Path, seats: list) -> None:
    write_json_atomic(d / 'seats.json', {'seats': seats})


def get_seat(sid, seat_id) -> dict:
    for s in load_seats(sdir(sid)):
        if s.get('id') == seat_id:
            return s
    raise BoardError(f'no such seat {seat_id!r}', 404)


@contextlib.contextmanager
def seat_txn(sid, seat_id=None):
    """Read-modify-write seats.json under the seats lock; yields (seats, seat)."""
    d = sdir(sid)
    with file_lock(d / '.seats.lock'):
        seats = load_seats(d, strict=True)
        seat = None
        if seat_id is not None:
            seat = next((s for s in seats if s.get('id') == seat_id), None)
            if seat is None:
                raise BoardError(f'no such seat {seat_id!r}', 404)
        yield seats, seat
        _save_seats(d, seats)


_ACT_CALLER = contextvars.ContextVar('act_caller', default=None)


def turn_context(sid):
    """(seat id, turn dict) when the caller runs inside one of this session's seat turns, else (None, None)."""
    act = _ACT_CALLER.get()
    if act:
        return (act[1]['seat'], act[1]) if act[0] == sid else (None, None)
    seat, tid = os.environ.get('HARNESS_BOARD_SEAT'), os.environ.get('HARNESS_BOARD_TURN')
    if not seat or os.environ.get('HARNESS_BOARD_SESSION') != sid:
        return None, None
    t = None
    if tid and re.match(r'^t-\d+$', tid):
        t = read_json(sdir(sid) / 'turns' / tid / 'turn.json')
    return seat, (t if isinstance(t, dict) else None)


def new_handoff(sid, source, cwd):
    rows = load_entries(sid)
    return {'id': uuid.uuid4().hex, 'source': source, 'cwd': cwd, 'through': rows[-1]['seq'] if rows else 0}


def add_seat(sid, body: dict, forked_from=None) -> dict:
    check_active(sid)
    sid_ = str(body.get('id') or '')
    if not SEAT_RX.match(sid_) or sid_ in (HUMAN, '*'):
        raise BoardError(f'bad seat id {sid_!r}')
    if not body.get('harness'):
        raise BoardError('seat needs a harness')
    sess = load_session(sid)
    defaults = load_defaults()
    config = {k: v for k, v in body.items() if k not in SEAT_FACTS}
    ad = get_adapter(body['harness'])
    if forked_from is None and body.get('preset') is not None:
        config = _apply_seat_preset(defaults, body['preset'], config, ad)
    seat = {**deep_copy(SEAT_SHELL), **(defaults.get('seat') or {}), **config}
    seat['access'] = seat_access(ad, config.get('access')) if ad.get('access') else seat.get('access')
    seat['id'] = sid_
    seat['label'] = seat.get('label') or sid_
    seat['cwd'] = norm_path(seat.get('cwd') or sess.get('cwd') or os.getcwd())
    caller, ctx = turn_context(sid)
    seat.update(created=now_iso(), created_by=caller or HUMAN, spawned_by_seq=(ctx or {}).get('trigger'),
                parent_seat=body['parent_seat'] if 'parent_seat' in body else caller, forked_from=forked_from,
                queue=[], lease=None, metrics={}, past_leases=[])
    with seat_txn(sid) as (seats, _):
        effect = _SETTLE_EFFECT.get()
        if effect:
            prior = effect.values.get('created_seat')
            old = next((s for s in seats if s.get('id') == sid_), None)
            if old and prior and all(old.get(k) == prior.get(k) for k in
                                     ('id', 'created', 'created_by', 'spawned_by_seq', 'parent_seat')):
                return old
            if not old:
                effect.remember('created_seat', seat)
        if any(s.get('id') == sid_ for s in seats):
            raise BoardError(f'seat {sid_} exists', 409)
        seats.append(seat)
    save_state(sid)
    return seat


def fork_seat(sid, src_id, body: dict) -> dict:
    """New seat with src's configuration; its first turn continues src's native conversation (§8.5)."""
    check_active(sid)
    src = get_seat(sid, src_id)
    lease = src.get('lease') or {}
    cfg = {k: deep_copy(v) for k, v in src.items() if k not in SEAT_FACTS and k not in ('label',)}
    changes = {k: v for k, v in (body or {}).items() if k not in SEAT_FACTS or k == 'parent_seat'}
    ad = get_adapter(changes.get('harness') or src['harness'])
    switched = changes.get('harness', src['harness']) != src['harness']
    if switched:
        changes = _handoff_options(changes)
    if switched and cfg.get('access') not in (ad.get('access') or {}):
        cfg.pop('access', None)
    if not switched and 'access' not in changes:
        cfg['access'] = seat_access(ad, cfg.get('access'), legacy=True)
    if switched and cfg.get('preset') in (get_adapter(src['harness']).get('seat_presets') or {}):
        cfg.pop('preset', None)
    if changes.get('preset') is not None:
        changes = _apply_seat_preset(load_defaults(), changes['preset'], changes, ad)
    cfg.update(changes)
    cfg['id'] = (body or {}).get('id')
    ff = {'seat': src_id, 'handle': lease.get('handle') if lease.get('turns') and not switched else None,
          'seq': lease.get('cursor') if lease.get('turns') else None}
    return add_seat(sid, cfg, forked_from=ff)


def _handoff_options(changes):
    # Model and reasoning choices belong to the outgoing adapter. Explicit choices
    # for the incoming adapter override its own defaults.
    return {'model': None, 'effort': None, **changes}


def patch_seat(sid, seat_id, patch: dict) -> dict:
    check_active(sid)
    with seat_txn(sid, seat_id) as (_, seat):
        changes = {k: v for k, v in (patch or {}).items() if k not in SEAT_FACTS}
        ad = get_adapter(changes.get('harness') or seat['harness'])
        if changes.get('preset') is not None:
            changes = _apply_seat_preset(load_defaults(), changes['preset'], changes, ad)
        if 'access' in changes:
            changes['access'] = seat_access(ad, changes['access'])
        if changes.get('cwd'):
            changes['cwd'] = norm_path(changes['cwd'])
        for k in ('model', 'effort'):
            if k in changes and changes[k] == '':
                changes[k] = None
        changed = {k for k, v in changes.items() if v != seat.get(k)}
        if changed.intersection(('harness', 'access', 'cwd', 'worktree')) and _seat_busy(sdir(sid), seat):
            raise BoardError('seat is busy; stop its turn before changing harness/access/cwd/worktree', 409)
        if 'cwd' in changed and (seat.get('worktree') or seat.get('worktree_dir')):
            session_cwd = load_session(sid).get('cwd') or os.getcwd()
            old_cwd = seat.get('cwd') or session_cwd
            repo = seat.get('worktree_repo') or git_toplevel(old_cwd)
            new_cwd = changes['cwd'] or session_cwd
            new_repo = git_toplevel(new_cwd)
            if ((repo and (not new_repo or path_key(new_repo) != path_key(repo))) or
                    (seat.get('worktree_dir') and not repo and not under(new_cwd, old_cwd))):
                raise BoardError('worktree_unavailable', 409)
        if 'harness' in changed:
            changes = _handoff_options(changes)
            if 'preset' not in changes and seat.get('preset') in (get_adapter(seat['harness']).get('seat_presets') or {}):
                changes['preset'] = None
            seat['handoff'] = new_handoff(sid, seat_id, seat.get('worktree_dir') or seat.get('cwd'))
            access = ad.get('access') or {}
            if access and 'access' not in changes and seat.get('access') not in access:
                prefer = dflt('lead_seat', 'access_prefer', []) if load_session(sid).get('lead') == seat_id else []
                # lead: its wish list first; everyone: the adapter's default, then a writer, then any offered level
                changes['access'] = next(k for k in (*prefer, ad.get('default_access'), 'write', *sorted(access))
                                         if k in access)
            seat['forked_from'] = None
            seat.setdefault('metrics', {})['compacted'] = False
        if changed.intersection(('harness', 'cwd', 'worktree')):
            _end_lease(seat, 'config_changed')
        if 'tool_json_only' in changes and 'receipt' not in changes:
            seat.pop('receipt', None)
        seat.update(changes)
    save_state(sid)
    return seat


def _seat_busy(d: Path, seat: dict) -> bool:
    rt = seat.get('running_turn')
    cur = (read_json(d / 'turns' / rt / 'turn.json', {}) or {}) if rt else {}
    return _turn_inflight(d, cur)


def delete_seat(sid, seat_id, force: bool = True) -> dict:
    """A busy seat is refused (409: stop it first) — its runner would otherwise settle into a seat that is gone, or
    into a new one that reused the id.  The seat's own worktree and branch go with it."""
    check_active(sid)
    d = sdir(sid)
    with file_lock(d / '.seats.lock'), file_lock(d / '.session.lock'):
        with seat_txn(sid, seat_id) as (seats, seat):
            if _seat_busy(d, seat):
                raise BoardError('seat is busy; stop its turn first', 409, running=[seat['running_turn']])
            if not force:
                st = _worktree_status(sid, {**seat, 'worktree': True})
                if (st['dirty'] or st['ahead'] > 0) and not st['merged']:
                    raise BoardError('worktree has unmerged changes; merge first or confirm force delete', 409,
                                     dirty=st['dirty'], ahead=st['ahead'])
            seats.remove(seat)
            gone = dict(seat)
        sess = load_session(sid)
        if sess.get('lead') == seat_id:
            sess['lead'] = seats[0]['id'] if seats else None
            write_json_atomic(d / 'session.json', sess)
    wt = _drop_seat_worktree(sid, d, gone)
    if wt:
        update_session(sid, lambda s: s.__setitem__(
            'roots', [r for r in s.get('roots') or [] if path_key(r) != path_key(wt)]))
    save_state(sid)
    return {'deleted': seat_id, 'worktree_removed': wt}


def clear_queue(sid, seat_id) -> dict:
    check_active(sid)
    with seat_txn(sid, seat_id) as (_, seat):
        effect = _SETTLE_EFFECT.get()
        dropped = list(seat.get('queue') or [])
        if effect:
            if 'dropped' not in effect.values:
                effect.remember('dropped', dropped)
            dropped = effect.values['dropped']
        seat['queue'] = [item for item in seat.get('queue') or [] if item not in dropped]
    save_state(sid)
    return {'seat': seat_id, 'cleared': [q.get('seq') for q in dropped]}


def _end_lease(seat, reason) -> None:
    lease = seat.get('lease')
    if lease and lease.get('handle'):
        seat.setdefault('past_leases', []).append({'handle': lease.get('handle'), 'born': lease.get('born'),
                                                   'ended': now_iso(), 'turns': lease.get('turns', 0),
                                                   'reason': reason})
    seat['lease'] = None


def release(sid, seat_id, reason='manual') -> dict:
    check_active(sid)
    with seat_txn(sid, seat_id) as (_, seat):
        _end_lease(seat, reason or 'manual')
    save_state(sid)
    return seat


def seat_view(d: Path, seat: dict, adapters: dict, history=None) -> dict:
    v = dict(seat)
    ad = adapters.get(seat.get('harness')) or {}
    v['dispatch'] = dispatch_info(ad, seat, history)
    v['access'] = v['dispatch']['access']
    if fork_pending(seat):
        v['fork_mode'], _ = plan_mode(seat, ad=ad)
    m = seat.get('metrics') or {}
    last = parse_iso(m.get('last_active'))
    v['idle_sec'] = int(time.time() - last) if last else None
    ttl = (adapters.get(seat.get('harness')) or {}).get('cache_ttl_sec') or 0
    lease = seat.get('lease') or {}
    if not lease.get('handle'):
        v['cache'] = 'none'
    else:
        v['cache'] = 'hot' if v['idle_sec'] is not None and v['idle_sec'] < ttl else 'cold'
    tot = sum(int(m.get(k) or 0) for k in ('input', 'cache_read', 'cache_write'))
    v['cache_hit'] = round(int(m.get('cache_read') or 0) / tot, 4) if tot else None
    rt = seat.get('running_turn')
    t = read_json(d / 'turns' / rt / 'turn.json') if rt else None
    st = t.get('status') if isinstance(t, dict) else None
    if st not in BUSY and _turn_inflight(d, t or {}):
        st = 'running'
        v['settling'] = True
    v['running'] = st == 'running'
    if v['running'] and v['cache'] != 'none':
        # a turn in progress is using its conversation's cache right now; idle time counts again from when it ends
        v['idle_sec'], v['cache'] = 0, 'hot'
    v['status'] = st if st in ('running', 'queued') else 'idle'
    v['waiting_on'] = t.get('waiting_on') if st == 'queued' else None
    v['queue'] = list(seat.get('queue') or [])
    return v


def fork_pending(seat) -> bool:
    return bool(seat.get('forked_from')) and not (seat.get('lease') or {}).get('handle') \
        and not seat.get('past_leases')


def lease_policy_of(seat) -> dict:
    """The seat's own lease_policy; a seat that never set one follows the kit's (defaults.json `seat.lease_policy`,
    the lead its own template's).  {} on the seat means: never rotate on its own."""
    pol = seat.get('lease_policy')
    return pol if isinstance(pol, dict) else (dflt('seat', 'lease_policy') or {})


def ctx_window_of(seat, ad=None):
    m = seat.get('metrics') or {}
    return int(m.get('ctx_window') or (ad or {}).get('ctx_window') or 0) or None


def plan_mode(seat, fresh=False, ad=None):
    """('fresh'|'resume'|'fork', reason).  Rotation follows lease_policy_of(seat)."""
    lease = seat.get('lease') or {}
    if lease.get('harness') and lease['harness'] != seat.get('harness'):
        return 'fresh', 'config_changed'
    if fresh:
        return 'fresh', 'fresh'
    if fork_pending(seat):
        if (ad or {}).get('fork') and (seat.get('forked_from') or {}).get('handle'):
            return 'fork', None
        return 'fresh', 'fork_fresh'
    if not lease.get('handle'):
        return 'fresh', None
    if not lease.get('turns'):
        return 'fresh', 'incomplete'
    pol = lease_policy_of(seat)
    m = seat.get('metrics') or {}
    if pol.get('rotate_on_compact') and m.get('compacted'):
        return 'fresh', 'policy:compacted'
    if pol.get('max_ctx_tokens') and int(m.get('ctx_tokens') or 0) > int(pol['max_ctx_tokens']):
        return 'fresh', 'policy:max_ctx_tokens'
    window = ctx_window_of(seat, ad)
    if pol.get('max_ctx_ratio') and window and int(m.get('ctx_tokens') or 0) > float(pol['max_ctx_ratio']) * window:
        return 'fresh', 'policy:max_ctx_ratio'
    last = parse_iso(m.get('last_active'))
    if pol.get('max_idle_sec') and last and time.time() - last > float(pol['max_idle_sec']):
        return 'fresh', 'policy:max_idle_sec'
    return 'resume', None


# ----------------------------------------------------------------------------------------------------------------------
# blackboard -> prompt.  The kernel renders entries and fills kit/prompt.fresh.md / kit/prompt.resume.md; every
# heading and connecting word lives in those templates (and convention.md / mounts), none in code.

