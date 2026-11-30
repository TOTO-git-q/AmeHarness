#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""board.py — harness-board kernel + CLI.  Contract: ARCHITECTURE.md (§1–§4, §7, §8).

Mechanism only: append-only log, cross-process locks, seats/leases/queues, turns, harness adapters (data-driven,
kit/adapters.json), stream dialect parsers, file probes, content-addressed snapshots, workspace write locks.
Roles, wording, formats and thresholds live in kit/ (defaults.json, prompt.*.md, convention.md) and
session.json / seats.json, never here.
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import datetime as _dt
import fnmatch
import functools
import glob
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat as _stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import uuid
from pathlib import Path
import mimetypes
from urllib.parse import quote

KERNEL_PARTS = ('base', 'sessions', 'log', 'adapters', 'parsers', 'markers', 'receipt', 'seats', 'prompt',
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
def main(argv=None) -> int:
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding='utf-8')
    a = build_parser().parse_args(argv)
    try:
        return _execute_cli(a)
    except BoardError as ex:
        out({'ok': False, 'error': str(ex), 'status': ex.status, **ex.extra})
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
