"""The screen of a run: a scrolling terminal with a live footer while a task runs."""
from __future__ import annotations

import contextlib
import os
import signal
import sys
import termios
import threading
import time

from rich.console import Console, Group
from rich.live import Live
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from sage_flow.engine import TaskEnded
from sage_flow.model import Action
from sage_flow.screen import RISK_STYLE, flow_plan

try:
    import readline
    readline.set_auto_history(False)     # arrow-up must not bring back an earlier YES
except (ImportError, AttributeError):
    readline = None

SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SYMBOL = {"queued": ("◌", "dim"), "running": ("⠹", "cyan"), "completed": ("✔", "bold green"),
          "failed": ("✘", "bold red"), "backed out": ("↩", "yellow"), "backing out": ("↩", "cyan"), "backout failed": ("✘", "bold white on red"),
          "interrupted": ("?", "bold yellow"), "skipped": ("○", "yellow"), "stopped": ("■", "yellow"), "dropped": ("○", "dim")}
BAR = {"zero": "green", "low": "cyan", "medium": "yellow", "high": "red", "extreme": "red"}
ANSI = {"cyan": 36, "yellow": 33, "red": 31, "green": 32}
MAX_WIDTH = 110


def clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


class Terminal:
    def __init__(self, con: Console, log: str, quiet: bool = False):
        self.con, self.log, self.quiet = con, log, quiet
        self.live: Live | None = None
        self.drawn = 0.0
        self.saved = None            # the terminal's settings while typing is hidden
        self.menu = False            # a menu is open while a task runs
        self.asking = False
        self.ended = False

    @property
    def width(self) -> int:
        return min(self.con.width, MAX_WIDTH)

    def lost(self):
        """The terminal is gone: go on without drawing, so that a task can finish."""
        self.con.file = open(os.devnull, "w")
        self.live = None

    # --- pieces ---

    def line(self, *parts):
        self.con.print(Text.assemble(*parts), soft_wrap=True)

    def rule(self):
        self.con.print(Text("─" * self.width, "dim"))

    def row(self, left: Text, right: str):
        g = Table.grid(padding=0)
        room = max(len(right), 8)
        g.add_column(width=max(self.width - room - 2, 20), no_wrap=True, overflow="ellipsis")
        g.add_column(width=room + 1, justify="right", no_wrap=True)
        g.add_row(left, Text(right, "dim"))
        return g

    def block(self, lines, style="dim"):
        for x in lines:
            self.line("    ", ("│", style), " ", x)

    def say(self, text: str):
        self.line("   ", text)

    def warn(self, text: str):
        self.line("   ", ("▲", "yellow"), " ", text)

    # --- the run ---

    def start(self, engine):
        mode = (" REHEARSAL ", "black on yellow") if engine.rehearsal else (" REAL RUN ", "bold white on red")
        self.line("\n ", ("sage-flow", "bold cyan"), "  ", (engine.flow.name, "bold"), "  ", mode, "  ", engine.flow.description)
        self.line((f" Log: {self.log}\n", "dim"))

    def target(self, engine, target, number, total):
        self.con.print()
        self.rule()
        mode = (" REHEARSAL ", "black on yellow") if engine.rehearsal else (" REAL RUN ", "bold white on red")
        self.line(" ", (engine.flow.name, "bold"), "  ", mode, "  ", (f"target {number} of {total}: ", "dim"), (target, "bold cyan"), "\n")

    def target_done(self, target, state):
        sym, style = SYMBOL[state]
        if state == "failed":
            style = "red"
        self.line("  ", (f"{sym} {target} {'is done' if state == 'completed' else state}", style))

    def finished(self, result, engine):
        self.con.print()
        self.rule()
        style = {"finished": "bold green", "failed": "bold red"}.get(result, "bold yellow")
        self.line(" ", ({"finished": "Finished", "failed": "Failed"}.get(result, "Stopped"), style),
                  (" (rehearsal)", "yellow") if engine.rehearsal else "")
        self.status(engine)
        self.line((f"   Log: {self.log}\n", "dim"))

    # --- tasks ---

    @contextlib.contextmanager
    def working(self):
        """The footer, for as long as a task runs."""
        self.ended = False
        self._footer_on()
        try:
            yield
        finally:
            self._footer_off()

    @contextlib.contextmanager
    def paused(self):
        """No footer while the menu is open. The task runs on."""
        self._footer_off()
        self.menu = True
        try:
            yield
        finally:
            self.menu = False
            self._footer_on()

    def _footer_on(self):
        """Hides typing too: it would end up in the middle of the footer."""
        try:
            self.saved = termios.tcgetattr(sys.stdin)
            new = termios.tcgetattr(sys.stdin)
            new[3] &= ~(termios.ECHO | termios.ICANON)
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, new)
        except (termios.error, OSError, ValueError):
            self.saved = None
        self.drawn = 0.0
        # Drawn by progress() only; a drawing thread would have to handle a lost terminal too.
        self.live = Live(console=self.con, transient=True, auto_refresh=False)
        with contextlib.suppress(OSError):
            self.live.start()

    def _footer_off(self):
        if self.live:
            with contextlib.suppress(OSError):
                self.live.stop()
        self.live = None
        if self.saved is not None:
            with contextlib.suppress(termios.error, OSError):
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, self.saved)
            self.saved = None

    def task_ended(self):
        """Called from the task's thread: closes the menu, if one is open."""
        self.ended = True
        if self.menu and self.asking:
            signal.pthread_kill(threading.main_thread().ident, signal.SIGUSR1)

    def on_task_ended(self, *_):
        """The handler for that signal, in the main thread."""
        if self.menu and self.asking:
            raise TaskEnded

    def progress(self, engine, action: Action, last: str, seconds: float, killing: bool = False):
        if self.live is None or time.monotonic() - self.drawn < 0.09:
            return
        self.drawn = time.monotonic()
        limit = action.timeout
        right = clock(seconds) + (f" of {clock(limit)}" if limit else "")
        spin = SPIN[int(seconds * 10) % len(SPIN)]
        left = Text.assemble("  ", (spin, "cyan"), " ", (f"{action.title:<15} ", "bold"), last)
        counts = Text("  ")
        for state, word in (("completed", "done"), ("running", "running"), ("backing out", "backing out"), ("queued", "queued")):
            n = sum(s == state for s in engine.states.values())
            if n:
                counts.append(f"{SYMBOL[state][0]} {n} {word}  ", SYMBOL[state][1])
        if killing:
            counts.append("✘ told to end, waiting for it", "bold red")
        elif engine.stop_after:
            counts.append("■ stops when this task has ended", "yellow")
        else:
            counts.append("Ctrl-C: menu", "dim")
        with contextlib.suppress(OSError):
            self.live.update(Group(Text("─" * self.width, "dim"), self.row(left, right), counts), refresh=True)

    def task_done(self, action: Action, out, lines: list[str]):
        last = next((x for x in reversed(lines) if x.strip()), "")
        if out.ok:
            head = "" if action.show_output else last
            self.con.print(self.row(Text.assemble("  ", ("✔", "bold green"), f" {action.title:<15} ", head), clock(out.seconds)))
            if action.show_output and not self.quiet:
                self.block(lines)
        else:
            self.con.print(self.row(Text.assemble("  ", ("✘", "bold red"), f" {action.title:<15} ", out.text), clock(out.seconds)))
            if len(lines) > 15:
                self.block([f"({len(lines) - 15} earlier lines are in the log)"], "red")
            self.block(lines[-15:], "red")

    def would_run(self, action: Action, shown: str):
        self.con.print(self.row(Text.assemble("  ", ("·", "yellow"), f" {action.title:<15} ",
                                              ("would run: ", "yellow"), " ".join(shown.split())), "not run"))

    def kept(self, task):
        self.con.print(self.row(Text.assemble("  ", ("✔", "green"), f" {task.title:<15} ", ("kept from the first attempt", "dim")), "not run"))

    # --- gates ---

    def gate(self, gate):
        bar = BAR[gate.risk]
        self.con.print()
        if gate.queue:
            self.line("  ", ("┏━━ ", bar), (gate.title, "bold"))
            return
        badge = [(f" {gate.risk.upper()} RISK ", RISK_STYLE[gate.risk]), " "] if gate.badge else []
        self.line("  ", ("┏━━ ", bar), *badge, (gate.title, "bold"))
        for x in gate.body:
            self.line("  ", ("┃ ", bar), x)
        if gate.if_stopped:
            self.line("  ", ("┃", bar))
            self.line("  ", ("┃ ", bar), ("If you stop here: ", "dim"), gate.if_stopped)

    def answer(self, gate) -> str | None:
        """One line from the human; None if the terminal is gone."""
        bar = BAR[gate.risk]
        if gate.queue:
            hint = ["Enter to accept, or: ", ("2 1 3", "cyan"), " (new order) · ", ("move 3 1", "cyan"), " · ", ("drop 2", "cyan"), " · ", ("?", "cyan")]
        elif gate.want is None or (gate.options and not gate.want):
            hint = ["Enter to go on · "] if gate.want == "" else []
            hint += [x for o in gate.options for x in ((o, "cyan"), " · ")] + [("?", "cyan")]
        elif gate.want:
            hint = ["Type ", (gate.want, "bold"), " to go on, ", *[x for o in gate.options for x in ((o, "cyan"), f" {gate.options[o]}, ")], ("?", "cyan"), " for other commands"]
        else:
            hint = ["Enter to go on, ", ("?", "cyan"), " for other commands"]
        prompt = "  ┗━━ "
        if self.con.color_system and not self.con.no_color:
            prompt = f"\001\033[{ANSI[bar]}m\002{prompt}\001\033[0m\002"
        while True:
            try:
                self.line("  ", ("┃ ", bar), *hint)
                # Whatever was typed before the question was on screen isn't an answer to it.
                termios.tcflush(sys.stdin, termios.TCIFLUSH)
                self.asking = True
                if self.menu and self.ended:
                    raise TaskEnded
                return input(prompt).strip()
            except TaskEnded:
                self.asking = False
                print()
                self.say("The task has ended")
                raise
            except KeyboardInterrupt:
                print()
                self.warn("Nothing is running. To end the run, type stop")
                if gate.queue and "stop" not in gate.commands:
                    self.say("(after leaving this list with Enter)")
            except (EOFError, OSError, termios.error):
                return None
            finally:
                self.asking = False

    def queue(self, engine):
        for i, t in enumerate(engine.queue.todo, 1):
            note = engine.flow.target_notes.get(t)
            at = engine.progress_of(t)
            tasks = engine.flow.phase("each")
            start = f"   from {tasks[at].title}" if 0 < at < len(tasks) else ""
            text = ": ".join(x for x in ("last" if note and note.last else "", note.note if note else "") if x)
            self.line(f"  {i:>3}  ", (t, "bold"), (start, "cyan"), (f"   {text}", "dim"))
        if not engine.queue.todo:
            self.line(("       (empty)", "dim"))
        if engine.queue.dropped:
            self.line((f"       not in the queue: {', '.join(engine.queue.dropped)}", "dim"))

    def status(self, engine):
        for t, s in engine.states.items():
            sym, style = SYMBOL[s]
            self.line("   ", (sym, style), f" {t}  ", (s, "dim"))

    def plan(self, engine):
        """The whole flow, with a mark for what's done and where we are."""
        known = dict(engine.values)
        done = {**engine.tasks.get("", {}), **(engine.tasks.get(engine.target, {}) if engine.target else {})}
        if engine.target:
            known |= {"target": engine.target, "state_dir": str(engine.record.state_dir(engine.target))}
        look = {"passed": ("✔", "bold green"), "verified": ("✔", "yellow"), "shown": ("·", "yellow"), "running": ("⠹", "cyan"),
                "failed": ("✘", "bold red"), "killed": ("✘", "bold red"), "unknown": ("?", "bold yellow")}
        marks = {i: look[d["state"]] for i, d in done.items()}
        if engine.task and engine.task.id not in marks:
            marks[engine.task.id] = ("▶", "bold cyan")
        self.con.print()
        flow_plan(self.con, engine.flow, known, marks)
        self.con.print()

    def help(self, commands: dict[str, str]):
        for k, v in commands.items():
            self.line("     ", (f"{k:<14}", "cyan"), v)

    def command(self, text: str):
        self.line("     ", ("$ ", "dim"), text.replace("\n", "\n       ") or "(this isn't about one command)")

    def output(self, lines: list[str]):
        self.block(lines)
