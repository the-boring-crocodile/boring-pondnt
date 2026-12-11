"""Setup must refuse to ask where input cannot reach its prompts."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "setup.ps1"
if not SETUP.exists():
    SETUP = ROOT / "tools/setup.ps1"


def powershell():
    shell = os.environ.get("BORING_TEST_POWERSHELL") or shutil.which("powershell.exe") or shutil.which("pwsh")
    if not shell:
        pytest.skip("PowerShell required for no-console fixture")
    return shell


def test_can_ask_host_and_redirect_matrix():
    shell = powershell()
    script = r'''
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($env:PONDNT_SETUP, [ref]$null, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
$fn = @($ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Can-Ask'}, $false))
if ($fn.Count -ne 1) { throw 'Missing Can-Ask' }
. ([scriptblock]::Create($fn[0].Extent.Text))
if (-not (Can-Ask 'ConsoleHost' $false)) { throw 'Interactive console refused' }
if (Can-Ask 'ConsoleHost' $true) { throw 'Redirected console accepted' }
if (Can-Ask 'Windows PowerShell ISE Host' $false) { throw 'ISE accepted' }
if (Can-Ask 'Windows PowerShell ISE Host' $true) { throw 'Redirected ISE accepted' }
'''
    result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                            env={**os.environ, "PONDNT_SETUP": str(SETUP)},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("options,stops", [([], True), (["-Uninstall"], True),
                                             (["-WhatIf"], False), (["-Yes"], False),
                                             (["-WhatIf", "-Uninstall"], False),
                                             (["-Yes", "-Uninstall"], False)])
def test_redirected_input_guard_before_setup_io(tmp_path, options, stops):
    shell = powershell()
    source = SETUP.read_text(encoding="utf-8-sig")
    admin_end = source.index("$env:PYTHONUTF8 = '1'")
    admin_start = source.index("# Task registration and optional Defender settings")
    # The fixture replaces only the Windows administrator check, then runs the
    # real early guard. A sentinel replaces the rest of setup: no real machine
    # or release files are touched even for -Yes or -Uninstall.
    admin = source[admin_start:admin_end]
    end = admin.index("\n}\n") + len("\n}\n")
    fixture = tmp_path / "guard.ps1"
    fixture.write_text("param([switch]$WhatIf, [switch]$Yes, [switch]$Uninstall)\n" +
                       "if (-not [Console]::IsInputRedirected) { throw 'Fixture needs redirected input' }\n" +
                       "function Read-Host { throw 'Unexpected prompt' }\n" +
                       "function Get-Content { throw 'Unexpected read' }\n" +
                       "function Test-Path { throw 'Unexpected read' }\n" +
                       "function Set-Content { throw 'Unexpected write' }\n" +
                       admin[end:] + "\nWrite-Output 'CONTINUED'\n", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as input_pipe, os.fdopen(write_fd, "wb") as writer:
        writer.write(b"unread fixture input\n")
        writer.close()
        result = subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(fixture), *options],
                                stdin=input_pipe, capture_output=True, text=True, timeout=30)
        assert input_pipe.read() == b"unread fixture input\n"
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    if stops:
        assert result.returncode == 1, result.stdout + result.stderr
        assert result.stderr == ""
        assert "yes/no questions" in result.stdout
        assert "PowerShell ISE" in result.stdout and "redirected input" in result.stdout
        assert "-Yes" in result.stdout
        assert "CONTINUED" not in result.stdout
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "CONTINUED"
