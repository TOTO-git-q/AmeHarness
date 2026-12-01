"""Build the portable Windows release from local Electron and Python installations."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile


APP_FILES = ('package.json', 'board.py', 'hub_server.py', 'hb', 'hb.cmd', 'hb.exe', 'PRODUCT_RULES.md',
             'ARCHITECTURE.md', 'README.md')
APP_DIRS = ('app', 'ui', 'lenses', 'kit', 'demo', 'samples', 'drivers', 'harness')
APP_EXCLUDED = ('node_modules', 'tests', '_attic', 'shots', 'tools', '.git', '__pycache__', '*.pyc',
                'release', 'hub_location.json', '.tmp')
STDLIB_EXCLUDED = {'site-packages', 'test', 'tests', 'idlelib', 'tkinter', 'turtledemo',
                   'ensurepip', 'venv', 'lib2to3', '__pycache__'}


def copy_app(root: Path, app: Path) -> None:
    app.mkdir(parents=True)
    for name in APP_FILES:
        shutil.copy2(root / name, app / name)
    for name in APP_DIRS:
        ignore = shutil.ignore_patterns(*APP_EXCLUDED, '_dev') if name == 'lenses' else shutil.ignore_patterns(*APP_EXCLUDED)
        shutil.copytree(root / name, app / name, ignore=ignore)


def bundle_python(source: Path, runtime: Path, abi: str) -> None:
    runtime.mkdir(parents=True)
    for name in ('python.exe', 'pythonw.exe', 'python3.dll', f'{abi}.dll'):
        shutil.copy2(source / name, runtime)
    for dll in sorted(source.glob('vcruntime140*.dll')):
        shutil.copy2(dll, runtime)
    for ext in sorted((source / 'DLLs').iterdir()):
        name = ext.name.lower()
        if ext.suffix.lower() in ('.pyd', '.dll') and name != '_tkinter.pyd' and not name.startswith(('tcl', 'tk')):
            shutil.copy2(ext, runtime)

    lib = source / 'Lib'
    # Store uncompressed entries so Python can import encodings before it needs zlib.
    with zipfile.ZipFile(runtime / f'{abi}.zip', 'w') as archive:
        for directory, dirs, files in os.walk(lib):
            dirs[:] = sorted(set(dirs) - STDLIB_EXCLUDED)
            for name in sorted(files):
                if not name.endswith('.pyc'):
                    file = Path(directory) / name
                    archive.write(file, file.relative_to(lib).as_posix())
    (runtime / f'{abi}._pth').write_text(f'{abi}.zip\n.\n..\\..\n', encoding='ascii')


def smoke_check(app: Path, runtime: Path) -> None:
    env = {**os.environ, 'PATH': str(runtime)}
    python = runtime / 'python.exe'

    def run(*args: str) -> str:
        result = subprocess.run([str(python), *args], cwd=app, env=env, capture_output=True, text=True)
        if result.returncode:
            raise SystemExit(f'Bundled Python {args!r} exited with {result.returncode}\n{result.stdout}{result.stderr}')
        return result.stdout.strip()

    try:
        output = run('-I', '-c', "import board, hub_server; print('ok')")
        if output != 'ok':
            raise SystemExit(f'Unexpected bundled Python smoke output: {output!r}')
        print(output, flush=True)
        run('board.py', '--help')
    finally:
        cache = app / '__pycache__'
        if cache.is_dir():
            for file in cache.glob('*.pyc'):
                file.unlink()
            cache.rmdir()


def set_exe_icon(exe: Path, rcedit: str, icon: Path, version: str) -> None:
    """Harness.exe is electron.exe renamed: give it the Harness icon and name (Explorer, taskbar, Alt+Tab)."""
    tool = rcedit or os.environ.get('HB_RCEDIT') or shutil.which('rcedit-x64') or shutil.which('rcedit')
    if not tool or not Path(tool).is_file():
        print('rcedit not found (--rcedit / HB_RCEDIT): Harness.exe keeps the Electron icon', flush=True)
        return
    subprocess.run([tool, str(exe), '--set-icon', str(icon), '--set-version-string', 'FileDescription', 'Harness',
                    '--set-version-string', 'ProductName', 'Harness', '--set-file-version', version,
                    '--set-product-version', version], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--electron', type=Path, default=Path(r'C:\dev\electron33'))
    parser.add_argument('--python', type=Path, default=Path(sys.base_prefix))
    parser.add_argument('--locales', default='en-US,zh-CN,zh-TW,ja',
                        help='Chromium UI locales to keep (comma-separated); the others are dropped to save ~40 MB')
    parser.add_argument('--out', default='',
                        help='sub-folder of release/ to build into (default: release/ itself). Use it while a '
                             'Harness.exe from release/Harness is running: its folder is locked and would be torn down')
    parser.add_argument('--rcedit', default='', help='rcedit(-x64).exe that stamps the icon into Harness.exe')
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    version = json.loads((root / 'package.json').read_text(encoding='utf-8'))['version']
    base = root / 'release'
    release = (base / args.out).resolve() if args.out else base
    if release != base and base not in release.parents:
        raise SystemExit(f'--out must stay under {base}')
    target = release / 'Harness'
    archive = release / f'Harness-{version}-win-x64.zip'
    if target.resolve() != target or archive.parent != release or archive.resolve() != archive:
        raise SystemExit(f'Release output must stay under {release}')
    release.mkdir(parents=True, exist_ok=True)

    electron = args.electron.resolve()
    source_python = args.python.resolve()
    abi = f'python{sys.version_info.major}{sys.version_info.minor}'
    for required in (electron / 'electron.exe', electron / 'resources' / 'default_app.asar',
                     source_python / 'python.exe', source_python / 'pythonw.exe', source_python / 'python3.dll',
                     source_python / f'{abi}.dll', source_python / 'Lib' / 'encodings' / '__init__.py',
                     source_python / 'DLLs'):
        if not required.exists():
            raise SystemExit(f'Missing release input: {required}')
    if target.is_relative_to(electron) or electron.is_relative_to(target) or source_python.is_relative_to(target):
        raise SystemExit('Release output overlaps an input installation')

    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(electron, target)
    (target / 'electron.exe').rename(target / 'Harness.exe')
    set_exe_icon(target / 'Harness.exe', args.rcedit, root / 'app' / 'icon' / 'harness.ico', version)
    resources = target / 'resources'
    (resources / 'default_app.asar').unlink()
    keep = {f'{name.strip()}.pak' for name in args.locales.split(',') if name.strip()}
    for pak in (target / 'locales').glob('*.pak'):
        if pak.name not in keep:
            pak.unlink()
    app = resources / 'app'
    copy_app(root, app)
    shutil.copy2(root / 'kit' / 'README_PORTABLE.txt', target / '使用说明.txt')  # next to Harness.exe, for whoever unzips it
    runtime = app / 'runtime' / 'python'
    bundle_python(source_python, runtime, abi)
    smoke_check(app, runtime)

    shutil.make_archive(str(archive.with_suffix('')), 'zip', root_dir=release, base_dir=target.name)
    folder_size = sum(file.stat().st_size for file in target.rglob('*') if file.is_file())
    print(f'{target} ({folder_size:,} bytes)')
    print(f'{archive} ({archive.stat().st_size:,} bytes)')


if __name__ == '__main__':
    main()
