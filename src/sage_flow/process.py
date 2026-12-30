"""Run one command and hand over its output line by line."""
from __future__ import annotations

import codecs
import contextlib
import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from sage_flow.model import BASH

TICK = 0.1        # seconds between calls of on_tick
LINGER = 1.0      # how long to read on after the command itself has ended
# Colors, cursor movements and window titles; what's left is plain text.
ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[0-~])")


def plain(line: str) -> str:
    line = ESCAPES.sub("", line).expandtabs()
    return "".join(c if c.isprintable() else "�" for c in line).rstrip()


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
        decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        rest, ended = "", None
        with selectors.DefaultSelector() as sel, p.stdout:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                data = None
                if sel.select(TICK):
                    data = os.read(fd, 65536)
                    # A lone carriage return redraws a line, as progress bars do.
                    *lines, rest = re.split(r"\r\n|\n|\r(?!$)", rest + decode(data))
                    for line in lines:
                        on_line(plain(line))
                on_tick()
                if data == b"":
                    break
                # Something it left in the background can keep the pipe open forever.
                if p.poll() is not None:
                    ended = ended or time.monotonic()
                    if data is None or time.monotonic() - ended > LINGER:
                        break
        if rest.strip():
            on_line(plain(rest))
        while True:
            try:
                return p.wait(TICK)
            except subprocess.TimeoutExpired:
                on_tick()
