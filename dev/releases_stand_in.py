"""A stand-in for GitHub's release pages on this machine, for the tests and the
gate's trials: a folder of releases served as GitHub serves them.

    <folder>/v0.7.5.3/zero-0.7.5.3-x86_64-linux.tar.gz (and its .sha256)

    GET …/releases/latest                  302 to …/releases/tag/v<newest>
    GET …/releases/tag/v<version>          200, a page
    GET …/releases/download/v<version>/<file>  the file, or 404
    GET …/releases/latest/download/<file>      the newest release's file

Whatever comes before /releases is ignored, so a source may name an owner
and a repository. `cut_at` cuts every file short after so many bytes (a
download broken off).

Usage: releases_stand_in.py FOLDER [--port N]   (prints its URL, serves on)
"""

import argparse
from contextlib import contextmanager
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = re.compile(r"v(\d+(?:\.\d+)*)")


def newest(folder):
    found = [entry.name for entry in Path(folder).iterdir()
             if VERSION.fullmatch(entry.name)]
    return max(found, key=lambda tag: tuple(map(int, tag[1:].split("."))),
               default=None)


def handler(folder, cut_at=None):
    folder = Path(folder)

    class Releases(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = self.path.split("?")[0]
            with self.server.lock:
                self.server.requests.append((self.command, path))
                tag = self.server.selected or newest(folder)
                paused = self.server.paused
            _, found, rest = path.partition("/releases/")
            if not found:
                return self.send_error(404)
            if rest == "latest":
                if tag is None:
                    return self.send_error(404)
                self.send_response(302)
                self.send_header("Location", path.replace(
                    "/releases/latest", f"/releases/tag/{tag}"))
                self.send_header("Content-Length", "0")
                return self.end_headers()
            if rest.startswith("tag/"):
                body = b"<html>a release</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
                return
            parts = rest.split("/")
            if parts[:2] == ["latest", "download"] and len(parts) == 3:
                parts = ["download", tag or "", parts[2]]
            if len(parts) != 3 or parts[0] != "download":
                return self.send_error(404)
            file = folder / parts[1] / parts[2]
            if (not VERSION.fullmatch(parts[1])
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", parts[2])
                    or not file.is_file()):
                return self.send_error(404)
            size = file.stat().st_size
            self.send_response(200)
            self.send_header("Content-Length", str(size))
            self.end_headers()
            if self.command == "HEAD":
                return
            if paused and paused[0] == file.name:
                _, started, release = paused
                started.set()
                if not release.wait(25):
                    self.close_connection = True
                    return
            sent = 0
            with open(file, "rb") as stream:
                while chunk := stream.read(1 << 20):
                    if cut_at is not None and sent + len(chunk) > cut_at:
                        self.wfile.write(chunk[:cut_at - sent])
                        self.wfile.flush()
                        self.close_connection = True
                        return
                    self.wfile.write(chunk)
                    sent += len(chunk)

    return Releases


class StandIn:
    """The stand-in, serving on a thread: `url` its source."""

    def __init__(self, folder, cut_at=None, port=0):
        self.server = ThreadingHTTPServer(("127.0.0.1", port),
                                          handler(folder, cut_at))
        self.server.requests = []
        self.server.selected = None
        self.server.paused = None
        self.server.lock = threading.Lock()
        self.url = f"http://127.0.0.1:{self.server.server_port}/owner/zero"
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)

    def select(self, version):
        """Advance the mirror without changing the URL of a running user service."""
        if not VERSION.fullmatch("v" + version):
            raise ValueError("Expected a numeric fixture version.")
        with self.server.lock:
            self.server.selected = "v" + version

    @contextmanager
    def pause_download(self, filename):
        """Let the test admit new work after preflight and before the first archive byte."""
        started, release = threading.Event(), threading.Event()
        with self.server.lock:
            if self.server.paused:
                raise RuntimeError("Another download is already paused.")
            self.server.paused = filename, started, release
        try:
            yield started
        finally:
            with self.server.lock:
                self.server.paused = None
            release.set()

    def requests(self):
        with self.server.lock:
            return list(self.server.requests)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="releases_stand_in.py")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)
    with StandIn(args.folder, port=args.port) as stand_in:
        print(stand_in.url, flush=True)
        try:
            stand_in.thread.join()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
