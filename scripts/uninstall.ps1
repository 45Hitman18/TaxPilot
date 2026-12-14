<#
.SYNOPSIS
    Remove local .venv, data/, and .env after confirmation.
#>
param(
    [switch]$Force
)
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

if (-not $Force) {
    $reply = Read-Host "This will delete .venv, data/, and .env. Continue? (y/N)"
    if ($reply -notmatch "^(y|yes)$") {
        Write-Host "Cancelled."
        exit 0
    }
}

foreach ($target in @(".venv", "data", ".env")) {
    if (Test-Path $target) {
        Remove-Item -Recurse -Force $target
        Write-Host "Removed $target"
    }
}
Write-Host "Uninstall complete."
