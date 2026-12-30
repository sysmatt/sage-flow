"""A run of the real program in a pseudo-terminal."""
import json
import os
import pty
import re
import select
import socket
import sys
import time
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src"
# A question: its last line, then the prompt (which readline may draw twice).
PROMPT = re.compile(r"(?:for other commands|for more options| · \?)\n[^\n]*┗━━ ")

class Session:
    """Answers each prompt with the next of `answers`, then collects what's left."""

    def __init__(self, tmp, flow, *options, resume=False, rehearse=False):
        self.tmp = tmp
        if flow:
            (tmp / "f.yml").write_text(flow)
        (tmp / "journal").unlink(missing_ok=True)
        self.journal = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.journal.bind(str(tmp / "journal"))
        env = dict(os.environ, PYTHONPATH=str(SRC), TERM="xterm-256color", XDG_STATE_HOME=str(tmp / "state"),
                   XDG_CONFIG_HOME=str(tmp / "config"), SAGE_FLOW_ETC=str(tmp / "etc"),
                   SAGE_FLOW_JOURNAL=str(tmp / "journal"), PATH=f"{tmp}/bin:{os.environ['PATH']}")
        env.pop("NO_COLOR", None)
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execve(sys.executable, [sys.executable, "-m", "sage_flow", *(["resume"] if resume else ["rehearse" if rehearse else "run", str(tmp / "f.yml")]), *options], env)
        self.raw, self.entries, self.code = "", [], None

    def pump(self, seconds):
        """False when the program has ended."""
        while True:      # keep the pretend journal from filling up
            try:
                self.entries.append(self.journal.recv(65536, socket.MSG_DONTWAIT).decode())
            except BlockingIOError:
                break
        if not select.select([self.fd], [], [], seconds)[0]:
            return True
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            return False
        self.raw += data.decode(errors="replace")
        return bool(data)

    def until(self, text, count=1, limit=6):
        end = time.monotonic() + limit
        while (len(text.findall(self.text)) if isinstance(text, re.Pattern) else self.text.count(text)) < count:
            assert time.monotonic() < end and self.pump(0.05), f"no {text!r} in:\n{self.text}"

    def send(self, *answers):
        for a in answers:
            self.seen = getattr(self, "seen", 0) + 1
            self.until(PROMPT, self.seen)
            os.write(self.fd, a.encode() + b"\n")
        return self

    def end(self, limit=6):
        stop = time.monotonic() + limit
        while self.pump(0.05):
            assert time.monotonic() < stop, f"didn't end:\n{self.text}"
        self.code = os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])
        self.pump(0)
        os.close(self.fd)
        self.journal.close()
        return self

    @property
    def text(self):
        raw = re.sub(r"\x1b\[\dA\r\x1b\[6C[^▶]*▶\x1b\[0m\x1b\[\dB\r", "", self.raw)      # a triangle that stops blinking
        return re.sub(r"\x1b\[[0-9;?]* ?[A-Za-z]|[\x01\x02]", "", raw).replace("\r\n", "\n")

    @property
    def dir(self):
        return next((self.tmp / "state/sage/flow/runs").iterdir())

    @property
    def state(self):
        return json.loads((self.dir / "state.json").read_text())

    @property
    def log(self):
        return (self.dir / "log.txt").read_text()

    @property
    def changed(self):
        f = self.tmp / "changed"
        return f.read_text().split() if f.exists() else []


@pytest.fixture
def session(tmp_path):
    return lambda flow, *options, **kw: Session(tmp_path, flow, *options, **kw)
