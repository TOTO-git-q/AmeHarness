#!/bin/sh
# harness-board blackboard CLI wrapper (bash / sh):  hb post --kind worklog --text "..."
# Inside a seat's turn this directory is on PATH and HARNESS_BOARD_PY names the interpreter the kernel runs on.
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "${HARNESS_BOARD_PY:-python}" "$here/board.py" "$@"
