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

from harness import facade, mcp_bridge, runner
from harness.contracts import BoardError, INFLIGHT
from harness.facade import (
    ROOT, add_seat, archive_session, cancel_wake, clear_queue, create_session, delete_seat, delete_session,
    fork_seat, get_log, get_seat, get_state, get_turn, hub, hub_info, inline_baseline, list_sessions,
    load_session, mark, patch_seat, post_entry, preview, recover, release, schedule_wake, session_ref,
    set_hub_dir, start_turn, stop, stop_all, topology, turn_delivery_status, unarchive_session, wait_for_delivery,
)
from harness.files import fs_locate, load_steps, manual_step, resolve, restore, targets, upload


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
    ap = parser_class(prog='board.py', description='harness-board CLI (outputs JSON)')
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
            exists = any(seat['id'] == a.id for seat in get_state(sid)['seats'])
            seat = patch_seat(sid, a.id, patch) if exists else add_seat(sid, {'id': a.id, **patch})
            emit({'ok': True, 'seat': seat})
    elif a.cmd == 'run':
        detach = bool(not a.wait and (a.detach or os.environ.get('HARNESS_BOARD_TURN')))
        delivery_id = f'cli:{uuid.uuid4().hex}' if a.wait else None
        t = start_turn(sid, a.seat, text=getattr(a, 'text', None), model=a.model, effort=a.effort, fresh=a.fresh,
                       detach=detach, timeout=a.timeout, refs=_json_arg(a.refs, cwd), re_=a.re,
                       allow_prose=bool(getattr(a, 'allow_prose', False)),
                       delivery_id=delivery_id)
        if t.get('approval_pending'):
            emit(t)
            return 0
        if a.wait and (t.get('queued') or t.get('status') in INFLIGHT):
            t = wait_for_delivery(sid, a.seat, {**t, 'delivery_id': delivery_id})
        if t.get('queued'):
            emit({'ok': True, **t, 'turn': None})
            return 0
        outcome = turn_delivery_status(t)
        ok = outcome == 'done' if a.wait else outcome in (*INFLIGHT, 'done')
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
        after = a.after if a.after is not None else get_state(sid)['seq']
        while True:
            for e in get_log(sid, after):
                sys.stdout.write(json.dumps(e, ensure_ascii=False) + '\n')
                after = e['seq']
            sys.stdout.flush()
            time.sleep(0.5)
    else:
        emit({'ok': True, **_v2_command(a, sid, cwd)})
    return 0


def _add_v2_commands(sub, common):
    def group(name, actions):
        parent = sub.add_parser(name)
        parent.add_argument('-s', '--session')
        children = parent.add_subparsers(dest='action', required=True)
        parsers = {}
        for action in actions:
            child = children.add_parser(action)
            child.add_argument('-s', '--session', default=argparse.SUPPRESS)
            parsers[action] = child
        return parsers

    sub.add_parser('_mcp').add_argument('--token')
    sub.add_parser('quota').add_argument('--refresh', action='store_true')
    sub.add_parser('heartbeat', parents=[common]).add_argument('--once', action='store_true')
    group('meta', ['run'])['run'].add_argument('role', choices=('curator', 'critic'))

    project = group('project', ('create', 'show', 'pause', 'resume', 'checkpoint', 'gate'))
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
    project['gate'].add_argument('--inputs', nargs='*')

    approval = group('approval', ('list', 'approve', 'reject'))
    approval['list'].add_argument('--status')
    for action in ('approve', 'reject'):
        approval[action].add_argument('approval_id', nargs='?')
        approval[action].add_argument('--id', '--approval-id', dest='id')

    subtasks = group('subtask', ('register', 'event', 'list', 'replay', 'import'))
    for action in ('register', 'event', 'import'):
        subtasks[action].add_argument('--json', '--data', help='JSON object or @file')
    for action in ('register', 'event', 'list', 'replay'):
        subtasks[action].add_argument('--task-id')
    for action in ('register', 'event'):
        subtasks[action].add_argument('--attempt', type=int)
    for action in ('register', 'list', 'import'):
        subtasks[action].add_argument('--parent-turn-id')
    for action in ('register', 'list'):
        subtasks[action].add_argument('--project-id')
    subtasks['replay'].add_argument('--after', '--after-hub-seq', dest='after_hub_seq', type=int, default=0)
    subtasks['event'].add_argument('--event')
    subtasks['import'].add_argument('--summaries')


def _v2_command(a, sid, cwd):
    if a.cmd == 'heartbeat':
        return facade.heartbeat_once(sid) if a.once else facade.heartbeat_status(sid)
    if a.cmd == 'meta':
        return facade.run_meta(sid, a.role)
    if a.cmd == 'approval':
        if a.action == 'list':
            return {'approvals': facade.list_approvals(sid, a.status)}
        return facade.decide_approval(sid, a.approval_id or a.id, a.action)
    body = _json_arg(getattr(a, 'json', None), cwd) or {}
    if not isinstance(body, dict):
        raise BoardError('expected a JSON object')
    for key in ('goal', 'owner_seat', 'stage', 'criterion_id', 'command', 'exit_code', 'inputs', 'cwd', 'attempt_id',
                'expected_version', 'task_id', 'attempt', 'parent_turn_id', 'after_hub_seq'):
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
        pid = getattr(a, 'project_id', None) or a.id
        result = facade.project_action(sid, a.action, pid, body)
        return {'evidence' if a.action == 'gate' else 'project': result}
    if getattr(a, 'project_id', None):
        body['project_id'] = a.project_id
    return facade.subtask_action(sid, a.action, body)


def main(argv=None):
    with suppress(Exception):
        sys.stdout.reconfigure(encoding='utf-8')
    args = build_parser().parse_args(argv)
    try:
        return _execute_cli(args)
    except BoardError as error:
        out({'ok': False, 'error': str(error), 'status': error.status, **error.extra})
        return 2
    except (OSError, TypeError, ValueError) as error:
        out({'ok': False, 'error': str(error), 'status': 400})
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
