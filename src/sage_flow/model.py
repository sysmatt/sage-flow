"""What a flow is, once its file has been read. No parsing and no screen here."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

RISKS = ("zero", "low", "medium", "high", "extreme")
SYSLOG = ("events", "full")
PHASES = ("before", "each", "after")

# What the human types to go on. None: runs without asking, or (extreme) the
# flow's own text.
ANSWERS = {"zero": None, "low": "", "medium": "yes", "high": "YES", "extreme": None}

# A command given as a string. Without these options only its last line would
# decide, and a check that failed halfway would pass.
BASH = ["bash", "-euo", "pipefail", "-c"]


def riskier(a: str, b: str) -> bool:
    return RISKS.index(a) > RISKS.index(b)


@dataclass
class Action:
    """Something that can be done: a command, a job for the human, or another flow."""

    title: str
    risk: str
    run: list[str] | str | None = None    # a list runs as is, a string through BASH
    manual: str | None = None
    until: list[str] | str | None = None  # manual only: done when this passes
    unless: list[str] | str | None = None  # a task only: not needed if this passes
    flow: str | None = None
    pass_vars: dict[str, str] = field(default_factory=dict)   # flow only ("with")
    other: Flow | None = None             # flow only: that flow, once it has been looked up
    confirm: str | None = None
    ask: str = ""
    if_stopped: str = ""
    timeout: int | None = None            # seconds
    show_output: bool = False             # when it has ended
    scroll: bool = False                  # while it runs
    interactive: bool = False
    sensitive: bool = False
    # In a rehearsal: "show", "run", or something else to do instead.
    rehearse: str | Action = "show"

    @property
    def kind(self) -> str:
        return "run" if self.run is not None else "manual" if self.manual is not None else "flow"


@dataclass
class Task(Action):
    id: str = ""
    phase: str = "each"
    baseline: bool = False
    # Only what the task itself says. Flow.backout_at() has the one that applies.
    backout: Action | None = None
    clears_backout: bool = False          # backout: none


@dataclass
class Note:
    """A remark on a target, and the file it comes from."""

    text: str
    source: str = ""


def short_path(path: str | Path, workdir: Path) -> str:
    """Relative to where the flow runs, if it's in there. Otherwise ~ for the home directory."""
    path = Path(path)
    for base in (workdir, workdir.resolve()):
        if path.is_relative_to(base):
            return str(path.relative_to(base))
    try:
        home = Path.home()
    except RuntimeError:
        return str(path)
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


@dataclass
class Flow:
    name: str
    path: Path
    workdir: Path
    description: str = ""
    targets: list[str] | None = None      # None: from the command line, or no targets
    group: str | None = None              # an Ansible group, instead of a list
    target_notes: dict[str, list[Note]] = field(default_factory=dict)
    host_notes: dict[str, list[Note]] = field(default_factory=dict)     # from the inventory, for a run
    between: str = "low"                  # risk of the gate between two targets
    vars: dict[str, str | None] = field(default_factory=dict)   # None: has to be given
    syslog: str | None = None             # events or full; None: as configured
    backout: Action | None = None
    tasks: list[Task] = field(default_factory=list)
    uses_target: bool = False

    @property
    def takes_targets(self) -> bool:
        return bool(self.uses_target or self.targets or self.group)

    def notes_for(self, target: str) -> list[Note]:
        """The inventory's, then the flow's own."""
        return self.host_notes.get(target, []) + self.target_notes.get(target, [])

    def phase(self, name: str) -> list[Task]:
        return [t for t in self.tasks if t.phase == name]

    def backout_at(self, task: Task) -> Action | None:
        """The way back if this task fails.

        In "each" the flow's backout holds until a task replaces it, or clears
        it, for itself and the tasks after it. "before" and "after" have no
        global one: they aren't about a target.
        """
        current = self.backout if task.phase == "each" else None
        for t in self.phase(task.phase):
            if t.clears_backout:
                current = None
            elif t.backout:
                current = t.backout
            if t is task:
                return current
        raise ValueError(f"{task.id} is not in {self.name}")
