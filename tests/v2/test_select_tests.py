import json
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from textwrap import dedent
from uuid import uuid4

import pytest

from ameharness.config import native_path


ROOT = Path(__file__).resolve().parents[2]
SELECTOR = ROOT / 'tools' / 'select_tests.py'


def run_selector(*args, cwd=ROOT, exit_code=0):
    result = subprocess.run([sys.executable, '-B', str(SELECTOR), *args], cwd=cwd,
                            capture_output=True, text=True, encoding='utf-8', timeout=20)
    assert result.returncode == exit_code, (result.stdout, result.stderr)
    return result.stdout


@pytest.mark.parametrize(('files', 'suite'), [
    (['ameharness/adapters.py', r'ameharness\config.py', 'kit/defaults.json'], 'foundation'),
    (['ameharness/runner.py', 'ameharness/prompt.py', 'ameharness/receipt.py', 'ameharness/markers.py'], 'runner'),
    (['ameharness/mcp_bridge.py'], 'mcp'),
    (['ameharness/engine.py'], 'engine'),
    (['ameharness/browser.py', 'drivers/gemini_web.py'], 'browser_dot'),
    (['hub_server.py', 'ameharness/facade.py', 'board.py'], 'facade_e2e'),
])
def test_maps_one_suite_and_deduplicates_targets(files, suite):
    for path in files:
        assert json.loads(run_selector('--files', path, '--json'))['pytest_args'] == [f'tests/v2/test_{suite}.py']
    assert json.loads(run_selector('--files', *files, '--pytest-args', '--json')) == [f'tests/v2/test_{suite}.py']


@pytest.mark.parametrize('files', [
    ['ameharness/store.py'], ['ameharness/contracts.py'], ['ameharness/new_module.py'],
    [f'docs/change-{i}.md' for i in range(7)],
])
def test_escalates_to_full_suite(files):
    selection = json.loads(run_selector('--files', *files, '--json'))
    assert selection['mode'] == 'full' and selection['pytest_args'] == ['tests/v2']


def test_force_full_and_combined_targeted_selection():
    assert run_selector('--full', '--pytest-args').strip() == 'tests/v2'
    files = ['ui/main.js', 'app/preload.js', 'ameharness/runner.py', 'ameharness/runner.py', 'kit/defaults.json',
             'tests/v2/test_browser_dot.py', 'docs/note.md']
    selection = json.loads(run_selector('--files', *files, '--json'))
    expected = ['tests/v2/test_browser_dot.py', 'tests/v2/test_foundation.py', 'tests/v2/test_runner.py']
    assert selection == {'files': sorted(set(files)), 'mode': 'targeted', 'pytest_args': expected,
                         'notes': ['electron --selftest']}
    assert run_selector('--files', *files, '--pytest-args').strip() == ' '.join(expected)
    assert json.loads(run_selector('--files', 'ui/main.js', '--pytest-args', '--json')) == []


def remove_readonly_file(delete, path, exc_info):
    error = exc_info[1]
    file = Path(path)
    if not isinstance(error, PermissionError) or not file.is_file() or file.stat().st_mode & stat.S_IWRITE:
        raise error
    file.chmod(stat.S_IREAD | stat.S_IWRITE)
    delete(path)


@pytest.fixture
def work():
    # Inherit the Windows sandbox temp root's ACL, as in test_browser_dot.py.
    root = Path(tempfile.gettempdir()).resolve()
    directory = root / f'selector-{uuid4().hex[:10]}'
    directory.mkdir()
    try:
        yield directory
    finally:
        if directory.resolve() == directory and directory.parent == root:
            shutil.rmtree(native_path(directory, force=True), onerror=remove_readonly_file)


def write(work, path, content):
    dest = work / path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(dedent(content).lstrip('\n'), encoding='utf-8')
    return dest


def git(work, *args):
    return subprocess.run(['git', '-c', 'user.name=Selector test', '-c', 'user.email=selector@example.test',
                           *args], cwd=work, check=True, capture_output=True, timeout=20).stdout.decode().strip()


def snapshot(work, *parent_args):
    git(work, 'add', '.')
    tree = git(work, 'write-tree')
    commit = git(work, 'commit-tree', tree, *parent_args, '-m', 'test snapshot')
    git(work, 'update-ref', 'HEAD', commit)


def test_git_selection_includes_staged_unstaged_untracked_and_renamed_files(work):
    git(work, 'init', '-q')
    write(work, 'ameharness/engine.py', 'version = 1\n')
    write(work, 'ameharness/browser.py', 'version = 1\n')
    write(work, 'docs/old name.md', 'docs\n')
    snapshot(work)
    write(work, 'ameharness/engine.py', 'version = 2\n')
    snapshot(work, '-p', 'HEAD')
    git(work, 'mv', 'docs/old name.md', 'docs/new name.md')
    write(work, 'ameharness/runner.py', 'version = 2\n')
    git(work, 'add', 'ameharness/runner.py')
    write(work, 'ameharness/browser.py', 'version = 2\n')
    write(work, 'tests/v2/test_new space.py', 'def test_case(): assert 1 + 1 == 2\n')
    git_result = json.loads(run_selector('--git-diff', '--json', cwd=work))
    files = ['ameharness/browser.py', 'ameharness/runner.py', 'docs/new name.md', 'docs/old name.md',
             'tests/v2/test_new space.py']
    assert git_result['files'] == files
    assert git_result['pytest_args'] == ['tests/v2/test_browser_dot.py', 'tests/v2/test_new space.py',
                                        'tests/v2/test_runner.py']
    comparison = json.loads(run_selector('--git-diff', 'HEAD~1', '--json', cwd=work))
    assert comparison['files'] == sorted([*files, 'ameharness/engine.py'])
    assert 'tests/v2/test_engine.py' in comparison['pytest_args']


def test_padding_reports_mock_only_skipped_trivial_and_commented_checks(work):
    path = write(work, 'test_padding.py', '''
        from unittest.mock import MagicMock, patch
        from sample import produce
        import pytest as pt

        def fake_service():
            return MagicMock(return_value=42)

        def test_only_mock():
            service = fake_service()
            assert service('x') == 42
            service.assert_called_once_with('x')

        @patch('sample.produce', return_value=1)
        def test_patch_only(stub):
            assert produce() == 1
            stub.assert_called_once()

        @pt.mark.skip(reason='unfinished')
        def test_skip():
            assert True
            # assert produce() == 3

        def test_context_only():
            with patch('sample.produce', return_value='ready') as stub:
                assert produce() == 'ready'
                stub.assert_called_once()
    ''')
    findings = json.loads(run_selector('--check-padding', str(path), cwd=work, exit_code=1))['findings']
    assert [(item['kind'], item['scope']) for item in findings] == [
        ('mock_only_test', 'test_only_mock'), ('mock_only_test', 'test_patch_only'), ('skipped_test', 'test_skip'),
        ('trivial_assertion', 'test_skip'), ('commented_assertion', ''), ('mock_only_test', 'test_context_only'),
    ]
    assert all(item['path'] == 'test_padding.py' and item['line'] > 0 for item in findings)


def test_padding_accepts_real_entrypoint_with_mocked_boundary(work):
    write(work, 'test_genuine.py', '''
        from unittest.mock import MagicMock, patch
        from package import cli

        def test_command():
            sink = MagicMock()
            with patch('package.cli.output', sink):
                assert cli.main(['--version']) == 0
            sink.assert_called_once()

        def test_argument_passthrough():
            sink = MagicMock(return_value='done')
            cli.dispatch('x', sink)
            sink.assert_called_once_with('x')

        def test_call_after_patch_is_restored():
            with patch('package.cli.main', return_value=0) as stub:
                stub.assert_not_called()
            assert cli.main(['--version']) == 0
    ''')
    assert json.loads(run_selector('--check-padding', 'test_genuine.py', cwd=work)) == {'findings': []}


def test_diff_padding_checks_new_violations_and_assertion_removal_per_test(work):
    git(work, 'init', '-q')
    path = 'tests/test_behavior.py'
    write(work, path, '''
        def test_old_issue():
            assert True

        def test_removal():
            assert calculate(2) == 4

        def test_weakening():
            assert result.ready and result.count == 3

        def test_replacement():
            assert calculate(4) == 16
    ''')
    snapshot(work)
    write(work, path, '''
        def test_old_issue():
            assert True

        def test_removal():
            calculate(2)

        def test_weakening():
            assert result.ready

        def test_replacement():
            assert calculate(5) == 25
            assert calculate(0) == 0
    ''')
    git(work, 'add', path)
    untracked = 'tests/test_untracked.py'
    write(work, untracked, 'def test_new(): assert True\n')
    findings = json.loads(run_selector('--check-diff-padding', 'HEAD', cwd=work, exit_code=1))['findings']
    assert {(item['path'], item['scope'], item['kind']) for item in findings} == {
        (path, 'test_removal', 'removed_assertion'), (path, 'test_weakening', 'weakened_assertion'),
        (untracked, 'test_new', 'trivial_assertion'),
    }


def test_diff_padding_detects_deleted_test_file(work):
    git(work, 'init', '-q')
    path = write(work, 'test_removed.py', 'def test_square(): assert calculate(2) == 4\n')
    snapshot(work)
    path.unlink()
    findings = json.loads(run_selector('--check-diff-padding', cwd=work, exit_code=1))['findings']
    assert findings == [{'path': 'test_removed.py', 'line': 1, 'kind': 'removed_assertion', 'scope': 'test_square'}]


def test_diff_padding_preserves_checks_when_a_test_file_is_renamed(work):
    git(work, 'init', '-q')
    write(work, 'test_before.py', 'def test_square(): assert calculate(2) == 4\n')
    snapshot(work)
    git(work, 'mv', 'test_before.py', 'test_after.py')
    assert json.loads(run_selector('--check-diff-padding', cwd=work)) == {'findings': []}


def test_git_flags_work_before_the_first_snapshot(work):
    git(work, 'init', '-q')
    write(work, 'ameharness/config.py', 'version = 1\n')
    write(work, 'test_new.py', 'def test_new(): assert True\n')
    assert json.loads(run_selector('--git-diff', '--json', cwd=work))['files'] == ['ameharness/config.py', 'test_new.py']
    findings = json.loads(run_selector('--check-diff-padding', cwd=work, exit_code=1))['findings']
    assert findings[0]['kind'] == 'trivial_assertion'
