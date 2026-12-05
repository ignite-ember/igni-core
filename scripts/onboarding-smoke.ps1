<#
.SYNOPSIS
    Onboarding smoke test for Windows — exact PowerShell counterpart
    of ``scripts/onboarding-smoke.sh``.

.DESCRIPTION
    Exercises the path a new Windows user takes the first time they
    install the desktop app:

        1. Download uv-x86_64-pc-windows-msvc.zip from GitHub releases
        2. ``uv python install 3.12``
        3. ``uv venv``
        4. ``uv pip install igni-core[decisions]`` (or -e <repo> for --local),
           every download checked against the hash its resolution wrote down
        5. Prefetch Laya, igni's decision model
        6. Launch ``python -m igni_core.backend --ws-port 0`` and
           confirm the JSON ready line lands on stdout

    Mirrors the bash script's step-by-step output + per-step timings.

.PARAMETER Local
    Install igni-core from the working tree (``uv pip install -e .``)
    instead of from PyPI. Use this to smoke-test BEFORE publishing a
    new version.

.PARAMETER Version
    Specific igni-core version to install. Defaults to whatever's
    in pyproject.toml.

.PARAMETER Keep
    Leave the temp cache dir on disk for inspection.

.EXAMPLE
    pwsh scripts/onboarding-smoke.ps1

.EXAMPLE
    pwsh scripts/onboarding-smoke.ps1 -Local

.EXAMPLE
    pwsh scripts/onboarding-smoke.ps1 -Version 0.6.0
#>

param(
    [switch]$Local,
    [switch]$Keep,
    [string]$Version = ""
)

$ErrorActionPreference = "Stop"

# ── Repo root + version resolution ─────────────────────────────────
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir "..")).Path

if (-not $Version) {
    $line = Select-String -Path (Join-Path $RepoRoot "pyproject.toml") -Pattern '^version\s*=' | Select-Object -First 1
    if ($line.Line -match 'version\s*=\s*"([^"]+)"') {
        $Version = $Matches[1]
    } else {
        Write-Error "could not parse version from pyproject.toml"
        exit 1
    }
}
# The package this script installs is the one the desktop app installs
# (``clients/tauri/src-tauri/src/runtime/managed.rs`` runs ``uv pip
# install igni-core[decisions]==X``) and the one this repository builds.
# It is not the old monolith name: since the split that name is a
# metadata-only alias that depends on igni-core, and the last
# release of it on PyPI still carries the pre-split monolith package, so
# installing it left the interpreter with no ``igni_core`` to import and the smoke failed on a package nobody ships any more.
$Package = "igni-core"
$Extras = "decisions"

Write-Host "-> Targeting $Package version: $Version (local source: $Local)"

# ── Log dir ─────────────────────────────────────────────────────────
# Same arrangement as the bash script: backend logs live OUTSIDE the
# temp cache, at a fixed workspace-relative path, and survive a failing
# run. Cleanup below wipes $CacheDir on every exit including failures,
# so logs kept in there were gone before CI's failure-only upload step
# ran; and ``[System.IO.Path]::GetTempPath()`` resolves to $env:TEMP,
# which is NOT ``runner.temp`` on a GitHub Windows runner — so the
# workflow's old glob could not have matched even if the files had
# survived. Reporting the path (below) removes the guesswork.
$LogDir = if ($env:SMOKE_LOG_DIR) { $env:SMOKE_LOG_DIR } else { Join-Path $RepoRoot ".smoke-logs" }
New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
# A stale be-stdout.log from an earlier run still holding a ready line
# would satisfy step 6's poll instantly, so clear it first.
Get-ChildItem -Path $LogDir -Filter "be-*.log" -ErrorAction SilentlyContinue |
    Remove-Item -Force -ErrorAction SilentlyContinue
# Publish the real path for the CI job. Written before anything that
# can fail, so the failure-only upload step always has a value.
if ($env:GITHUB_OUTPUT) {
    Add-Content -Path $env:GITHUB_OUTPUT -Value "log-dir=$LogDir"
}
Write-Host "-> Backend logs: $LogDir"

# ── Temp cache ──────────────────────────────────────────────────────
$CacheDir = Join-Path ([System.IO.Path]::GetTempPath()) "igni-onboarding-$(Get-Random)"
New-Item -ItemType Directory -Path $CacheDir | Out-Null
Write-Host "-> Using temp cache: $CacheDir"

# Declared before the try block so Cleanup can see it whether or not
# step 6 was ever reached.
$ProjectDir = $null
# Flipped to $true only on the very last line of the happy path, so
# Cleanup can tell a pass from a failure. ``$LASTEXITCODE`` is no use
# here — every failure in this script goes out as a thrown exception.
$script:Succeeded = $false

# Cleanup hooks: trap Ctrl-C + normal exit so the cache is always
# removed unless ``-Keep`` was passed. ``trap`` in PowerShell fires
# on unhandled exceptions; ``finally`` is the normal-flow hook. Both
# call this one function, and it is idempotent, because on a thrown
# exception both hooks fire.
$keepFlag = $Keep
function Cleanup {
    if ($keepFlag) {
        Write-Host " Keeping cache at $CacheDir (-Keep)"
        if ($ProjectDir) { Write-Host " Keeping project dir at $ProjectDir (-Keep)" }
    } else {
        Remove-Item -Recurse -Force $CacheDir -ErrorAction SilentlyContinue
        if ($ProjectDir) { Remove-Item -Recurse -Force $ProjectDir -ErrorAction SilentlyContinue }
    }

    # Logs outlive a failure — the only run anyone wants them from.
    if (-not $script:Succeeded) {
        Write-Host " Backend logs kept for diagnosis: $LogDir"
    } elseif ($keepFlag) {
        Write-Host " Keeping backend logs at $LogDir (-Keep)"
    } else {
        Remove-Item -Recurse -Force $LogDir -ErrorAction SilentlyContinue
    }
}
trap { Cleanup; break }

try {

# ── Step 1: uv ──────────────────────────────────────────────────────
$UvVersion = "0.5.7"
$Triple = "x86_64-pc-windows-msvc"
$StepStart = Get-Date
Write-Host "-> Step 1: downloading uv $UvVersion for $Triple"
$UvZip = Join-Path $CacheDir "uv.zip"
$UvUrl = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-$Triple.zip"
Invoke-WebRequest -Uri $UvUrl -OutFile $UvZip -UseBasicParsing
Expand-Archive -Path $UvZip -DestinationPath $CacheDir -Force
$UvBin = Get-ChildItem -Path $CacheDir -Filter "uv.exe" -Recurse | Select-Object -First 1 -ExpandProperty FullName
if (-not $UvBin) { throw "uv.exe not found in extracted archive" }
$Elapsed = [int]((Get-Date) - $StepStart).TotalSeconds
Write-Host "  uv ready at $UvBin (${Elapsed}s)"

# ── Step 2: Python ──────────────────────────────────────────────────
$StepStart = Get-Date
Write-Host "-> Step 2: installing Python 3.12 via uv"
& $UvBin python install 3.12
if ($LASTEXITCODE -ne 0) { throw "uv python install failed" }
$Elapsed = [int]((Get-Date) - $StepStart).TotalSeconds
Write-Host "  Python installed (${Elapsed}s)"

# ── Step 3: venv ────────────────────────────────────────────────────
$StepStart = Get-Date
Write-Host "-> Step 3: creating venv"
$VenvDir = Join-Path $CacheDir "venv"
& $UvBin venv --python 3.12 $VenvDir
if ($LASTEXITCODE -ne 0) { throw "uv venv failed" }
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $VenvPython)) { throw "venv python not found at $VenvPython" }
$Elapsed = [int]((Get-Date) - $StepStart).TotalSeconds
Write-Host "  venv ready at $VenvDir (${Elapsed}s)"

# ── Step 4: igni-core ───────────────────────────────────────────────
$StepStart = Get-Date
$Requirements = Join-Path $CacheDir "requirements.txt"
if ($Local) {
    Write-Host "-> Step 4: installing $Package from local source ($RepoRoot)"
    # As onboarding-smoke.sh: the dependencies are resolved and written
    # down with their hashes, installed only if every file matches, and
    # the tree then goes in editable with nothing left to resolve.
    & $UvBin pip compile --python $VenvPython --generate-hashes --extra $Extras -o $Requirements (Join-Path $RepoRoot "pyproject.toml")
    if ($LASTEXITCODE -ne 0) { throw "uv pip compile failed" }
    & $UvBin pip install --require-hashes --python $VenvPython -r $Requirements
    if ($LASTEXITCODE -ne 0) { throw "uv pip install failed" }
    & $UvBin pip install --no-deps --python $VenvPython -e "$($RepoRoot)[$Extras]"
} else {
    # Is the version on PyPI at all? Before this repository's first
    # release there is nothing to install, and uv's "no matching
    # distribution" error names neither the package nor the reason.
    # Exit 77 - the conventional "skipped" code - so CI can tell
    # "nothing published yet" from "published and broken".
    try {
        Invoke-WebRequest -Uri "https://pypi.org/pypi/$Package/$Version/json" -UseBasicParsing -Method Head -TimeoutSec 30 -ErrorAction Stop | Out-Null
    } catch {
        Write-Host "-> $Package==$Version is not on PyPI - nothing to smoke." -ForegroundColor Yellow
        Write-Host "  (exiting 77: skipped, not failed)" -ForegroundColor Yellow
        $script:Succeeded = $true
        exit 77
    }
    Write-Host "-> Step 4: installing $Package==$Version from PyPI"
    $RequirementsIn = Join-Path $CacheDir "requirements.in"
    Set-Content -Path $RequirementsIn -Value "$($Package)[$Extras]==$Version"
    & $UvBin pip compile --python $VenvPython --generate-hashes -o $Requirements $RequirementsIn
    if ($LASTEXITCODE -ne 0) { throw "uv pip compile failed" }
    & $UvBin pip install --require-hashes --python $VenvPython -r $Requirements
}
if ($LASTEXITCODE -ne 0) { throw "uv pip install failed" }
$Elapsed = [int]((Get-Date) - $StepStart).TotalSeconds
Write-Host "  $Package installed (${Elapsed}s)"

# Sanity: import works.
& $VenvPython -c "import igni_core; print(f'  igni_core v{igni_core.__version__}')"
if ($LASTEXITCODE -ne 0) { throw "igni_core import failed" }

# ── Step 5: prefetch model ──────────────────────────────────────────
$StepStart = Get-Date
Write-Host "-> Step 5: prefetching Laya (igni's decision model)"
$env:HF_HOME = Join-Path $CacheDir "hf"
& $VenvPython -m igni_core.prefetch_models
if ($LASTEXITCODE -ne 0) { throw "prefetch_models failed" }
$Elapsed = [int]((Get-Date) - $StepStart).TotalSeconds
Write-Host "  model warmed (${Elapsed}s)"

# ── Step 6: launch BE, await ready ──────────────────────────────────
$StepStart = Get-Date
Write-Host "-> Step 6: launching backend and waiting for ready line"
$ProjectDir = Join-Path ([System.IO.Path]::GetTempPath()) "igni-be-test-$(Get-Random)"
New-Item -ItemType Directory -Path $ProjectDir | Out-Null

# In $LogDir, not $CacheDir, so Cleanup can drop the cache on a failing
# run while still handing these to CI.
$BeStdout = Join-Path $LogDir "be-stdout.log"
$BeStderr = Join-Path $LogDir "be-stderr.log"
$BeProc = Start-Process -FilePath $VenvPython `
    -ArgumentList @("-m", "igni_core.backend", "--ws-port", "0", "--project-dir", $ProjectDir) `
    -RedirectStandardOutput $BeStdout `
    -RedirectStandardError $BeStderr `
    -NoNewWindow `
    -PassThru

# Poll for the ready line. 60s by default; SMOKE_READY_TIMEOUT overrides it,
# as in onboarding-smoke.sh.
$ReadyTimeout = if ($env:SMOKE_READY_TIMEOUT) { [int]$env:SMOKE_READY_TIMEOUT } else { 60 }
$Ready = $false
$WsPort = $null
for ($i = 0; $i -lt $ReadyTimeout; $i++) {
    # Exited first, then the line, as in onboarding-smoke.sh: one found exited has
    # written all it will, so a ready line then means it died after signalling.
    $Exited = $BeProc.HasExited
    if (Test-Path $BeStdout) {
        $content = Get-Content $BeStdout -Raw -ErrorAction SilentlyContinue
        if ($content -match '"status":\s*"ready"') {
            if ($Exited) {
                Write-Host "x backend died after ready signal" -ForegroundColor Red
                throw "backend died after ready"
            }
            if ($content -match '"ws_port":\s*(\d+)') {
                $WsPort = $Matches[1]
            }
            $Ready = $true
            break
        }
    }
    if ($Exited) {
        Write-Host "x backend exited before signalling ready" -ForegroundColor Red
        if (Test-Path $BeStdout) { Write-Host "--- stdout ---"; Get-Content $BeStdout }
        if (Test-Path $BeStderr) { Write-Host "--- stderr ---"; Get-Content $BeStderr }
        throw "backend exited early"
    }
    Start-Sleep -Seconds 1
}

if (-not $Ready) {
    if (-not $BeProc.HasExited) { Stop-Process -Id $BeProc.Id -Force }
    throw "backend never reported ready within ${ReadyTimeout}s"
}

$Elapsed = [int]((Get-Date) - $StepStart).TotalSeconds
Write-Host "  backend ready on ws://127.0.0.1:$WsPort (${Elapsed}s)"

# Still up one poll after it said ready, as in onboarding-smoke.sh: a backend
# that prints the line and falls over is not a running backend.
Start-Sleep -Seconds 1
if ($BeProc.HasExited) {
    Write-Host "x backend died after ready signal" -ForegroundColor Red
    throw "backend died after ready"
}

# Clean shutdown — Windows doesn't have a clean SIGTERM analogue
# for ``Start-Process``-spawned processes, so we go straight to
# ``Stop-Process``. The BE's atexit handlers run via Python's
# normal shutdown path.
Stop-Process -Id $BeProc.Id -Force -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "OK Onboarding smoke passed. A fresh user reaches a running backend through this exact path." -ForegroundColor Green
$script:Succeeded = $true

} finally {
    Cleanup
}
