"""Asking the human, and what can be typed at a gate."""
from __future__ import annotations

from dataclasses import dataclass, field

from sage_flow.model import ANSWERS, Flow, Note, Task
from sage_flow.record import NOTICE, Record
from sage_flow.targets import Queue, Reply

COMMANDS = {
    "plan": "the whole flow, and where we are in it",
    "list": "the targets still to do",
    "reorder": "change their order",
    "move N TO": "move one target",
    "drop N": "take one out of the queue",
    "restore NAME": "put one back that isn't in the queue",
    "skip": "leave this target, go to the next",
    "stop": "end the run here; it can be resumed",
    "status": "every target so far",
    "show": "the exact command of this task",
    "output": "full output of the last task",
    "note TEXT": "put a remark in the log",
}
QUEUE_COMMANDS = ("list", "move N TO", "drop N", "restore NAME")
QUEUE_WORDS = {c.split()[0] for c in COMMANDS} | {"?"}      # a target with such a name needs "run" in front
PICKING = {"3 or NAME": "do this target now, the others stay in the queue. The start of its name will do",
           "3 5": "these first, in this order", "run NAME": "the same, also for a name that's a command"}
# Answers that only some gates take. Listed so that no text to type can be one of them.
OPTION_WORDS = {"retry", "verify", "backout", "back", "leave", "wait", "kill", "continue", "queued", "keep", "new", "old", "problem"}
TAKEN = {c.split()[0] for c in COMMANDS} | OPTION_WORDS | {"?"}


class Stop(Exception):
    """The run ends here because the human wants it to."""


class Interrupted(Stop):
    """The run ends here because it can't go on: nobody is there to ask."""


class NeedsHuman(Interrupted):
    """A backout failed, so nothing else is tried. A flow that handed over here still asks."""


class Skip(Exception):
    """The human leaves this target."""


@dataclass
class Gate:
    title: str
    risk: str = "low"
    want: str | None = ""          # what to type to go on; None: one of the options
    body: list[str] = field(default_factory=list)
    if_stopped: str = ""
    options: dict[str, str] = field(default_factory=dict)
    commands: list[str] = field(default_factory=lambda: list(COMMANDS))
    command: str = ""              # for "show"
    badge: bool = True             # show the risk
    queue: bool = False            # this gate is about the queue itself
    pick: int = 0                  # how many targets there are to choose from, by number or name
    busy: bool = False             # a task is running meanwhile
    by_hand: bool = False          # the human did the work, and says whether it's done
    notes: list[Note] = field(default_factory=list)      # about the target


def logged(note: Note) -> str:
    return note.text + (f" (from {note.source})" if note.source else "")


class Desk:
    """The state of a run, and the human's side of it. Engine adds the work."""

    def __init__(self, flow: Flow, targets: list[str], values: dict, screen, record: Record, rehearsal: bool):
        self.flow, self.screen, self.record, self.rehearsal = flow, screen, record, rehearsal
        self.queue = Queue(list(targets))
        self.values = dict(values)
        self.states = {t: "queued" for t in targets}
        self.tasks: dict[str, dict] = {}       # target ("" for once) -> task id -> what happened
        self.last_output: list[str] = []
        self.target: str | None = None
        self.task: Task | None = None

    def log(self, kind: str, text: str, target: str | None = None, **more):
        self.record.event(kind, text, target or self.target, self.task.id if self.task else None, **more)

    def commands(self, *without: str) -> list[str]:
        """What a gate takes here. Without targets there's no queue."""
        if not self.states:
            without += ("list", "reorder", "move N TO", "drop N", "restore NAME", "skip", "status")
        if self.target is None:
            without += ("skip",)
        return [c for c in COMMANDS if c not in without]

    def ask(self, gate: Gate, until_changed: bool = False) -> str:
        """Repeats until there's a real answer: "go", or one of the gate's options.

        With until_changed it also returns, with "changed", when the queue did. Picking
        one target is a "go" where Enter would be one too.
        """
        how = [f"Type {gate.want or 'Enter'} to go on"] if gate.want is not None else []
        self.log("gate", "\n".join([(f"{gate.risk} risk: " if gate.badge else "") + gate.title, *map(logged, gate.notes), *gate.body]
                                   + ([f"If you stop here: {gate.if_stopped}"] if gate.if_stopped else [])
                                   + how + ([f"Options: {', '.join(gate.options)}"] if gate.options else [])),
                 risk=gate.risk, want=gate.want)
        self.screen.gate(gate)
        words = {c.split()[0] for c in gate.commands}
        while True:
            ans = self.answer(gate)
            if gate.want is not None and ans == gate.want:
                self.log("confirmed", f"confirmed: {gate.title}")
                return "go"
            if ans in gate.options:
                self.log("chosen", f"{ans}: {gate.options[ans]}")
                return ans
            word, _, rest = ans.partition(" ")
            if gate.pick and (reply := self.queue.pick(ans, QUEUE_WORDS)):
                self.queue_reply(reply)
                if reply.start and gate.want == "":
                    return "go"
                if reply.changed:
                    return "changed"
            elif ans == "?":
                self.screen.help({**gate.options, **(PICKING if gate.pick else {}), **{c: COMMANDS[c] for c in gate.commands if c not in gate.options}})
            elif ans == "stop" and "stop" in words:
                raise Stop
            elif ans == "skip" and "skip" in words:
                raise Skip
            elif ans == "plan" and "plan" in words:
                self.screen.plan(self)
            elif ans == "status" and "status" in words:
                self.screen.status(self)
            elif ans == "show" and "show" in words:
                self.screen.command(gate.command)
            elif ans == "output" and "output" in words:
                self.screen.output(self.last_output or ["(nothing yet)"])
            elif word == "note" and rest.strip():
                self.note(rest)
            elif ans == "reorder" and "reorder" in words:
                before = list(self.queue.todo)
                self.queue_gate("Reorder the remaining targets")
                if until_changed and self.queue.todo != before:
                    return "changed"
            elif "drop" in words and (reply := self.queue.command(ans)):
                self.queue_reply(reply)
                if until_changed and reply.changed:
                    return "changed"
            else:
                self.screen.warn(f"'{ans}' isn't an answer here, nothing was done" if ans else "Enter alone isn't enough here")

    def note(self, text: str):
        self.log("note", text.strip(), priority=NOTICE)
        self.screen.say("Noted in the log")

    def queue_gate(self, title: str, first: bool = False):
        self.log("gate", "\n".join([f"{title}: " + ", ".join(self.queue.todo),
                                    *(f"{t}: {logged(n)}" for t in self.queue.todo for n in self.flow.notes_for(t) if first)]))
        gate = Gate(title, queue=True, commands=[*QUEUE_COMMANDS, "note TEXT", *(["plan", "stop"] if first else [])])
        self.screen.gate(gate)
        self.screen.queue(self)
        while True:
            gate.pick = len(self.queue.todo) if first else 0
            ans = self.answer(gate)
            if first and (reply := self.queue.pick(ans, QUEUE_WORDS)):
                self.queue_reply(reply)
                if not reply.start:
                    continue
                ans = ""
            if ans == "":
                if first and not self.queue.todo:
                    self.screen.warn("The queue is empty: restore a target, or stop")
                    continue
                self.log("queue", "accepted: " + (", ".join(self.queue.todo) or "(empty)"), queue=list(self.queue.todo))
                self.save()
                return
            if ans == "?":
                self.screen.help({**(PICKING if first else {"2 1 3": "a whole new order"}),
                                  **{c: COMMANDS[c] for c in gate.commands}})
            elif ans == "stop" and first:
                raise Stop
            elif ans == "plan" and first:
                self.screen.plan(self)
            elif ans.startswith("note ") and ans[5:].strip():
                self.note(ans[5:])
            elif reply := self.queue.command(ans):
                self.queue_reply(reply)
            else:
                self.screen.warn(f"'{ans}' isn't an order or a command")

    def queue_reply(self, reply: Reply):
        if reply.problem:
            self.screen.warn(reply.problem)
            return
        todo, out = self.queue.todo, self.queue.dropped
        if reply.changed:
            for t in todo:
                self.states[t] = "queued"
            for t in out:
                if self.states[t] == "queued":     # in a resumed run it can also be one that failed
                    self.states[t] = "dropped"
            self.log("queue", "now: " + (", ".join(todo) or "(empty)") + (f"; not in it: {', '.join(out)}" if out else ""),
                     queue=list(todo))
            self.save()
        if reply.start:
            self.screen.say(f"{todo[0]} first" + (f", {len(todo) - 1} more in the queue" if len(todo) > 1 else ""))
        else:
            self.screen.queue(self)

    def answer(self, gate: Gate) -> str:
        if self.record.broken:
            raise Interrupted(self.record.broken)
        ans = self.screen.answer(gate)
        if ans is None:
            self.log("input", "(end of input)")
            raise Interrupted("the terminal is gone")
        self.log("input", f"typed: {ans!r}", typed=ans)
        return ans

    def answer_for(self, risk: str, confirm: str | None) -> str:
        return (confirm if risk == "extreme" else ANSWERS[risk]) or ""

    def save(self, result: str | None = None):
        raise NotImplementedError
