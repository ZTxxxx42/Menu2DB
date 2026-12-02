#Requires -Version 5.1
<#
.SYNOPSIS
    Build the Windows portable bundle and (optionally) the Inno Setup installer for Menu2DB.

.DESCRIPTION
    Runtime layout (relocatable, no venv):
        build/payload/Menu2DB.exe            PyInstaller tray launcher (onedir + _internal)
        build/payload/runtime-cpu/python/    uv-managed CPython + CPU dependencies (--target)
        build/payload/runtime-gpu/python/    optional GPU runtime (paddlepaddle-gpu + CUDA)
        build/payload/README.txt
        build/payload/version.txt

    Artifacts:
        dist/Menu2DB-portable-<version>.zip
        dist/Menu2DB-Setup-<version>.exe    (when Inno Setup / ISCC is available)
        dist/SHA256SUMS.txt

.PARAMETER Version
    Release version. Defaults to the version declared in pyproject.toml.

.PARAMETER SkipGpu
    Skip the optional GPU runtime (downloads several GB).

.PARAMETER SkipInno
    Skip the Inno Setup installer even when ISCC is installed.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -SkipGpu -SkipInno
#>
[CmdletBinding()]
param(
    [string]$Version = "",
    [switch]$SkipGpu,
    [switch]$SkipInno,
    [switch]$Online,
    [switch]$Offline,
    [string]$Repo = "ZTxxxx42/Menu2DB",
    [string]$PythonVersion = "3.13"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
# Prevent build-time Python probes from recreating __pycache__ inside the runtime
# after the optimization cleanup.
$env:PYTHONDONTWRITEBYTECODE = "1"

$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root

function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Info {
    param([string]$Message)
    Write-Host "    $Message" -ForegroundColor DarkGray
}

function Fail {
    param([string]$Message)
    throw "BUILD FAILED: $Message"
}

function Assert-File {
    param([string]$Path, [string]$What)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        Fail "$What not found: $Path"
    }
}

function Invoke-Exe {
    param([string]$File, [string[]]$Arguments, [string]$What)
    # Host stdout so it does not leak into the caller's return value. Do not merge
    # stderr (2>&1): under $ErrorActionPreference=Stop, PowerShell 5.1 turns native
    # stderr lines into terminating NativeCommandError records.
    try {
        & $File @Arguments | Out-Host
    }
    catch {
        Fail "$What could not start: $($_.Exception.Message)"
    }
    if ($LASTEXITCODE -ne 0) {
        Fail "$What exited with code $LASTEXITCODE"
    }
}

function Invoke-ExeRetry {
    param([string]$File, [string[]]$Arguments, [string]$What, [int]$Attempts = 4)
    for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
        $code = 0
        try {
            & $File @Arguments | Out-Host
            $code = $LASTEXITCODE
        }
        catch {
            # Newly written executables can be briefly locked by antivirus.
            $code = -1
            Write-Info "$What couldn't start: $($_.Exception.Message)"
        }
        if ($code -eq 0) {
            return
        }
        if ($attempt -eq $Attempts) {
            Fail "$What exited with code $code"
        }
        Write-Info "$What failed (code $code); retrying in 2s ($attempt/$Attempts)"
        Start-Sleep -Seconds 2
    }
}

function Copy-Tree {
    param([string]$Source, [string]$Destination)
    if (-not (Test-Path -LiteralPath $Source)) {
        Fail "Source directory not found: $Source"
    }
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    & robocopy $Source $Destination /E /COPY:DAT /DCOPY:DAT /NFL /NDL /NJH /NJS /NP /R:2 /W:1 | Out-Null
    $code = $LASTEXITCODE
    # robocopy: 0-7 are success, >=8 is a real error.
    if ($code -ge 8) {
        Fail "robocopy failed ($code): $Source -> $Destination"
    }
}

function Remove-PathWithRetry {
    param([string]$Path, [int]$Attempts = 8)
    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }
    for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
        try {
            Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
            return
        }
        catch {
            if ($attempt -eq $Attempts) {
                Fail "Cannot remove $Path (file in use): $($_.Exception.Message)"
            }
            Start-Sleep -Seconds 1
        }
    }
}

function Move-PathWithRetry {
    param([string]$Source, [string]$Destination, [int]$Attempts = 10)
    for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
        try {
            Move-Item -LiteralPath $Source -Destination $Destination -ErrorAction Stop
            return
        }
        catch {
            if ($attempt -eq $Attempts) {
                Fail "Cannot move $Source -> $Destination (file in use): $($_.Exception.Message)"
            }
            Start-Sleep -Seconds 1
        }
    }
}

function Set-ContentWithRetry {
    param([string]$Path, $Value, [string]$Encoding = "ASCII", [int]$Attempts = 10)
    for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
        try {
            Set-Content -LiteralPath $Path -Value $Value -Encoding $Encoding -ErrorAction Stop
            return
        }
        catch {
            if ($attempt -eq $Attempts) {
                Fail "Cannot write $Path (file in use): $($_.Exception.Message)"
            }
            Start-Sleep -Seconds 1
        }
    }
}

function Get-Sha256 {
    param([string]$Path)
    # Do not rely on Get-FileHash: some machines have a broken PSModulePath where
    # the PowerShell 7 Utility module shadows the Windows PowerShell 5.1 one.
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            $bytes = $sha.ComputeHash($stream)
            return ([System.BitConverter]::ToString($bytes) -replace '-', '').ToLowerInvariant()
        }
        finally {
            $sha.Dispose()
        }
    }
    finally {
        $stream.Dispose()
    }
}

function Install-Runtime {
    param(
        [string]$PythonRoot,
        [string]$RuntimeDir,
        [string]$RequirementsFile,
        [string]$Label
    )
    $runtimePythonDir = Join-Path $RuntimeDir "python"
    Write-Info "Copying CPython to $runtimePythonDir"
    Copy-Tree $PythonRoot $runtimePythonDir

    $pythonExe = Join-Path $runtimePythonDir "python.exe"
    $sitePackages = Join-Path $runtimePythonDir "Lib\site-packages"
    Assert-File $pythonExe "$Label python.exe"
    New-Item -ItemType Directory -Force -Path $sitePackages | Out-Null

    Write-Info "Installing $Label dependencies from $RequirementsFile"
    Invoke-ExeRetry $script:Uv @(
        "pip", "install",
        "--python", $pythonExe,
        "--target", $sitePackages,
        "-r", $RequirementsFile
    ) "uv pip install ($Label dependencies)"

    # The project itself is excluded from `uv export --no-emit-project`; install it
    # separately so site-packages/menu2db contains templates/ and static/.
    Write-Info "Installing menu2db package into $sitePackages"
    Invoke-ExeRetry $script:Uv @(
        "pip", "install",
        "--python", $pythonExe,
        "--target", $sitePackages,
        "--no-deps", "."
    ) "uv pip install ($Label project)"

    $binDir = Join-Path $sitePackages "bin"
    if (Test-Path -LiteralPath $binDir) {
        # The generic `bin` scripts (e.g. aistudio.exe) contain absolute build paths
        # and are unused; antivirus may briefly lock new executables, so retry.
        Remove-PathWithRetry -Path $binDir -Attempts 5
    }

    $template = Join-Path $sitePackages "menu2db\templates\upload.html"
    $appJs = Join-Path $sitePackages "menu2db\static\app.js"
    if (-not (Test-Path -LiteralPath $template) -or -not (Test-Path -LiteralPath $appJs)) {
        Write-Warning "menu2db package data missing in $Label; copying src/menu2db as fallback."
        $targetPackage = Join-Path $sitePackages "menu2db"
        if (Test-Path -LiteralPath $targetPackage) {
            Copy-Item -Path (Join-Path $Root "src\menu2db\*") -Destination $targetPackage -Recurse -Force
        } else {
            Copy-Tree (Join-Path $Root "src\menu2db") $targetPackage
        }
        Write-Info "Fallback copy result: templates=$(Test-Path $template) static=$(Test-Path $appJs)"
    }
    Assert-File $template "$Label menu2db/templates/upload.html"
    Assert-File $appJs "$Label menu2db/static/app.js"

    Write-Info "$Label runtime ready: $runtimePythonDir"
    return $runtimePythonDir
}

function Optimize-Runtime {
    param(
        [string]$RuntimeDir,
        [string]$Label,
        [switch]$Cuda
    )
    $pythonDir = Join-Path $RuntimeDir "python"
    $pythonExe = Join-Path $pythonDir "python.exe"
    $sitePackages = Join-Path $pythonDir "Lib\site-packages"
    Assert-File $pythonExe "$Label python.exe"

    Write-Step "Optimizing $Label runtime (OpenCV headless + safe cleanup)"
    # 1) Replace GUI OpenCV with the headless build at the PaddleX-declared version.
    # PaddleX checks the `opencv-contrib-python` distribution metadata at runtime,
    # so keep a copy of its dist-info and restore it after installing headless.
    $opencvMetaBackup = Join-Path $RuntimeDir ".opencv-meta"
    Remove-PathWithRetry -Path $opencvMetaBackup
    $opencvMeta = @(Get-ChildItem -LiteralPath $sitePackages -Directory -Filter "opencv*4.10.0.84.dist-info" -ErrorAction SilentlyContinue)
    if ($opencvMeta.Count -gt 0) {
        New-Item -ItemType Directory -Force -Path $opencvMetaBackup | Out-Null
        foreach ($meta in $opencvMeta) {
            Copy-Tree $meta.FullName (Join-Path $opencvMetaBackup $meta.Name)
        }
    }
    Remove-PathWithRetry -Path (Join-Path $sitePackages "cv2") -Attempts 6
    Get-ChildItem -LiteralPath $sitePackages -Directory -Filter "opencv*4.10.0.84.dist-info" -ErrorAction SilentlyContinue |
        ForEach-Object { Remove-PathWithRetry -Path $_.FullName -Attempts 6 }
    Invoke-ExeRetry $script:Uv @(
        "pip", "install",
        "--python", $pythonExe,
        "--target", $sitePackages,
        "--no-deps",
        "opencv-contrib-python-headless==4.10.0.84"
    ) "uv pip install (opencv-contrib-python-headless)"
    if (Test-Path -LiteralPath $opencvMetaBackup) {
        Get-ChildItem -LiteralPath $opencvMetaBackup -Directory |
            ForEach-Object { Copy-Tree $_.FullName (Join-Path $sitePackages $_.Name) }
        Remove-PathWithRetry -Path $opencvMetaBackup
    }
    $cvVersion = (& $pythonExe -c "import cv2; print(cv2.__version__)" | Select-Object -Last 1)
    $cvMeta = (& $pythonExe -c "from importlib.metadata import version; print(version('opencv-contrib-python-headless')); print(version('opencv-contrib-python'))" | Select-Object -Last 2)
    # OpenCV wheels use a 4-part package version (4.10.0.84) while cv2.__version__
    # reports the 3-part library version (4.10.0). Assert both consistently.
    $cvMetaText = ($cvMeta -join "`n")
    if ($LASTEXITCODE -ne 0 -or -not $cvVersion -or
        $cvMetaText -notmatch "4\.10\.0\.84" -or
        $cvVersion.Trim() -notin @("4.10.0", "4.10.0.84")) {
        Fail "$Label OpenCV headless version check failed: cv2=$cvVersion package=$cvMetaText"
    }
    Write-Info "$Label OpenCV headless: package=4.10.0.84 cv2=$($cvVersion.Trim()) (metadata shim for PaddleX)"

    # 2) Safe cleanup (headers, pip, caches, unused stdlib, tcl/tk).
    Remove-PathWithRetry -Path (Join-Path $sitePackages "paddle\include") -Attempts 6
    Remove-PathWithRetry -Path (Join-Path $sitePackages "pip") -Attempts 6
    Get-ChildItem -LiteralPath $sitePackages -Directory -Filter "pip-*.dist-info" -ErrorAction SilentlyContinue |
        ForEach-Object { Remove-PathWithRetry -Path $_.FullName -Attempts 6 }

    $cacheDirs = @()
    foreach ($root in @($sitePackages, (Join-Path $pythonDir "Lib"))) {
        if (Test-Path -LiteralPath $root) {
            $cacheDirs += @(Get-ChildItem -LiteralPath $root -Directory -Recurse -Filter "__pycache__" -ErrorAction SilentlyContinue)
        }
    }
    $cacheDirs = @($cacheDirs | Sort-Object FullName -Unique | Sort-Object { $_.FullName.Length } -Descending)
    foreach ($dir in $cacheDirs) {
        Remove-PathWithRetry -Path $dir.FullName -Attempts 3
    }
    Write-Info "$Label removed $($cacheDirs.Count) __pycache__ directories"

    foreach ($name in @("idlelib", "turtledemo", "ensurepip", "venv", "tkinter")) {
        Remove-PathWithRetry -Path (Join-Path $pythonDir "Lib\$name") -Attempts 4
    }
    Remove-PathWithRetry -Path (Join-Path $pythonDir "tcl") -Attempts 4
    foreach ($dll in @("_tkinter.pyd", "tcl86t.dll", "tk86t.dll")) {
        Remove-PathWithRetry -Path (Join-Path $pythonDir "DLLs\$dll") -Attempts 3
    }
    $scriptsDir = Join-Path $pythonDir "Scripts"
    if (Test-Path -LiteralPath $scriptsDir) {
        Get-ChildItem -LiteralPath $scriptsDir -Filter "pip*.exe" -File -ErrorAction SilentlyContinue |
            ForEach-Object { Remove-PathWithRetry -Path $_.FullName -Attempts 3 }
    }

    # 3) Post-cleanup import and device assertions.
    $probe = & $pythonExe -c "import cv2, paddle, paddleocr_mcp, mcp, fastapi, modelscope; print('cv2=' + cv2.__version__); print('cuda=' + str(paddle.device.is_compiled_with_cuda()))"
    if ($LASTEXITCODE -ne 0) {
        Fail "$Label runtime import check failed after cleanup (cv2/paddle/paddleocr_mcp/mcp/fastapi/modelscope)."
    }
    $probeText = ($probe -join "`n")
    if ($probeText -notmatch "(?m)^cv2=4\.10\.0(\.84)?\r?$") {
        Fail "$Label runtime cv2 version after cleanup is not 4.10.0(.84): $probeText"
    }
    $expectedCuda = if ($Cuda) { "True" } else { "False" }
    if ($probeText -notmatch "(?m)^cuda=$expectedCuda\r?$") {
        Fail "$Label runtime is_compiled_with_cuda expected ${expectedCuda}: $probeText"
    }
    Write-Info "$Label runtime optimization OK (imports + cuda=$expectedCuda)"
}

function Optimize-BaseRuntime {
    param([string]$RuntimeDir, [string]$Label)
    $pythonDir = Join-Path $RuntimeDir "python"
    $pythonExe = Join-Path $pythonDir "python.exe"
    $sitePackages = Join-Path $pythonDir "Lib\site-packages"
    Assert-File $pythonExe "$Label python.exe"
    Write-Step "Optimizing $Label runtime (safe cleanup, no OCR)"

    Remove-PathWithRetry -Path (Join-Path $sitePackages "pip") -Attempts 6
    Get-ChildItem -LiteralPath $sitePackages -Directory -Filter "pip-*.dist-info" -ErrorAction SilentlyContinue |
        ForEach-Object { Remove-PathWithRetry -Path $_.FullName -Attempts 6 }
    $cacheDirs = @(Get-ChildItem -LiteralPath $pythonDir\Lib -Directory -Recurse -Filter "__pycache__" -ErrorAction SilentlyContinue)
    foreach ($dir in @($cacheDirs | Sort-Object FullName -Unique | Sort-Object { $_.FullName.Length } -Descending)) {
        Remove-PathWithRetry -Path $dir.FullName -Attempts 3
    }
    foreach ($name in @("idlelib", "turtledemo", "ensurepip", "venv", "tkinter")) {
        Remove-PathWithRetry -Path (Join-Path $pythonDir "Lib\$name") -Attempts 4
    }
    Remove-PathWithRetry -Path (Join-Path $pythonDir "tcl") -Attempts 4
    foreach ($dll in @("_tkinter.pyd", "tcl86t.dll", "tk86t.dll")) {
        Remove-PathWithRetry -Path (Join-Path $pythonDir "DLLs\$dll") -Attempts 3
    }
    $scriptsDir = Join-Path $pythonDir "Scripts"
    if (Test-Path -LiteralPath $scriptsDir) {
        Get-ChildItem -LiteralPath $scriptsDir -Filter "pip*.exe" -File -ErrorAction SilentlyContinue |
            ForEach-Object { Remove-PathWithRetry -Path $_.FullName -Attempts 3 }
    }

    $probe = & $pythonExe -c "import fastapi, sqlalchemy, uvicorn, menu2db; import importlib.util; print('paddle=' + str(importlib.util.find_spec('paddle') is not None)); print('base-ok')"
    if ($LASTEXITCODE -ne 0) {
        Fail "$Label base runtime import check failed (fastapi/sqlalchemy/uvicorn/menu2db)."
    }
    $probeText = ($probe -join "`n")
    if ($probeText -notmatch "(?m)^paddle=False\r?$" -or $probeText -notmatch "(?m)^base-ok\r?$") {
        Fail "$Label base runtime is not clean: $probeText"
    }
    Write-Info "$Label base runtime optimization OK (no paddle)"
}

function New-ZipFromDirectory {
    param([string]$Source, [string]$Destination)
    if (-not (Test-Path -LiteralPath $Source)) { Fail "zip source not found: $Source" }
    Remove-PathWithRetry -Path $Destination
    $tar = Join-Path $env:SystemRoot "System32\tar.exe"
    $created = $false
    if (Test-Path -LiteralPath $tar) {
        & $tar -a -c -f $Destination -C $Source .
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $Destination)) {
            $created = $true
        }
    }
    if (-not $created) {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::CreateFromDirectory(
            $Source, $Destination, [System.IO.Compression.CompressionLevel]::Optimal, $true
        )
    }
    Assert-File $Destination "zip"
}

function Compare-Runtime {
    param(
        [string]$PythonRoot,
        [string]$BaseDir,
        [string]$FullDir,
        [string]$OverlayDir,
        [string]$Label
    )
    Write-Step "Diffing $Label runtime (site-packages overlay)"
    $diffScript = Join-Path $BuildDir "diff_runtime.py"
    $scriptText = @'
import hashlib
import shutil
import sys
import time
from pathlib import Path

base = Path(sys.argv[1])
full = Path(sys.argv[2])
overlay = Path(sys.argv[3])


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


base_map = {}
for path in base.rglob("*"):
    if path.is_file():
        base_map[path.relative_to(base).as_posix()] = sha256(path)

if overlay.exists():
    shutil.rmtree(overlay)
overlay.mkdir(parents=True)
count = 0
total = 0
for path in full.rglob("*"):
    if not path.is_file():
        continue
    rel = path.relative_to(full)
    key = rel.as_posix()
    if base_map.get(key) == sha256(path):
        continue
    dest = overlay / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(10):
        try:
            shutil.copy2(path, dest)
            break
        except OSError:
            if attempt == 9:
                raise
            time.sleep(1)
    count += 1
    total += dest.stat().st_size
print("overlay_files=" + str(count))
print("overlay_bytes=" + str(total))
'@
    Set-ContentWithRetry -Path $diffScript -Value $scriptText -Encoding ASCII
    & (Join-Path $PythonRoot "python.exe") $diffScript $BaseDir $FullDir $OverlayDir
    if ($LASTEXITCODE -ne 0) { Fail "$Label runtime diff failed" }
    if (-not (Test-Path -LiteralPath $OverlayDir)) { Fail "$Label overlay not created" }
}

function Find-Iscc {
    $command = Get-Command iscc.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $candidates = @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles(x86)}\Inno Setup 5\ISCC.exe"
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $candidate
        }
    }
    return $null
}

function Invoke-OnlineBuild {
    $runtimeBase = Join-Path $BuildDir "runtime-base"
    $runtimeFull = Join-Path $BuildDir "runtime-full"
    $runtimeGpuFull = Join-Path $BuildDir "runtime-gpu-full"
    $overlayCpu = Join-Path $BuildDir "ocr-overlay-cpu"
    $overlayGpu = Join-Path $BuildDir "ocr-overlay-gpu"
    $onlinePayload = Join-Path $BuildDir "online-payload"
    $baseReq = Join-Path $BuildDir "requirements-base.txt"
    $fullReq = Join-Path $BuildDir "requirements-cpu.txt"
    $gpuReq = Join-Path $BuildDir "requirements-gpu.txt"

    Write-Step "Online build: cleaning"
    Remove-PathWithRetry -Path $BuildDir
    New-Item -ItemType Directory -Force -Path $BuildDir, $DistDir | Out-Null

    # ---- source CPython (shared by base/full/GPU builds) ----
    Write-Step "Installing CPython $PythonVersion (uv managed)"
    $savedUvPythonDir = $env:UV_PYTHON_INSTALL_DIR
    $savedVirtualEnv = $env:VIRTUAL_ENV
    try {
        $env:UV_PYTHON_INSTALL_DIR = $UvPythonDir
        $env:VIRTUAL_ENV = $null
        Invoke-Exe $Uv @("python", "install", $PythonVersion, "--no-registry", "--no-bin") "uv python install"
        $foundPython = $null
        $savedErrorAction = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $foundPython = & $Uv python find $PythonVersion --no-project --managed-python --resolve-links 2>$null
        }
        catch {
            Write-Info "uv python find raised: $($_.Exception.Message)"
        }
        finally {
            $ErrorActionPreference = $savedErrorAction
        }
        $foundPython = ($foundPython | Where-Object { $_ -and $_.Trim() } | Select-Object -Last 1)
        if ($foundPython) { $foundPython = $foundPython.Trim() }
        if (-not $foundPython -or -not (Test-Path -LiteralPath $foundPython -PathType Leaf)) {
            $candidate = Get-ChildItem -LiteralPath $UvPythonDir -Directory |
                Where-Object {
                    $_.Name -like "cpython-*-windows-*-none" -and
                    -not ($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -and
                    (Test-Path -LiteralPath (Join-Path $_.FullName "python.exe"))
                } |
                Sort-Object Name -Descending | Select-Object -First 1
            if (-not $candidate) { Fail "Managed Python interpreter not found under $UvPythonDir" }
            $foundPython = Join-Path $candidate.FullName "python.exe"
        }
        $script:OnlinePythonRoot = Split-Path -Parent $foundPython
        Assert-File (Join-Path $script:OnlinePythonRoot "python.exe") "CPython python.exe"
        Write-Info "CPython root: $script:OnlinePythonRoot"
    }
    finally {
        $env:UV_PYTHON_INSTALL_DIR = $savedUvPythonDir
        $env:VIRTUAL_ENV = $savedVirtualEnv
    }

    # ---- base runtime (no OCR extras) ----
    Write-Step "Exporting base requirements (no extras)"
    Invoke-Exe $Uv @(
        "export", "--frozen", "--no-dev", "--no-emit-project",
        "--no-hashes", "--emit-index-url", "-o", $baseReq
    ) "uv export (base)"
    $baseText = Get-Content -LiteralPath $baseReq -Raw
    if ($baseText -match '(?m)^(paddle|opencv)') {
        Fail "Base requirements unexpectedly contain Paddle/OpenCV packages."
    }
    $baseFiltered = Get-Content -LiteralPath $baseReq | Where-Object { $_ -notmatch 'paddlepaddle\.org\.cn' }
    Set-ContentWithRetry -Path $baseReq -Value $baseFiltered -Encoding ASCII
    Write-Info "Base requirements verified: no Paddle / OpenCV"

    Install-Runtime -PythonRoot $script:OnlinePythonRoot -RuntimeDir $runtimeBase `
        -RequirementsFile $baseReq -Label "Base" | Out-Null
    Set-ContentWithRetry -Path (Join-Path $runtimeBase "version.txt") -Value $Version -Encoding ASCII
    Optimize-BaseRuntime -RuntimeDir $runtimeBase -Label "Base"

    $relocateBase = Join-Path $BuildDir ".relocate-base"
    try {
        Copy-Tree $runtimeBase $relocateBase
        $relocated = Join-Path $relocateBase "python\python.exe"
        Assert-File $relocated "relocated base python.exe"
        $probe = & $relocated -c "import sys; print(sys.prefix); import fastapi, sqlalchemy, uvicorn, menu2db; print('base-relocation-ok')"
        if ($LASTEXITCODE -ne 0 -or -not ($probe -match "base-relocation-ok")) {
            Fail "Relocated base runtime import failed."
        }
        Write-Info ($probe | Select-Object -Last 2 | Out-String).Trim()
    }
    finally {
        if (Test-Path -LiteralPath $relocateBase) { Remove-PathWithRetry -Path $relocateBase }
    }

    # ---- full CPU OCR runtime ----
    Write-Step "Exporting full CPU requirements (ocr extra)"
    Invoke-Exe $Uv @(
        "export", "--frozen", "--no-dev", "--no-emit-project",
        "--extra", "ocr", "--no-hashes", "--emit-index-url", "-o", $fullReq
    ) "uv export (full CPU)"
    $fullText = Get-Content -LiteralPath $fullReq -Raw
    if ($fullText -notmatch '(?m)^paddlepaddle==') { Fail "Full CPU requirements missing paddlepaddle." }
    if ($fullText -match '(?m)^paddlepaddle-gpu==') { Fail "Full CPU requirements contain paddlepaddle-gpu." }
    $fullFiltered = Get-Content -LiteralPath $fullReq | Where-Object { $_ -notmatch 'paddlepaddle\.org\.cn' }
    Set-ContentWithRetry -Path $fullReq -Value $fullFiltered -Encoding ASCII

    Install-Runtime -PythonRoot $script:OnlinePythonRoot -RuntimeDir $runtimeFull `
        -RequirementsFile $fullReq -Label "Full CPU" | Out-Null
    Set-ContentWithRetry -Path (Join-Path $runtimeFull "version.txt") -Value $Version -Encoding ASCII
    Optimize-Runtime -RuntimeDir $runtimeFull -Label "Full CPU"

    $relocateFull = Join-Path $BuildDir ".relocate-full"
    try {
        Copy-Tree $runtimeFull $relocateFull
        $relocated = Join-Path $relocateFull "python\python.exe"
        Assert-File $relocated "relocated full python.exe"
        $probe = & $relocated -c "import sys; print(sys.prefix); import fastapi, paddleocr_mcp, mcp; print('full-relocation-ok')"
        if ($LASTEXITCODE -ne 0 -or -not ($probe -match "full-relocation-ok")) {
            Fail "Relocated full runtime import failed."
        }
        Write-Info ($probe | Select-Object -Last 2 | Out-String).Trim()
    }
    finally {
        if (Test-Path -LiteralPath $relocateFull) { Remove-PathWithRetry -Path $relocateFull }
    }

    Compare-Runtime -PythonRoot $script:OnlinePythonRoot `
        -BaseDir (Join-Path $runtimeBase "python\Lib\site-packages") `
        -FullDir (Join-Path $runtimeFull "python\Lib\site-packages") `
        -OverlayDir $overlayCpu -Label "CPU"

    # ---- optional GPU OCR runtime ----
    if (-not $SkipGpu) {
        Write-Step "Building GPU OCR runtime (large download)"
        Invoke-Exe $Uv @(
            "export", "--frozen", "--no-dev", "--no-emit-project",
            "--extra", "ocr-gpu", "--no-hashes", "--emit-index-url", "-o", $gpuReq
        ) "uv export (GPU)"
        $gpuText = Get-Content -LiteralPath $gpuReq -Raw
        if ($gpuText -notmatch '(?m)^paddlepaddle-gpu==') { Fail "GPU requirements missing paddlepaddle-gpu." }
        if ($gpuText -match '(?m)^paddlepaddle==') { Fail "GPU requirements contain CPU paddlepaddle." }
        foreach ($pkg in @("nvidia-cudnn-cu12", "nvidia-cublas-cu12")) {
            if ($gpuText -notmatch "(?m)^$([regex]::Escape($pkg))==") { Fail "GPU requirements missing $pkg." }
        }
        if ($gpuText -notmatch '(?m)^(paddlepaddle-gpu==[^\s;]+)') { Fail "Cannot read paddlepaddle-gpu pin." }
        $paddleGpuPin = $Matches[1]
        $gpuPypiReq = Join-Path $BuildDir "requirements-gpu-pypi.txt"
        $gpuFiltered = Get-Content -LiteralPath $gpuReq | Where-Object {
            $_ -notmatch 'paddlepaddle\.org\.cn' -and $_ -notmatch '^paddlepaddle-gpu=='
        }
        Set-ContentWithRetry -Path $gpuPypiReq -Value $gpuFiltered -Encoding ASCII
        Install-Runtime -PythonRoot $script:OnlinePythonRoot -RuntimeDir $runtimeGpuFull `
            -RequirementsFile $gpuPypiReq -Label "GPU" | Out-Null
        Invoke-ExeRetry $Uv @(
            "pip", "install", "--python", (Join-Path $runtimeGpuFull "python\python.exe"),
            "--target", (Join-Path $runtimeGpuFull "python\Lib\site-packages"),
            "--no-deps", "--index-url", "https://www.paddlepaddle.org.cn/packages/stable/cu126/",
            $paddleGpuPin
        ) "uv pip install (paddlepaddle-gpu)"
        Set-ContentWithRetry -Path (Join-Path $runtimeGpuFull "version.txt") -Value $Version -Encoding ASCII
        Optimize-Runtime -RuntimeDir $runtimeGpuFull -Label "GPU" -Cuda
        Compare-Runtime -PythonRoot $script:OnlinePythonRoot `
            -BaseDir (Join-Path $runtimeBase "python\Lib\site-packages") `
            -FullDir (Join-Path $runtimeGpuFull "python\Lib\site-packages") `
            -OverlayDir $overlayGpu -Label "GPU"
    }

    # ---- zips ----
    Write-Step "Creating runtime zips"
    $baseZip = Join-Path $DistDir "runtime-base-$Version.zip"
    $ocrZip = Join-Path $DistDir "runtime-ocr-cpu-$Version.zip"
    New-ZipFromDirectory -Source $runtimeBase -Destination $baseZip
    New-ZipFromDirectory -Source $overlayCpu -Destination $ocrZip
    $gpuZip = $null
    if (-not $SkipGpu) {
        $gpuZip = Join-Path $DistDir "runtime-ocr-gpu-$Version.zip"
        New-ZipFromDirectory -Source $overlayGpu -Destination $gpuZip
    }
    Write-Info "base zip: $([math]::Round((Get-Item $baseZip).Length / 1MB, 1)) MB"
    Write-Info "ocr cpu zip: $([math]::Round((Get-Item $ocrZip).Length / 1MB, 1)) MB"
    if ($gpuZip) { Write-Info "ocr gpu zip: $([math]::Round((Get-Item $gpuZip).Length / 1MB, 1)) MB" }

    # ---- manifest ----
    Write-Step "Writing manifest.json"
    $releaseBase = "https://github.com/$Repo/releases/download/v$Version"
    $packages = [ordered]@{}
    foreach ($entry in @(
        @{ key = "base"; zip = $baseZip },
        @{ key = "ocr_cpu"; zip = $ocrZip }
    ) + $(if ($gpuZip) { @(@{ key = "ocr_gpu"; zip = $gpuZip }) } else { @() })) {
        $zipFile = Get-Item -LiteralPath $entry.zip
        $packages[$entry.key] = [ordered]@{
            file = $zipFile.Name
            url = "$releaseBase/$($zipFile.Name)"
            sha256 = Get-Sha256 -Path $zipFile.FullName
            size = [int64]$zipFile.Length
        }
    }
    $manifest = [ordered]@{
        version = $Version
        release = "v$Version"
        repo = $Repo
        base = $packages["base"]
        ocr_cpu = $packages["ocr_cpu"]
        packages = $packages
    }
    if ($gpuZip) {
        $manifest["ocr_gpu"] = $packages["ocr_gpu"]
    }
    $manifestJson = $manifest | ConvertTo-Json -Depth 6
    $manifestPath = Join-Path $DistDir "manifest.json"
    Set-ContentWithRetry -Path $manifestPath -Value $manifestJson -Encoding ASCII
    Write-Info "manifest: $manifestPath"

    # ---- lightweight launcher (includes tkinter for the download window) ----
    Write-Step "Building lightweight launcher (PyInstaller, tkinter)"
    Invoke-Exe $Uv @("venv", $LauncherVenv, "--python", (Join-Path $script:OnlinePythonRoot "python.exe")) "uv venv (launcher)"
    $launcherPython = Join-Path $LauncherVenv "Scripts\python.exe"
    Invoke-ExeRetry $Uv @(
        "pip", "install", "--python", $launcherPython,
        "pyinstaller", "pystray", "pillow"
    ) "uv pip install (launcher build deps)"
    $pyinstaller = Join-Path $LauncherVenv "Scripts\pyinstaller.exe"
    New-Item -ItemType Directory -Force -Path $LauncherDist | Out-Null
    Invoke-ExeRetry $pyinstaller @(
        "--noconfirm", "--clean", "--noconsole", "--name", "Menu2DB",
        "--distpath", $LauncherDist,
        "--workpath", (Join-Path $BuildDir "pyinstaller-work"),
        "--specpath", (Join-Path $BuildDir "pyinstaller-spec"),
        "--hidden-import", "pystray._win32",
        "--hidden-import", "tkinter",
        "--hidden-import", "tkinter.ttk",
        "--hidden-import", "tkinter.messagebox",
        (Join-Path $Root "launcher\menu2db_launcher.py")
    ) "PyInstaller" 2
    Assert-File (Join-Path $LauncherDist "Menu2DB\Menu2DB.exe") "build Menu2DB.exe"

    # ---- online payload ----
    Write-Step "Assembling online payload"
    New-Item -ItemType Directory -Force -Path $onlinePayload | Out-Null
    Copy-Tree (Join-Path $LauncherDist "Menu2DB") $onlinePayload
    Copy-Item -LiteralPath $manifestPath -Destination (Join-Path $onlinePayload "manifest.json") -Force
    $readme = Join-Path $Root "README.md"
    if (Test-Path -LiteralPath $readme) {
        Copy-Item -LiteralPath $readme -Destination (Join-Path $onlinePayload "README.txt") -Force
    }
    $versionText = @(
        "Menu2DB $Version"
        "Built: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz')"
        "Online installer: runtime packages download on first start."
        "Manifest: manifest.json"
    ) -join "`r`n"
    Set-ContentWithRetry -Path (Join-Path $onlinePayload "version.txt") -Value $versionText -Encoding UTF8
    Assert-File (Join-Path $onlinePayload "Menu2DB.exe") "online payload Menu2DB.exe"
    Assert-File (Join-Path $onlinePayload "manifest.json") "online payload manifest.json"

    # ---- online installer ----
    $onlineSetup = $null
    if ($SkipInno) {
        Write-Step "Skipping online installer (-SkipInno)"
    } else {
        Write-Step "Building online Inno installer"
        $iscc = Find-Iscc
        if (-not $iscc) {
            Write-Error "ISCC.exe not found. Install Inno Setup 6 (winget install --id JRSoftware.InnoSetup -e) or re-run with -SkipInno." -ErrorAction Continue
            exit 1
        }
        $onlineSetup = Join-Path $DistDir "Menu2DB-Setup-$Version-online.exe"
        Remove-PathWithRetry -Path $onlineSetup
        Invoke-Exe $iscc @(
            "/DVersion=$Version",
            "/DMySourceDir=$onlinePayload",
            "/DMyOutputDir=$DistDir",
            (Join-Path $Root "installer\Menu2DB-online.iss")
        ) "Inno Setup compile (online)"
        Assert-File $onlineSetup "online installer"
        Write-Info "Created $onlineSetup ($([math]::Round((Get-Item $onlineSetup).Length / 1MB, 1)) MB)"
    }

    # ---- checksums ----
    Write-Step "Writing SHA256SUMS.txt"
    $artifacts = @($baseZip, $ocrZip)
    if ($gpuZip) { $artifacts += $gpuZip }
    if ($onlineSetup -and (Test-Path -LiteralPath $onlineSetup)) { $artifacts += $onlineSetup }
    $artifacts += $manifestPath
    $lines = foreach ($artifact in $artifacts) {
        "$(Get-Sha256 -Path $artifact)  $(Split-Path -Leaf $artifact)"
    }
    Set-ContentWithRetry -Path (Join-Path $DistDir "SHA256SUMS.txt") -Value $lines -Encoding ASCII
    $lines | ForEach-Object { Write-Info $_ }

    Write-Host ""
    Write-Host "Online build complete (version $Version)" -ForegroundColor Green
    Write-Info "Base runtime : $baseZip"
    Write-Info "OCR CPU      : $ocrZip"
    if ($gpuZip) { Write-Info "OCR GPU      : $gpuZip" }
    Write-Info "Manifest     : $manifestPath"
    if ($onlineSetup) { Write-Info "Online setup : $onlineSetup" }
}

# ---------------------------------------------------------------------------
# 0. Resolve parameters and paths
# ---------------------------------------------------------------------------

if (-not $Version) {
    $pyproject = Get-Content -LiteralPath (Join-Path $Root "pyproject.toml") -Raw
    if ($pyproject -match '(?m)^version\s*=\s*"([^"]+)"') {
        $Version = $Matches[1]
    } else {
        Fail "Cannot read version from pyproject.toml; pass -Version explicitly."
    }
}

$Uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $Uv) {
    Fail "uv not found on PATH. Install it first: https://docs.astral.sh/uv/"
}
$script:Uv = $Uv

$BuildDir = Join-Path $Root "build"
$DistDir = Join-Path $Root "dist"
$UvPythonDir = Join-Path $BuildDir ".python"
$RuntimeCpuDir = Join-Path $BuildDir "runtime-cpu"
$RuntimeGpuDir = Join-Path $BuildDir "runtime-gpu"
$PayloadDir = Join-Path $BuildDir "payload"
$LauncherVenv = Join-Path $BuildDir ".launcher-venv"
$LauncherDist = Join-Path $BuildDir "launcher-dist"
$CpuRequirements = Join-Path $BuildDir "requirements-cpu.txt"
$GpuRequirements = Join-Path $BuildDir "requirements-gpu.txt"

Write-Host "Menu2DB Windows build" -ForegroundColor Green
Write-Info "Version   : $Version"
Write-Info "Mode      : $(if ($Offline) { 'offline (full bundle)' } else { 'online (lightweight + runtime zips)' })"
Write-Info "Python    : $PythonVersion"
Write-Info "GPU       : $(if ($SkipGpu) { 'skipped' } else { 'enabled' })"
Write-Info "Installer : $(if ($SkipInno) { 'skipped' } else { 'auto-detect ISCC' })"
Write-Info "Repo      : $Repo"

if ($Online -and $Offline) {
    Fail "Choose either -Online or -Offline."
}
if (-not $Offline) {
    Invoke-OnlineBuild
    exit 0
}

# ---------------------------------------------------------------------------
# 1. Clean build directory
# ---------------------------------------------------------------------------

Write-Step "Cleaning build directory"
Remove-PathWithRetry -Path $BuildDir
New-Item -ItemType Directory -Force -Path $BuildDir, $DistDir | Out-Null

# ---------------------------------------------------------------------------
# 2. Install a relocatable CPython 3.13 via uv
# ---------------------------------------------------------------------------

Write-Step "Installing CPython $PythonVersion (uv managed)"

$savedUvPythonDir = $env:UV_PYTHON_INSTALL_DIR
$savedVirtualEnv = $env:VIRTUAL_ENV
try {
    $env:UV_PYTHON_INSTALL_DIR = $UvPythonDir
    $env:VIRTUAL_ENV = $null
    Invoke-Exe $Uv @("python", "install", $PythonVersion, "--no-registry", "--no-bin") "uv python install"

    $foundPython = $null
    $savedErrorAction = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $foundPython = & $Uv python find $PythonVersion --no-project --managed-python --resolve-links 2>$null
    }
    catch {
        Write-Info "uv python find raised: $($_.Exception.Message)"
    }
    finally {
        $ErrorActionPreference = $savedErrorAction
    }
    $foundPython = ($foundPython | Where-Object { $_ -and $_.Trim() } | Select-Object -Last 1)
    if ($foundPython) {
        $foundPython = $foundPython.Trim()
    }
    if (-not $foundPython -or -not (Test-Path -LiteralPath $foundPython -PathType Leaf)) {
        Write-Info "uv python find failed; searching $UvPythonDir directly"
        $candidate = Get-ChildItem -LiteralPath $UvPythonDir -Directory |
            Where-Object {
                $_.Name -like "cpython-*-windows-*-none" -and
                -not ($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -and
                (Test-Path -LiteralPath (Join-Path $_.FullName "python.exe"))
            } |
            Sort-Object Name -Descending |
            Select-Object -First 1
        if (-not $candidate) {
            Fail "Managed Python interpreter not found under $UvPythonDir"
        }
        $foundPython = Join-Path $candidate.FullName "python.exe"
    }
    $PythonRoot = Split-Path -Parent $foundPython
    Assert-File (Join-Path $PythonRoot "python.exe") "CPython python.exe"
    Write-Info "CPython root: $PythonRoot"
}
finally {
    $env:UV_PYTHON_INSTALL_DIR = $savedUvPythonDir
    $env:VIRTUAL_ENV = $savedVirtualEnv
}

# ---------------------------------------------------------------------------
# 3. Export and install CPU runtime
# ---------------------------------------------------------------------------

Write-Step "Exporting CPU requirements"
Invoke-Exe $Uv @(
    "export", "--frozen", "--no-dev", "--no-emit-project",
    "--extra", "ocr", "--no-hashes", "--emit-index-url",
    "-o", $CpuRequirements
) "uv export (CPU)"

$cpuText = Get-Content -LiteralPath $CpuRequirements -Raw
if ($cpuText -notmatch '(?m)^paddlepaddle==') {
    Fail "CPU requirements must contain paddlepaddle (CPU build)."
}
if ($cpuText -match '(?m)^paddlepaddle-gpu==') {
    Fail "CPU requirements unexpectedly contain paddlepaddle-gpu."
}
# uv export --emit-index-url adds the Paddle CUDA index globally. Its HTML/WAF
# simple-index responses make uv's resolver fail even for unrelated packages.
# CPU wheels all come from PyPI, so drop that line for the CPU install.
$cpuFiltered = Get-Content -LiteralPath $CpuRequirements |
    Where-Object { $_ -notmatch 'paddlepaddle\.org\.cn' }
Set-ContentWithRetry -Path $CpuRequirements -Value $cpuFiltered -Encoding ASCII
Write-Info "CPU requirements verified: paddlepaddle present, paddlepaddle-gpu absent"
Write-Info "Paddle CUDA index removed from CPU requirements (CPU wheels are on PyPI)"

$CpuPythonDir = Install-Runtime -PythonRoot $PythonRoot -RuntimeDir $RuntimeCpuDir `
    -RequirementsFile $CpuRequirements -Label "CPU"
$CpuPython = Join-Path $CpuPythonDir "python.exe"
# Marker used by the launcher to detect a runtime left over from an older app version.
Set-ContentWithRetry -Path (Join-Path $RuntimeCpuDir "version.txt") -Value $Version -Encoding ASCII
Optimize-Runtime -RuntimeDir $RuntimeCpuDir -Label "CPU"

# Relocation test: copy the runtime elsewhere and import heavy dependencies.
# A copy (not a move) keeps the original runtime untouched; a move-back raced with
# antivirus locks and could nest the directory inside runtime-cpu.
Write-Step "Relocation test (CPU runtime)"
$RelocateDir = Join-Path $BuildDir ".relocate-cpu"
try {
    Copy-Tree $RuntimeCpuDir $RelocateDir
    $relocatedPython = Join-Path $RelocateDir "python\python.exe"
    Assert-File $relocatedPython "relocated python.exe"
    $probe = & $relocatedPython -c "import sys; print(sys.prefix); import fastapi, paddleocr_mcp, mcp; print('relocation-ok')"
    if ($LASTEXITCODE -ne 0 -or -not ($probe -match "relocation-ok")) {
        Fail "Relocated CPU runtime cannot import fastapi/paddleocr_mcp/mcp."
    }
    Write-Info ($probe | Select-Object -Last 2 | Out-String).Trim()
}
finally {
    if (Test-Path -LiteralPath $RelocateDir) {
        Remove-PathWithRetry -Path $RelocateDir
    }
}

# ---------------------------------------------------------------------------
# 4. Optional GPU runtime
# ---------------------------------------------------------------------------

if (-not $SkipGpu) {
    Write-Step "Building GPU runtime (large download: several GB)"
    Write-Warning "GPU runtime includes paddlepaddle-gpu, nvidia-cudnn-cu12 and nvidia-cublas-cu12."
    Write-Warning "Ensure NVIDIA driver + CUDA 12.6 compatibility and enough disk space."

    Invoke-Exe $Uv @(
        "export", "--frozen", "--no-dev", "--no-emit-project",
        "--extra", "ocr-gpu", "--no-hashes", "--emit-index-url",
        "-o", $GpuRequirements
    ) "uv export (GPU)"

    $gpuText = Get-Content -LiteralPath $GpuRequirements -Raw
    if ($gpuText -notmatch '(?m)^paddlepaddle-gpu==') {
        Fail "GPU requirements must contain paddlepaddle-gpu."
    }
    if ($gpuText -match '(?m)^paddlepaddle==') {
        Fail "GPU requirements unexpectedly contain CPU paddlepaddle."
    }
    foreach ($pkg in @("nvidia-cudnn-cu12", "nvidia-cublas-cu12")) {
        if ($gpuText -notmatch "(?m)^$([regex]::Escape($pkg))==") {
            Fail "GPU requirements missing $pkg (Windows CUDA runtime)."
        }
    }
    if ($gpuText -notmatch 'paddlepaddle\.org\.cn') {
        Fail "GPU requirements missing the Paddle CUDA index URL."
    }
    Write-Info "GPU requirements verified: paddlepaddle-gpu + Windows CUDA libraries"

    if ($gpuText -notmatch '(?m)^(paddlepaddle-gpu==[^\s;]+)') {
        Fail "Cannot extract the paddlepaddle-gpu pin from requirements-gpu.txt."
    }
    $paddleGpuPin = $Matches[1]

    # Same WAF/simple-index issue as CPU: use the Paddle CUDA index only for the
    # paddlepaddle-gpu wheel itself (--no-deps), and install everything else from PyPI.
    $gpuPypiRequirements = Join-Path $BuildDir "requirements-gpu-pypi.txt"
    $gpuFiltered = Get-Content -LiteralPath $GpuRequirements |
        Where-Object {
            $_ -notmatch 'paddlepaddle\.org\.cn' -and
            $_ -notmatch '^paddlepaddle-gpu=='
        }
    Set-ContentWithRetry -Path $gpuPypiRequirements -Value $gpuFiltered -Encoding ASCII
    Write-Info "Installing GPU dependencies from PyPI (paddlepaddle-gpu handled separately)"

    $GpuPythonDir = Install-Runtime -PythonRoot $PythonRoot -RuntimeDir $RuntimeGpuDir `
        -RequirementsFile $gpuPypiRequirements -Label "GPU"
    $gpuPython = Join-Path $GpuPythonDir "python.exe"
    $gpuSitePackages = Join-Path $GpuPythonDir "Lib\site-packages"
    Write-Info "Installing $paddleGpuPin from the Paddle CUDA index"
    Invoke-ExeRetry $Uv @(
        "pip", "install",
        "--python", $gpuPython,
        "--target", $gpuSitePackages,
        "--no-deps",
        "--index-url", "https://www.paddlepaddle.org.cn/packages/stable/cu126/",
        $paddleGpuPin
    ) "uv pip install (paddlepaddle-gpu)"
    Set-ContentWithRetry -Path (Join-Path $RuntimeGpuDir "version.txt") -Value $Version -Encoding ASCII
    Optimize-Runtime -RuntimeDir $RuntimeGpuDir -Label "GPU" -Cuda
    Write-Info "GPU runtime ready: $GpuPythonDir"
} else {
    Write-Step "Skipping GPU runtime (-SkipGpu)"
}

# ---------------------------------------------------------------------------
# 5. Build the PyInstaller launcher (onedir)
# ---------------------------------------------------------------------------

Write-Step "Building launcher (PyInstaller)"
# Use the untouched uv-managed CPython for the build venv; the optimized runtime
# intentionally has venv/ensurepip/pip removed and is not a good venv base.
Invoke-Exe $Uv @("venv", $LauncherVenv, "--python", (Join-Path $PythonRoot "python.exe")) "uv venv (launcher)"
$launcherPython = Join-Path $LauncherVenv "Scripts\python.exe"
Invoke-ExeRetry $Uv @(
    "pip", "install", "--python", $launcherPython,
    "pyinstaller", "pystray", "pillow"
) "uv pip install (launcher build deps)"

$pyinstaller = Join-Path $LauncherVenv "Scripts\pyinstaller.exe"
Assert-File $pyinstaller "PyInstaller"
New-Item -ItemType Directory -Force -Path $LauncherDist | Out-Null
Invoke-ExeRetry $pyinstaller @(
    "--noconfirm",
    "--clean",
    "--noconsole",
    "--name", "Menu2DB",
    "--distpath", $LauncherDist,
    "--workpath", (Join-Path $BuildDir "pyinstaller-work"),
    "--specpath", (Join-Path $BuildDir "pyinstaller-spec"),
    "--hidden-import", "pystray._win32",
    (Join-Path $Root "launcher\menu2db_launcher.py")
) "PyInstaller" 2

$launcherExe = Join-Path $LauncherDist "Menu2DB\Menu2DB.exe"
Assert-File $launcherExe "built Menu2DB.exe"

# ---------------------------------------------------------------------------
# 6. Assemble the payload
# ---------------------------------------------------------------------------

Write-Step "Assembling payload"
New-Item -ItemType Directory -Force -Path $PayloadDir | Out-Null
Copy-Tree (Join-Path $LauncherDist "Menu2DB") $PayloadDir
Copy-Tree $RuntimeCpuDir (Join-Path $PayloadDir "runtime-cpu")
if (-not $SkipGpu) {
    Copy-Tree $RuntimeGpuDir (Join-Path $PayloadDir "runtime-gpu")
}

$readme = Join-Path $Root "README.md"
if (Test-Path -LiteralPath $readme) {
    Copy-Item -LiteralPath $readme -Destination (Join-Path $PayloadDir "README.txt") -Force
}
foreach ($licenseName in @("LICENSE", "LICENSE.txt", "LICENSE.md")) {
    $license = Join-Path $Root $licenseName
    if (Test-Path -LiteralPath $license) {
        Copy-Item -LiteralPath $license -Destination (Join-Path $PayloadDir "LICENSE.txt") -Force
        break
    }
}
$versionText = @(
    "Menu2DB $Version"
    "Built: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz')"
    "Python: $PythonVersion"
    "Runtime: runtime-cpu$(if (-not $SkipGpu) { ', runtime-gpu' })"
    "Layout: Menu2DB.exe + _internal + runtime-*/python"
) -join "`r`n"
Set-ContentWithRetry -Path (Join-Path $PayloadDir "version.txt") -Value $versionText -Encoding UTF8

Assert-File (Join-Path $PayloadDir "Menu2DB.exe") "payload Menu2DB.exe"
Assert-File (Join-Path $PayloadDir "runtime-cpu\python\python.exe") "payload CPU python"
if (-not $SkipGpu) {
    Assert-File (Join-Path $PayloadDir "runtime-gpu\python\python.exe") "payload GPU python"
}

# ---------------------------------------------------------------------------
# 7. Portable zip
# ---------------------------------------------------------------------------

Write-Step "Creating portable zip"
$zipPath = Join-Path $DistDir "Menu2DB-portable-$Version.zip"
if (Test-Path -LiteralPath $zipPath) {
    Remove-PathWithRetry -Path $zipPath
}
$tar = Join-Path $env:SystemRoot "System32\tar.exe"
$zipCreated = $false
if (Test-Path -LiteralPath $tar) {
    & $tar -a -c -f $zipPath -C $PayloadDir .
    if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $zipPath)) {
        $zipCreated = $true
    }
}
if (-not $zipCreated) {
    Write-Info "System tar unavailable; falling back to Compress-Archive"
    try {
        Compress-Archive -Path (Join-Path $PayloadDir "*") -DestinationPath $zipPath -CompressionLevel Optimal -Force
    }
    catch {
        Write-Info "Compress-Archive unavailable; falling back to .NET ZipFile"
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::CreateFromDirectory(
            $PayloadDir,
            $zipPath,
            [System.IO.Compression.CompressionLevel]::Optimal,
            $true
        )
    }
}
Assert-File $zipPath "portable zip"
Write-Info "Created $zipPath ($([math]::Round((Get-Item $zipPath).Length / 1MB, 1)) MB)"

# ---------------------------------------------------------------------------
# 8. Inno Setup installer (optional)
# ---------------------------------------------------------------------------

$setupPath = $null
if ($SkipInno) {
    Write-Step "Skipping Inno Setup (-SkipInno)"
} else {
    Write-Step "Building Inno Setup installer"
    $iscc = $null
    $command = Get-Command iscc.exe -ErrorAction SilentlyContinue
    if ($command) {
        $iscc = $command.Source
    } else {
        $candidates = @(
            "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
            "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
            "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
            "${env:ProgramFiles(x86)}\Inno Setup 5\ISCC.exe"
        )
        foreach ($candidate in $candidates) {
            if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
                $iscc = $candidate
                break
            }
        }
    }

    if (-not $iscc) {
        Write-Error "ISCC.exe not found. Install Inno Setup 6 (winget install --id JRSoftware.InnoSetup -e) or re-run with -SkipInno." -ErrorAction Continue
        exit 1
    } else {
        Write-Info "Using $iscc"
        $setupPath = Join-Path $DistDir "Menu2DB-Setup-$Version.exe"
        if (Test-Path -LiteralPath $setupPath) {
            Remove-PathWithRetry -Path $setupPath
        }
        Invoke-Exe $iscc @(
            "/DVersion=$Version",
            "/DMySourceDir=$PayloadDir",
            "/DMyOutputDir=$DistDir",
            (Join-Path $Root "installer\Menu2DB.iss")
        ) "Inno Setup compile"
        Assert-File $setupPath "installer executable"
        Write-Info "Created $setupPath ($([math]::Round((Get-Item $setupPath).Length / 1MB, 1)) MB)"
    }
}

# ---------------------------------------------------------------------------
# 9. SHA256 checksums
# ---------------------------------------------------------------------------

Write-Step "Writing SHA256SUMS.txt"
$artifacts = @($zipPath)
if ($setupPath -and (Test-Path -LiteralPath $setupPath)) {
    $artifacts += $setupPath
}
$lines = foreach ($artifact in $artifacts) {
    $hash = Get-Sha256 -Path $artifact
    "$hash  $(Split-Path -Leaf $artifact)"
}
Set-ContentWithRetry -Path (Join-Path $DistDir "SHA256SUMS.txt") -Value $lines -Encoding ASCII
$lines | ForEach-Object { Write-Info $_ }

Write-Host ""
Write-Host "Build complete (version $Version)" -ForegroundColor Green
Write-Info "Payload : $PayloadDir"
Write-Info "Portable: $zipPath"
if ($setupPath) {
    Write-Info "Setup   : $setupPath"
} elseif (-not $SkipInno) {
    Write-Info "Setup   : not built (ISCC unavailable)"
}
Write-Info "SHA256  : $(Join-Path $DistDir 'SHA256SUMS.txt')"
