@echo off
rem harness-board blackboard CLI wrapper (cmd / PowerShell):  hb post --kind worklog --text "..."
rem Inside a seat's turn this directory is on PATH and HARNESS_BOARD_PY names the interpreter the kernel runs on.
setlocal
if defined HARNESS_BOARD_PY (set "HB_PY=%HARNESS_BOARD_PY%") else (set "HB_PY=python")
"%HB_PY%" "%~dp0board.py" %*
exit /b %ERRORLEVEL%
