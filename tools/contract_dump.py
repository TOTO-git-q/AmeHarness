"""Dump the current kernel contract as Markdown."""

import argparse
import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import board  # noqa: E402
from ameharness.contracts import TRANSITIONS  # noqa: E402


def cli_lines():
    def walk(parser, prefix=""):
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in sorted(action.choices.items()):
                    command = f"{prefix} {name}".strip()
                    options = [max(item.option_strings, key=len) if item.option_strings else item.dest
                               for item in child._actions if not isinstance(item, argparse._SubParsersAction)]
                    yield f'{command}: {" ".join(sorted(options))}'
                    yield from walk(child, command)

    yield from walk(board.build_parser())


def key_paths(obj, depth):
    for name, value in obj.items():
        if name.startswith('_'):
            continue
        yield name
        if depth > 1 and isinstance(value, dict):
            for child in key_paths(value, depth - 1):
                yield f'{name}.{child}'


def kit_lines():
    for name, depth in (('defaults', 3), ('adapters', 2)):
        obj = json.loads((ROOT / 'kit' / f'{name}.json').read_text(encoding='utf-8'))
        yield from (f'{name}: {key}' for key in key_paths(obj, depth))


def render():
    kernel = '\n'.join(p.read_text(encoding='utf-8') for p in sorted((ROOT / 'ameharness').rglob('*.py')))
    sources = (ROOT / 'board.py').read_text(encoding='utf-8') + '\n' + kernel
    server = (ROOT / 'hub_server.py').read_text(encoding='utf-8')
    drivers = [path.read_text(encoding='utf-8') for path in (ROOT / 'drivers').glob('*.py')]
    http = re.findall(r'''['"](/api/[^'"\s]*)['"]''', server)
    http += re.findall(r'''r['"]\^?(/api/[^'"]*)['"]''', server)
    kinds = re.findall(r'''(?:\bappend_entry\(\s*(?:[^,\n]+,\s*){2}|\bcall\.append\(\s*)
                           kind\s*=\s*['"]([a-z][a-z0-9_]*)['"]''', kernel, re.VERBOSE)
    session_files = re.findall(r'''/\s*f?['"]([\w.{}-]+\.(?:json|jsonl|md|patch|log|txt|lock))['"]''', kernel)
    session_files += re.findall(r'''['"]turns/\{[^}]+\}/([\w.-]+)['"]''', kernel)
    sections = (
        ('CLI', cli_lines()),
        ('HTTP', http),
        ('ENV', re.findall(r'HARNESS_[A-Z_]+', '\n'.join([sources, server, *drivers]))),
        ('KIT', kit_lines()),
        ('ENTRY KINDS', [*TRANSITIONS, *kinds]),
        ('SESSION FILES', session_files),
    )
    return '\n\n'.join('\n'.join([f'## {title}', '', *(f'- {line}' for line in sorted(set(lines)))])
                       for title, lines in sections) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--write', action='store_true')
    output = render().encode('utf-8')
    if parser.parse_args().write:
        (ROOT / 'CONTRACT.md').write_bytes(output)
    else:
        sys.stdout.buffer.write(output)


if __name__ == '__main__':
    main()
