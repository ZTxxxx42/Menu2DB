#Requires -Version 5.1
<#
.SYNOPSIS
    Publish Menu2DB online runtime packages to a GitHub Release.

.DESCRIPTION
    Uploads:
        runtime-base-<version>.zip
        runtime-ocr-cpu-<version>.zip
        runtime-ocr-gpu-<version>.zip   (optional)
        Menu2DB-Setup-<version>-online.exe
        manifest.json
        SHA256SUMS.txt

    If the release already exists, uses `gh release upload --clobber`.

.PARAMETER Version
    Release version. Defaults to pyproject.toml.

.PARAMETER Repo
    GitHub repository (owner/name). Defaults to ZTxxxx42/Menu2DB.

.PARAMETER DryRun
    Print the gh commands without uploading.
#>
[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$Repo = "ZTxxxx42/Menu2DB",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root

if (-not $Version) {
    $pyproject = Get-Content -LiteralPath (Join-Path $Root "pyproject.toml") -Raw
    if ($pyproject -match '(?m)^version\s*=\s*"([^"]+)"') {
        $Version = $Matches[1]
    } else {
        throw "Cannot read version from pyproject.toml; pass -Version explicitly."
    }
}

$DistDir = Join-Path $Root "dist"
$Tag = "v$Version"
$required = @(
    "runtime-base-$Version.zip",
    "runtime-ocr-cpu-$Version.zip",
    "Menu2DB-Setup-$Version-online.exe",
    "manifest.json",
    "SHA256SUMS.txt"
)
$assets = foreach ($name in $required) {
    $path = Join-Path $DistDir $name
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Missing release asset: $path"
    }
    $path
}
$gpuZip = Join-Path $DistDir "runtime-ocr-gpu-$Version.zip"
if (Test-Path -LiteralPath $gpuZip -PathType Leaf) {
    $assets += $gpuZip
}

Write-Host "Menu2DB release $Tag -> $Repo" -ForegroundColor Green
Write-Host "Assets:" -ForegroundColor Cyan
$assets | ForEach-Object { Write-Host "  $_" }

$assetArgs = ($assets | ForEach-Object { '"' + $_ + '"' }) -join " "
$createCommand = "gh release create $Tag $assetArgs --repo $Repo --title `"Menu2DB $Version`" --notes `"Menu2DB $Version online installer and runtime packages.`""
$uploadCommand = "gh release upload $Tag $assetArgs --clobber --repo $Repo"

if ($DryRun) {
    Write-Host ""
    Write-Host "Dry run. Would run:" -ForegroundColor Yellow
    Write-Host "  # if release does not exist:"
    Write-Host "  $createCommand"
    Write-Host "  # if release exists:"
    Write-Host "  $uploadCommand"
    Write-Host ""
    Write-Host "Manifest URLs expected:" -ForegroundColor Yellow
    $manifest = Get-Content -LiteralPath (Join-Path $DistDir "manifest.json") -Raw | ConvertFrom-Json
    foreach ($key in $manifest.packages.PSObject.Properties.Name) {
        Write-Host "  $($manifest.packages.$key.url)"
    }
    exit 0
}

$gh = Get-Command gh -ErrorAction SilentlyContinue
if (-not $gh) {
    throw "GitHub CLI (gh) not found. Install it and run 'gh auth login'."
}

# Detect whether the release already exists.
& gh release view $Tag --repo $Repo *> $null
$exists = ($LASTEXITCODE -eq 0)

if ($exists) {
    Write-Host "Release $Tag exists; uploading with --clobber" -ForegroundColor Cyan
    & gh release upload $Tag @assets --clobber --repo $Repo
} else {
    Write-Host "Creating release $Tag" -ForegroundColor Cyan
    & gh release create $Tag @assets --repo $Repo --title "Menu2DB $Version" --notes "Menu2DB $Version online installer and runtime packages."
}
if ($LASTEXITCODE -ne 0) {
    throw "gh release command failed (exit $LASTEXITCODE)."
}
Write-Host "Release $Tag published." -ForegroundColor Green
