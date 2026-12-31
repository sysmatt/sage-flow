"""The screen of a run: a scrolling terminal with a live footer while a task runs."""
from __future__ import annotations

import contextlib
import os
import select
import signal
import sys
import termios
import threading
import time
import tty

from rich.cells import cell_len
from rich.console import Console, Group
from rich.live import Live
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from sage_flow.engine import TaskEnded
from sage_flow.model import Action
from sage_flow.screen import RISK_STYLE, flow_plan, problems, show_diff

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
MENU_KEY = b"\x1d"          # Ctrl-], as in telnet and virsh
END_OF_INPUT = b"\x04"      # Ctrl-D
BLINKING, USUAL = b"\x1b[1 q", b"\x1b[0 q"      # the cursor: a blinking block, and what the terminal is set to


def clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


class Terminal:
    def __init__(self, con: Console, quiet: bool = False, verbose: bool = False):
        self.con, self.quiet, self.verbose = con, quiet, verbose
        self.bar = "cyan"          # the color of the last question's frame
        self.owner = None          # an interactive one that has the terminal right now
        self.held = bytearray()      # what it printed while a menu was open
        self.at_start = True         # its last output ended a line
        self.gone = False            # nobody can type any more
        self.told = 0.0              # when the command was last told so
        self.writing = threading.Lock()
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
        self.gone = True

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
        if engine.parent:
            self.line((f" Part of {engine.parent}", "dim"))
        self.line((f" Log: {engine.record.dir / 'log.txt'}\n", "dim"))

    def back(self, engine):
        """Another flow is over, and this one goes on."""
        self.line(" Back in ", (engine.flow.name, "bold"), (f": {engine.target}" if engine.target else "", "bold cyan"), "\n")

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
        self.status(engine, short=True)
        self.line((f"   Log: {engine.record.dir / 'log.txt'}\n", "dim"))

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
        with self.writing:
            self.menu = True
        self._raw_off() if self.owner else self._footer_off()
        try:
            yield
        finally:
            if self.owner:
                self._raw_on()
            else:
                self._footer_on()
            with self.writing:
                self.menu = False
                self._write(bytes(self.held))
                self.held.clear()

    # --- a command that has the terminal ---

    @contextlib.contextmanager
    def handed_over(self, command):
        self.line("  ", ("┄┄ ", "cyan"), "The command has the terminal now. ", ("Ctrl-]", "cyan"), " opens the menu")
        self.ended, self.at_start, self.owner = False, True, command
        self._raw_on()
        try:
            yield
        finally:
            self._raw_off()
            self.owner = None

    def _raw_on(self):
        """Every key goes to the command, Ctrl-C too."""
        try:
            self.saved = termios.tcgetattr(sys.stdin)
            tty.setraw(sys.stdin, termios.TCSAFLUSH)
        except (termios.error, OSError, ValueError):
            self.saved = None

    def _raw_off(self):
        """It may have ended, or been interrupted, in the middle of a line or in color."""
        with self.writing:
            self._write((b"" if self.at_start else b"\r\n") + (b"" if self.con.no_color else b"\x1b[0m\x1b[?25h"))
            self.at_start = True
        if self.saved is not None:
            with contextlib.suppress(termios.error, OSError):
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, self.saved)
            self.saved = None

    def direct(self, data: bytes):
        """What the command prints, from its own thread."""
        with self.writing:
            if self.menu:
                self.held += data
            else:
                self._write(data)
                self.at_start = data.endswith(b"\n")

    def _write(self, data: bytes):
        with contextlib.suppress(OSError, ValueError):
            self.con.file.flush()
            fd = self.con.file.fileno()
            while data:
                data = data[os.write(fd, data):]

    def relay(self, command) -> bool:
        """Pass on what's typed, for a tenth of a second. True if the menu was asked for."""
        with contextlib.suppress(OSError):
            command.resize(*os.get_terminal_size(sys.stdin.fileno()))
        if self.gone:
            # Hidden behind a lost connection it could wait for an answer forever.
            time.sleep(0.1)
            if time.monotonic() - self.told > 1:
                self.told = time.monotonic()
                command.send(END_OF_INPUT)
            return False
        data = b""
        try:
            if select.select([sys.stdin], [], [], 0.1)[0]:
                data = os.read(sys.stdin.fileno(), 4096)
                self.gone = not data
        except OSError:
            self.gone = True
        keys, menu, _ = data.partition(MENU_KEY)
        command.send(keys)
        return bool(menu)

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

    def scrolls(self, action: Action) -> bool:
        """Whether its output goes on screen while it runs."""
        return ((action.scroll or self.verbose) and not self.quiet
                and action.run is not None and not action.interactive and not action.sensitive)

    def scroll_start(self, action: Action):
        self.line("  ", ("▸", "cyan"), " ", (action.title, "bold"))

    def scroll(self, lines: list[str]):
        """Above the footer, one row for each line. The log has all of a long one."""
        for x in lines:
            with contextlib.suppress(OSError):
                self.con.print(Text.assemble("    ", ("│", "cyan"), " ", (x, "dim")), no_wrap=True, overflow="ellipsis", crop=True)

    def task_done(self, action: Action, out, lines: list[str]):
        last = next((x for x in reversed(lines) if x.strip()), "")
        if out.ok:
            head = "" if action.show_output else last
            self.con.print(self.row(Text.assemble("  ", ("✔", "bold green"), f" {action.title:<15} ", head), clock(out.seconds)))
            if action.show_output and not self.quiet and not self.scrolls(action):
                self.block(lines)
        elif out.stop:       # by the human, so nothing went wrong
            self.con.print(self.row(Text.assemble("  ", ("■", "yellow"), f" {action.title:<15} ", out.text), clock(out.seconds)))
        else:
            self.con.print(self.row(Text.assemble("  ", ("✘", "bold red"), f" {action.title:<15} ", out.text), clock(out.seconds)))
            if self.scrolls(action):
                return          # it's right above
            if len(lines) > 15:
                self.block([f"({len(lines) - 15} earlier lines are in the log)"], "red")
            self.block(lines[-15:], "red")

    def instructions(self, action: Action):
        """Something for the human to do. It goes on by itself when it's done."""
        self.line("\n  ", ("┏━━ ", "cyan"), ("By hand: ", "cyan"), (action.title, "bold"))
        for x in [*action.ask.splitlines(), *action.manual.splitlines()]:
            self.line("  ", ("┃ ", "cyan"), x)
        self.line("  ", ("┗━━ ", "cyan"), ("Goes on by itself when it's done", "dim"))

    def diff(self, lines: list[str]):
        show_diff(self.con, lines)

    def problems(self, loaded):
        problems(self.con, loaded)

    def would_run(self, action: Action, shown: str):
        self.con.print(self.row(Text.assemble("  ", ("·", "yellow"), f" {action.title:<15} ",
                                              ("would run: " if action.run is not None else "would do: ", "yellow"), " ".join(shown.split())), "not run"))

    def kept(self, task):
        self.con.print(self.row(Text.assemble("  ", ("✔", "green"), f" {task.title:<15} ", ("kept from the first attempt", "dim")), "not run"))

    # --- gates ---

    def framed(self, *parts):
        self.line("  ", ("┃ ", self.bar), *parts)

    def notes(self, notes, indent: int = 0):
        """Wrapped within the frame. The file stays in one piece, to be copied."""
        pad = " " * indent
        for note in notes:
            for n, x in enumerate(Text(note.text).wrap(self.con, max(self.width - indent - 6, 20))):
                x.rstrip()
                self.framed(pad, ("• " if n == 0 else "  ", "yellow"), x)
            if note.source:
                self.framed(pad, "  ", (f"> {note.source}", "dim"))

    def gate(self, gate):
        bar = self.bar = BAR[gate.risk]
        self.con.print()
        if gate.queue:
            self.line("  ", ("┏━━ ", bar), (gate.title, "bold"))
            return
        badge = [(f" {gate.risk.upper()} RISK ", RISK_STYLE[gate.risk]), " "] if gate.badge else []
        self.line("  ", ("┏━━ ", bar), *badge, (gate.title, "bold"))
        self.notes(gate.notes)
        for x in gate.body:
            self.framed(x)
        if gate.if_stopped:
            self.framed()
            self.framed(("If you stop here: ", "dim"), gate.if_stopped)

    def answer(self, gate) -> str | None:
        """One line from the human; None if the terminal is gone."""
        bar = self.bar = BAR[gate.risk]
        if gate.pick > 1:
            hint = ["Type ", (gate.want, "bold")] if gate.want else ["Hit Enter"]
            hint += [" to start, or a " if gate.queue else " to go on, or a ", ("number or name", "cyan"),
                     " to do that one now · " if gate.queue else " to do another · ",
                     *([("drop 2", "cyan")] if gate.queue else [("list", "cyan"), " · ", ("stop", "cyan")]), " · ", ("?", "cyan")]
        elif gate.queue:
            hint = ["Hit Enter to accept, or: ", ("2 1 3", "cyan"), " (new order) · ", ("move 3 1", "cyan"), " · ", ("drop 2", "cyan"), " · ", ("?", "cyan")]
        elif gate.by_hand:
            hint = ["Type ", (gate.want, "bold")] if gate.want else ["Hit Enter"]
            hint += [" when it's done, or ", "" if gate.want else "type ", ('"problem"', "cyan"), " for more options"]
        elif gate.want is None or (gate.options and not gate.want):
            hint = ["Hit Enter to go on, or: "] if gate.want == "" else []
            hint += [x for o in gate.options for x in ((o, "cyan"), " · ")] + [("?", "cyan")]
        elif gate.want:
            hint = ["Type ", (gate.want, "bold"), " to go on, ", *[x for o in gate.options for x in ((o, "cyan"), f" {gate.options[o]}, ")],
                    'or "', ("?", "cyan"), '" for other commands']
        else:
            hint = ['Hit Enter to go on, or type "', ("?", "cyan"), '" for other commands']
        prompt = "  ┗━━ ▶ "
        colored = self.con.color_system and not self.con.no_color
        if colored:
            # \001 and \002 keep readline from counting the codes between them.
            prompt = f"  \001\033[{ANSI[bar]}m\002┗━━ \001\033[1;5m\002▶\001\033[0m\002 "
        while True:
            shown = False
            try:
                self.line("  ", ("┃ ", bar), *hint)
                # Whatever was typed before the question was on screen isn't an answer to it.
                termios.tcflush(sys.stdin, termios.TCIFLUSH)
                self.asking = True
                self._cursor(BLINKING if colored else b"")
                if self.menu and self.ended:
                    raise TaskEnded
                shown = True
                ans = input(prompt)
                self._steady(bar, ans, colored)
                return ans.strip()
            except TaskEnded:
                self.asking = False
                print()
                self._steady(bar, readline.get_line_buffer() if readline else "", colored and shown)
                self.say("The task has ended")
                raise
            except KeyboardInterrupt:
                print()
                self._steady(bar, readline.get_line_buffer() if readline else "", colored and shown)
                self.warn("Nothing is running. To end the run, type stop")
                if gate.queue and "stop" not in gate.commands:
                    self.say("(after leaving this list with Enter)")
            except (EOFError, OSError, termios.error):
                return None
            finally:
                self.asking = False
                self._cursor(USUAL if colored else b"")

    def _steady(self, bar: str, typed: str, colored: bool):
        """The question is answered: draw its triangle again, without the blinking. The cursor is on the line below."""
        rows, rest = divmod(len("  ┗━━ ▶ ") + cell_len(typed), self.con.width)
        if colored and rest:        # an answer that just fills a row: no telling where the cursor went
            up = rows + 1
            self._write(f"\033[{up}A\r\033[6C\033[1;{ANSI[bar]}m▶\033[0m\033[{up}B\r".encode())

    def _cursor(self, shape: bytes):
        """The text console doesn't know these, and its cursor blinks anyway."""
        if os.environ.get("TERM") != "linux":
            self._write(shape)

    def queue(self, engine):
        for i, t in enumerate(engine.queue.todo, 1):
            at = engine.progress_of(t)
            tasks = engine.flow.phase("each")
            start = f"   from {tasks[at].title}" if 0 < at < len(tasks) else ""
            self.framed(f"{i:>3}  ", (t, "bold"), (start, "cyan"))
            self.notes(engine.flow.notes_for(t), 5)
        if not engine.queue.todo:
            self.framed(("     (empty)", "dim"))
        if engine.queue.dropped:
            self.framed((f"     not in the queue: {', '.join(engine.queue.dropped)}", "dim"))
        self.framed()

    def status(self, engine, short: bool = False):
        """Every target. In short: only a number for those that weren't touched, if they're many."""
        states = engine.states
        many = [x for x in ("queued", "dropped") if short and list(states.values()).count(x) > 3]
        for t, s in states.items():
            if s not in many:
                sym, style = SYMBOL[s]
                self.line("   ", (sym, style), f" {t}  ", (s, "dim"))
        for s in many:
            sym, style = SYMBOL[s]
            self.line("   ", (sym, style), f" {list(states.values()).count(s)} {'still queued' if s == 'queued' else s}")

    def plan(self, engine):
        """The whole flow, with a mark for what's done and where we are."""
        known = dict(engine.values)
        done = {**engine.tasks.get("", {}), **(engine.tasks.get(engine.target, {}) if engine.target else {})}
        if engine.target:
            known |= {"target": engine.target, "state_dir": str(engine.record.state_dir(engine.target))}
        look = {"passed": ("✔", "bold green"), "verified": ("✔", "yellow"), "shown": ("·", "yellow"), "running": ("⠹", "cyan"),
                "failed": ("✘", "bold red"), "killed": ("✘", "bold red"), "unknown": ("?", "bold yellow"), "stopped": ("■", "yellow")}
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
        self.line("     ", text.replace("\n", "\n     ") or "(this isn't about one command)")

    def output(self, lines: list[str]):
        self.block(lines)
