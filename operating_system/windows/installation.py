"""Per-user console command, shell registration and cleanup of loaded images."""

import ctypes
import json
import os
import secrets
from pathlib import Path
import shutil
import subprocess
import winreg


command = "zero.exe"
interpreter = Path("python/python.exe")


def default_folder():
    return Path(os.environ["LOCALAPPDATA"]) / "Zero"


def default_bin():
    return default_folder() / "bin"


def server(generation):
    return str(generation / interpreter), "-I", "-B", "-X", "utf8"


def prepare_engine(folder):
    """The private store's owner-only ACL excludes the child token's restricted SID.

    Grant that second read check on the verified runtime and ZERO modules once,
    before publication. Leave the store, dispatcher, leases and user data private.
    """
    from contextlib import ExitStack
    from operating_system.windows import access, api

    with ExitStack() as stack:
        # A store created by an elevated installer can give Administrators
        # the owner's slot. LUA tokens drop that group. Both access checks
        # need the executable files without relying on the user's PATH.
        owner = access.sid(stack, api.user_sid())
        reader = access.sid(stack, access.RESTRICTED_CODE)
        offline = access.sid(stack, access.engine_reader())
        for path in (folder / "python", folder / "zero"):
            access.change(path, (owner, reader, offline), access.GRANT_ACCESS, access.READ_EXECUTE)


def change_path(directory, add):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment",
                            access=winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        parts = value.split(";") if value else []
        matches = [n for n, item in enumerate(parts) if Path(winreg.ExpandEnvironmentStrings(item)) == directory]
        if add:
            if matches:
                return False
            parts.append(str(directory))
        elif matches:
            del parts[matches[-1]]
        else:
            return False
        winreg.SetValueEx(key, "Path", 0, kind, ";".join(parts))
    # This timeout applies per top-level window. The registry commit has
    # already succeeded, even if an application is not processing messages.
    ctypes.windll.user32.SendMessageTimeoutW(0xffff, 0x1a, 0, ctypes.c_wchar_p("Environment"), 2, 100, None)
    return True


def add_to_path(directory, write_whole):
    return ["Path"] if change_path(directory, True) else []


def remove_from_path(directory, changes, write_whole):
    if changes:
        change_path(directory, False)


def retire(paths, *, lock, pointer, moves=None):
    """Remove only retired names. Never unlink a replacement command.

    Detach files first so a reinstallation can proceed while a loaded image
    drains. If even rename is denied, the helper takes the installation's
    byte lock and checks identity and ownership before retrying the move.
    """
    pending = []
    for path in paths:
        if not path.exists():
            continue
        removed = moves[path] if moves else path.with_name(".zero-removed-" + secrets.token_hex(12))
        birth = path.stat().st_birthtime_ns // 100 + 116444736000000000
        original = None
        try:
            if path != removed:
                path.rename(removed)
        except PermissionError:
            original = str(path)
        else:
            try:
                if removed.is_dir() and not removed.is_symlink() and not removed.is_junction():
                    shutil.rmtree(removed)
                else:
                    removed.unlink()
                continue
            except PermissionError:
                pass
        pending.append({
            "original": original, "removed": str(removed),
            "birth": birth,
        })
    if not pending:
        return
    script = r"""
$ErrorActionPreference = 'Stop'
$paths = $env:ZERO_RETIRED_FILES | ConvertFrom-Json
foreach ($attempt in 1..180) {
    $remaining = @()
    foreach ($item in $paths) {
        try {
            if ($item.original) {
                $file = [IO.File]::Open($env:ZERO_RETIRE_LOCK, 'Open', 'ReadWrite', 'ReadWrite, Delete')
                try {
                    # The same byte as operating_system/windows/locks.py.
                    $file.Lock(4294967296, 1)
                    if (!(Test-Path -LiteralPath $item.original)) { continue }
                    $old = Get-Item -LiteralPath $item.original -Force
                    if ($old.CreationTimeUtc.ToFileTimeUtc() -ne $item.birth) { continue }
                    if (Test-Path -LiteralPath $env:ZERO_STORE_POINTER) {
                        $state = Get-Content -LiteralPath $env:ZERO_STORE_POINTER -Raw -Encoding utf8 | ConvertFrom-Json
                        if ($old.PSIsContainer -and $state.verified.PSObject.Properties[$old.Name]) { continue }
                        if (!$old.PSIsContainer -and $state.owners.cli) { continue }
                    }
                    [IO.FileSystemInfo]$entry = $old
                    $entry.MoveTo($item.removed)
                    $item.original = $null
                } finally { $file.Dispose() }
            }
            if (Test-Path -LiteralPath $item.removed) {
                $old = Get-Item -LiteralPath $item.removed -Force
                if ($old.CreationTimeUtc.ToFileTimeUtc() -ne $item.birth) { continue }
                Remove-Item -Force -Recurse -LiteralPath $item.removed
            }
        } catch { $remaining += $item }
    }
    if (!$remaining) { exit 0 }
    $paths = $remaining
    Start-Sleep -Milliseconds 500
}
exit 1
"""
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=dict(os.environ, ZERO_RETIRED_FILES=json.dumps(pending), ZERO_RETIRE_LOCK=str(lock),
                 ZERO_STORE_POINTER=str(pointer)),
        # Do not pin a profile or an installation parent while waiting for
        # the command and its loaded DLLs to exit.
        cwd=os.environ["SystemRoot"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
    )
