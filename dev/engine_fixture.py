"""Installed-engine fixtures using the actual Python and shell dispatcher."""

import build_release as build
import json
from pathlib import Path
import shlex
import shutil
import sys

from cryptography.hazmat.primitives.asymmetric import rsa

from installation import install_folder, releases
from paths import home_formats
from protocol import version


SRC = Path(__file__).resolve().parents[1]
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC_KEY = build.pem(KEY)


def describe(top, release, source="", **values):
    data = {
        "version": release, "machine": releases.machine(), "source": source, "public_key": PUBLIC_KEY,
        "formats": home_formats(), "tracks": install_folder.TRACKS, "protocol": version.PROTOCOL, "oldest": version.OLDEST,
        "features": list(version.REQUIRED_FEATURES), "payload": install_folder.content_hash(top),
        **values,
    }
    (top / "release.json").write_text(json.dumps(data), encoding="utf-8")


def runnable(top, release=None):
    release = release or version.release()
    for relative in version.engine_files():
        output = top / "zero" / relative
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SRC / relative, output)
    (top / "zero/CHANGELOG.md").write_text(f"## {release}\n", encoding="utf-8")
    launcher = top / "bin/zero"
    launcher.parent.mkdir()
    shutil.copyfile(SRC / "operating_system/linux/launcher.sh", launcher)
    launcher.chmod(0o755)
    python = top / "python/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    describe(top, release)
    return top
