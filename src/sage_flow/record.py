"""Everything a run leaves behind: its directory, its logs and the system log."""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import shutil
import socket
import syslog as plain_syslog
import threading
from pathlib import Path
from urllib.parse import quote

JOURNAL_SOCKET = "/run/systemd/journal/socket"
ERR, WARNING, NOTICE, INFO = 3, 4, 5, 6


def state_home() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser()
    return base / "sage" / "flow"


def filename(name: str) -> str:
    return quote(name, safe="@+= ")


class Locked(Exception):
    pass


def lock_names(flow, targets: list[str]) -> list[str]:
    return [f"target {t}" for t in targets] or [f"flow {flow.name}"]


class Locks:
    """One run at a time per target, on this machine. Gone when the process is."""

    def __init__(self, names: list[str], held: set[str] = frozenset()):
        """held: locked already by the run that hands over to this one."""
        names = [n for n in names if n not in held]
        folder = state_home() / "locks"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.files, self.names = [], set(names)
        for n in names:
            f = open(folder / filename(n), "a")
            self.files.append(f)
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.release()
                raise Locked(n) from None

    def release(self):
        for f in self.files:
            f.close()


class Record:
    """Events go to log.txt (for humans), events.jsonl (for programs) and syslog.

    A log that can't be written doesn't raise, since that could interrupt a task.
    It sets `broken`, and the engine doesn't start anything new after that.
    """

    def __init__(self, folder: Path, flow_name: str, syslog: str = "events"):
        self.dir, self.id, self.flow, self.full_syslog = folder, folder.name, flow_name, syslog == "full"
        self.broken = ""
        self._lock = threading.RLock()       # a task's output comes from another thread
        self._text = open(folder / "log.txt", "a", encoding="utf-8")
        self._json = open(folder / "events.jsonl", "a", encoding="utf-8")

    @classmethod
    def new(cls, flow_name: str, flow_file: Path, syslog: str = "events") -> Record:
        now = datetime.datetime.now()
        runs = state_home() / "runs"
        runs.mkdir(parents=True, exist_ok=True, mode=0o700)
        base = f"{now:%Y%m%d-%H%M%S}-{flow_name}"
        n = 1
        while True:
            folder = runs / (base if n == 1 else f"{base}-{n}")
            try:
                folder.mkdir(mode=0o700)
                break
            except FileExistsError:
                n += 1
        shutil.copyfile(flow_file, folder / "flow.yml")
        return cls(folder, flow_name, syslog)

    def state_dir(self, target: str | None) -> Path:
        """Empty at first in each new run, since the run's directory is new."""
        return self.dir / "targets" / filename(target or "none")

    def retire_state_dir(self, target: str | None) -> None:
        """Start with an empty one; the old one stays next to it."""
        old = self.state_dir(target)
        n = 1
        while (to := old.with_name(f"{old.name}.old-{n}")).exists():
            n += 1
        if old.exists():
            old.rename(to)

    def replace_flow(self, flow_file: Path) -> None:
        """The run goes on with a newer flow file; the old one stays."""
        n = 1
        while (to := self.dir / f"flow-{n}.yml").exists():
            n += 1
        (self.dir / "flow.yml").rename(to)
        shutil.copyfile(flow_file, self.dir / "flow.yml")

    def event(self, kind: str, text: str, target: str | None = None, task: str | None = None,
              priority: int = INFO, **data) -> None:
        with self._lock:
            self._event(kind, text, target, task, priority, data)

    def _event(self, kind, text, target, task, priority, data):
        now = datetime.datetime.now().astimezone()
        about = "/".join(x for x in (target, task) if x)
        entry = {"time": now.isoformat(), "event": kind, "target": target, "task": task, "text": text, **data}
        try:
            self._json.write(json.dumps({k: v for k, v in entry.items() if v is not None}, ensure_ascii=False) + "\n")
            mark = "  | " if kind == "output" else "  "
            for line in text.split("\n"):
                self._text.write(f"{now:%Y-%m-%d %H:%M:%S}  {about or '-'}{mark}{line}\n")
            if kind != "output":
                self.flush()
        except OSError as e:
            self.broken = self.broken or f"can't write the log in {self.dir}: {e.strerror}"
        if kind != "output" or self.full_syslog:
            self._syslog(kind, text, about, target, task, priority)

    def flush(self) -> None:
        with self._lock:
            try:
                self._text.flush()
                self._json.flush()
            except OSError as e:
                self.broken = self.broken or f"can't write the log in {self.dir}: {e.strerror}"

    def save_state(self, state: dict) -> None:
        """Replaced in one go: a crash leaves the old one or the new one."""
        tmp = self.dir / "state.json.new"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=1, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(self.dir / "state.json")
        except OSError as e:
            self.broken = self.broken or f"can't write the state in {self.dir}: {e.strerror}"

    def _syslog(self, kind, text, about, target, task, priority):
        message = " / ".join(x.strip() for x in text.split("\n") if x.strip())
        message = f"{self.flow}{' ' + about if about else ''}: {message}"[:8000]
        fields = {"MESSAGE": message, "PRIORITY": str(priority), "SYSLOG_IDENTIFIER": "sage-flow", "SAGE_KIND": kind,
                  "SAGE_FLOW": self.flow, "SAGE_RUN": self.id, "SAGE_TARGET": target, "SAGE_TASK": task}
        data = "".join(f"{k}={v}\n" for k, v in fields.items() if v)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.setblocking(False)      # a stuck journald must not hold up a run
                s.sendto(data.encode("utf-8", "replace"), os.environ.get("SAGE_FLOW_JOURNAL") or JOURNAL_SOCKET)
        except OSError:
            plain_syslog.openlog("sage-flow")
            plain_syslog.syslog(priority, message)

    def close(self) -> None:
        self.flush()
        for f in (self._text, self._json):
            try:
                f.close()
            except OSError:
                pass


def run_folder(name: str) -> Path:
    return state_home() / "runs" / name


def read_state(folder: Path) -> dict:
    """Empty if there's none that can be read."""
    try:
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def unfinished(state: dict) -> bool:
    return state.get("result") != "finished" or any(s not in ("completed", "dropped") for s in state["targets"].values())


def past_runs() -> list[tuple[Path, dict]]:
    """Every run on this machine, newest first."""
    return [(d, read_state(d)) for d in sorted((state_home() / "runs").glob("*/"), reverse=True)]
