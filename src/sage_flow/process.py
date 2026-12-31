"""Run a command and hand over its output line by line: alone, with the terminal,
or again and again until it passes."""
from __future__ import annotations

import codecs
import contextlib
import fcntl
import os
import pty
import re
import selectors
import signal
import struct
import subprocess
import termios
import threading
import time
from collections.abc import Callable
from pathlib import Path

from sage_flow.model import BASH

TICK = 0.1        # seconds between calls of on_tick
LINGER = 1.0      # how long to read on after the command itself has ended
TRY_EVERY = 3.0   # seconds between two tries of an "until"
TRY_LIMIT = 60.0  # one try that takes longer is ended, and counts as not yet
# Colors, cursor movements and window titles; what's left is plain text.
ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[0-~])")


def plain(line: str) -> str:
    line = ESCAPES.sub("", line).expandtabs()
    return "".join(c if c.isprintable() else "�" for c in line).rstrip()


class Lines:
    """Cuts output into plain lines as it comes in."""

    def __init__(self):
        self._decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self.rest = ""

    def feed(self, data: bytes) -> list[str]:
        # A lone carriage return redraws a line, as progress bars do.
        *lines, self.rest = re.split(r"\r\n|\n|\r(?!$)", self.rest + self._decode(data))
        return [plain(x) for x in lines]

    def last(self) -> list[str]:
        return [plain(self.rest)] if self.rest.strip() else []


class Command:
    """A command that can run in its own thread, and be killed from another.

    It gets its own session: Ctrl-C and a lost terminal don't reach it, and it
    can't ask anything (stdin is empty, and there's no terminal to open).
    """

    def __init__(self, command: list[str] | str, cwd: Path, env: dict[str, str]):
        self.argv = [*BASH, command] if isinstance(command, str) else command
        self.cwd, self.env = cwd, env
        self.process: subprocess.Popen | None = None
        self.killed = False

    def kill(self, sig: int = signal.SIGTERM) -> None:
        """The command and everything it started."""
        p = self.process
        if p is not None and p.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, sig)
                self.killed = True

    def run(self, on_line: Callable[[str], None], on_tick: Callable[[], None]) -> int:
        """The exit code; 127 if it can't be started."""
        try:
            p = self.process = subprocess.Popen(self.argv, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            on_line(f"can't start {self.argv[0]}: {e.strerror}")
            return 127
        fd = p.stdout.fileno()
        os.set_blocking(fd, False)
        lines, ended = Lines(), None
        with selectors.DefaultSelector() as sel, p.stdout:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                # Asked before waiting for output: its last lines can come just after that.
                if ended is None and p.poll() is not None:
                    ended = time.monotonic()
                data = None
                if sel.select(TICK):
                    data = os.read(fd, 65536)
                    for line in lines.feed(data):
                        on_line(line)
                on_tick()
                if data == b"":
                    break
                # Something it left in the background can keep the pipe open forever.
                if ended and (data is None or time.monotonic() - ended > LINGER):
                    break
        for line in lines.last():
            on_line(line)
        return self.wait(on_tick)

    def wait(self, on_tick: Callable[[], None]) -> int:
        while True:
            try:
                return self.process.wait(TICK)
            except subprocess.TimeoutExpired:
                on_tick()


class Interactive(Command):
    """A command with a terminal of its own, which passes everything on to the real one.

    So it can ask for a passphrase, and Ctrl-C goes to the command. on_screen
    gets what it prints, untouched. What's typed only comes back that way, if
    the command echoes it: hidden typing never gets to the log.
    """

    def __init__(self, command, cwd, env, on_screen: Callable[[bytes], None]):
        super().__init__(command, cwd, env)
        self.on_screen = on_screen
        self.master, self.slave = pty.openpty()
        os.set_blocking(self.master, False)
        self.typed = bytearray()            # not taken by the command yet
        self.closed = False
        self._lock = threading.Lock()       # typing comes from another thread

    def resize(self, columns: int, rows: int) -> None:
        with self._lock:
            if not self.closed:
                fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

    def send(self, data: bytes) -> None:
        with self._lock:
            if self.closed:
                return
            self.typed += data
            with contextlib.suppress(OSError):      # full: the rest goes with the next call
                while self.typed:
                    del self.typed[:os.write(self.master, self.typed)]

    def run(self, on_line, on_tick) -> int:
        try:
            # setsid makes it the terminal's session, without a new process in between.
            self.process = subprocess.Popen(["setsid", "--ctty", *self.argv], cwd=self.cwd, env=self.env,
                                            stdin=self.slave, stdout=self.slave, stderr=self.slave)
        except OSError as e:
            os.close(self.slave)
            self._close()
            on_line(f"can't start setsid: {e.strerror}")
            return 127
        os.close(self.slave)
        lines, ended = Lines(), None
        with selectors.DefaultSelector() as sel:
            sel.register(self.master, selectors.EVENT_READ)
            while True:
                if ended is None and self.process.poll() is not None:
                    ended = time.monotonic()
                data = None
                if sel.select(TICK):
                    try:
                        data = os.read(self.master, 65536)
                    except BlockingIOError:
                        pass
                    except OSError:         # how a pseudo-terminal says that nobody has it open any more
                        break
                    if data:
                        self.on_screen(data)
                        for line in lines.feed(data):
                            on_line(line)
                on_tick()
                if data == b"":
                    break
                if ended and (data is None or time.monotonic() - ended > LINGER):
                    break
        for line in lines.last():
            on_line(line)
        code = self.wait(on_tick)
        self._close()
        return code

    def _close(self):
        with self._lock:
            self.closed = True
            os.close(self.master)


class Until:
    """A check that's tried every few seconds until it passes. Ends early only by kill()."""

    def __init__(self, command, cwd, env):
        self.args = (command, cwd, env)
        self.current: Command | None = None
        self.killed = False
        self._stop = threading.Event()

    def kill(self, sig: int = signal.SIGTERM) -> None:
        self.killed = True
        self._stop.set()
        if self.current:
            self.current.kill(sig)

    def run(self, on_line, on_tick) -> int:
        """Hands over a try's output only if it differs from the one before."""
        before = None
        while not self._stop.is_set():
            lines: list[str] = []
            start = time.monotonic()
            self.current = one = Command(*self.args)

            def tick():
                if self._stop.is_set() or time.monotonic() - start > TRY_LIMIT:
                    one.kill()
                on_tick()

            code = one.run(lines.append, tick)
            if lines != before:
                for line in lines:
                    on_line(line)
                before = lines
            on_tick()
            if code == 0 and not one.killed:
                return 0
            self._stop.wait(TRY_EVERY)
        return 1
