import subprocess
import sys
from pathlib import Path


def test_contract_is_unchanged():
    root = Path(__file__).resolve().parents[1]
    actual = subprocess.check_output([sys.executable, 'tools/contract_dump.py'], cwd=root)
    assert actual == (root / 'CONTRACT.md').read_bytes(), (
        '对外合同变了：确认是有意的，再跑 python tools/contract_dump.py --write'
    )
