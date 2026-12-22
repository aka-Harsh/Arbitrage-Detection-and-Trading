<#
.SYNOPSIS
  Live view of what every worker is writing.

.DESCRIPTION
  Refreshes every few seconds and shows, for one worktree (-Path) or all of
  them, the branch, a diffstat against main, the tail of the coloured diff and
  the newest untracked file being written. Added lines are green and removed
  lines are red.

.EXAMPLE
  .\watch-worktrees.ps1                       # all worker worktrees in one pane
  .\watch-worktrees.ps1 -Path E:\Arbitrage-wt\T11-risk-engine -Lines 40
#>
param(
    [string]$Repo = "E:\Arbitrage",
    [string]$Path = "",
    [int]$Lines = 25,
    [int]$Interval = 3
)

$ErrorActionPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$esc = [char]27

function Get-WorkerTrees {
    $trees = @()
    $current = $null
    foreach ($line in (git -C $Repo worktree list --porcelain)) {
        if ($line -like "worktree *") { $current = $line.Substring(9) }
        elseif ($line -like "branch *" -and $current) {
            $normal = ($current -replace "/", "\").TrimEnd("\")
            if ($normal -ne ($Repo -replace "/", "\").TrimEnd("\")) { $trees += $current }
        }
    }
    return $trees
}

function Show-Tree([string]$tree, [int]$maxLines) {
    $branch = git -C $tree rev-parse --abbrev-ref HEAD
    $base = git -C $tree merge-base HEAD main
    $commits = git -C $tree rev-list --count "$base..HEAD"
    Write-Host ("$esc[1;36m== {0}  $esc[0;37m({1} commits)  {2}$esc[0m" -f $branch, $commits, $tree)
    git -C $tree -c color.ui=always diff --stat=100 $base | Select-Object -Last 6 | ForEach-Object { Write-Host "  $_" }
    $untracked = @(git -C $tree ls-files --others --exclude-standard)
    if ($untracked.Count -gt 0) {
        Write-Host ("$esc[33m  {0} new uncommitted file(s)$esc[0m" -f $untracked.Count)
        $newest = $untracked | ForEach-Object { Get-Item (Join-Path $tree $_) } | Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($newest) {
            $rel = $newest.FullName.Substring($tree.Length).TrimStart("\", "/")
            Write-Host "$esc[1;32m  + writing $rel$esc[0m"
            Get-Content $newest.FullName -Tail $maxLines | ForEach-Object { Write-Host "$esc[32m  + $_$esc[0m" }
            return
        }
    }
    git -C $tree -c color.ui=always diff $base | Select-Object -Last $maxLines | ForEach-Object { Write-Host "  $_" }
}

while ($true) {
    $trees = if ($Path) { @($Path) } else { Get-WorkerTrees }
    Clear-Host
    Write-Host ("$esc[1;35mArbiter worker activity  $esc[0;37m{0}  {1} worktree(s)$esc[0m" -f (Get-Date -Format "HH:mm:ss"), $trees.Count)
    if ($trees.Count -eq 0) { Write-Host "No worker worktrees yet." }
    $per = if ($Path) { $Lines } else { [Math]::Max(4, [int]($Lines / [Math]::Max(1, $trees.Count))) }
    foreach ($t in $trees) { Show-Tree $t $per; Write-Host "" }
    Start-Sleep -Seconds $Interval
}
