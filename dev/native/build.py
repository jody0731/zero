"""Build the native command for this interpreter and source installation."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile


SOURCE = Path(__file__).resolve().parents[2]


sys.path.insert(0, str(SOURCE))
from operating_system.build import compiler


def windows(work):
    source = SOURCE / "operating_system/windows"
    build = compiler()
    subprocess.run([*build, "cl.exe", "/nologo", "/O2", "/utf-8", f"/I{work}",
                    str(source / "launcher.c"), "/Fezero.exe"], cwd=work, check=True)
    return [work / "zero.exe"]


def macos(work):
    source = SOURCE / "operating_system/macos"
    library = Path(sysconfig.get_config_var("LIBDIR")) / sysconfig.get_config_var("LDLIBRARY")
    if not library.is_file():
        library = Path(sys.base_prefix) / "Python"
    subprocess.run(["xcrun", "clang", "-O2", "-Wall", "-Werror",
                    "-I", sysconfig.get_path("include"), "-I", str(work),
                    str(source / "launcher.c"), str(library), "-o", "zero"],
                   cwd=work, check=True)
    subprocess.run(["codesign", "--force", "--sign", "-", "--identifier", "local.zero.command",
                    "zero"], cwd=work, check=True)
    return [work / "zero"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Command installation directory")
    parser.add_argument("--source", type=Path, default=SOURCE, help="Stable source path, e.g. current/zero")
    args = parser.parse_args()
    destination = args.output.absolute()
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="zero-build-") as temp:
        work = Path(temp)
        wide = "L" if sys.platform == "win32" else ""
        variables = dict(PYTHON=sys.executable, ENTRY=args.source.absolute() / "apps/cli/main.py",
                         SERVER=args.source.absolute() / "server/main.py",
                         KEYRING=args.source.absolute() / "operating_system/keyring.py")
        config = "".join(f"#define {key} {wide}{json.dumps(str(value), ensure_ascii=False)}\n"
                         for key, value in variables.items())
        (work / "installation.h").write_text(config, encoding="utf-8")
        products = {"win32": windows, "darwin": macos}[sys.platform](work)
        for product in products:
            temporary = destination / (product.name + ".new")
            shutil.copy2(product, temporary)
            temporary.replace(destination / product.name)
            print(destination / product.name)


if __name__ == "__main__":
    main()
