# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).
# ruff: noqa
def out(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=1) + '\n')
    sys.stdout.flush()


def _json_arg(s, cwd=None):
    if not s:
        return None
    if s.startswith('@'):
        return json.loads((Path(cwd or '.') / s[1:]).read_text(encoding='utf-8-sig'))
    return json.loads(s)


SEAT_CLI_FIELDS = ('harness', 'model', 'effort', 'cwd', 'access', 'scope', 'label', 'preset')


def build_parser(parser_class=argparse.ArgumentParser, session_type=None):
    ap = parser_class(prog='board.py', description='harness-board kernel CLI (outputs JSON)')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('-s', '--session', type=session_type)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('init', parents=[common])
    p.add_argument('--title', default='')
    p.add_argument('--cwd')
    p.add_argument('--roots', nargs='*')
    sub.add_parser('sessions')
    sub.add_parser('state', parents=[common])
    sub.add_parser('recover', parents=[common], help='resume unfinished settlement and reclaim abandoned turns')
    p = sub.add_parser('post', parents=[common])
    p.add_argument('--kind', default='msg')
    p.add_argument('--text', default=argparse.SUPPRESS)
    p.add_argument('--to', nargs='*')
    p.add_argument('--re', type=int)
    p.add_argument('--refs', help='JSON list or @file')
    p.add_argument('--data', help='JSON object or @file')
    p.add_argument('--from', dest='from_')
    p = sub.add_parser('mark', parents=[common])
    p.add_argument('--re', type=int, required=True)
    p.add_argument('--op', required=True)
    p.add_argument('--text', default=argparse.SUPPRESS)
    p.add_argument('--run', action='store_true')
    p = sub.add_parser('seat', parents=[common])
    p.add_argument('id', nargs='?')
    for k in SEAT_CLI_FIELDS:
        p.add_argument('--' + k)
    p.add_argument('--json', help='JSON patch object or @file')
    p.add_argument('--delete', action='store_true')
    p.add_argument('--clear-queue', action='store_true')
    p.add_argument('--seat', dest='src', help='legacy spelling of `fork --seat <src> --id <new>`')
    p.add_argument('--id', dest='new_id')
    p = sub.add_parser('fork', parents=[common], help='new seat continuing <src>\'s native conversation')
    p.add_argument('--seat', dest='src', required=True)
    p.add_argument('--id', dest='new_id', required=True)
    for k in SEAT_CLI_FIELDS:
        p.add_argument('--' + k)
    p.add_argument('--json', help='JSON object or @file merged into the new seat')
    p = sub.add_parser('run', parents=[common])
    p.add_argument('--seat', required=True)
    p.add_argument('--text', default=argparse.SUPPRESS)
    p.add_argument('--re', type=int)
    p.add_argument('--refs', help='JSON list or @file')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--fresh', action='store_true')
    p.add_argument('--timeout', type=float)
    p.add_argument('--detach', action='store_true')
    p.add_argument('--wait', action='store_true')
    p.add_argument('--allow-prose', action='store_true',
                   help='a receipt seat (8.20) may answer this turn in free text, marked untrusted')
    p = sub.add_parser('wake', parents=[common], help='an alarm: the seat (default: you, or the lead) carries on later')
    p.add_argument('--seat')
    p.add_argument('--in', dest='in_', help='after this long: 90s, 30m, 2h, 1h30m')
    p.add_argument('--at', help='at this ISO time')
    p.add_argument('--text', default=argparse.SUPPRESS, help='what to pick up when it fires')
    p.add_argument('--cancel', type=int, help='cancel the alarm with this id')
    p = sub.add_parser('hub')
    p.add_argument('--set', dest='hub_dir')
    p.add_argument('--migrate', action='store_true')
    p = sub.add_parser('stop', parents=[common])
    p.add_argument('--seat')
    p.add_argument('--turn')
    p = sub.add_parser('release', parents=[common])
    p.add_argument('--seat', required=True)
    p.add_argument('--reason', default='manual')
    p = sub.add_parser('step', parents=[common])
    p.add_argument('--label', default='')
    p = sub.add_parser('restore', parents=[common])
    p.add_argument('n', type=int)
    p.add_argument('--paths', nargs='*')
    p = sub.add_parser('preview', parents=[common])
    p.add_argument('--seat', required=True)
    p.add_argument('--text')
    p.add_argument('--fresh', action='store_true')
    p.add_argument('--show', action='store_true', help='include the assembled prompt')
    p = sub.add_parser('watch', parents=[common])
    p.add_argument('--after', type=int)
    sub.add_parser('topology', parents=[common])
    p = sub.add_parser('archive', parents=[common])
    p.add_argument('--stop', action='store_true')
    sub.add_parser('unarchive', parents=[common])
    p = sub.add_parser('delete', parents=[common])
    p.add_argument('--confirm', required=True)
    p = sub.add_parser('upload', parents=[common])
    p.add_argument('file')
    p.add_argument('--name')
    p = sub.add_parser('serve')
    p.add_argument('--port', type=int, default=47800)
    p = sub.add_parser('_exec')
    p.add_argument('sid')
    p.add_argument('tid')
    p = sub.add_parser('_inline')
    p.add_argument('sid')
    p.add_argument('n', type=int)
    for cmd in ('post', 'mark', 'run', 'wake'):
        sub.choices[cmd].add_argument('--text-file', help='read the complete UTF-8 message from this file')
    return ap


def _cli_seat_patch(a, cwd):
    body = {k: getattr(a, k) for k in SEAT_CLI_FIELDS if getattr(a, k) is not None}
    body.update(_json_arg(a.json, cwd) or {})
    if cwd and body.get('cwd'):
        body['cwd'] = os.path.join(cwd, body['cwd'])
    return body


def _execute_cli(a, emit=out, sid=None, cwd=None):
    if getattr(a, 'text_file', None) is not None:
        if sid is not None:
            raise BoardError('--text-file is only available at the local CLI')
        if hasattr(a, 'text'):
            raise BoardError('choose either --text or --text-file')
        try:
            a.text = (Path(cwd or '.') / a.text_file).read_bytes().decode('utf-8-sig')
        except (OSError, UnicodeError) as exc:
            raise BoardError(f'cannot read message file: {exc}') from exc
    if sid is None:
        if a.cmd == 'serve':
            import hub_server
            return hub_server.serve(a.port)
        if a.cmd == '_exec':
            execute_turn(a.sid, a.tid)
            return 0
        if a.cmd == '_inline':
            inline_baseline(a.sid, a.n)
            return 0
        if a.cmd == 'init':
            emit({'ok': True, 'session': create_session(a.title, a.cwd, a.roots, inline='detach')})
            return 0
        if a.cmd == 'sessions':
            emit({'ok': True, 'sessions': list_sessions()})
            return 0
        if a.cmd == 'hub':
            emit({'ok': True, **(set_hub_dir(a.hub_dir, a.migrate) if a.hub_dir else hub_info())})
            return 0
        sid = session_ref(a.session)
    if a.cmd == 'state':
        emit(get_state(sid))
    elif a.cmd == 'recover':
        emit({'ok': True, 'recovered': recover(sid)})
    elif a.cmd == 'post':
        body = {'kind': a.kind, 'text': getattr(a, 'text', ''), 'to': a.to, 're': a.re, 'refs': _json_arg(a.refs, cwd),
                'data': _json_arg(a.data, cwd)}
        if a.from_:
            body['from'] = a.from_
        emit({'ok': True, 'entry': post_entry(sid, body)})
    elif a.cmd == 'mark':
        emit({'ok': True, **mark(sid, {'re': a.re, 'op': a.op, 'text': getattr(a, 'text', ''), 'run': a.run})})
    elif a.cmd == 'wake':
        if a.cancel is not None:
            emit({'ok': True, **cancel_wake(sid, a.cancel)})
        elif not hasattr(a, 'text') and not a.in_ and not a.at:
            emit({'ok': True, 'wakes': load_session(sid).get('wakes') or []})
        else:
            emit({'ok': True, **schedule_wake(sid, {'seat': a.seat, 'in': a.in_, 'at': a.at, 'text': getattr(a, 'text', '')})})
    elif a.cmd == 'fork' or (a.cmd == 'seat' and a.id == 'fork' and a.src):  # the latter: legacy spelling
        body = _cli_seat_patch(a, cwd)
        body['id'] = a.new_id
        emit({'ok': True, 'seat': fork_seat(sid, a.src, body)})
    elif a.cmd == 'seat':
        if not a.id:
            emit({'ok': True, 'seats': get_state(sid)['seats']})
        elif a.clear_queue:
            emit({'ok': True, **clear_queue(sid, a.id)})
        elif a.delete:
            emit({'ok': True, **delete_seat(sid, a.id)})
        else:
            patch = _cli_seat_patch(a, cwd)
            exists = any(s.get('id') == a.id for s in load_seats(sdir(sid)))
            effect = _SETTLE_EFFECT.get()
            creating = effect and 'created_seat' in effect.values
            seat = patch_seat(sid, a.id, patch) if exists and not creating else add_seat(sid, {'id': a.id, **patch})
            emit({'ok': True, 'seat': seat})
    elif a.cmd == 'run':
        detach = bool(not a.wait and (a.detach or os.environ.get('HARNESS_BOARD_TURN')))
        t = start_turn(sid, a.seat, text=getattr(a, 'text', None), model=a.model, effort=a.effort, fresh=a.fresh,
                       detach=detach, timeout=a.timeout, refs=_json_arg(a.refs, cwd), re_=a.re,
                       allow_prose=bool(getattr(a, 'allow_prose', False)),
                       delivery_id=f'cli:{uuid.uuid4().hex}' if a.wait else None)
        if a.wait and t.get('queued'):
            t = wait_for_delivery(sid, a.seat, t)
        if t.get('queued'):
            emit({'ok': True, **t, 'turn': None})
            return 0
        outcome = turn_delivery_status(t)
        ok = outcome == 'done' if a.wait else outcome in ('running', 'queued', 'done')
        emit({'ok': ok, 'turn': t, **({'delivery_status': outcome} if a.wait else {})})
        return 0 if ok else 1
    elif a.cmd == 'stop':
        emit({'ok': True, **stop(sid, a.seat, a.turn)})
    elif a.cmd == 'release':
        emit({'ok': True, 'seat': release(sid, a.seat, a.reason)})
    elif a.cmd == 'step':
        emit({'ok': True, 'step': manual_step(sid, a.label)})
    elif a.cmd == 'restore':
        emit({'ok': True, **restore(sid, a.n, a.paths)})
    elif a.cmd == 'preview':
        r = preview(sid, a.seat, a.text, a.fresh)
        if not a.show:
            r.pop('prompt', None)
        emit(r)
    elif a.cmd == 'topology':
        emit({'ok': True, **topology(sid)})
    elif a.cmd == 'archive':
        emit({'ok': True, 'session': archive_session(sid, a.stop)})
    elif a.cmd == 'unarchive':
        emit({'ok': True, 'session': unarchive_session(sid)})
    elif a.cmd == 'delete':
        emit({'ok': True, **delete_session(sid, a.confirm)})
    elif a.cmd == 'upload':
        emit({'ok': True, **upload(sid, a.name or os.path.basename(a.file), (Path(cwd or '.') / a.file).read_bytes())})
    elif a.cmd == 'watch':
        after = a.after if a.after is not None else (load_entries(sdir(sid)) or [{'seq': 0}])[-1]['seq']
        while True:
            for e in get_log(sid, after):
                sys.stdout.write(json.dumps(e, ensure_ascii=False) + '\n')
                after = e['seq']
            sys.stdout.flush()
            time.sleep(0.5)
    return 0


class _ActParser(argparse.ArgumentParser):
    def error(self, message):
        raise BoardError(message)

    def print_help(self, file=None):
        self.error(self.format_usage().strip())


def act_policy(sess) -> dict:
    policy = (sess or {}).get('act')
    return policy if isinstance(policy, dict) else (dflt('act', fallback={}) or {})


def acting_seats(sess) -> set:
    """The seats whose reply acts run (defaults / session `act.seats`; "$lead" = the session lead)."""
    return {(sess or {}).get('lead') if s == '$lead' else s for s in act_policy(sess).get('seats') or []}


def act_words(sess):
    return {**dflt('act', 'words', {}), **(act_policy(sess).get('words') or {})}


def _run_reply_acts(sid, sess, turn, reply_seq, acts):
    policy = act_policy(sess)
    seat = turn['seat']
    allowed = seat in acting_seats(sess)
    commands, denied = set(policy.get('commands') or []), set(policy.get('deny_flags') or [])

    def same_session(ref):
        if ref != sid:
            raise argparse.ArgumentTypeError(f'session must be {sid!r}')
        return ref

    def execute(command, text):
        argv = shlex.split(command)
        if not argv:
            raise BoardError('no command given')
        if argv[0] not in commands:
            raise BoardError(f'command {argv[0]!r} is not allowed')
        for arg in argv[1:]:
            flag = arg.partition('=')[0]
            if flag in denied or (flag.startswith('--') and len(flag) > 2 and any(d.startswith(flag) for d in denied)):
                raise BoardError(f'flag {flag!r} is not allowed')
        a = parser.parse_args(argv)
        if not hasattr(a, 'session') or a.cmd == 'watch':
            raise BoardError(f'command {a.cmd!r} cannot run at turn close')
        if text and not hasattr(a, 'text'):
            # Pass the extra text through the same argument validation as an explicit --text.
            a = parser.parse_args([*argv, '--text=' + text])
        if a.cmd == 'run':
            # A reply action executes inside settlement. Waiting for its child
            # would prevent the parent from releasing its seat and finishing.
            a.detach, a.wait = True, False
        results = []
        if _execute_cli(a, results.append, sid=sid, cwd=turn.get('cwd') or sess.get('cwd')):
            result = results[-1]
            raise BoardError(result.get('error') or (result.get('turn') or {}).get('status') or 'command failed')

    failures = 0
    parser = build_parser(_ActParser, same_session) if allowed else None
    token = _ACT_CALLER.set((sid, turn))
    try:
        for source, command, text in acts:
            if allowed:
                try:
                    execute(command, text)
                    continue
                except Exception as ex:
                    note = act_words(sess)['failed'].format(source=source, error=ex)
            else:
                note = act_words(sess)['not_lead'].format(source=source)
            failures += 1
            append_entry(sid, {'kind': 'msg', 'from': policy.get('sender'), 'to': [seat, HUMAN],
                               're': reply_seq, 'text': note})
    finally:
        _ACT_CALLER.reset(token)
    return failures


