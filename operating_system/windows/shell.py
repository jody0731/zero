"""One private UTF-8 script per PowerShell invocation."""

import os
from pathlib import Path
import re
import shutil
import winreg

from operating_system.contracts import CommandScript, ShellCommand


signals_ready = False


def current_path():
    """Keep launcher-specific entries and pick up installs since the server started."""
    paths = [os.environ.get("PATH", "")]
    for root, location in (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    ):
        try:
            with winreg.OpenKey(root, location) as key:
                value, kind = winreg.QueryValueEx(key, "Path")
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                paths.append(winreg.ExpandEnvironmentStrings(value))
        except OSError:
            continue
    unique = {}
    for path in paths:
        for part in path.split(os.pathsep):
            if part:
                unique.setdefault(os.path.normcase(os.path.normpath(part)), part)
    return os.pathsep.join(unique.values())


def executable():
    path = current_path()
    return shutil.which("pwsh.exe", path=path) or shutil.which("powershell.exe", path=path)


# Scan command positions, including pipelines, subexpressions and assignment
# right-hand sides. Keep quoted arguments and comments out of the decision.
TOKENS = re.compile(
    r"""<\#.*?\#>|\#[^\r\n]*|'(?:''|[^'])*'|"(?:`.|""|[^"`])*"|"""
    r"""`\r?\n|[\r\n=;|&({]|[^\s=;|&({)}'"`]+|[^\s]""", re.DOTALL,
)
SCHANNEL = {"curl", "curl.exe", "irm", "iwr", "invoke-webrequest", "invoke-restmethod"}


def system_tls(text):
    """Choose the Schannel profile without changing ordinary host reads for data mentions."""
    position, invocation = True, False
    for match in TOKENS.finditer(text):
        token = match[0]
        if token.startswith(("#", "<#", "`\n", "`\r")):
            continue
        if token in "\r\n=;|&({":
            position, invocation = True, token == "&"
        elif position:
            if invocation or token[0] not in "'\"":
                name = Path(token.strip("'\"")).name.lower()
                if name in SCHANNEL:
                    return True
            position = token.lower() in ("return", "throw", "exit", "!")
            invocation = False
    return False


def command(text, scratch, *, background):
    shell = executable()
    if not shell:
        raise FileNotFoundError("PowerShell is unavailable.")
    # PowerShell's provider location can differ from the Win32 current directory.
    # The workspace is an argument to -File so no path content becomes source.
    lines = (
        "param([string]$ZeroCommandWorkspace)",
        "if ($env:TMPDIR) { $env:TEMP = $env:TMP = $env:TMPDIR }",
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
        # Some provider versions inspect every ancestor during path normalization.
        # With a private parent use a session-local drive rooted at the workspace.
        "try {",
        "    Set-Location -LiteralPath $ZeroCommandWorkspace -ErrorAction Stop",
        "} catch {",
        "    $null = New-PSDrive -Name Workspace -PSProvider FileSystem -Root $ZeroCommandWorkspace -ErrorAction Stop",
        "    Set-Location -LiteralPath 'Workspace:\\' -ErrorAction Stop",
        "}",
        "if (!$PWD.ProviderPath -or $PWD.ProviderPath.TrimEnd('\\') -ne $ZeroCommandWorkspace.TrimEnd('\\')) {",
        "    throw 'PowerShell could not select the command workspace.'",
        "}",
        "[Environment]::CurrentDirectory = $ZeroCommandWorkspace",
        "Remove-Variable ZeroCommandWorkspace",
        text,
        "if (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }",
        "",
    )
    argv = (shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File")
    return ShellCommand(argv, CommandScript(Path(scratch()), "\r\n".join(lines).encode("utf-8-sig"), system_tls(text)))


arities = {}
