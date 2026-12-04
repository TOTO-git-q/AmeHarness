#!/usr/bin/env python3
"""Harness Board CLI and compatibility imports."""
from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import sys
import time
import uuid

from ameharness import browser, facade, mcp_bridge, runner
from ameharness.contracts import BoardError, INFLIGHT, entry_seq
from ameharness.facade import (
    ROOT, add_seat, archive_session, cancel_wake, clear_queue, create_session, delete_seat, delete_session,
    fork_seat, get_log, get_seat, get_state, get_turn, hub, hub_info, inline_baseline, list_sessions,
    load_session, mark, patch_seat, post_entry, preview, recover, release, schedule_wake, session_ref,
    set_hub_dir, start_turn, stop, stop_all, topology, turn_delivery_status, unarchive_session, wait_for_delivery,
)
from ameharness.files import fs_locate, load_steps, manual_step, resolve, restore, targets, upload


def out(obj, *, compact=False) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=None if compact else 1) + '\n')
    sys.stdout.flush()


def _json_arg(s, cwd=None):
    if not s:
        return None
    if s.startswith('@'):
        return json.loads((Path(cwd or '.') / s[1:]).read_text(encoding='utf-8-sig'))
    return json.loads(s)


SEAT_CLI_FIELDS = ('harness', 'model', 'effort', 'cwd', 'access', 'scope', 'label', 'preset', 'worktree', 'receipt')


def _add_seat_fields(parser):
    for key in SEAT_CLI_FIELDS:
        if key == 'worktree':
            parser.add_argument('--worktree', action=argparse.BooleanOptionalAction, default=None,
                                help='use an isolated Git worktree for the seat')
        else:
            parser.add_argument('--' + key)


def build_parser(parser_class=argparse.ArgumentParser, session_type=None):
    ap = parser_class(prog='board.py', description='ameharness CLI (outputs JSON)')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('-s', '--session', type=session_type)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('init', parents=[common])
    p.add_argument('--title', default='')
    p.add_argument('--cwd')
    p.add_argument('--roots', nargs='*')
    sub.add_parser('sessions')
    sub.add_parser('state', parents=[common])
    p = sub.add_parser('standing', parents=[common],
                       help='where the session stands for the person: who works on what, what was said to them, what waits for their word')
    p.add_argument('--after', type=int, help='only what was said to the person after this board seq')
    p.add_argument('--wait', type=float, default=0,
                   help='wait up to this many seconds until the session is quiet or asks the person something')
    sub.add_parser('recover', parents=[common], help='resume unfinished settlement and reclaim abandoned turns')
    p = sub.add_parser('post', parents=[common])
    p.add_argument('--kind', default='msg')
    p.add_argument('--text', default=argparse.SUPPRESS)
    p.add_argument('--to', nargs='*')
    p.add_argument('--re', type=entry_seq)
    p.add_argument('--refs', help='JSON list or @file')
    p.add_argument('--data', help='JSON object or @file')
    p.add_argument('--from', dest='from_')
    p = sub.add_parser('mark', parents=[common])
    p.add_argument('--re', type=entry_seq, required=True)
    p.add_argument('--op', required=True)
    p.add_argument('--text', default=argparse.SUPPRESS)
    p.add_argument('--run', action='store_true')
    p = sub.add_parser('seat', parents=[common])
    p.add_argument('id', nargs='?')
    _add_seat_fields(p)
    p.add_argument('--json', help='JSON patch object or @file')
    actions = p.add_mutually_exclusive_group()
    actions.add_argument('--delete', action='store_true', help='remove the seat and its Git worktree')
    actions.add_argument('--clear-queue', action='store_true')
    p.add_argument('--force', action='store_true', help='allow deletion of an unmerged worktree')
    p.add_argument('--seat', dest='src', help='legacy spelling of `fork --seat <src> --id <new>`')
    p.add_argument('--id', dest='new_id')
    p = sub.add_parser('fork', parents=[common], help='new seat continuing <src>\'s native conversation')
    p.add_argument('--seat', dest='src', required=True)
    p.add_argument('--id', dest='new_id', required=True)
    _add_seat_fields(p)
    p.add_argument('--json', help='JSON object or @file merged into the new seat')
    p = sub.add_parser('run', parents=[common])
    p.add_argument('--seat', required=True)
    p.add_argument('--text', default=argparse.SUPPRESS)
    p.add_argument('--re', type=entry_seq)
    p.add_argument('--refs', help='JSON list or @file')
    p.add_argument('--model')
    p.add_argument('--effort')
    p.add_argument('--fresh', action='store_true')
    p.add_argument('--timeout', type=float)
    wait_mode = p.add_mutually_exclusive_group()
    wait_mode.add_argument('--detach', action='store_true')
    wait_mode.add_argument('--wait', action='store_true')
    p.add_argument('--full', action='store_true')
    p.add_argument('--allow-prose', action='store_true',
                   help='a receipt seat (8.20) may answer this turn in free text, marked untrusted')
    p = sub.add_parser('wake', parents=[common], help='an alarm: the seat (default: you, or the lead) carries on later')
    p.add_argument('--seat')
    timing = p.add_mutually_exclusive_group()
    timing.add_argument('--in', dest='in_', help='after this long: 90s, 30m, 2h, 1h30m')
    timing.add_argument('--at', help='at this ISO time')
    timing.add_argument('--cancel', type=int, help='cancel the alarm with this id')
    p.add_argument('--when', help='a command that tells by exit code 0 that what the seat waits for has happened: '
                                  'the alarm goes off then, and at its time at the latest')
    p.add_argument('--text', default=argparse.SUPPRESS, help='what to pick up when it fires')
    for command in ('run', 'wake'):
        sub.choices[command].add_argument('--project', '--project-id', dest='project_id')
        sub.choices[command].add_argument('--attempt-id')
    p = sub.add_parser('hub')
    p.add_argument('--set', dest='hub_dir')
    p.add_argument('--migrate', action='store_true')
    p = sub.add_parser('stop', parents=[common])
    p.add_argument('--seat')
    p.add_argument('--turn')
    p = sub.add_parser('release', parents=[common])
    p.add_argument('--seat', required=True)
    p.add_argument('--reason', default='manual')
    p = sub.add_parser('merge', parents=[common],
                       help="bring what a worktree seat did into the main workspace, as uncommitted changes")
    p.add_argument('--seat', required=True)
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
    _add_v2_commands(sub, common)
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
            runner.execute_turn(hub(), a.sid, a.tid)
            return 0
        if a.cmd == '_inline':
            inline_baseline(a.sid, a.n)
            return 0
        if a.cmd == 'init':
            emit({'ok': True, 'session': create_session(a.title, a.cwd, a.roots, sid=a.session, inline='detach')})
            return 0
        if a.cmd == 'sessions':
            emit({'ok': True, 'sessions': list_sessions()})
            return 0
        if a.cmd == 'hub':
            emit({'ok': True, **(set_hub_dir(a.hub_dir, a.migrate) if a.hub_dir else hub_info())})
            return 0
        if a.cmd == '_mcp':
            mcp_bridge.serve_stdio(hub(), a.token or os.environ.get('HARNESS_MCP_TOKEN'))
            return 0
        if a.cmd == 'quota':
            emit({'ok': True, 'quotas': facade.quotas(a.refresh)})
            return 0
        if a.cmd == 'browser' and a.action == 'abandon-takeover':
            emit({'ok': True, **browser.abandon_takeover(hub(), a.instance_id, reason=a.reason)})
            return 0
        sid = session_ref(a.session)
    if a.cmd == 'state':
        emit(get_state(sid))
    elif a.cmd == 'standing':
        until = time.monotonic() + (a.wait or 0)
        view = facade.standing(sid, a.after)
        while not (view['quiet'] or view['asks']) and time.monotonic() < until:
            time.sleep(2)
            view = facade.standing(sid, a.after)
        emit({'ok': True, **view})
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
        options = {'seat': a.seat, 'project_id': a.project_id, 'attempt_id': a.attempt_id, 'when': a.when}
        if a.cancel is not None:
            if hasattr(a, 'text') or any(options.values()):
                raise BoardError('--cancel cannot be combined with wake scheduling options')
            emit({'ok': True, **cancel_wake(sid, a.cancel)})
        elif not hasattr(a, 'text') and not a.in_ and not a.at and not any(options.values()):
            emit({'ok': True, 'wakes': load_session(sid).get('wakes') or []})
        else:
            emit({'ok': True, **schedule_wake(sid, {**options, 'in': a.in_, 'at': a.at, 'text': getattr(a, 'text', '')})})
    elif a.cmd == 'fork' or (a.cmd == 'seat' and a.id == 'fork' and a.src):  # the latter: legacy spelling
        body = _cli_seat_patch(a, cwd)
        body['id'] = a.new_id
        emit({'ok': True, 'seat': fork_seat(sid, a.src, body)})
    elif a.cmd == 'seat':
        if a.force and not a.delete:
            raise BoardError('--force requires --delete')
        if (a.delete or a.clear_queue) and not a.id:
            raise BoardError('a seat id is required')
        if not a.id:
            emit({'ok': True, 'seats': get_state(sid)['seats']})
        elif a.clear_queue:
            emit({'ok': True, **clear_queue(sid, a.id)})
        elif a.delete:
            emit({'ok': True, **delete_seat(sid, a.id, force=a.force)})
        else:
            patch = _cli_seat_patch(a, cwd)
            exists = any(seat['id'] == a.id for seat in get_state(sid)['seats'])
            seat = patch_seat(sid, a.id, patch) if exists else add_seat(sid, {'id': a.id, **patch})
            emit({'ok': True, 'seat': seat})
    elif a.cmd == 'run':
        detach = bool(not a.wait and (a.detach or os.environ.get('HARNESS_BOARD_TURN')))
        delivery_id = f'cli:{uuid.uuid4().hex}' if a.wait else None
        t = start_turn(sid, a.seat, text=getattr(a, 'text', None), model=a.model, effort=a.effort, fresh=a.fresh,
                       detach=detach, timeout=a.timeout, refs=_json_arg(a.refs, cwd), re_=a.re,
                       allow_prose=bool(getattr(a, 'allow_prose', False)),
                       delivery_id=delivery_id, project_id=a.project_id, attempt_id=a.attempt_id)
        if t.get('approval_pending'):
            result = {**t, 'ok': False, **facade.delivery_verdict({'status': 'approval_pending'})} if a.wait else t
        else:
            if a.wait and (t.get('queued') or t.get('status') in INFLIGHT):
                t = wait_for_delivery(sid, a.seat, {**t, 'delivery_id': delivery_id})
            verdict = facade.delivery_verdict(t) if a.wait else {}
            if t.get('queued'):
                result = {**t, 'ok': not a.wait, 'turn': None, **verdict}
            else:
                outcome = turn_delivery_status(t)
                ok = outcome == 'done' and verdict['process_exit_code'] == 0 if a.wait else outcome in (*INFLIGHT, 'done')
                result = {'ok': ok, 'turn': t, **({'delivery_status': outcome, **verdict} if a.wait else {})}
        if not a.wait and not a.full:
            queued = bool(result.get('queued'))
            pending = result.get('approval_pending')
            row = result.get('turn') or result.get('queued_item') or result.get('approval') or {}
            status = 'approval_pending' if pending else 'queued' if queued else row['status']
            emit({'ok': result.get('ok', True), 'turn': (result.get('turn') or {}).get('id'), 'queued': queued, 'seat': a.seat,
                  'status': status, 'project': row.get('project_id'), **({'approval_pending': True} if pending else {})})
        else:
            emit(result)
        # a dispatch held for approval went out as far as it can: it is not a failure of the command
        return 0 if result.get('ok', True) else 1
    elif a.cmd == 'stop':
        emit({'ok': True, **stop(sid, a.seat, a.turn)})
    elif a.cmd == 'release':
        emit({'ok': True, 'seat': release(sid, a.seat, a.reason)})
    elif a.cmd == 'merge':
        emit({'ok': True, **facade.worktree_merge(sid, a.seat)})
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
        after = a.after if a.after is not None else get_state(sid)['seq']
        while True:
            for e in get_log(sid, after):
                sys.stdout.write(json.dumps(e, ensure_ascii=False) + '\n')
                after = e['seq']
            sys.stdout.flush()
            time.sleep(0.5)
    else:
        result = {'ok': True, **_v2_command(a, sid, cwd)}
        emit(result)
        return 0 if result['ok'] else 1
    return 0


def _add_v2_commands(sub, common):
    def group(name, help_text, actions):
        parent = sub.add_parser(name, help=help_text, description=help_text)
        parent.add_argument('-s', '--session')
        children = parent.add_subparsers(dest='action', required=True)
        parsers = {}
        for action, description in actions.items():
            child = children.add_parser(action, help=description, description=description)
            child.add_argument('-s', '--session', default=argparse.SUPPRESS)
            parsers[action] = child
        return parsers

    sub.add_parser('_mcp', help='serve turn-scoped MCP over stdio').add_argument('--token')
    sub.add_parser('quota', help='show observed Anthropic, OpenAI and Google quotas').add_argument(
        '--refresh', action='store_true', help='request fresh quota telemetry from AGY')
    sub.add_parser('heartbeat', parents=[common], help='show the latest session heartbeat').add_argument(
        '--once', action='store_true', help='evaluate one session heartbeat now')
    group('meta', 'run board curation or critique', {'run': 'dispatch the selected meta role'})['run'].add_argument(
        'role', choices=('curator', 'critic'))
    session = sub.add_parser('session', parents=[common], help='show or set the session lead and dispatch confirmation')
    session.add_argument('--lead', '--lead-seat', dest='lead_seat')
    session.add_argument('--confirm-dispatch', action=argparse.BooleanOptionalAction, default=None,
                         help='require human confirmation for delegated dispatch')
    sub.add_parser('health-hooks', parents=[common], help='list or replace local hub health hooks').add_argument(
        '--json', '--set', help='replace hooks with a JSON array or an object containing hooks, or @file')

    project = group('project', 'manage projects, verification gates and continuations', {
        'create': 'create a project with a goal and acceptance criteria',
        'show': 'show project state and closure evidence',
        'pause': 'pause project automation',
        'resume': 'resume project automation',
        'checkpoint': 'record the current project checkpoint',
        'gate': 'record a gate observation supplied by the caller',
        'gate-run': 'execute a gate and record independently verified evidence',
        'close': 'close a project after checking its delivery and gates',
        'continuations': 'list project continuations',
        'cancel-continuation': 'cancel a pending continuation',
        'event': 'publish a deduplicated external event',
    })
    for name, child in project.items():
        if name != 'create':
            child.add_argument('project_id', nargs='?')
        child.add_argument('--id', '--project', '--project-id', dest='id')
        if name in ('create', 'checkpoint', 'gate'):
            child.add_argument('--json', '--data', help='JSON object or @file')
    project['create'].add_argument('--goal')
    project['create'].add_argument('--acceptance')
    for name in ('create', 'checkpoint'):
        project[name].add_argument('--owner-seat')
        project[name].add_argument('--stage')
    project['checkpoint'].add_argument('--checkpoint')
    project['checkpoint'].add_argument('--expected-version', type=int)
    project['gate'].add_argument('--criterion-id')
    project['gate'].add_argument('--command')
    project['gate'].add_argument('--exit-code', type=int)
    project['gate'].add_argument('--cwd')
    project['gate'].add_argument('--attempt-id')
    project['gate-run'].add_argument('--criterion-id', required=True)
    project['gate-run'].add_argument('--command', required=True, help='local shell command to execute')
    project['gate-run'].add_argument('--cwd', help='defaults to the session workspace')
    project['gate-run'].add_argument('--timeout-sec', type=float)
    project['close'].add_argument('--force', action='store_true', help='override failed closure checks')
    project['continuations'].add_argument('--status')
    project['cancel-continuation'].add_argument('continuation_id', nargs='?')
    project['cancel-continuation'].add_argument('--continuation-id', dest='cid')
    project['event'].add_argument('--event', required=True)
    project['event'].add_argument('--event-id', required=True)
    project['event'].add_argument('--data', help='JSON event payload or @file')

    approval = group('approval', 'inspect or decide dispatch approvals', {
        'list': 'list dispatch approvals', 'approve': 'authorize a pending dispatch', 'reject': 'reject a pending dispatch',
    })
    approval['list'].add_argument('--status')
    for action in ('approve', 'reject'):
        approval[action].add_argument('approval_id', nargs='?')
        approval[action].add_argument('--id', '--approval-id', dest='id')

    subtasks = group('subtask', 'track external subtask work and evidence', {
        'register': 'register a subtask attempt', 'event': 'ingest a subtask event',
        'list': 'list subtasks', 'replay': 'replay subtask events from a hub sequence',
        'import': 'import external subtask summaries', 'conflicts': 'list conflicting subtask event payloads',
    })
    for action in ('register', 'event', 'import'):
        subtasks[action].add_argument('--json', '--data', help='JSON object or @file')
    for action in ('register', 'event', 'list', 'replay'):
        subtasks[action].add_argument('--task-id')
    for action in ('register', 'event'):
        subtasks[action].add_argument('--attempt', type=int)
    for action in ('register', 'list', 'import', 'conflicts'):
        subtasks[action].add_argument('--parent-turn-id')
    for action in ('register', 'list'):
        subtasks[action].add_argument('--project-id')
    subtasks['replay'].add_argument('--after', '--after-hub-seq', dest='after_hub_seq', type=int, default=0)
    subtasks['event'].add_argument('--event')
    subtasks['import'].add_argument('--summaries')

    browsers = group('browser', 'manage browser seat bindings and takeover', {
        'bind': 'bind a verified browser page to a seat',
        'abandon-takeover': 'release takeover and flag the instance for reconciliation',
    })
    for child in browsers.values():
        child.add_argument('--instance-id', required=True)
    browsers['bind'].add_argument('--seat', '--seat-id', dest='seat_id', required=True)
    browsers['bind'].add_argument('--target-id', required=True)
    browsers['bind'].add_argument('--url', required=True)
    browsers['bind'].add_argument('--conversation-id')
    browsers['abandon-takeover'].add_argument('--reason', default='operator_abandoned')


def _identifier(positional, option, label, *, required=True):
    if positional and option:
        raise BoardError(f'give {label} only once')
    value = positional or option
    if required and not value:
        raise BoardError(f'{label} is required')
    return value


def _v2_command(a, sid, cwd):
    if a.cmd == 'session':
        patch = {}
        if a.lead_seat is not None:
            patch['lead_seat'] = a.lead_seat
        if a.confirm_dispatch is not None:
            patch['auto'] = {'confirm_dispatch': a.confirm_dispatch}
        session = facade.patch_session(sid, patch) if patch else load_session(sid)
        return {'session': session, 'lead_seat': session['lead_seat'], 'confirm_dispatch': session['confirm_dispatch']}
    if a.cmd == 'health-hooks':
        body = _json_arg(a.json, cwd)
        return facade.health_hooks(sid, body if isinstance(body, dict) else {'hooks': body} if a.json else None)
    if a.cmd == 'browser':
        return {'binding': facade.bind_browser(instance_id=a.instance_id, session_id=sid, seat_id=a.seat_id,
                                               target_id=a.target_id, url=a.url, conversation_id=a.conversation_id)}
    if a.cmd == 'heartbeat':
        return facade.heartbeat_once(sid) if a.once else facade.heartbeat_status(sid)
    if a.cmd == 'meta':
        return facade.run_meta(sid, a.role)
    if a.cmd == 'approval':
        if a.action == 'list':
            return {'approvals': facade.list_approvals(sid, a.status)}
        return facade.decide_approval(sid, _identifier(a.approval_id, a.id, 'approval id'), a.action)
    if a.cmd == 'project' and a.action == 'event':
        pid = _identifier(a.project_id, a.id, 'project id', required=False)
        return facade.project_action(sid, a.action, pid, {'event': a.event, 'event_id': a.event_id,
                                                          'data': _json_arg(a.data, cwd)})
    body = _json_arg(getattr(a, 'json', None), cwd) or {}
    if not isinstance(body, dict):
        raise BoardError('expected a JSON object')
    for key in ('goal', 'owner_seat', 'stage', 'criterion_id', 'command', 'exit_code', 'cwd', 'attempt_id',
                'expected_version', 'task_id', 'attempt', 'parent_turn_id', 'after_hub_seq', 'force', 'status',
                'timeout_sec'):
        value = getattr(a, key, None)
        if value is not None:
            body[key] = value
    for key in ('acceptance', 'checkpoint', 'event', 'summaries'):
        value = getattr(a, key, None)
        if value is not None:
            body[key] = _json_arg(value, cwd)
    if a.cmd == 'project':
        if a.action == 'create' and a.id:
            body['project_id'] = a.id
        positional = getattr(a, 'project_id', None)
        if a.action == 'cancel-continuation':
            cid = _identifier(a.continuation_id, a.cid, 'continuation id', required=False)
            if cid is None:
                cid, positional = positional, None
            pid = _identifier(positional, a.id, 'project id', required=False)
            return {'continuation': facade.project_action(sid, a.action, pid, {
                'continuation_id': _identifier(cid, None, 'continuation id')})}
        pid = _identifier(positional, a.id, 'project id', required=a.action != 'create')
        result = facade.project_action(sid, a.action, pid, body)
        if a.action == 'close':
            return result
        key = {'gate': 'evidence', 'gate-run': 'evidence', 'continuations': 'continuations'}.get(a.action, 'project')
        return {key: result}
    if getattr(a, 'project_id', None):
        body['project_id'] = a.project_id
    return facade.subtask_action(sid, a.action, body)


def main(argv=None):
    with suppress(Exception):
        sys.stdout.reconfigure(encoding='utf-8')
    args = build_parser().parse_args(argv)
    try:
        compact = args.cmd == 'run' and not args.wait and not args.full
        return _execute_cli(args, emit=lambda obj: out(obj, compact=compact))
    except BoardError as error:
        verdict = facade.delivery_verdict({}) if args.cmd == 'run' and args.wait else {}
        out({'ok': False, 'error': str(error), 'status': error.status, **verdict, **error.extra})
        return 2
    except (OSError, TypeError, ValueError) as error:
        verdict = facade.delivery_verdict({}) if args.cmd == 'run' and args.wait else {}
        out({'ok': False, 'error': str(error), 'status': 400, **verdict})
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
