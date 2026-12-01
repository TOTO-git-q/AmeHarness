#!/usr/bin/env python3
"""Select AmeHarness tests or statically check Python tests for padding."""

import argparse
import ast
import builtins
from collections import Counter
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tokenize


SUITES = {
    **dict.fromkeys(('ameharness/adapters.py', 'ameharness/config.py', 'kit/defaults.json', 'defaults.json'), 'foundation'),
    **dict.fromkeys(('ameharness/runner.py', 'ameharness/prompt.py', 'ameharness/receipt.py', 'ameharness/markers.py'), 'runner'),
    'ameharness/mcp_bridge.py': 'mcp',
    'ameharness/engine.py': 'engine',
    'ameharness/browser.py': 'browser_dot',
    'drivers/gemini_web.py': 'browser_dot',
    **dict.fromkeys(('hub_server.py', 'ameharness/facade.py', 'facade.py', 'board.py'), 'facade_e2e'),
}
CORE = {'ameharness/contracts.py', 'ameharness/store.py'}
MOCKS = {'unittest.mock.' + name for name in ('Mock', 'MagicMock', 'AsyncMock', 'NonCallableMock', 'NonCallableMagicMock')}
PATCHES = {'unittest.mock.patch', 'unittest.mock.patch.object'}
SKIPS = {'pytest.skip', 'pytest.mark.skip', 'pytest.mark.skipif', 'unittest.skip', 'unittest.skipIf', 'unittest.skipUnless'}
COMMENTED_CHECK = re.compile(r'#\s*(?:assert\b(?!\s+that\b)|(?:\w+\.)+assert[A-Za-z_]+\s*\(|with\s+pytest\.raises\s*\()')


def path_name(path):
    path = path.replace('\\', '/')
    if os.path.isabs(path) and Path(path).drive.casefold() == Path.cwd().drive.casefold():
        path = os.path.relpath(path).replace('\\', '/')
    return Path(path).as_posix()


def is_test(path):
    name = Path(path).name
    return name.endswith('.py') and (name.startswith('test_') or name.endswith('_test.py'))


def select(files, full=False, *, missing=()):
    files = sorted(set(files))
    notes = []
    if any(path.startswith(('ui/', 'app/')) for path in files):
        notes.append('electron --selftest')
    tests = set()
    full = full or len(files) > 6 or bool(CORE.intersection(files))
    for path in files:
        if path in SUITES:
            tests.add(f'tests/v2/test_{SUITES[path]}.py')
        elif is_test(path):
            if path in missing:
                full = True
            else:
                tests.add(path)
        elif not path.startswith(('ui/', 'app/')) and Path(path).suffix in {'.py', '.json', '.toml', '.ini', '.cfg'}:
            full = True  # An unmapped code/config edit may affect any suite.
    return {'mode': 'full' if full else 'targeted', 'files': files,
            'pytest_args': ['tests/v2'] if full else sorted(tests), 'notes': notes}


def git(*args, cwd=None, check=True):
    return subprocess.run(['git', '--no-optional-locks', *args], cwd=cwd, check=check, capture_output=True)


def git_changes(revision, *, padding=False):
    root = Path(os.fsdecode(git('rev-parse', '--show-toplevel').stdout).rstrip('\r\n'))
    ref = git('rev-parse', '--verify', '--end-of-options', f'{revision or "HEAD"}^{{commit}}', cwd=root,
              check=bool(revision))
    base = ref.stdout.decode('ascii').strip()
    status = os.fsdecode(git('status', '--porcelain=v1', '-z', '--untracked-files=all', cwd=root).stdout)
    files, untracked = set(), set()
    records = iter(status.rstrip('\0').split('\0') if status else ())
    for record in records:
        flags, path = record[:2], record[3:]
        files.add(path)
        if flags == '??':
            untracked.add(path)
        if 'R' in flags or 'C' in flags:
            files.add(next(records))  # In -z output, the previous path follows the new path.
    renamed = {}
    if padding and base:
        changes = git('diff', '--name-status', '--find-renames', '-z', base, '--', cwd=root)
        records = iter(os.fsdecode(changes.stdout).rstrip('\0').split('\0') if changes.stdout else ())
        changed = set()
        for flags in records:
            path = next(records)
            changed.add(path)
            if flags.startswith(('R', 'C')):
                dest = next(records)
                changed.add(dest)
                if flags.startswith('R') and is_test(path) and is_test(dest):
                    renamed[dest] = path
        if revision:
            files = changed | untracked
    elif revision:
        changed = git('diff', '--name-only', '--no-renames', '-z', base, '--', cwd=root)
        files = (set(os.fsdecode(changed.stdout).split('\0')) - {''}) | untracked
    return root, base, sorted(files - set(renamed.values())), renamed


def dotted(node):
    if isinstance(node, ast.Attribute):
        return f'{dotted(node.value)}.{node.attr}'
    return node.id if isinstance(node, ast.Name) else ''


def qualified(node, aliases):
    first, dot, tail = dotted(node).partition('.')
    return aliases.get(first, first) + dot + tail


def imports(tree):
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                aliases[name.asname or name.name.split('.')[0]] = name.name if name.asname else name.name.split('.')[0]
        elif isinstance(node, ast.ImportFrom) and node.module:
            for name in node.names:
                aliases[name.asname or name.name] = f'{node.module}.{name.name}'
    return aliases


def scope_nodes(node):
    """Walk one scope in source order, leaving nested definitions for their own pass."""
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield child
            yield from scope_nodes(child)


def scopes(node, prefix=''):
    yield prefix, node
    for child in getattr(node, 'body', []):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield from scopes(child, f'{prefix}.{child.name}'.lstrip('.'))


def is_mock_check(node):
    return isinstance(node, ast.Attribute) and node.attr.startswith((
        'assert_called', 'assert_any_call', 'assert_has_calls', 'assert_not_called',
        'assert_awaited', 'assert_any_await', 'assert_has_awaits', 'assert_not_awaited',
    ))


def is_trivial(node):
    return isinstance(node, ast.Assert) and isinstance(node.test, ast.Constant) and bool(node.test.value)


def is_check(node, aliases):
    if isinstance(node, ast.Assert):
        return True
    if isinstance(node, ast.Call):
        return (qualified(node.func, aliases) in {'pytest.raises', 'pytest.warns', 'pytest.fail'}
                or isinstance(node.func, ast.Attribute) and node.func.attr.startswith('assert'))
    return False


def patch_target(call, aliases):
    if not call.args:
        return ''
    if qualified(call.func, aliases) == 'unittest.mock.patch':
        arg = call.args[0]
        return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else ''
    if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
        return f'{qualified(call.args[0], aliases)}.{call.args[1].value}'
    return ''


class MockAudit:
    """Track mock bindings and calls to code outside the test's mock setup."""

    def __init__(self, scope, aliases, mock_helpers):
        self.aliases = aliases
        self.mock_helpers = mock_helpers
        self.names = set()
        self.targets = set()
        self.checks = []
        self.target_called = False
        self.mock_return = False
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decorators = [d for d in reversed(scope.decorator_list) if self.is_patch(d)]
            for decorator in decorators:
                self.targets.add(patch_target(decorator, aliases))
            args = [a.arg for a in (*scope.args.posonlyargs, *scope.args.args) if a.arg not in {'self', 'cls'}]
            injecting = [d for d in decorators if len(d.args) <= (2 if qualified(d.func, aliases).endswith('.object') else 1)
                         and not any(k.arg == 'new' for k in d.keywords)]
            self.names.update(args[:len(injecting)])
        # Decorators are setup and may contain arbitrary fixture expressions.
        for statement in getattr(scope, 'body', []):
            if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.visit(statement)

    def is_patch(self, node):
        return isinstance(node, ast.Call) and qualified(node.func, self.aliases) in PATCHES

    def is_mock(self, node):
        name = dotted(node)
        reference = qualified(node, self.aliases)
        if name and (name.partition('.')[0] in self.names or any(
                reference == target or reference.startswith(target + '.') for target in self.targets if target)):
            return True
        if isinstance(node, (ast.Attribute, ast.Subscript)):
            return self.is_mock(node.value)
        if isinstance(node, ast.Call):
            return (self.is_mock(node.func) or self.is_patch(node)
                    or qualified(node.func, self.aliases) in MOCKS or dotted(node.func) in self.mock_helpers)
        return False

    def visit(self, node):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            outer_targets = self.targets.copy()
            for child in ast.iter_child_nodes(node):
                self.visit(child)
            self.targets = outer_targets
            return
        if isinstance(node, ast.withitem) and self.is_patch(node.context_expr):
            self.targets.add(patch_target(node.context_expr, self.aliases))
            if isinstance(node.optional_vars, ast.Name):
                self.names.add(node.optional_vars.id)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            mock_value = self.is_mock(node.value)
            for target in targets:
                if isinstance(target, ast.Name):
                    (self.names.add if mock_value else self.names.discard)(target.id)
        if isinstance(node, ast.Return):
            self.mock_return |= self.is_mock(node.value)
        if is_check(node, self.aliases):
            if isinstance(node, ast.Assert):
                mock = any(self.is_mock(part) for part in ast.walk(node.test))
            else:
                mock = is_mock_check(node.func) or any(self.is_mock(arg) for arg in node.args)
            self.checks.append((node, mock))
        elif isinstance(node, ast.Call):
            name = qualified(node.func, self.aliases)
            if (not self.is_mock(node) and name not in SKIPS and not name.startswith(('pytest.', 'unittest.mock.patch.'))
                    and not hasattr(builtins, name)):
                self.target_called = True
        for child in ast.iter_child_nodes(node):
            self.visit(child)


def fingerprint(node):
    return ast.dump(node, include_attributes=False)


def weaker(before, after):
    if not isinstance(before, ast.Assert) or not isinstance(after, ast.Assert):
        return False
    old, new = before.test, after.test
    if isinstance(old, ast.BoolOp) and isinstance(old.op, ast.And):
        old_parts = {fingerprint(part) for part in old.values}
        new_parts = {fingerprint(part) for part in new.values} if isinstance(new, ast.BoolOp) and isinstance(new.op, ast.And) else {fingerprint(new)}
        return new_parts < old_parts
    return isinstance(old, ast.Compare) and fingerprint(new) == fingerprint(old.left)


def inspect_source(source):
    tree = ast.parse(source)
    aliases = imports(tree)
    findings, checks = [], {}
    mock_helpers = set()
    definitions = list(scopes(tree))
    for scope, node in definitions:
        if scope and not node.name.startswith('test_'):
            audit = MockAudit(node, aliases, mock_helpers)
            if audit.mock_return and not audit.target_called:
                mock_helpers.add(node.name)

    for scope, node in definitions:
        def flag(kind, lineno):
            findings.append((kind, scope, lineno))

        if scope:
            for decorator in node.decorator_list:
                if qualified(decorator.func if isinstance(decorator, ast.Call) else decorator, aliases) in SKIPS:
                    flag('skipped_test', decorator.lineno)
        for part in scope_nodes(node):
            if is_trivial(part):
                flag('trivial_assertion', part.lineno)
            if isinstance(part, ast.Call) and qualified(part.func, aliases) in SKIPS:
                flag('skipped_test', part.lineno)
        audit = MockAudit(node, aliases, mock_helpers)
        if scope and node.name.startswith('test_') and audit.checks and not audit.target_called:
            if all(mock for _, mock in audit.checks):
                flag('mock_only_test', audit.checks[0][0].lineno)
        checks[scope] = [check for check, mock in audit.checks if (not mock or audit.target_called) and not is_trivial(check)]
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT and COMMENTED_CHECK.match(token.string):
            findings.append(('commented_assertion', '', token.start[0]))
    return findings, checks


def padding_findings(path, source, baseline=None):
    def finding(kind, scope, line):
        return {'path': path, 'line': line, 'kind': kind, 'scope': scope}

    try:
        findings, checks = inspect_source(source)
        if baseline is None:
            return [finding(*item) for item in sorted(set(findings), key=lambda item: (item[2], item[0]))]
        old_findings, old_checks = inspect_source(baseline)
    except (SyntaxError, tokenize.TokenError) as exc:
        return [finding('unreadable_test', '', getattr(exc, 'lineno', None))]

    def identity(item, lines):
        kind, scope, line = item
        return kind, scope, '' if kind == 'mock_only_test' else lines[line - 1].strip()

    new_lines, old_lines = source.splitlines(), baseline.splitlines()
    inherited = Counter(identity(item, old_lines) for item in set(old_findings))
    result = []
    for item in sorted(set(findings), key=lambda item: (item[2], item[0])):
        key = identity(item, new_lines)
        if inherited[key]:
            inherited[key] -= 1
        else:
            result.append(finding(*item))

    for scope, previous in old_checks.items():
        current = checks.get(scope, [])
        retained = Counter(map(fingerprint, current))
        removed = []
        for check in previous:
            key = fingerprint(check)
            if retained[key]:
                retained[key] -= 1
            else:
                removed.append(check)
        for check in removed:
            replacement = next((new for new in current if weaker(check, new)), None)
            if replacement is not None:
                result.append(finding('weakened_assertion', scope, replacement.lineno))
        if removed and len(current) < len(previous):
            result.append(finding('removed_assertion', scope, removed[0].lineno))
    return result


def decode_python(data):
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    return data.decode(encoding)


def check_padding(root, files, base=None, *, renamed=None):
    renamed = renamed or {}
    findings = []
    for path in sorted(set(files)):
        test = root / path
        try:
            before = None
            if base:
                old = git('show', f'{base}:{renamed.get(path, path)}', cwd=root, check=False)
                before = decode_python(old.stdout) if old.returncode == 0 else ''
            source = decode_python(test.read_bytes()) if base is None or test.exists() else ''
            findings.extend(padding_findings(path, source, before))
        except (OSError, SyntaxError, UnicodeError) as exc:
            findings.append({'path': path, 'line': None, 'kind': 'unreadable_test', 'message': str(exc)})
    print(json.dumps({'findings': findings}))
    return int(bool(findings))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument('--files', nargs='+', metavar='PATH')
    sources.add_argument('--git-diff', nargs='?', const='', metavar='REV', help='select from the worktree and index, or compare to REV')
    sources.add_argument('--check-padding', nargs='+', metavar='PATH', help='check the supplied Python test files')
    sources.add_argument('--check-diff-padding', nargs='?', const='', metavar='REV', help='check changes to tests relative to HEAD or REV')
    parser.add_argument('--full', action='store_true', help='select the full tests/v2 suite')
    parser.add_argument('--pytest-args', action='store_true', help='print only pytest target arguments')
    parser.add_argument('--json', action='store_true', help='print the selection as JSON')
    args = parser.parse_args(argv)
    try:
        if args.check_padding:
            return check_padding(Path.cwd(), map(path_name, args.check_padding))
        if args.check_diff_padding is not None:
            root, base, files, renamed = git_changes(args.check_diff_padding, padding=True)
            return check_padding(root, filter(is_test, files), base, renamed=renamed)
        if args.git_diff is not None or not (args.files or args.full):
            root, _, files, _ = git_changes(args.git_diff)
            missing = {path for path in files if not (root / path).exists()}
        else:
            files, missing = list(map(path_name, args.files or [])), set()
        selection = select(files, args.full, missing=missing)
    except subprocess.CalledProcessError as exc:
        parser.error(os.fsdecode(exc.stderr).strip())
    except OSError as exc:
        parser.error(str(exc))

    targets = selection['pytest_args']
    args_text = subprocess.list2cmdline(targets) if os.name == 'nt' else shlex.join(targets)
    if args.json:
        print(json.dumps(targets if args.pytest_args else selection))
    elif args.pytest_args:
        print(args_text)
    else:
        print(f'{selection["mode"]}: {args_text or "no pytest targets"}')
        for note in selection['notes']:
            print(note)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
