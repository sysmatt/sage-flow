"""Takes the targets through the chain. Draws nothing: that's the screen's job.

The screen is anything with the methods of terminal.Terminal. Every event goes to
the record first, then to the screen, so the log has all that was shown.
"""
from __future__ import annotations

import dataclasses
import datetime
import os
import signal
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass

from sage_flow.gates import TAKEN, Desk, Gate, Interrupted, Skip, Stop
from sage_flow.model import Action, Task, riskier
from sage_flow.process import Command
from sage_flow.record import ERR, NOTICE, WARNING
from sage_flow.template import TemplateError, command_text, render, render_command

KEEP = 5000        # lines of the last task's output kept for "output"
KILL_AFTER = 10    # seconds between asking a killed task to end and forcing it
DONE = ("passed", "verified", "shown")          # task states that let the chain go on
BAD = ("failed", "backed out", "backing out", "backout failed")


class PlanError(Exception):
    """Found before the first task, while nothing has been done."""


class TaskEnded(Exception):
    """Raised in the screen's answer() when the task ends while its menu is open."""


@dataclass
class Outcome:
    code: int
    seconds: float
    lines: list[str]
    killed: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.killed      # some commands end with 0 when killed

    @property
    def text(self) -> str:
        return "passed" if self.ok else "killed" if self.killed else f"failed, exit code {self.code}"


class Engine(Desk):
    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.running = False                    # a command is running right now
        self.menu_wanted = False                # Ctrl-C was pressed meanwhile
        self.stop_after: Stop | None = None     # raise this when the task has ended
        self.once = ""                          # "backed out" and so on, for a flow without targets
        self.before_start = None                # a resumed run asks where to go on first
        self.started = _now()

    # --- the run ---

    def run(self) -> str:
        """"finished", "failed" or "stopped"."""
        self.log("run_start", ("RESUMED: " if self.before_start else "") + ("REHEARSAL" if self.rehearsal else "REAL RUN")
                 + f" of {self.flow.path}, log in {self.record.dir}",
                 priority=NOTICE, rehearsal=self.rehearsal, vars=dict(self.values), cwd=str(self.flow.workdir))
        self.save()
        try:
            if self.before_start:
                self.before_start()
            self.first_gate()
            self.values.setdefault("targets", list(self.queue.todo))
            self.prepare()
            self.chain()
            bad = self.once in BAD or any(s in BAD for s in self.states.values())
            result = "failed" if bad else "finished"
        except Stop as e:
            result = "stopped"
            if self.target is not None and self.states[self.target] == "running":
                self.set_state(self.target, "stopped")
            if str(e):
                self.screen.warn(str(e))
                self.log("stop", str(e), priority=WARNING)
            if self.once in BAD or any(s in BAD for s in self.states.values()):
                result = "failed"
        except PlanError as e:
            self.log("stop", f"nothing was run: {e}", priority=ERR)
            self.save("stopped")
            raise
        except Exception:
            # A bug in sage-flow. The state says which task was running.
            self.log("crash", traceback.format_exc(), priority=ERR)
            raise
        self.target = self.task = None
        self.save(result)
        summary = ", ".join(f"{t} {s}" for t, s in self.states.items())
        self.log("run_end", result + (f": {summary}" if summary else ""), priority=ERR if result == "failed" else NOTICE,
                 result=result)
        self.screen.finished(result, self)
        return result

    def first_gate(self):
        if self.queue.todo or (self.states and not self.before_start):
            self.queue_gate("Queue", first=True)
        elif not self.before_start:
            self.ask(Gate(f"Start {self.flow.name}", body=[self.flow.description] if self.flow.description else [],
                          commands=["plan", "stop", "note TEXT"]))

    def prepare(self):
        """Work out everything for every target now, while nothing has been done."""
        for t in self.flow.tasks:
            for target in ([*self.queue.todo, *self.queue.dropped] or [None]) if t.phase == "each" else [None]:
                for a in (t, t.rehearse, t.backout, self.flow.backout if t.phase == "each" else None):
                    if isinstance(a, Action):
                        self.fill(a, self.values_for(t.phase, target), t.id)
                        if isinstance(a.rehearse, Action):
                            self.fill(a.rehearse, self.values_for(t.phase, target), t.id)

    def fill(self, a: Action, values: dict, where: str) -> Action:
        """The action with its variables filled in."""
        def text(s):
            return render(s, values) if s else s

        def command(c):
            return None if c is None else render_command(c, values)

        try:
            out = dataclasses.replace(
                a, title=text(a.title), ask=text(a.ask), if_stopped=text(a.if_stopped), manual=text(a.manual),
                confirm=text(a.confirm), run=command(a.run), until=command(a.until))
        except TemplateError as e:
            raise PlanError(f"{where}: {e}") from None
        if a.confirm is not None:
            c = out.confirm or ""
            # Otherwise Enter, or a word such as "stop" or "back", would confirm it.
            if not c.strip() or c != c.strip() or not c.isprintable():
                raise PlanError(f"{where}: the text to type comes out as {c!r}")
            if c.split()[0] in TAKEN:
                raise PlanError(f"{where}: the text to type, {c!r}, is also a command")
        return out

    def values_for(self, phase: str, target: str | None) -> dict:
        if phase != "each":
            return self.values
        v = {**self.values, "state_dir": str(self.record.state_dir(target))}
        return v if target is None else {**v, "target": target}

    def chain(self):
        if not self.phase("before", None):
            self.once = self.once or "failed"
            return
        if self.states:
            self.each_target()
        elif not self.phase("each", None):
            self.once = self.once or "failed"
            return
        after = self.flow.phase("after")
        undone = [f"{t} {s}" for t, s in self.states.items() if s not in ("completed", "dropped")]
        if after and undone:
            self.ask(Gate("Go on with the final tasks?", "medium", "yes",
                          ["Not every target is completed: " + ", ".join(undone),
                           "Still to come: " + ", ".join(t.title for t in after)], commands=self.commands("show")))
        if not self.phase("after", None):
            self.once = self.once or "failed"

    def each_target(self):
        first, ended = True, ""
        while self.queue.todo:
            if not first:
                self.next_gate(ended)
                if not self.queue.todo:
                    break
            first = False
            self.target = target = self.queue.todo.pop(0)
            self.set_state(target, "running")
            number = sum(s not in ("queued", "dropped") for s in self.states.values())
            self.screen.target(self, target, number, number + len(self.queue.todo))
            try:
                if self.phase("each", target):
                    self.set_state(target, "completed")
            except Skip:
                if self.states[target] == "running":
                    self.set_state(target, "skipped")
            ended = self.states[target]
            self.screen.target_done(target, ended)
            self.target = None
            if self.queue.todo:
                self.check_stop()

    def next_gate(self, ended: str):
        """Asked again after a change: Enter has to mean the target it names."""
        while self.queue.todo:
            t = self.queue.todo[0]
            risk = "medium" if ended in BAD and riskier("medium", self.flow.between) else self.flow.between
            body = ["Still to do: " + ", ".join(self.queue.todo)]
            if t in self.flow.target_notes and self.flow.target_notes[t].note:
                body.append(f"{t}: {self.flow.target_notes[t].note}")
            if self.ask(Gate(f"Next: {t}", risk, self.answer_for(risk, None), body,
                             commands=self.commands("skip", "show")), until_changed=True) == "go":
                return

    # --- the tasks of one target ---

    def progress_of(self, target: str | None, name: str = "each") -> int:
        """How many tasks of a phase are behind us: where a resumed run goes on."""
        done = self.tasks.get(target or "", {})
        tasks = self.flow.phase(name)
        return next((i for i, t in enumerate(tasks) if done.get(t.id, {}).get("state") not in DONE), len(tasks))

    def phase(self, name: str, target: str | None) -> bool:
        """True if the chain got to its end."""
        tasks = self.flow.phase(name)
        values = self.values_for(name, target)
        if tasks and name == "each":
            self.record.state_dir(target).mkdir(parents=True, exist_ok=True)
        i = self.progress_of(target, name)
        if i:
            self.screen.say("Already done: " + ", ".join(t.title for t in tasks[:i]))
        try:
            while i < len(tasks):
                self.check_stop()
                self.task = tasks[i]
                record = self.record_of(tasks[i])
                if record.get("state") in ("failed", "killed", "unknown"):   # resumed right there
                    how = "how it ended is unknown" if record["state"] == "unknown" else record["state"]
                    i = self.failure(tasks, i, values, f"{how} (at {record['time'][:19].replace('T', ' ')})")
                elif record.get("kept"):
                    self.screen.kept(tasks[i])
                    self.log("kept", "not repeated: the baseline of the first attempt still counts")
                    i += 1
                elif (out := self.do(tasks[i], values)) is None or out.ok:
                    i += 1
                else:
                    i = self.failure(tasks, i, values, out.text)
                if i is None:
                    return False
        except Interrupted:
            raise
        except (Stop, Skip):
            self.leaving(tasks, i, values)
            raise
        finally:
            self.task = None
        return True

    def check_stop(self):
        if self.stop_after:
            why, self.stop_after = self.stop_after, None
            raise why
        if self.record.broken:
            raise Interrupted(self.record.broken)

    def do(self, task: Task, values: dict) -> Outcome | None:
        """Ask and run it. None if a rehearsal only shows it."""
        self.task = task
        action = self.version(task, values)
        if action is None:
            self.pretend(self.fill(task, values, task.id))
            self.note_task("shown")
            return None
        if action.risk != "zero":
            self.confirm(action, ["There's no way back from here on."] if task.clears_backout else [])
        self.note_task("running")
        out = self.perform(action)
        self.note_task("passed" if out.ok else "killed" if out.killed else "failed",
                       code=out.code, seconds=round(out.seconds, 1))
        return out

    def version(self, a: Action, values: dict) -> Action | None:
        """What to really run: in a rehearsal maybe something else, or nothing."""
        if self.rehearsal and a.rehearse != "run":
            if a.rehearse == "show":
                return None
            a = a.rehearse
        return self.fill(a, values, self.task.id)

    def confirm(self, action: Action, body=(), prefix: str = "", options: dict | None = None) -> str:
        where = f" {self.target}" if self.target and not prefix else ""
        return self.ask(Gate(f"{prefix}{action.title}{where}", action.risk, self.answer_for(action.risk, action.confirm),
                             [*action.ask.splitlines(), *body], action.if_stopped, options or {},
                             self.commands("skip", "stop") if options else self.commands(), command_text(action.run)))

    def perform(self, action: Action) -> Outcome:
        self.log("task_start", f"{action.title} ({action.risk}): {command_text(action.run)}", command=action.run)
        out = self.execute(action)
        self.last_output = ["(withheld: this task is marked sensitive)"] if action.sensitive else out.lines
        self.log("task_end", f"{action.title}: {out.text if out.ok else out.text.upper()} after {out.seconds:.1f}s",
                 priority=NOTICE if out.ok else ERR, code=out.code, seconds=round(out.seconds, 1))
        self.screen.task_done(action, out, self.last_output)
        return out

    def pretend(self, action: Action, prefix: str = ""):
        shown = command_text(action.run)
        self.log("rehearse", f"{prefix}{action.title} ({action.risk}): would run {shown}")
        if action.risk != "zero":
            self.ask(Gate(f"{prefix}{action.title}: only shown in this rehearsal", "low",
                          body=[*action.ask.splitlines(),
                                f"Would need {self.answer_for(action.risk, action.confirm) or 'Enter'} ({action.risk} risk), and would run:",
                                *(f"  {x}" for x in shown.splitlines())],
                          command=shown, commands=self.commands()))
        self.screen.would_run(action, shown)

    # --- a command, and the menu while it runs ---

    def execute(self, action: Action) -> Outcome:
        """The command runs in a thread of its own, so that the menu doesn't hold up its log."""
        env = dict(os.environ, PYTHONUNBUFFERED="1", SAGE_FLOW_RUN=self.record.id)
        if self.task and self.task.phase == "each":
            env["SAGE_FLOW_STATE_DIR"] = str(self.record.state_dir(self.target))
        if self.target is not None:
            env["SAGE_FLOW_TARGET"] = self.target
        if action.sensitive:
            self.log("withheld", "output is not recorded: this task is marked sensitive")
        command = Command(action.run or [], self.flow.workdir, env)
        lines: deque[str] = deque(maxlen=KEEP)
        lock, ended, result = threading.Lock(), threading.Event(), {}
        target, task = self.target, self.task.id if self.task else None

        def on_line(line):
            with lock:
                lines.append(line)
            if not action.sensitive:
                self.record.event("output", line, target, task)

        def work():
            try:
                result["code"] = command.run(on_line, self.record.flush)
            except BaseException as e:
                result["error"] = e
            ended.set()
            self.screen.task_ended()

        def so_far() -> list[str]:
            with lock:
                return list(lines)

        start = time.monotonic()
        thread = threading.Thread(target=work)
        self.menu_wanted, self.running = False, True
        alarm = action.timeout
        killing = None
        try:
            thread.start()
            with self.screen.working():
                while not ended.wait(0.1):
                    seconds = time.monotonic() - start
                    late = alarm is not None and seconds > alarm
                    if killing and time.monotonic() - killing > KILL_AFTER:
                        command.kill(signal.SIGKILL)
                    if (self.menu_wanted or late) and not killing and not isinstance(self.stop_after, Interrupted):
                        self.last_output = ["(withheld: this task is marked sensitive)"] if action.sensitive else so_far()
                        with self.screen.paused():
                            choice = self.menu(action, ended, late, seconds)
                        self.menu_wanted = False
                        if late:
                            alarm = time.monotonic() - start + action.timeout
                        if choice == "kill":
                            command.kill()
                            killing = time.monotonic()
                    now = [] if action.sensitive else so_far()
                    self.screen.progress(self, action, now[-1] if now else "", time.monotonic() - start, bool(killing))
        finally:
            thread.join()       # whatever went wrong here, the task itself gets to end
            self.running = False
        if "error" in result:
            raise result["error"]
        return Outcome(result["code"], time.monotonic() - start, so_far(), command.killed)

    def menu(self, action: Action, ended: threading.Event, late: bool, seconds: float) -> str:
        """Ctrl-C, or a task over its time. The task carries on meanwhile."""
        gate = Gate(f"{action.title} is taking longer than expected" if late else f"{action.title} is still running", "low", "",
                    ["It carries on while this menu is open, which closes by itself when the task ends."], busy=True, badge=False,
                    options={"wait": "close this menu, and don't stop afterwards", "stop": "let this task finish, then stop",
                             "kill": "end the task now, which can leave things half done"},
                    commands=self.commands("skip", "stop", "show"))
        self.log("menu", f"opened after {seconds:.0f}s")
        try:
            while not ended.is_set():
                choice = self.ask(gate)
                if choice in ("go", "wait", "stop"):
                    # Being told to end from outside stands, whatever is chosen here.
                    if not isinstance(self.stop_after, Interrupted):
                        self.stop_after = Stop("Stopped after the task that was running") if choice == "stop" else None
                elif self.ask(Gate(f"Kill {action.title}?", "high", "YES", ["It may be left half done."], busy=True,
                                   options={"back": "to the menu"}, commands=["note TEXT"])) == "back":
                    continue
                return choice
        except TaskEnded:
            self.log("menu", "closed: the task has ended")
        except Interrupted as e:
            self.stop_after = e
        return "wait"

    # --- when it goes wrong ---

    def failure(self, tasks: list[Task], i: int, values: dict, how: str) -> int | None:
        """The gate after a failure. Where the chain goes on, or None if this target is over."""
        task = tasks[i]
        phase = task.phase
        checks = 0
        while i + 1 + checks < len(tasks) and tasks[i + 1 + checks].risk == "zero":
            checks += 1
        following = tasks[i + 1:i + 1 + checks]
        can_verify = task.risk != "zero" and following and not (self.rehearsal and any(t.rehearse != "run" for t in following))
        while True:
            self.task = task
            if isinstance(self.stop_after, Interrupted):
                self.mark("failed")
                self.check_stop()
            self.stop_after = None       # "stop" is one of the choices now
            self.mark("failed")
            back = self.flow.backout_at(task)
            title = self.fill(task, values, task.id).title
            body = ["Done so far: " + (", ".join(t.title for t in tasks[:i]) or "nothing") + "."]
            options = {"retry": "run it again"}
            if can_verify:
                options["verify"] = "it may have worked anyway: run the checks that follow"
                body.append("A change that reports a failure may still have worked: verify runs " + ", ".join(t.title for t in following) + ".")
            if back:
                b = self.fill(back, values, task.id)
                options["backout"] = f"{b.title} (asks first)"
                body.append(f"Backout available: {b.title}.")
            elif phase == "each":
                body.append("There's no backout from here.")
            if self.target is not None:
                options["skip"] = "leave this target as failed, go to the next"
            options["stop"] = "end the run here; it can be resumed"
            where = f" on {self.target}" if self.target else ""
            choice = self.ask(Gate(f"{title}{where}: {how}", "high", None, body, options=options, badge=False,
                                   commands=self.commands("skip", "stop"), command=command_text(self.fill(task, values, task.id).run)))
            if choice == "stop":
                raise Stop
            if choice == "skip":
                if self.ask(Gate(f"Leave {self.target} as failed?", "medium", "yes", options={"back": "to the choices"},
                                 commands=["note TEXT"])) == "go":
                    return None
            elif choice == "backout":
                if self.back_out(back, values):
                    return None
            elif choice == "retry":
                self.mark("running")
                out = self.do(task, values)
                if out is None or out.ok:
                    return i + 1
                how = out.text + " again"
            elif choice == "verify":
                self.mark("running")
                if self.verify(task, following, values):
                    return i + 1 + checks

    def verify(self, task: Task, checks: list[Task], values: dict) -> bool:
        for t in checks:
            out = self.do(t, values)
            if out is not None and not out.ok:
                self.task = task
                self.screen.warn(f"Not verified: {t.title} {out.text}")
                self.log("verify", f"not verified: {t.id} {out.text}", priority=WARNING)
                return False
        self.task = task
        if self.ask(Gate(f"{task.title} reported a failure, but every check after it passed", "medium", "yes",
                         ["Going on records it as failed but verified."], options={"back": "to the choices"},
                         commands=["output", "note TEXT"])) == "back":
            return False
        self.note_task("verified", keep_later=True)
        self.log("verify", f"{task.title}: failed, but verified by " + ", ".join(t.id for t in checks), priority=NOTICE)
        return True

    def back_out(self, back: Action, values: dict) -> bool:
        """True if it was confirmed and run. If it fails, the run ends."""
        action = self.version(back, values)
        if action is None:
            self.pretend(self.fill(back, values, self.task.id), "Backout: ")
            self.mark("backed out")
            return True
        if self.confirm(action, ["We're leaving the normal path."], "Backout: ", {"back": "don't, return to the choices"}) == "back":
            return False
        self.log("backout", f"started: {action.title}", priority=WARNING)
        self.mark("backing out")
        out = self.perform(action)
        if not out.ok:
            self.mark("backout failed")
            raise Interrupted(f"The backout itself {out.text}. Nothing else is tried: this needs a human")
        self.mark("backed out")
        return True

    def leaving(self, tasks: list[Task], i: int | None, values: dict):
        """Stopping or skipping partway can be as bad as a failure, so offer the backout."""
        if i is None or self.rehearsal or self.state() in BAD:
            return
        # What's in force is up to the last task that ran, not the one we're asking about.
        ran = [t for t in tasks[:i + 1] if self.record_of(t).get("state") not in (None, "running")]
        touched = [t for t in ran if t.risk != "zero"]
        back = self.flow.backout_at(ran[-1]) if touched else None
        if not back:
            return
        self.task = ran[-1]
        title = self.fill(back, values, self.task.id).title
        while True:
            choice = self.ask(Gate(f"Leaving {self.target or 'the flow'} partway through", "high", None,
                                   ["Already changed by: " + ", ".join(t.title for t in touched) + "."], badge=False,
                                   options={"leave": "leave it as it is now", "backout": f"{title} (asks first)"},
                                   commands=["plan", "output", "note TEXT"]))
            if choice == "leave" or self.back_out(back, values):
                return

    # --- bookkeeping ---

    def state(self) -> str:
        return self.states[self.target] if self.target is not None else self.once

    def mark(self, state: str):
        """The state of the target, or of a flow without targets."""
        if self.target is None:
            self.once = "" if state == "running" else state
            self.save()
        elif self.states[self.target] != state:
            self.set_state(self.target, state)

    def set_state(self, target: str, state: str):
        self.states[target] = state
        self.log("target", state, target, priority=ERR if state in BAD else NOTICE)
        self.save()

    def record_of(self, task: Task) -> dict:
        return self.tasks.get(self.target or "", {}).get(task.id, {})

    def note_task(self, state: str, keep_later: bool = False, **more):
        """Also forgets the tasks after it: what they said is about an earlier attempt."""
        entries = self.tasks.setdefault(self.target or "", {})
        ids = [t.id for t in self.flow.phase(self.task.phase)]
        if not keep_later:
            for later in ids[ids.index(self.task.id) + 1:]:
                if not entries.get(later, {}).get("kept"):
                    entries.pop(later, None)
        entries[self.task.id] = {"state": state, "time": _now(), **more}
        self.save()

    def save(self, result: str | None = None):
        self.record.save_state({
            "version": 1, "flow": self.flow.name, "file": str(self.flow.path), "rehearsal": self.rehearsal,
            "started": self.started, "ended": _now() if result else None, "result": result, "once": self.once,
            "values": dict(self.values), "queue": self.queue.todo, "dropped": self.queue.dropped,
            "targets": self.states, "tasks": self.tasks})


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")
