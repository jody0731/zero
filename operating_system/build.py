"""Native compilation and Python distribution layout for the packaging tools."""

import os
from pathlib import Path
import shutil
import subprocess

from operating_system import SYSTEM, installation


def compiler():
    if shutil.which("cl.exe"):
        return []
    locator = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
    install = subprocess.check_output(
        [locator, "-latest", "-products", "*", "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
         "-property", "installationPath"], text=True,
    ).strip()
    if not install:
        raise SystemExit("Install Visual Studio Build Tools with Desktop development with C++.")
    setup = Path(install) / "VC/Auxiliary/Build/vcvars64.bat"
    return ["cmd.exe", "/d", "/s", "/c", "call", str(setup), "&&"]


def launcher(source, engine, protocol):
    code = Path(source) / "operating_system" / SYSTEM
    binary = engine / "bin" / installation.command
    binary.parent.mkdir()
    wire = f"ZERO_PROTOCOL={protocol}"
    if SYSTEM == "windows":
        subprocess.run([*compiler(), "cl.exe", "/nologo", "/O2", "/utf-8", "/DZERO_DISTRIBUTION", "/D" + wire,
                        str(code / "launcher.c"), f"/Fe{binary}"], cwd=engine.parent, check=True)
    elif SYSTEM == "macos":
        headers = engine / "python" / "include" / "python3.14t"
        subprocess.run(["xcrun", "clang", "-Wall", "-Werror", "-O2", "-DZERO_DISTRIBUTION", "-D" + wire,
                        "-I", str(headers), str(code / "launcher.c"), "-o", str(binary)], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", "--identifier", "local.zero.command",
                        str(binary)], check=True)
    else:
        subprocess.run(["cc", "-Wall", "-Werror", "-O2", "-D" + wire, str(code / "status.c"),
                        "-o", str(binary.with_name("status"))], check=True)
        shutil.copyfile(code / "launcher.sh", binary)
        binary.chmod(0o755)


def runtime_layout(engine):
    """Ship a regular executable on every OS, without pip, Tcl or build-time links."""
    root = engine / "python"
    lib = root / ("Lib" if SYSTEM == "windows" else "lib/python3.14t")
    python = engine / installation.interpreter
    if SYSTEM != "windows":
        executable = python.resolve(strict=True)
        python.unlink()
        executable.rename(python)
        for path in (root / "bin").iterdir():
            if path != python:
                path.unlink()
    for path in [lib / "site-packages", lib / "ensurepip", lib / "idlelib", lib / "tkinter",
                 lib / "turtledemo", lib / "test", root / "share", root / "lib/pkgconfig",
                 root / "include", root / "libs", root / "Scripts", root / "tcl"]:
        if path.is_dir():
            shutil.rmtree(path)
    libraries = root / "lib"
    if SYSTEM == "windows":
        for path in [*root.glob("pythonw*.exe"), *root.glob("python3*.exe"),
                     *root.glob("DLLs/*tkinter*"), *root.glob("DLLs/tcl*.dll"), *root.glob("DLLs/tk*.dll")]:
            path.unlink()
    else:
        # The Linux executable includes Python itself. On macOS the native
        # command loads libpython in its stable, signed process.
        for path in libraries.iterdir():
            if path == lib or (SYSTEM == "macos" and path.name == "libpython3.14t.dylib"):
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        for path in (lib / "lib-dynload").glob("_tkinter.*"):
            path.unlink()
    for link in root.rglob("*"):
        if link.is_symlink():
            link.unlink()
    return python, lib / "site-packages"
