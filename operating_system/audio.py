"""Capture mono PCM and play audio using this desktop’s available tools."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

from operating_system import native


terminal = native("terminal")
CAPTURE_BINARIES = terminal.CAPTURE_BINARIES
PLAYBACK_BINARIES = terminal.PLAYBACK_BINARIES


def capture_binary(which=shutil.which):
    """Return `(name, path)` for an available PCM capture command, or `(None, None)`."""
    for name in CAPTURE_BINARIES:
        found = which(name)
        if found:
            return name, found
    return None, None


def playback_binary(which=shutil.which):
    """Return `(name, path)` for an available audio player, or `(None, None)`."""
    for name in PLAYBACK_BINARIES:
        found = sys.executable if name == "winsound" else which(name)
        if found:
            return name, found
    return None, None


def capture_command(kind, exe, *, sample_rate=16000):
    """Build argv producing raw 16-bit LE mono PCM on stdout."""
    rate = str(int(sample_rate))
    if kind == "sox":
        return [exe, "-q", "-d", "-r", rate, "-c", "1", "-e", "signed-integer",
                "-b", "16", "-L", "-t", "raw", "-"]
    if kind == "pw-record":
        return [
            exe, "--format", "s16", "--rate", rate, "--channels", "1", "-",
        ]
    return [
        exe, "-q", "-f", "S16_LE", "-r", rate, "-c", "1", "-t", "raw", "-",
    ]


def playback_command(kind, exe, audio_path):
    """Build argv playing a WAV or audio file cleanly without UI windows."""
    target = str(audio_path)
    if kind == "winsound":
        play = ("import sys, winsound\n"
                "winsound.PlaySound(sys.argv[1], winsound.SND_FILENAME | winsound.SND_NODEFAULT)")
        return [exe, "-I", "-B", "-c", play, target]
    if kind == "ffplay":
        return [exe, "-nodisp", "-autoexit", "-loglevel", "quiet", target]
    if kind == "aplay":
        return [exe, "-q", target]
    return [exe, target]


class MicCapture:
    """Non-blocking subprocess PCM16 mono mic capture delivering chunks."""

    def __init__(
        self,
        *,
        sample_rate=16000,
        chunk_bytes=6400,
        which=shutil.which,
        popen=subprocess.Popen,
    ):
        self.sample_rate = int(sample_rate)
        self.chunk_bytes = int(chunk_bytes)
        self._which = which
        self._popen = popen
        self._proc = None
        self._stop = threading.Event()
        self._thread = None

    def start(self, on_chunk, on_error=None):
        """Start capturing PCM chunks on a daemon thread; return binary name."""
        kind, exe = capture_binary(self._which)
        if not exe:
            return None
        cmd = capture_command(kind, exe, sample_rate=self.sample_rate)
        try:
            self._proc = self._popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            if on_error is not None:
                on_error(exc)
            return None

        stream = self._proc.stdout

        def reader():
            try:
                while not self._stop.is_set() and stream is not None:
                    data = stream.read(self.chunk_bytes)
                    if not data:
                        break
                    on_chunk(data)
            except Exception as exc:
                if on_error is not None and not self._stop.is_set():
                    on_error(exc)

        self._thread = threading.Thread(
            target=reader, name="tui-mic-capture", daemon=True,
        )
        self._thread.start()
        return kind

    def stop(self):
        """Stop capturing and terminate the subprocess cleanly."""
        self._stop.set()
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.SubprocessError):
                    pass
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        if proc is not None and proc.stdout is not None and proc.poll() is not None:
            proc.stdout.close()


class Playback:
    """A single session's automatic player. Stop wins even during process startup."""

    def __init__(self):
        self.stopped = threading.Event()
        self.process = None
        self.lock = threading.Lock()

    def stop(self):
        self.stopped.set()
        with self.lock:
            if self.process:
                self.process.kill()

    def run(self, command, *, timeout, **options):
        if self.stopped.is_set():
            return subprocess.CompletedProcess(command, 1)
        with subprocess.Popen(command, **options) as process:
            with self.lock:
                self.process = process
                if self.stopped.is_set():
                    process.kill()
            try:
                return subprocess.CompletedProcess(command, process.wait(timeout=timeout))
            finally:
                with self.lock:
                    self.process = None
                if process.poll() is None:
                    process.kill()


def play_audio_bytes(
    audio_bytes,
    *,
    suffix=".wav",
    which=shutil.which,
    run=subprocess.run,
):
    """Play audio bytes synchronously via an OS player; return player name or None."""
    kind, exe = playback_binary(which)
    if not exe:
        return None
    tmp_dir = tempfile.mkdtemp(prefix="zero-audio-play-")
    try:
        target = Path(tmp_dir) / f"reply{suffix}"
        target.write_bytes(audio_bytes)
        cmd = playback_command(kind, exe, target)
        done = run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )
        return kind if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
