# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
class _Prober:
    """Debounced probe during a turn: tool_end/file events request one; it runs after a short quiet period."""

    def __init__(self, sid, tid, seat, on_step, cwd, own, delay):
        self.sid, self.tid, self.seat, self.on_step, self.own, self.delay = sid, tid, seat, on_step, own, delay
        self.cwd = cwd
        self.evidence = {}
        self.guard = threading.Lock()
        self.ev = threading.Event()
        self.stop_ev = threading.Event()
        self.label = ''
        self.th = threading.Thread(target=self._loop, daemon=True)
        self.th.start()

    def poke(self, label, weak=False):
        with self.guard:
            if not (weak and self.label):
                self.label = label
        self.ev.set()

    def file_event(self, path, data):
        evidence = turn_file_evidence(path, self.cwd, self.own, data.get('kind'))
        if evidence:
            key, digest = evidence
            with self.guard:
                self.evidence[key] = digest
        self.poke(path, weak=True)

    def take(self):
        with self.guard:
            result = self.label, self.evidence
            self.label, self.evidence = '', {}
            return result

    def _loop(self):
        while not self.stop_ev.is_set():
            if not self.ev.wait(0.2):
                continue
            while self.ev.is_set() and not self.stop_ev.is_set():
                self.ev.clear()
                time.sleep(self.delay)
            if self.stop_ev.is_set():
                return
            with contextlib.suppress(Exception):
                label, evidence = self.take()
                s = probe(self.sid, cause='tool', label=clip(label, dflt('turn', 'step_label_chars', 0)), turn=self.tid,
                          seat=self.seat, own=self.own, evidence=evidence)
                if s:
                    self.on_step(s)

    def close(self):
        self.stop_ev.set()
        self.th.join(timeout=30)


# ---- live input (§8.16).  A CLI whose adapter says `live_input` reads more messages on its open stdin while it works
# (one reads them into the running turn, another answers them right after, in the same process).  While such a turn
# runs, a plain message to its seat goes into td/inbox.jsonl instead of the seat queue; the runner writes it to the
# CLI and closes the input once the CLI has answered.  Anything that did not get an answer (written too late, turn
# failed or stopped) goes back to the seat queue at close, so nothing is lost.

def _injectable(item, entry) -> bool:
    if not entry or item.get('seq') is None:
        return False
    if any(item.get(k) for k in ('relay', 'model', 'fresh', 'retry_of')) or item.get('effort') is not None:
        return False  # a call that asks for its own turn (other model, fresh lease, relay bookkeeping) gets one
    return not any(ref_images(entry))  # images travel as CLI arguments, which a running process cannot take


def try_inject(d: Path, tid: str, item: dict, entry) -> bool:
    """Hand `item` to the running turn `tid` if its input is still open.  Caller holds the seat lock."""
    if not tid or not _injectable(item, entry):
        return False
    td = d / 'turns' / tid
    with file_lock(td / '.inbox.lock'):
        if not (read_json(td / 'turn.json', {}) or {}).get('input_open'):
            return False
        append_jsonl(td / 'inbox.jsonl', item)
    return True


class _LiveInput:
    """The runner's side of a turn's open input: writes inbox messages to the CLI until it has answered."""

    def __init__(self, sid, td, ad, cwd, live):
        self.sid, self.td, self.ad, self.cwd, self.live = sid, td, ad, cwd, live
        self.answered = threading.Event()
        self.sent = len(read_jsonl(td / 'inbox.jsonl'))  # a second attempt does not resend the first one's
        self.injected = []

    def _take(self):
        rows = read_jsonl(self.td / 'inbox.jsonl')
        new, self.sent = rows[self.sent:], len(rows)
        return new

    def _write(self, p, item):
        sess = load_session(self.sid)
        e = next((x for x in load_entries(sdir(self.sid)) if x['seq'] == item['seq']), None)
        if not e:
            return
        text = render_template(kit_text('prompt.inject.md'), {'new': render_entry(e, self.cwd, formats_of(sess))},
                               ('new',))
        p.stdin.write(stdin_payload(self.ad, text))
        p.stdin.flush()
        self.injected.append(item['seq'])
        update_turn(self.td, injected=list(self.injected))
        self.live('inject', '', {'seq': item['seq'], 'from': item.get('from')})

    def run(self, p):
        """Feed thread body once the prompt went in; always ends with the input closed."""
        try:
            with file_lock(self.td / '.inbox.lock'):
                update_turn(self.td, input_open=True)
            while True:
                closing = self.answered.is_set() or p.poll() is not None or (self.td / 'stop').exists()
                with file_lock(self.td / '.inbox.lock'):
                    if closing:
                        update_turn(self.td, input_open=False)
                        return
                    rows = self._take()
                for item in rows:
                    self._write(p, item)
                self.answered.wait(0.25)
        except (OSError, ValueError):
            pass  # the CLI is gone: what was not written is re-queued at close
        finally:
            with contextlib.suppress(Exception):
                with file_lock(self.td / '.inbox.lock'):
                    update_turn(self.td, input_open=False)
            with contextlib.suppress(OSError, ValueError):
                p.stdin.close()


def _stream(argv, cwd, env, stdin_bytes, td: Path, timeout, on_line, on_start, live_in=None):
    """Run argv, feed stdin, tee stdout to events.jsonl and on_line, stderr to stderr.log.
    Returns (rc, timed_out, stopped).  Timeout/stop kill the exact PID tree.  timeout None = no limit.
    live_in (a _LiveInput): stdin stays open after the prompt and it feeds the CLI until the CLI has answered."""
    # Stop marks and adapter launches are ordered under the same session seats lock.
    with file_lock(td.parent.parent / '.seats.lock'):
        if _settlement_stopped(td):
            return None, False, True
        try:
            p = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 env=env, creationflags=_NO_WINDOW, start_new_session=not IS_WIN)
        except OSError as ex:
            with open(td / 'stderr.log', 'ab') as f:
                f.write(f'[board] cannot start {argv[0]}: {ex}\n'.encode('utf-8'))
            return 127, False, False
        p_ctime = process_create_time(p.pid)  # the held process handle protects this identity
        on_start(p, p_ctime)
    abort = threading.Event()

    def feed():
        if live_in is None:
            with contextlib.suppress(OSError):
                p.stdin.write(stdin_bytes)
                p.stdin.close()
            return
        with contextlib.suppress(OSError, ValueError):
            p.stdin.write(stdin_bytes)
            p.stdin.flush()
        live_in.run(p)

    def pump_out():
        with open(td / 'events.jsonl', 'ab') as f:
            for raw in iter(p.stdout.readline, b''):
                f.write(raw)
                f.flush()
                try:
                    if on_line(raw.decode('utf-8', 'replace').rstrip('\r\n')) == 'abort':
                        abort.set()
                except Exception as ex:  # a handler bug must never stall the pipe
                    with open(td / 'stderr.log', 'ab') as ef:
                        ef.write(f'[board] event handler error: {ex!r}\n'.encode('utf-8'))

    def pump_err():
        with open(td / 'stderr.log', 'ab') as f:
            for raw in iter(p.stderr.readline, b''):
                f.write(raw)
                f.flush()

    threads = [threading.Thread(target=fn, daemon=True) for fn in (feed, pump_out, pump_err)]
    for th in threads:
        th.start()
    deadline = time.monotonic() + float(timeout) if timeout else None
    timed_out = stopped = False
    while True:
        try:
            rc = p.wait(timeout=0.25)
            break
        except subprocess.TimeoutExpired:
            if (td / 'stop').exists():
                stopped = True
            elif deadline is not None and time.monotonic() > deadline:
                timed_out = True
            if stopped or timed_out or abort.is_set():
                if not kill_tree(p.pid, p_ctime):
                    p.kill()  # identity not verifiable: end only the process behind our own handle
                try:
                    rc = p.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    p.kill()
                    rc = p.wait()
                break
    for th in threads if live_in is not None else threads[1:]:  # live input: its inbox is settled before close
        th.join(timeout=20)
    stopped = stopped or (td / 'stop').exists()
    return rc, timed_out, stopped


def execute_turn(sid, tid) -> dict:
    d = sdir(sid)
    td = d / 'turns' / tid
    with file_lock(td / '.launch.lock'):
        turn = read_json(td / 'turn.json', {})
        if turn.get('status') not in BUSY or (td / '.executing').exists():
            return turn
        if not _settlement_stopped(td):
            (td / '.executing').touch()
            t = update_turn(td, runner_pid=os.getpid(), runner_ctime=process_create_time(os.getpid()))
        else:
            t = None
    if t is None:
        return _finish_orphan(sid, td, turn, 'stopped', 'stopped')
    seat_id = t['seat']
    signals = list(t.get('signals') or [])
    live_i = [_live_count(td)]
    live_lock = threading.Lock()
    text_chars = dflt('turn', 'live_text_chars', 0)
    turn_steps = []
    marks = {}  # (marker name, body) -> times posted live during this turn (§8.3)

    def live(ev, text='', data=None):
        with live_lock:
            live_i[0] += 1
            append_jsonl(td / 'live.jsonl', {'i': live_i[0], 'ts': now_iso(), 'turn': tid, 'seat': seat_id, 'ev': ev,
                                             'text': clip(text, text_chars), 'data': data or {}})

    def on_step(s):
        turn_steps.append(s['n'])
        update_turn(td, steps=list(turn_steps))

    res, prober, lock = None, None, None
    err_msg = None
    try:
        seat = get_seat(sid, seat_id)
        ad = get_adapter(seat.get('harness'))
        seat_access(ad, seat.get('access'), legacy=True)
        exe = resolve_exe(seat.get('harness'), ad)
    except BoardError as ex:
        live('start', '', {'error': str(ex)})
        return _close_turn(sid, td, seat_id, 'failed', None, '', None, signals + ['adapter_error'], str(ex), live)
    try:
        cwd, notes = effective_cwd(sid, seat)
        signals += notes
        writable = needs_ws_lock(ad, seat)
        dirs = workspace_dirs(cwd, seat) if writable else []
        if writable:
            lock = wait_ws_lock(sid, td, tid, seat_id, cwd, live, dirs)
        if (td / 'stop').exists() or (writable and lock is None):
            status, err_msg = 'stopped', 'stopped'
            signals.append(status)
        else:
            # Other seat settings may have changed in queue. Keep the requested write grant bound to its lock.
            seat_snap = get_seat(sid, seat_id)
            seat_snap['add_dirs'] = seat.get('add_dirs')
            s0 = probe(sid, cause='external', label='before turn', watch=dirs, exact=dirs)
            if s0:
                live('file', '', {'step': s0['n'], 'external': True})
            own = dirs + [norm_path(td / 'out')]
            update_turn(td, cwd=cwd, probe_scope=own)
            git_dirs = {}
            for root in dirs:
                top = git_toplevel(root)
                if top:
                    git_dirs.setdefault(norm_path(top), []).append(root)
            git_before = [g for g in (git_snapshot(top, paths=roots, exact=True) for top, roots in git_dirs.items()) if g]
            before = {}
            if git_before:
                before = (read_json(d / 'probe.json', {}) or {}).get('hashes') or {}
            prober = _Prober(sid, tid, seat_id, on_step, cwd, own, float(dflt('turn', 'probe_debounce_sec', 0.6)))
            live('start', '', {'model': t.get('model'), 'effort': t.get('effort')})
            mode, reason = plan_mode(seat_snap, t.get('fresh'), ad)
            if reason and reason.startswith('policy'):
                signals.append(f'lease_rotated:{reason.split(":", 1)[1]}')
            if reason == 'fork_fresh':
                signals.append('fork_fresh')
            res = _attempt(sid, td, t, seat_snap, ad, exe, mode, reason, live, prober, cwd, marks)
            if mode in ('resume', 'fork') and res['handle_lost'] and not res['stopped'] and not res['timed_out']:
                signals.append('lease_reset' if mode == 'resume' else 'fork_fresh')
                live('text', 'lease handle lost; starting a fresh lease', {'kernel': True})
                if mode == 'fork':
                    with seat_txn(sid, seat_id) as (_, s):
                        s['lease'] = None
                mode = 'fresh'
                res = _attempt(sid, td, t, seat_snap, ad, exe, mode, 'handle_lost', live, prober, cwd, marks)
            prober.close()
            _, evidence = prober.take()
            prober = None
            s_end = probe(sid, cause='turn_end', label='turn end', turn=tid, seat=seat_id, own=own, evidence=evidence)
            if s_end:
                on_step(s_end)
            if git_before:
                observed = [s for s in load_steps(d) if s.get('turn') == tid or s.get('observed_turn') == tid]
                confirmed = {f['path']: f for s in observed if s.get('turn') == tid for f in s.get('files') or []}
                unknown = {f['path'] for s in observed if s.get('observed_turn') == tid for f in s.get('files') or []}
                hashes = (read_json(d / 'probe.json', {}) or {}).get('hashes') or {}
                patch = b''
                for top, tree_a in git_before:
                    candidates = sorted(p for p in confirmed.keys() - unknown if under_norm(p, top))
                    if not candidates:
                        continue
                    snap = git_snapshot(top, paths=git_dirs[top], exact=True)
                    if snap and snap[1] != tree_a:
                        paths = [p for p in candidates if matches_file_evidence(p, confirmed[p], hashes.get(p))]
                        if paths:
                            patch += git_diff_patch(top, tree_a, snap[1], paths=paths)
                if patch:
                    (td / 'diff.patch').write_bytes(patch)
                with contextlib.suppress(Exception):
                    recover_prev_from_git(d, git_before, [s['n'] for s in observed], expected=before)

            if res['stopped'] or (td / 'stop').exists():
                status = 'stopped'
            elif res['timed_out']:
                status = 'timeout'
            elif res['rc'] != 0 or res['terminal_error']:
                status = 'failed'
            else:
                status = 'done'
            signals += res['notes']
            if not res['reply'].strip():
                signals.append('no_reply')
            if res['terminal_error'] and res['rc'] == 0:
                signals.append('protocol_error')
            if res['rc'] not in (0, None) and status == 'failed':
                signals.append('nonzero_exit')
            if status in ('timeout', 'stopped'):
                signals.append(status)
            if status != 'done':
                err_msg = '\n'.join(res['errors']).strip()[:600] or res['stderr_tail'][-600:]
                err_msg = err_msg or (f'exit_code={res["rc"]}' if res['rc'] not in (0, None) else status)
            changed = {f['path'] for s in load_steps(d) if s['n'] in turn_steps for f in s.get('files') or []}
            if changed:
                signals.append(f'files_changed:{len(changed)}')
            with seat_txn(sid, seat_id) as (_, seat):
                m = seat.setdefault('metrics', {})
                lease = seat.get('lease') or {}
                usage = res['usage'] or {}
                if ad.get('usage_cumulative') and usage:
                    # the CLI reports its whole conversation's running total: this turn is the difference to the last
                    # total seen on this lease (a new lease starts from zero)
                    prev = (lease.get('usage_total') or {}) if mode == 'resume' else {}
                    lease['usage_total'] = {k: int(usage.get(k) or 0) for k in ('input', 'cache_read', 'cache_write',
                                                                                'output')}
                    usage = {**usage, **{k: max(0, int(usage.get(k) or 0) - int(prev.get(k) or 0))
                                         for k in lease['usage_total']}}
                    res['usage'] = usage
                ctx = res['ctx']
                if res.get('ctx_window'):
                    m['ctx_window'] = res['ctx_window']
                if res['compacted'] or (mode == 'resume' and ctx and m.get('ctx_tokens') and ctx < int(m['ctx_tokens'])):
                    signals.append('ctx_dropped')
                    m['compacted'] = True
                # a CLI whose record keeps what a stopped turn did (adapter `resume_partial`) goes on from there next
                # time instead of from before it: the person stopping a long turn must not wipe its memory (§8.17)
                kept = status in ('stopped', 'timeout') and bool(ad.get('resume_partial')) and res['acted'] \
                    and bool(res['new_handle'] or mode in ('fresh', 'fork'))
                replied = status == 'done' and bool(res['reply'].strip())
                if status == 'done' or kept:
                    if res['new_handle']:
                        lease['handle'] = res['new_handle']
                    if replied or kept:
                        lease['cursor'] = res['cursor']
                        # Messages answered mid-turn are not new in the next prompt.
                        answered = res['injected'] if replied else []
                        seen = sorted(s for s in {*(lease.get('seen') or []), *answered} if s > int(res['cursor'] or 0))
                        if seen:
                            lease['seen'] = seen
                        else:
                            lease.pop('seen', None)
                    lease['turns'] = int(lease.get('turns') or 0) + 1
                    seat['lease'] = lease if lease.get('handle') else None
                    if kept:
                        signals.append('kept_partial')
                if replied and res.get('handoffs'):
                    seat['handoff_seen'] = list(dict.fromkeys([*(seat.get('handoff_seen') or []), *res['handoffs']]))[-8:]
                if status == 'done':
                    for k in ('input', 'cache_read', 'cache_write', 'output'):
                        m[k] = int(usage.get(k) or 0)
                    if ctx:
                        m['ctx_tokens'] = ctx
                    if not res['compacted'] and mode in ('fresh', 'fork'):
                        m['compacted'] = False
                elif mode == 'fork' and not kept:  # the fork never took: the next turn tries the fork again
                    seat['lease'] = None
                m['last_active'] = now_iso()
            update_turn(td, lease_after=get_seat(sid, seat_id).get('lease'), injected=res['injected'])
    except Exception as ex:
        if prober:
            with contextlib.suppress(Exception):
                prober.close()
        with contextlib.suppress(OSError), open(td / 'stderr.log', 'ab') as f:
            f.write(f'[board] kernel error: {ex!r}\n'.encode('utf-8'))
        status, err_msg = 'failed', repr(ex)[:600]
        signals.append('kernel_error')
    finally:
        if lock is not None:
            ws_release(lock, sid, tid)
    res = res or {}
    return _close_turn(sid, td, seat_id, status, res.get('rc'), res.get('reply', ''), res.get('usage'), signals,
                       err_msg, live, marks)


def _attempt(sid, td, t, seat, ad, exe, mode, reason, live, prober, cwd, marks) -> dict:
    tid, seat_id = t['id'], seat['id']
    new_handle = None
    if mode in ('fresh', 'fork'):
        with seat_txn(sid, seat_id) as (_, s):
            if mode == 'fresh':
                _end_lease(s, reason or 'fresh')
            nh = str(uuid.uuid4()) if ad.get('handle') == 'uuid' else None
            s['lease'] = {'handle': nh, 'born': now_iso(), 'turns': 0, 'cursor': None, 'harness': seat.get('harness')}
            seat = {**seat, 'lease': s['lease']}
        new_handle = (seat['lease'] or {}).get('handle')
        handle = (seat.get('forked_from') or {}).get('handle') if mode == 'fork' else None
    else:
        handle = seat['lease']['handle']
        if resume_switches_handle(ad):
            new_handle = str(uuid.uuid4())
    rmode = receipt_mode(load_session(sid), seat, t.get('allow_prose'))  # 8.20: decided when the turn really runs
    update_turn(td, receipt=rmode)
    trig_seqs = [x for x in (t.get('trigger'), *(t.get('drained') or ())) if x is not None]
    with file_lock(sdir(sid) / '.seats.lock'):
        all_rows = load_entries(sid)
        withheld = {i.get('seq') for i in get_seat(sid, seat_id).get('queue') or []}
    rows = [e for e in all_rows if e['seq'] not in withheld] if withheld else all_rows
    handoffs = []
    prompt, cursor, notes, images = build_prompt(sid, seat, mode, rows=rows, receipt=rmode, trigger_seqs=trig_seqs,
                                               drained=trig_seqs, delivered=handoffs)
    if (td / 'prompt.md').exists():
        os.replace(td / 'prompt.md', td / f'prompt.{int(time.time() * 1000)}.md')
    (td / 'prompt.md').write_bytes(prompt.encode('utf-8'))
    access = access_spec(ad, seat)
    out = norm_path(td / 'out')
    add_dirs = workspace_dirs(None, seat)
    scratch_tmp = None
    if needs_ws_lock(ad, seat):
        scratch_tmp = td / 'scratch' / 'tmp'
        scratch_tmp.mkdir(parents=True, exist_ok=True)
        add_dirs.extend([out, norm_path(scratch_tmp)])
    add_dirs = list(dict.fromkeys(add_dirs))
    image_dirs = list(dict.fromkeys(norm_path(os.path.dirname(p)) for p in images))
    vars_ = {'model': t.get('model'), 'effort': t.get('effort'), 'cwd': norm_path(cwd), 'handle': handle,
             'new_handle': new_handle, 'add_dir': add_dirs, 'add_dirs_json': json.dumps(add_dirs) if add_dirs else '',
             'image': images, 'image_dir': image_dirs,
             'out': out, 'turn': tid, 'session': sid, 'seat': seat_id, 'hub': norm_path(hub()),
             'access': seat_access(ad, seat.get('access'), legacy=True) or '', **(access.get('vars') or {}),
             'access_args': access.get('args') or [], 'extra_args': seat_args(ad, seat),
             'receipt_schema': norm_path(receipt_schema_file()) if rmode == 'json' and receipt_schema_file() else ''}
    argv = exe + expand_args(ad.get(mode) or ad.get('new') or [], vars_)
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in {x.upper() for x in ad.get('clear_env') or []}}
    env.update({str(k): str(v) for k, v in (seat.get('env') or {}).items()})
    # The CLI three ways: interpreter + script as two plain paths (any shell can call those), the two joined as a
    # ready command line for shells that split one, and the wrapper directory on PATH.
    env.update(HARNESS_BOARD_SESSION=sid, HARNESS_BOARD_SEAT=seat_id, HARNESS_BOARD_TURN=tid,
               HARNESS_BOARD_OUT=str(td / 'out'), HARNESS_BOARD_HUB=str(hub()), HARNESS_HUB_DIR=str(hub()),
               HARNESS_BOARD_PY=sys.executable, HARNESS_BOARD_SCRIPT=str(ROOT / 'board.py'),
               HARNESS_BOARD_CLI=f'"{sys.executable}" "{ROOT / "board.py"}"')
    if scratch_tmp is not None:
        overrides = seat.get('env') or {}
        if IS_WIN:
            overrides = {key.upper() for key in overrides}
            for key in tuple(env):
                if key.upper() in overrides and key not in seat['env']:
                    del env[key]
        for key in ('TMP', 'TEMP', 'TMPDIR'):
            if key not in overrides:
                env[key] = str(scratch_tmp)
    path_key_ = next((k for k in env if k.upper() == 'PATH'), 'PATH')
    extra_path = [str(ROOT)]
    if IS_WIN:
        git_exe = shutil.which('git')
        if git_exe:
            git_bin = Path(git_exe).resolve().parent.parent / 'bin'
            if (git_bin / 'bash.exe').is_file():
                extra_path.append(str(git_bin))
        wsl_vars = 'HARNESS_BOARD_SESSION/u:HARNESS_BOARD_SEAT/u:HARNESS_BOARD_TURN/u:' \
                   'HARNESS_BOARD_OUT/up:HARNESS_BOARD_HUB/up:HARNESS_HUB_DIR/up:HARNESS_BOARD_PY/up'
        prev_wsl = env.get('WSLENV', '').strip(':')
        env['WSLENV'] = f'{prev_wsl}:{wsl_vars}' if prev_wsl else wsl_vars
    env[path_key_] = os.pathsep.join(extra_path + [env.get(path_key_, '')])  # hb / hb.cmd live next to this file
    update_turn(td, mode=mode, argv=argv, cwd=cwd, images=images, lease_after={'handle': new_handle or handle},
                lease_before=seat.get('lease') if mode == 'resume' else t.get('lease_before'))
    parser = make_parser(ad)
    # a receipt seat's text is never read for markers or acts (8.20): it reports through its receipt alone
    specs = {} if rmode else marker_specs(load_session(sid), include_acts=True)
    scanner = MarkerScanner(specs)
    reply_to = list(t.get('reply_to') or [t.get('trigger_from') or HUMAN])
    st = {'finals': [], 'texts': [], 'errors': [], 'terminal_error': False, 'usage': None, 'call': None,
          'compacted': False,
          'handle': None, 'lost': False, 'acted': False, 'tools': {}}
    live_in = _LiveInput(sid, td, ad, cwd, live) if ad.get('live_input') and ad.get('stdin_json') is not None else None

    def post_marks(found):
        for name, body in found:
            e = marker_entry(name, body, seat_id, reply_to, t.get('trigger'), specs)
            e['data'] = {**(e.get('data') or {}), 'turn': tid, 'live': True}
            with contextlib.suppress(BoardError):
                settle_own(sid, append_entry(sid, e))
                marks[(name, body)] = marks.get((name, body), 0) + 1

    tool_chars = dflt('turn', 'live_tool_chars', 0)

    def consume(evs):
        if st['lost']:
            return 'abort'
        for ev, text, data in evs:
            if ev in ('tool', 'tool_end'):  # display labels (live feed, step labels), never prompt content
                text = clip(text, tool_chars)
            if ev == 'handle':
                st['handle'] = text
                if mode == 'resume' and ad.get('resume_handle_check') and text and text not in (handle, new_handle):
                    st['lost'] = True  # the harness silently opened a new conversation instead of resuming
                    return 'abort'
                if mode in ('fresh', 'fork') and ad.get('handle') != 'uuid' and text:
                    with seat_txn(sid, seat_id) as (_, s):  # persist the handle the moment it appears
                        if s.get('lease') is not None and not s['lease'].get('handle'):
                            s['lease']['handle'] = text
                    update_turn(td, lease_after={'handle': text})
                continue
            if ev == 'final':
                st['finals'].append(text)  # a CLI with live input answers a late message with a second final
                if live_in:
                    live_in.answered.set()
                continue
            if ev == 'error':
                st['errors'].append(text)
                if data.get('signal') and data['signal'] not in notes:
                    notes.append(data['signal'])  # e.g. denied: the turn may be retried with the adapter's nudge
                if data.get('terminal') or not st['finals']:
                    st['terminal_error'] = True
                if live_in and data.get('terminal'):
                    live_in.answered.set()
                live('text', text, {'error': True})
                continue
            if ev == 'compact':
                st['compacted'] = True
                continue
            if ev == 'usage':
                st['call' if data.get('scope') == 'call' else 'usage'] = data
            if ev == 'text' and not data.get('raw'):
                st['texts'].append((text, data))
                st['acted'] = True
            if ev in ('tool', 'tool_end', 'file'):
                st['acted'] = True
            live(ev, text, data)
            if ev == 'text' and not data.get('raw') and not data.get('kernel'):
                if data.get('delta') or data.get('line'):
                    post_marks(scanner.stream(text + ('\n' if data.get('line') else '')))
                else:
                    post_marks(scanner.flush())
                    scanner.fence = None
                    post_marks(scanner.block(text))
            if ev == 'tool':
                st['tools'][data.get('id')] = text
            elif ev == 'tool_end':  # label the step with what was run, not with the bare "ok" of its result
                prober.poke(st['tools'].pop(data.get('id'), None) or text)
            elif ev == 'file':
                prober.file_event(text, data)
        return None

    def on_line(line):
        return consume(parser.feed_line(line))

    def on_start(p, p_ctime):
        update_turn(td, pid=p.pid, pid_ctime=p_ctime)

    with open(td / 'events.jsonl', 'ab') as f:
        f.write((json.dumps({'_board': 'attempt', 'mode': mode, 'ts': now_iso()}) + '\n').encode('utf-8'))
    err_off = (td / 'stderr.log').stat().st_size if (td / 'stderr.log').exists() else 0
    timeout = t.get('timeout_sec') or seat.get('timeout_sec') or ad.get('timeout_sec') or dflt('turn', 'timeout_sec')
    log0 = session_log_path(ad, handle) if mode == 'resume' else None  # only what this turn appends counts
    log_off = os.path.getsize(log0) if log0 else 0
    rc, timed_out, stopped = _stream(argv, cwd, env, stdin_payload(ad, prompt), td, timeout, on_line, on_start,
                                     live_in)
    consume(parser.finish())
    log_path = session_log_path(ad, st['handle'] or new_handle or handle)
    log_info = read_session_log(ad, log_path, log_off if log_path == log0 else 0) if log_path else {}
    if log_info.get('compacted'):
        st['compacted'] = True
    if not st['lost']:
        post_marks(scanner.flush())
    try:
        with open(td / 'stderr.log', 'rb') as f:
            f.seek(err_off)
            errtext = f.read().decode('utf-8', 'replace').rstrip()
    except OSError:
        errtext = ''
    if not st['lost'] and mode in ('resume', 'fork') and rc != 0 and not stopped and not timed_out \
            and not st['acted']:
        pats = ad.get('resume_fail') or []
        diagnostics = '\n'.join([errtext, *st['errors']])
        st['lost'] = any(re.search(p, diagnostics, re.I) for p in pats) if pats else True
    reply = '\n\n'.join(f for f in st['finals'] if f.strip()) if st['finals'] else None
    if reply is None:
        parts, prev = [], None
        separators = {'delta': '', 'line': '\n'}
        for text, data in st['texts']:
            kind = 'delta' if data.get('delta') else 'line' if data.get('line') else 'block'
            if text or kind == 'line':
                if parts:
                    parts.append(separators.get(kind, '\n\n') if kind == prev else '\n\n')
                parts.append(text)
                prev = kind
        reply = ''.join(parts)
    usage = st['usage'] or st['call']
    call = st['call'] or st['usage']
    ctx = sum(int(call.get(k) or 0) for k in ('input', 'cache_read', 'cache_write', 'output')) if call else None
    if log_info.get('ctx') is not None:  # the CLI's own record knows the real context size better than a total
        ctx = log_info['ctx']
    return {'rc': rc, 'timed_out': timed_out, 'stopped': stopped, 'reply': reply or '', 'usage': usage, 'ctx': ctx,
            'handoffs': handoffs,
            'ctx_window': log_info.get('window'),
            'cursor': cursor, 'new_handle': new_handle if mode == 'resume' else None, 'handle_lost': st['lost'],
            'compacted': st['compacted'], 'notes': notes, 'errors': list(st['errors']),
            'terminal_error': bool(st['terminal_error']), 'stderr_tail': errtext[-1200:],
            'injected': list(live_in.injected) if live_in else [], 'acted': bool(st['acted'] or st['finals'])}


