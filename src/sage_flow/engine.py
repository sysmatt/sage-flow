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

from sage_flow.catalog import Catalog, CatalogError
from sage_flow.gates import TAKEN, Desk, Gate, Interrupted, NeedsHuman, Skip, Stop
from sage_flow.model import Action, Flow, Task, riskier
from sage_flow.process import Command, Interactive, Until
from sage_flow.record import (ERR, NOTICE, WARNING, Locked, Locks, Record, lock_names, read_state,
                              run_folder, unfinished)
from sage_flow.targets import TargetError, host_notes, resolve
from sage_flow.template import TemplateError, action_text, command_text, render, render_command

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
    how: str = ""                 # in place of "failed, exit code 1"
    stop: Exception | None = None      # the human ended more than this task: Stop or Skip
    run: str = ""                 # the other flow's run, after a handoff

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.killed      # some commands end with 0 when killed

    @property
    def text(self) -> str:
        return "passed" if self.ok else self.how if self.how else "killed" if self.killed else f"failed, exit code {self.code}"


def tidy(lines: list[str], most: int = 40) -> list[str]:
    """For a question: no empty lines around it, and not too many."""
    while lines and not lines[0].strip():
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    return lines if len(lines) <= most else [f"({len(lines) - most} earlier lines are in the log)", *lines[-most:]]


class Engine(Desk):
    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.running = False                    # a command is running right now
        self.menu_wanted = False                # Ctrl-C was pressed meanwhile
        self.stop_after: Stop | None = None     # raise this when the task has ended
        self.once = ""                          # "backed out" and so on, for a flow without targets
        self.before_start = None                # a resumed run asks where to go on first
        self.started = _now()
        self.why: Stop | None = None            # what ended the run early
        self.catalog: Catalog | None = None     # for handoffs
        self.held: set[str] = set()             # names locked by this run and those above it
        self.parent = ""                        # the run that handed over to this one
        self.child: Engine | None = None        # the one this run has handed over to

    def chain_of_runs(self) -> list[Engine]:
        """This one, and those it has handed over to. The last one is at work."""
        return [self, *(self.child.chain_of_runs() if self.child else [])]

    # --- the run ---

    def run(self) -> str:
        """"finished", "failed" or "stopped"."""
        self.log("run_start", ("RESUMED: " if self.before_start else "") + ("REHEARSAL" if self.rehearsal else "REAL RUN")
                 + f" of {self.flow.path}, log in {self.record.dir}" + (f", part of {self.parent}" if self.parent else ""),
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
            result, self.why = "stopped", e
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
        if self.parent and len(self.queue.todo) < 2 and not self.queue.dropped:
            return          # the handoff itself was the question
        if self.queue.todo or (self.states and not self.before_start):
            self.queue_gate("Queue", first=True)
        elif not self.before_start:
            self.ask(Gate(f"Start {self.flow.name}", body=[self.flow.description] if self.flow.description else [],
                          commands=["plan", "stop", "note TEXT"]))

    def prepare(self):
        """Work out everything for every target now, while nothing has been done."""
        self.work_out(self.flow, [*self.queue.todo, *self.queue.dropped], self.values)

    def work_out(self, flow: Flow, targets: list[str], values: dict, trail: str = ""):
        """Also what other flows will do, as far as it's known already."""
        for t in flow.tasks:
            for target in (targets or [None]) if t.phase == "each" else [None]:
                known = self.values_for(t.phase, target, values)
                for main in (t, t.backout, flow.backout if t.phase == "each" else None):
                    for a in (main, main.rehearse) if main else ():
                        if not isinstance(a, Action):
                            continue
                        full = self.fill(a, known, trail + t.id)
                        if other := full.other:
                            theirs = [target] if target is not None and other.takes_targets else \
                                other.targets or (["<target>"] if other.group else [])
                            self.work_out(other, theirs, {**other.vars, **full.pass_vars, "targets": theirs},
                                          f"{trail}{t.id} → {other.name} › ")

    def fill(self, a: Action, values: dict, where: str) -> Action:
        """The action with its variables filled in."""
        def text(s):
            return render(s, values) if s else s

        def command(c):
            return None if c is None else render_command(c, values)

        try:
            out = dataclasses.replace(
                a, title=text(a.title), ask=text(a.ask), if_stopped=text(a.if_stopped), manual=text(a.manual),
                confirm=text(a.confirm), run=command(a.run), until=command(a.until), unless=command(a.unless),
                pass_vars={k: render(v, values) for k, v in a.pass_vars.items()})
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

    def values_for(self, phase: str, target: str | None, values: dict | None = None) -> dict:
        values = self.values if values is None else values
        if phase != "each":
            return values
        v = {**values, "state_dir": str(self.record.state_dir(target))}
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
            n = len(self.queue.todo)
            body = ["Still to do: " + (", ".join(self.queue.todo) if n <= 5 else f"{n} targets")]
            if self.ask(Gate(f"Next: {t}", risk, self.answer_for(risk, None), body=body, notes=self.flow.notes_for(t),
                             commands=self.commands("skip", "show"), pick=n), until_changed=True) == "go":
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
                if record.get("state") in ("failed", "killed", "unknown", "stopped"):   # resumed right there
                    how = {"unknown": "how it ended is unknown", "stopped": "was stopped partway"}.get(record["state"], record["state"])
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

    def do(self, task: Task, values: dict, run: str = "") -> Outcome | None:
        """Ask and run it. None if a rehearsal only shows it. run: go on with this one of another flow."""
        self.task = task
        action = self.version(task, values)
        if action is None:
            self.pretend(self.fill(task, values, task.id))
            self.note_task("shown")
            return None
        if action.until is not None and (out := self.already_done(action)):
            self.note_task("passed", code=0, seconds=round(out.seconds, 1))
            return out
        found = []
        if action.unless is not None and not run:
            out = self.not_needed(action)
            if out.ok:
                self.note_task("passed", code=0, seconds=round(out.seconds, 1), needed=False)
                return out
            found = tidy(out.lines)
        if action.risk != "zero" and not run:
            if self.confirm(action, ["There's no way back from here on."] if task.clears_backout else [],
                            found=found) == "problem":
                out = self.report(action, Outcome(1, 0.0, [], how="didn't work, as you said"))
                self.note_task("failed", code=1, seconds=0)
                return out
        self.note_task("running", **({"run": run} if run else {}))
        out = self.perform(action, lambda r: self.note_task("running", run=r), run)
        more = {"run": out.run} if out.run else {}
        if out.stop:
            if action.manual is not None and action.risk == "zero":
                self.tasks[self.target or ""].pop(task.id)      # only waited, so nothing to remember
            else:       # by hand, it may be half done
                self.note_task("stopped" if action.flow is not None else "unknown", **more)
            self.stop_after = None
            raise out.stop
        self.note_task("passed" if out.ok else "killed" if out.killed and not out.how else "failed",
                       code=out.code, seconds=round(out.seconds, 1), **more)
        return out

    def already_done(self, action: Action) -> Outcome | None:
        """Something to be done by hand may not be needed at all."""
        self.log("task_start", f"{action.title}: is it done already? {command_text(action.until)}", command=action.until)
        out = self.execute(dataclasses.replace(action, manual=None, until=None, run=action.until, risk="zero"))
        self.log("task_end", f"{action.title}: " + ("already done" if out.ok else "not done yet"))
        self.check_stop()
        if not out.ok:
            return None
        self.last_output = out.lines
        self.screen.task_done(action, out, ["nothing to do, it's done already"])
        return out

    def not_needed(self, action: Action) -> Outcome:
        """The task's "unless". Only if it passes is the task left out: one that broke mustn't do that."""
        self.log("task_start", f"{action.title}: is it needed? {command_text(action.unless)}", command=action.unless)
        out = self.execute(dataclasses.replace(action, manual=None, flow=None, run=action.unless, unless=None, risk="zero",
                                               timeout=None, interactive=False, show_output=False, scroll=False))
        self.log("task_end", f"{action.title}: " + ("not needed" if out.ok else f"needed, or can't tell: {out.text}"), code=out.code)
        self.last_output = ["(withheld: this task is marked sensitive)"] if action.sensitive else out.lines
        self.check_stop()
        if out.ok:
            why = "" if action.sensitive else next((x.strip() for x in reversed(out.lines) if x.strip()), "")
            self.screen.task_done(dataclasses.replace(action, show_output=False, scroll=False), out,
                                  ["not needed" + (f": {why}" if why else "")])
        return out

    def version(self, a: Action, values: dict) -> Action | None:
        """What to really run: in a rehearsal maybe something else, or nothing."""
        if self.rehearsal and a.rehearse != "run":
            if a.rehearse == "show":
                return None
            a = a.rehearse
        return self.fill(a, values, self.task.id)

    def confirm(self, action: Action, body=(), prefix: str = "", options: dict | None = None, found=()) -> str:
        """found: what "unless" printed, shown first: it's why this is needed."""
        where = f" {self.target}" if self.target and not prefix else ""
        text, options = action.ask.splitlines(), options or {}
        if found:
            hidden = ["(withheld: this task is marked sensitive)"] if action.sensitive else found
            text = [*hidden, *([""] if text else []), *text]
        if action.manual is not None:
            text += ["", *action.manual.splitlines()] if found else \
                ["By hand:", *(f"  {x}" for x in action.manual.splitlines())]
            if action.until is None:
                options = {"problem": "it can't be done, or didn't work: shows what you can do next"}
            else:
                text.append("Confirm before you start. sage-flow notices by itself when it's done.")
        elif action.other:
            text.append(f"Hands over to the flow {action.other.name}, which asks its own questions"
                        + (f": {action.other.description}" if action.other.description else "") + ".")
        return self.ask(Gate(f"{prefix}{action.title}{where}", action.risk, self.answer_for(action.risk, action.confirm),
                             [*text, *body], action.if_stopped, options,
                             self.commands("skip", "stop") if prefix else self.commands(), action_text(action),
                             by_hand=action.manual is not None and action.until is None))

    def perform(self, action: Action, on_run=None, run: str = "") -> Outcome:
        """on_run gets the name of the other flow's run, as soon as there is one."""
        self.log("task_start", f"{action.title} ({action.risk}): {action_text(action)}", command=action.run)
        if action.flow is not None:
            return self.report(action, self.hand_over(action, on_run, run))
        if action.manual is not None and action.until is None:
            return self.report(action, Outcome(0, 0.0, ["done by hand"]))
        if action.manual is not None and action.risk == "zero":      # otherwise the gate showed it
            self.screen.instructions(action)
        return self.report(action, self.execute(action))

    def report(self, action: Action, out: Outcome) -> Outcome:
        self.last_output = ["(withheld: this task is marked sensitive)"] if action.sensitive else out.lines
        self.log("task_end", f"{action.title}: {out.text if out.ok else out.text.upper()} after {out.seconds:.1f}s",
                 priority=NOTICE if out.ok or out.stop else ERR, code=out.code, seconds=round(out.seconds, 1))
        self.screen.task_done(action, out, self.last_output)
        return out

    def pretend(self, action: Action, prefix: str = ""):
        shown = action_text(action)
        self.log("rehearse", f"{prefix}{action.title} ({action.risk}): would run {shown}")
        if action.risk != "zero":
            self.ask(Gate(f"{prefix}{action.title}: only shown in this rehearsal", "low",
                          body=[*action.ask.splitlines(),
                                f"Would need {self.answer_for(action.risk, action.confirm) or 'Enter'} ({action.risk} risk), and would run:",
                                *(f"  {x}" for x in shown.splitlines())],
                          command=shown, commands=self.commands()))
        self.screen.would_run(action, shown)

    # --- another flow ---

    def hand_over(self, action: Action, on_run, run: str = "") -> Outcome:
        """Passes only if that flow's run finished with every target completed."""
        from sage_flow import resume       # which needs this module

        start = time.monotonic()
        locks = child = None
        flow = action.other
        try:
            if run and not unfinished(resume.state_of(run)):
                return Outcome(0, 0.0, [f"{flow.name} had finished"], run=run)
            if run:
                child, locks, choose = resume.reopen(run, self.catalog, self.screen, self.held,
                                                     given=[f"{k}={v}" for k, v in action.pass_vars.items()])
            else:
                handed = self.target if self.target is not None and flow.takes_targets else None
                targets = resolve(flow, handed, None, self.catalog.cfg.ansible_config)
                flow.host_notes = host_notes(flow, targets, self.catalog.cfg.ansible_config)
                locks = Locks(lock_names(flow, targets), self.held)
                record = Record.new(flow.name, flow.path,
                                    "full" if self.record.full_syslog else flow.syslog or self.catalog.cfg.syslog)
                child = Engine(flow, targets, {**flow.vars, **action.pass_vars}, self.screen, record, self.rehearsal)
            child.catalog, child.parent, child.held = self.catalog, self.record.id, self.held | locks.names
            if on_run:
                on_run(child.record.id)
            self.log("handoff", f"to {flow.name}, its log is in {child.record.dir}", priority=NOTICE)
            self.child = child
            self.screen.start(child)
            if run:
                choose()
            result = child.run()
        except (TargetError, CatalogError, PlanError, Locked) as e:
            text = f"{e} is being worked on by another run" if isinstance(e, Locked) else str(e)
            return Outcome(1, time.monotonic() - start, text.splitlines(), how=f"{flow.name} couldn't start",
                           run=child.record.id if child else run)
        except Stop as e:              # at the question which version of the flow to use
            return Outcome(1, time.monotonic() - start, [], how="was stopped", stop=e, run=run)
        finally:
            self.child = None
            if child:
                child.record.close()
                self.screen.back(self)
            if locks:
                locks.release()
        seconds = time.monotonic() - start
        left = [f"{t} {s}" for t, s in child.states.items() if s not in ("completed", "dropped")]
        lines = [f"{flow.name} {result}" + (f": {', '.join(left)}" if left else ""), f"Log: {child.record.dir / 'log.txt'}"]
        if result == "finished" and not left:
            return Outcome(0, seconds, lines[:1], run=child.record.id)
        stop = None
        if isinstance(child.why, Interrupted) and not isinstance(child.why, NeedsHuman):
            stop = child.why
        elif result == "stopped":      # "stop" means the whole run; after a failure there's more to choose here
            stop = Stop()
        return Outcome(1, seconds, lines, how="was stopped" if result == "stopped" else f"{flow.name} {result}"
                       if result == "failed" else "wasn't completed", stop=stop, run=child.record.id)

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
        by_hand = action.until is not None
        if by_hand:
            command = Until(action.until, self.flow.workdir, env)
        elif action.interactive:
            command = Interactive(action.run or [], self.flow.workdir, env, self.screen.direct)
            self.log("interactive", "the command has the terminal: what it prints is recorded, hidden typing isn't")
        else:
            command = Command(action.run or [], self.flow.workdir, env)
        lines: deque[str] = deque(maxlen=KEEP)
        fresh: deque[str] = deque(maxlen=KEEP)       # not on screen yet, for a task whose output scrolls
        scrolls = self.screen.scrolls(action)
        lock, ended, result = threading.Lock(), threading.Event(), {}
        target, task = self.target, self.task.id if self.task else None

        def on_line(line):
            with lock:
                lines.append(line)
                if scrolls:
                    fresh.append(line)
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

        def scroll():
            with lock:
                new = list(fresh)
                fresh.clear()
            self.screen.scroll(new)

        start = time.monotonic()
        thread = threading.Thread(target=work)
        self.menu_wanted, self.running = False, True
        alarm = action.timeout
        killing = None
        stop = None
        try:
            with self.screen.handed_over(command) if action.interactive else self.screen.working():
                if scrolls:
                    self.screen.scroll_start(action)
                thread.start()
                while not ended.wait(0 if action.interactive else 0.1):
                    if action.interactive and self.screen.relay(command):
                        self.menu_wanted = True
                    if by_hand and not killing and isinstance(self.stop_after, Interrupted):
                        stop = self.stop_after       # nobody is there to do it
                        command.kill()
                        killing = time.monotonic()
                    seconds = time.monotonic() - start
                    late = alarm is not None and seconds > alarm
                    if killing and time.monotonic() - killing > KILL_AFTER:
                        command.kill(signal.SIGKILL)
                    if (self.menu_wanted or late) and not killing and not isinstance(self.stop_after, Interrupted):
                        self.last_output = ["(withheld: this task is marked sensitive)"] if action.sensitive else so_far()
                        with self.screen.paused():
                            choice = (self.waiting_menu if by_hand else self.menu)(action, ended, late, seconds)
                        self.menu_wanted = False
                        if late:
                            alarm = time.monotonic() - start + action.timeout
                        if choice in ("kill", "problem", "stop now", "skip"):
                            stop = {"stop now": Stop(), "skip": Skip()}.get(choice)
                            command.kill()
                            killing = time.monotonic()
                    scroll()
                    now = [] if action.sensitive else so_far()
                    last = now[-1] if now else ""
                    self.screen.progress(self, action, f"waiting until it's done   {last}" if by_hand else last,
                                         time.monotonic() - start, bool(killing))
        finally:
            if thread.ident:
                thread.join()       # whatever went wrong here, the task itself gets to end
            self.running = False
        scroll()
        if "error" in result:
            raise result["error"]
        out = Outcome(result["code"], time.monotonic() - start, so_far(), command.killed)
        if by_hand and out.killed:
            out.stop, out.how = stop, "not finished" if stop else "didn't work, as you said"
        return out

    def waiting_menu(self, action: Action, ended: threading.Event, late: bool, seconds: float) -> str:
        """Ctrl-C while the human has something to do. Nothing of ours is running, so stopping is immediate."""
        options = {"wait": "close this menu", "problem": "it can't be done, or didn't work: shows what you can do next",
                   "stop": "end the run here; it can be resumed"}
        if self.target is not None:
            options["skip"] = "leave this target, go to the next"
        gate = Gate(f"Waiting until this is done: {action.title}", "low", "", action.manual.splitlines(), busy=True, badge=False,
                    options=options, commands=self.commands("skip", "stop", "show"))
        self.log("menu", f"opened after {seconds:.0f}s")
        try:
            choice = self.ask(gate) if not ended.is_set() else "wait"
            return "stop now" if choice == "stop" else choice
        except TaskEnded:
            self.log("menu", "closed: it's done")
        except Interrupted as e:
            self.stop_after = e
        return "wait"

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
            options = {"retry": "do it again"}
            run = self.record_of(task).get("run", "")
            if run and read_state(run_folder(run)):
                options["continue"] = "go on with the other flow's run where it ended"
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
                                   commands=self.commands("skip", "stop"), command=action_text(self.fill(task, values, task.id))))
            if choice == "stop":
                raise Stop
            if choice == "skip":
                if self.ask(Gate(f"Leave {self.target} as failed?", "medium", "yes", options={"back": "to the choices"},
                                 commands=["note TEXT"])) == "go":
                    return None
            elif choice == "backout":
                if self.back_out(back, values):
                    return None
            elif choice in ("retry", "continue"):
                self.mark("running")
                out = self.do(task, values, run if choice == "continue" else "")
                if out is None or out.ok:
                    return i + 1
                how = out.text + ("" if out.how else " again")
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
            raise (type(out.stop) if isinstance(out.stop, Interrupted) else NeedsHuman)(
                f"The backout itself failed ({out.text}). Nothing else is tried: this needs a human"
                + (f". To go on with its own run: sage-flow resume {out.run}" if out.run else ""))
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
            "version": 1, "parent": self.parent, "flow": self.flow.name, "file": str(self.flow.path), "rehearsal": self.rehearsal,
            "started": self.started, "ended": _now() if result else None, "result": result, "once": self.once,
            "values": dict(self.values), "queue": self.queue.todo, "dropped": self.queue.dropped,
            "targets": self.states, "tasks": self.tasks})


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")
