<#
.SYNOPSIS
  Opens a Windows Terminal window with one live pane per worker.

.DESCRIPTION
  Left column: live code diffs of every worker worktree.
  Right column: one pane per external worker log (Codex, Antigravity, Copilot,
  OpenCode) streaming as the worker runs.
#>
param([string]$Repo = "E:\Arbitrage")

$tools = Join-Path $Repo "tools\orchestration"
$logs = Join-Path $Repo ".orchestration\logs"
New-Item -ItemType Directory -Force $logs | Out-Null
$ps = "powershell -NoExit -ExecutionPolicy Bypass"

function Tail-Cmd([string]$name) {
    $log = Join-Path $logs "$name.log"
    if (-not (Test-Path $log)) { New-Item -ItemType File $log | Out-Null }
    return "$ps -Command `"`$host.UI.RawUI.WindowTitle='$name'; Get-Content -Path '$log' -Wait -Tail 40`""
}

$diff = "$ps -File `"$tools\watch-worktrees.ps1`" -Lines 60"
$wtArgs = @(
    "-w arbiter-workers new-tab --title Code -d $Repo $diff",
    "split-pane -V --size 0.5 --title Codex -d $Repo $(Tail-Cmd 'codex')",
    "split-pane -H --title Antigravity -d $Repo $(Tail-Cmd 'antigravity')",
    "move-focus up",
    "split-pane -H --title Copilot -d $Repo $(Tail-Cmd 'copilot')",
    "move-focus down",
    "split-pane -H --title OpenCode -d $Repo $(Tail-Cmd 'opencode')"
) -join " ; "
Start-Process wt -ArgumentList $wtArgs
