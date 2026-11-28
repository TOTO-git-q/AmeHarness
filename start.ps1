<#
  harness-board launcher (ASCII only).
    .\start.ps1                      attach to a running facade (HUB\server.json) or start `python board.py serve`
    .\start.ps1 -Session s-xxxx      open a specific session
    .\start.ps1 -Port 47800          if a kernel has to be started, bind it to this port
    .\start.ps1 -Demo                scratch hub .\.demo_hub (never the real one); seeds the orchestra demo on first run
    .\start.ps1 -Demo -Scene docx    seed another demo scene (orchestra|web|docx|xlsx|pptx|three|media)
  Electron: $env:HB_ELECTRON, else C:\dev\electron33\electron.exe.  Python: $env:HB_PYTHON, else python.
#>
param(
  [string]$Session = '',
  [int]$Port = 0,
  [switch]$Demo,
  [string]$Scene = 'orchestra',
  [switch]$Wait
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$electron = if ($env:HB_ELECTRON) { $env:HB_ELECTRON } else { 'C:\dev\electron33\electron.exe' }
if (-not (Test-Path $electron)) { throw "Electron not found: $electron (set HB_ELECTRON)" }

# '--' keeps our own switches away from Chromium's command-line parsing.
$argv = @('.', '--')
if ($Demo) {
  # Demo seats are driven by a scripted actor (demo/actor.py), so they live in their own hub.
  $env:HARNESS_HUB_DIR = Join-Path $root '.demo_hub'
  $argv += @('--seed', $Scene)
}
if ($Session) { $argv += @('--session', $Session) }
if ($Port -gt 0) { $argv += @('--port', "$Port") }

$p = Start-Process -FilePath $electron -ArgumentList $argv -WorkingDirectory $root -WindowStyle Normal -PassThru
if ($Wait) { $p.WaitForExit(); exit $p.ExitCode }
