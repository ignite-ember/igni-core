"""``scripts/onboarding-smoke.ps1``'s step 6, run in PowerShell against a stand-in backend.

The Windows smoke is the bash one's counterpart, and step 6 — launch the
backend, wait for its ready line, check it is still up — is where they
must agree. Steps 1 to 5 download Windows binaries; step 6 is read out of
the script as written and run with a stand-in for the venv's python, once
per way a backend can end: ready and up, ready then dead, dead before ready.

Needs ``pwsh`` (``IGNI_PWSH`` names another command, e.g. one that runs it
in Docker); skipped without one. The Windows release-readiness job runs the
whole script.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "onboarding-smoke.ps1"
PWSH = os.environ.get("IGNI_PWSH") or shutil.which("pwsh")

pytestmark = pytest.mark.skipif(PWSH is None, reason="pwsh required")

BACKEND = """#!/bin/bash
case "$BACKEND" in
    ready) echo '{"status": "ready", "ws_port": 4242}'; exec sleep 30 ;;
    dies-after-ready) echo '{"status": "ready", "ws_port": 4242}'; exit 0 ;;
    exits-early) echo "boom" >&2; exit 3 ;;
esac
"""


def step_six() -> str:
    text = SCRIPT.read_text()
    start = text.index("# ── Step 6")
    end = text.index("# Clean shutdown")
    return text[start:end]


def run(tmp_path: Path, backend: str) -> subprocess.CompletedProcess[str]:
    stub = tmp_path / "python"
    stub.write_text(BACKEND)
    stub.chmod(0o755)
    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    harness = tmp_path / "step6.ps1"
    harness.write_text(
        '$ErrorActionPreference = "Stop"\n'
        f'$env:BACKEND = "{backend}"\n'
        "$env:SMOKE_READY_TIMEOUT = '5'\n"
        f'$VenvPython = "{stub}"\n'
        f'$LogDir = "{logs}"\n'
        + step_six()
        + "\nWrite-Host 'STEP SIX PASSED'\n"
        + "if (-not $BeProc.HasExited) { Stop-Process -Id $BeProc.Id -Force }\n"
    )
    return subprocess.run(
        [*shlex.split(PWSH), "-NoProfile", "-File", str(harness)],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_a_backend_that_says_ready_and_stays_up_passes(tmp_path):
    r = run(tmp_path, "ready")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "backend ready on ws://127.0.0.1:4242" in r.stdout
    assert "STEP SIX PASSED" in r.stdout


def test_a_backend_that_dies_after_its_ready_line_died_after_ready(tmp_path):
    r = run(tmp_path, "dies-after-ready")
    assert r.returncode != 0
    assert "backend died after ready signal" in r.stdout
    assert "exited before signalling ready" not in r.stdout
    assert "STEP SIX PASSED" not in r.stdout


def test_a_backend_that_exits_before_ready_says_so(tmp_path):
    r = run(tmp_path, "exits-early")
    assert r.returncode != 0
    assert "backend exited before signalling ready" in r.stdout
    assert "boom" in r.stdout
