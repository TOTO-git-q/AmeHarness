"""Split board.py along the boundaries in REWRITE_SPEC §3."""

import argparse
import ast
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BOARD = ROOT / 'board.py'
KERNEL = ROOT / 'kernel'
PARTS = (
    ('base', 'IS_WIN', '_NO_WINDOW'),
    ('sessions', 'SID_RX', 'delete_session'),
    ('log', '_ECACHE', 'with_state'),
    ('adapters', 'load_adapters', 'stdin_payload'),
    ('parsers', '_u', 'make_parser'),
    ('markers', '_FENCE_RX', 'marker_entry'),
    ('receipt', 'receipt_policy', '_refuse_receipt_prose'),
    ('seats', 'SEAT_SHELL', 'plan_mode'),
    ('prompt', '_rel_display', 'preview'),
    ('probe', '_ignore_rx', 'recover_prev_from_git'),
    ('files', '_lazy_store', 'lens_file'),
    ('state', 'list_turns', 'topology'),
    ('entries', 'post_entry', 'say'),
    ('wake', '_DUR_RX', 'fire_due_wakes'),
    ('turns', 'upload', 'spawn_runner'),
    ('workspace', '_ws_dir', 'worktree_merge'),
    ('run', '_Prober', '_attempt'),
    ('settle', '_close_turn', 'stop_all'),
    ('inbox', 'do_action', 'kit_write'),
    ('cli', 'out', '_run_reply_acts'),
)
PART_HEADER = (
    "# Part of board.py's namespace: loaded by board.py with exec, in KERNEL_PARTS order (REWRITE_SPEC §3).\n"
    '# ruff: noqa\n'
).encode('utf-8')
LOADER = b"""KERNEL_PARTS = ('base', 'sessions', 'log', 'adapters', 'parsers', 'markers', 'receipt', 'seats', 'prompt',
                'probe', 'files', 'state', 'entries', 'wake', 'turns', 'workspace', 'run', 'settle', 'inbox', 'cli')


def _load_kernel_parts():
    # inside a function: the loop's own names never land in board's namespace (a top-level `_f` once replaced
    # kernel/prompt.py's function _f, 2026-12-01)
    here = os.path.dirname(os.path.abspath(__file__))
    for part in KERNEL_PARTS:
        path = os.path.join(here, 'kernel', part + '.py')
        with open(path, encoding='utf-8') as fh:
            exec(compile(fh.read(), path, 'exec'), globals())


_load_kernel_parts()
"""


def statement_lines(source):
    positions = {}
    for node in ast.parse(source, filename='board.py').body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # A decorated definition starts at its first decorator.
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            positions[node.name] = first - 1
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    positions[target.id] = node.lineno - 1
    return positions


def split():
    source = BOARD.read_bytes()
    lines = source.splitlines(keepends=True)
    positions = statement_lines(source)
    starts = [positions[first] for _, first, _ in PARTS] + [positions['main']]
    chunks = {}
    for (name, first, last), start, end in zip(PARTS, starts, starts[1:]):
        if last not in positions or not start <= positions[last] < end:
            raise SystemExit(f'{name}.py: {last} is outside the range starting at {first}')
        chunks[name] = b''.join(lines[start:end])
    KERNEL.mkdir()
    for name, content in chunks.items():
        (KERNEL / f'{name}.py').write_bytes(PART_HEADER + content)
    BOARD.write_bytes(b''.join(lines[:starts[0]]) + LOADER + b''.join(lines[starts[-1]:]))


def check():
    source = BOARD.read_bytes()
    assert source.count(LOADER) == 1, 'board.py: expected the REWRITE_SPEC loader exactly once'
    head, tail = source.split(LOADER)
    chunks = []
    for name, _, _ in PARTS:
        part = (KERNEL / f'{name}.py').read_bytes()
        assert part.startswith(PART_HEADER), f'kernel/{name}.py: incorrect header'
        chunks.append(part[len(PART_HEADER):])
    before = subprocess.check_output(['git', 'show', 'HEAD:board.py'], cwd=ROOT)
    assert head + b''.join(chunks) + tail == before, 'Reconstructed board.py differs from HEAD:board.py'
    print('Reconstructed board.py matches HEAD:board.py byte for byte.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    if parser.parse_args().check:
        check()
    else:
        split()


if __name__ == '__main__':
    main()
