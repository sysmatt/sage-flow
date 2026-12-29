#!/usr/bin/env python3
"""Throwaway mock-up of sage-flow's screen: a pretend upgrade of three routers.

Touches nothing: no network, no commands, no files, no log. Times are shortened.

    python3 sage-flow-mockup.py [--rehearse] [--fast] [--no-color]

router2's upgrade reports a failure although it worked: try "verify".
router3 comes back without one of its links: try "backout".
Ctrl-C during a task opens a menu.
"""
import argparse
import sys
import termios
import time

from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

try:
    import readline  # noqa: F401  (line editing at the prompts)
except ImportError:
    pass

ap = argparse.ArgumentParser(description="Mock-up of sage-flow. Touches nothing.")
ap.add_argument("--rehearse", action="store_true")
ap.add_argument("--fast", action="store_true", help="tasks take a quarter of the time")
ap.add_argument("--no-color", action="store_true")
args = ap.parse_args()
if not (sys.stdin.isatty() and sys.stdout.isatty()):
    sys.exit("sage-flow needs a terminal: a human always operates it.")

con = Console(no_color=args.no_color or None, highlight=False)
W = min(con.width, 100)
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
LOG = "~/.local/state/sage/flow/runs/20261229-141502-mikrotik-upgrade/"
RISK = {"zero": "green", "low": "cyan", "medium": "yellow", "high": "bold red", "extreme": "bold white on red"}
WANT = {"low": "", "medium": "yes", "high": "YES"}
SYM = {"queued": ("◌", "dim"), "running": ("⠹", "cyan"), "completed": ("✔", "bold green"),
       "failed": ("✘", "bold red"), "skipped": ("○", "yellow"), "stopped": ("■", "yellow"),
       "dropped": ("○", "dim"), "backed out": ("↩", "yellow")}
NOTES = {"router3": "last: the jump host's own connection goes through it"}
FQDN = "{}.example.net"

state = {"router1": "queued", "router2": "queued", "router3": "queued"}
queue = list(state)
last_output = ["(nothing has run yet)"]
stop_after = False


class Stop(Exception):
    pass


class Skip(Exception):
    pass


# --- the pretend tasks: (seconds, line) pairs, then pass or fail ---

def versions(t, after=False):
    now, res = ("7.25.3", "up to date") if after else ("7.24.4", "upgrade waiting")
    return [f"{'ROUTER':<10}{'ROUTEROS':<11}{'NEWEST':<10}{'FIRMWARE':<11}{'UPTIME':<10}RESULT",
            f"{t:<10}{now:<11}{'7.25.3':<10}{now:<11}{'2m' if after else '11w6d':<10}{res}"]


def tests(t, lost=False):
    ports = "FAIL ports       gone: ether3; 2 with a link: ether1, ether5" if lost else \
            "ok   ports       3 with a link: ether1, ether3, ether5"
    return ["ok   tunnel      both ways answer", "ok   wireguard   peer1: handshake 14s ago",
            "ok   dns         resolves", ports, "ok   devices     8 answer the router's ping"]


def chain(t):
    lost = t == "router3"
    up = [(0, "saving the current settings"), (1.5, "downloading RouterOS 7.25.3"),
          (3, "installing, the router reboots"), (4.5, "waiting for the router to come back"),
          (8, "it's back; waiting for the firmware to be written")]
    if t == "router2":
        up += [(10, "second reboot, for the firmware"),
               (11, "ERROR: Received SSH_MSG_DISCONNECT: 11:shutdown/reboot")]
    else:
        up += [(10, "second reboot, for the firmware"), (12, "RouterOS 7.25.3, firmware 7.25.3")]
    wait = "waiting for: ports: gone: ether3" if lost else "waiting for: tunnel: no answer yet"
    return [
        dict(title="Versions", risk="zero", rehearse="run", secs=2, show=versions(t),
             lines=[(0, "asking the router")], cmd="./ap playbooks/mikrotik_status.yml --limit " + t),
        dict(title="Tests before", risk="zero", rehearse="run", secs=3, tail="Everything passed after 3s",
             lines=[(0, "first round of tests still running")] + [(1, x) for x in tests(t)],
             cmd=f"./ap playbooks/mikrotik_check.yml --limit {t} -e save_baseline=.../{t}/baseline.json"),
        dict(title="Backup", risk="zero", secs=2.5, lines=[(0, "export"), (1.2, "binary backup, encrypted")],
             tail="stored in the repo", cmd=f"./ap playbooks/mikrotik_backup.yml --limit {t}"),
        dict(title="Upgrade", risk="high", secs=13 if t != "router2" else 11.5, limit="20:00", lines=up,
             fail=t == "router2", change=True, tail="RouterOS 7.25.3, firmware 7.25.3",
             ask=["Installs the newest RouterOS (see Versions above) and reboots twice.",
                  "The router's network goes down, and everything behind it."],
             if_stopped="the router is backed up, nothing else was changed.",
             cmd="./ap playbooks/mikrotik_upgrade_one.yml --limit " + t,
             alt=dict(title="Plain reboot", risk="medium", secs=6, limit="20:00", tail="back after 48s",
                      lines=[(0, "rebooting"), (1.5, "waiting for the router to come back")],
                      ask=["In place of the upgrade: a plain reboot.", "The router's network goes down for a minute."],
                      if_stopped="nothing was changed.", cmd="./ap playbooks/mikrotik_reboot_one.yml --limit " + t)),
        dict(title="Versions after", risk="zero", secs=2, lines=[(0, "asking the router")],
             tail="RouterOS 7.25.3, firmware 7.25.3: current",
             cmd=f"./ap playbooks/mikrotik_status.yml --limit {t} -e require_current=true"),
        dict(title="Tests after", risk="zero", rehearse="run", secs=5, limit="12:00",
             fail=lost and not args.rehearse,
             lines=[(0, "first round of tests still running"), (1.5, wait)] + [(4.5, x) for x in tests(t, lost and not args.rehearse)],
             tail="Everything that worked before works again",
             cmd=f"./ap playbooks/mikrotik_check.yml --limit {t} -e baseline=.../{t}/baseline.json"),
    ]


def backout_for(t):
    return dict(title="Put RouterOS 7.24.4 back", risk="extreme", confirm=FQDN.format(t), secs=7, limit="20:00",
                lines=[(0, "uploading RouterOS 7.24.4"), (2, "downgrading, the router reboots"),
                       (4, "waiting for the router to come back"), (6, "restoring the settings from the backup")],
                tail="RouterOS 7.24.4, settings restored", cmd="./ap playbooks/mikrotik_downgrade_one.yml --limit " + t,
                ask=["We're leaving the normal path: this undoes the upgrade.",
                     "Installs the old RouterOS and restores the backup taken before."],
                if_stopped="the router stays on 7.25.3, with ether3 down.")


# --- drawing ---

def clock(s):
    return f"{int(s) // 60}:{int(s) % 60:02d}"


def row(left, right):
    g = Table.grid(expand=False, padding=0)
    g.add_column(width=W - 16, no_wrap=True, overflow="ellipsis")
    g.add_column(width=15, justify="right", no_wrap=True)
    g.add_row(left, Text(right, "dim"))
    return g


def footer(title, line, secs, limit, n):
    counts = Text("  ")
    for st in ("completed", "failed", "running", "queued"):
        k = sum(1 for s in state.values() if s == st)
        if k:
            sym, style = SYM[st]
            counts.append(f"{sym} {k} {'done' if st == 'completed' else st}  ", style)
    counts.append("   Ctrl-C: menu", "dim")
    left = Text.assemble("  ", (SPIN[n % len(SPIN)], "cyan"), " ", (f"{title:<15} ", "bold"), (line, "default"))
    return Group(Rule(style="dim"), row(left, clock(secs) + (f" of {limit}" if limit else "")), counts)


def done_line(sym, style, title, text, secs):
    con.print(row(Text.assemble("  ", (sym, style), f" {title:<15} ", (text, "default")), clock(secs)))


def header(t, n, total):
    mode = Text(" REHEARSAL ", "black on yellow") if args.rehearse else Text(" REAL RUN ", "bold white on red")
    con.print()
    con.print(Rule(style="dim"))
    con.print(Text.assemble(" ", ("mikrotik-upgrade", "bold"), "  ", mode, "  ", (f"target {n} of {total}: ", "dim"), (t, "bold cyan")))
    con.print()


def show_queue():
    for i, t in enumerate(queue, 1):
        con.print(f"   [bold]{i}[/]  {t}" + (f"   [dim]{NOTES[t]}[/]" if t in NOTES else ""))
    if not queue:
        con.print("   [dim](empty)[/]")
    gone = [t for t, s in state.items() if s == "dropped"]
    if gone:
        con.print(f"   [dim]dropped: {', '.join(gone)} (restore brings one back)[/]")


def show_status():
    for t, s in state.items():
        con.print(f"   [{SYM[s][1]}]{SYM[s][0]}[/] {t}  [dim]{s}[/]")


# --- gates ---

HELP = {
    "list": "the targets still to do", "reorder": "change their order",
    "drop N": "take one out of the queue", "restore NAME": "put a dropped one back",
    "skip": "leave this target, go to the next", "stop": "end the run here; it can be resumed",
    "status": "every target so far", "show": "the exact command of this task",
    "output": "full output of the last task", "note TEXT": "put a remark in the log",
}


def ask_line(style):
    """One line from the human. Anything typed before the prompt is thrown away."""
    termios.tcflush(sys.stdin, termios.TCIFLUSH)
    p = "  ┗━━ "
    if con.is_terminal and not con.no_color:
        code = {"red": 31, "yellow": 33, "cyan": 36, "green": 32}.get(style.split()[-1], 31)
        p = f"\001\033[{code}m\002{p}\001\033[0m\002"
    try:
        return input(p).strip()
    except KeyboardInterrupt:
        print("^C")
        return "\0"
    except EOFError:
        print()
        return "stop"


def queue_command(ans):
    """Handle list/drop/restore/move/new order. False if it isn't one."""
    words = ans.replace(",", " ").split()
    if not words:
        return False
    cmd, rest = words[0], words[1:]

    def pick(w):
        if w.isdigit() and 1 <= int(w) <= len(queue):
            return queue[int(w) - 1]
        return w if w in queue else None

    if cmd == "list" and not rest:
        show_queue()
        return True
    if cmd == "drop":
        got = [pick(w) for w in rest]
        if not got or None in got:
            con.print("   [yellow]▲[/] drop which one? e.g. [cyan]drop 2[/] or [cyan]drop router2[/]")
            return True
        for t in dict.fromkeys(got):
            queue.remove(t)
            state[t] = "dropped"
    elif cmd == "restore":
        if len(rest) != 1 or state.get(rest[0]) != "dropped":
            con.print("   [yellow]▲[/] restore which one? Only a dropped target can come back; none can be added")
            return True
        state[rest[0]] = "queued"
        queue.append(rest[0])
    elif cmd == "move" and len(rest) == 2 and pick(rest[0]) and rest[1].isdigit():
        t = pick(rest[0])
        queue.remove(t)
        queue.insert(max(0, int(rest[1]) - 1), t)
    elif all(w.isdigit() for w in words) and sorted(map(int, words)) == list(range(1, len(queue) + 1)):
        queue[:] = [queue[int(w) - 1] for w in words]
    else:
        return False
    show_queue()
    if "router3" in queue and queue[-1] != "router3":
        con.print("   [yellow]▲ router3 should be last:[/] the jump host's own connection goes through it. Your call.")
    return True


def queue_gate(first):
    con.print("  [cyan]┏━━[/] [bold]" + ("Queue" if first else "Reorder the remaining targets") + "[/]")
    show_queue()
    hint = "Enter to accept, or: [cyan]3 1 2[/] (new order) · [cyan]move 3 1[/] · [cyan]drop 2[/] · [cyan]restore NAME[/]" + (" · [cyan]stop[/]" if first else "")
    while True:
        con.print(f"  [cyan]┃[/] {hint}")
        ans = ask_line("cyan")
        if ans == "":
            return
        if ans == "stop" and first:
            raise Stop
        if not queue_command(ans):
            con.print("   [yellow]▲[/] That's not an order or a command. For a new order, name every number once.")


def gate(title, risk, body=(), if_stopped="", confirm=None, extra=None, need_answer=False, cmd="", skip=True, queue_matters=False):
    """Ask until there's a real answer. Returns "go" or one of extra's commands."""
    extra = extra or {}
    c = RISK[risk]
    bar = "red" if risk == "extreme" else c.split()[-1]
    want = confirm if risk == "extreme" else WANT[risk]
    label = "" if need_answer else f"[{c}] {risk.upper()} RISK [/] "
    con.print()
    con.print(f"  [{bar}]┏━━[/] {label}[bold]{escape(title)}[/]")
    for x in body:
        con.print(f"  [{bar}]┃[/] {x}")
    if if_stopped:
        con.print(f"  [{bar}]┃[/]")
        con.print(f"  [{bar}]┃[/] [dim]If you stop here:[/] {if_stopped}")
    if need_answer:
        hint = " · ".join(f"[cyan]{k}[/]" for k in extra) + " · [cyan]?[/]"
    elif want == "":
        hint = "Enter to go on, [cyan]?[/] for other commands"
    else:
        hint = f"Type [bold]{want}[/] to go on, [cyan]?[/] for other commands"
    while True:
        con.print(f"  [{bar}]┃[/] {hint}")
        ans = ask_line(bar)
        if ans == want and not need_answer:
            return "go"
        if ans in extra:
            return ans
        if ans == "?":
            h = {k: v for k, v in HELP.items() if (k != "skip" or skip) and (k != "show" or cmd)}
            for k, v in {**extra, **h}.items():
                con.print(f"     [cyan]{k:<14}[/]{v}")
        elif ans == "stop":
            raise Stop
        elif ans == "skip" and skip:
            raise Skip
        elif ans == "reorder":
            queue_gate(False)
            if queue_matters:
                return "again"
        elif ans == "status":
            show_status()
        elif ans == "show" and cmd:
            con.print(f"     [dim]$[/] {escape(cmd)}")
        elif ans == "output":
            for x in last_output:
                con.print(f"     [dim]│[/] {escape(x)}")
        elif ans.startswith("note "):
            con.print("     [dim]noted in the log[/]")
        elif queue_command(ans):
            if queue_matters and ans != "list":
                return "again"
        elif ans == "\0":
            con.print("   [yellow]▲[/] Nothing is running. Type [cyan]stop[/] to end the run")
        elif ans == "":
            con.print("   [yellow]▲[/] Enter alone isn't enough here")
        else:
            con.print(f"   [yellow]▲[/] '{escape(ans)}' isn't an answer here, nothing was done")


# --- running ---

def interrupt_menu(title):
    global stop_after
    ans = gate(f"{title} is still running", "low", need_answer=True, skip=False,
               body=["It carries on while this menu is open."],
               extra={"wait": "close this menu", "stop after": "let this task finish, then stop",
                      "kill": "end the task now, which can leave the target half done"})
    if ans == "stop after":
        stop_after = True
        con.print("   Will stop when this task is done")
    if ans == "kill":
        try:
            sure = gate(f"Kill {title}?", "medium", body=["The target may be left half done."], skip=False,
                        extra={"wait": "don't kill it"}) == "go"
        except Stop:
            stop_after, sure = True, False
        if sure:
            raise InterruptedError


def run(task):
    """Pretend to run a task. True if it passed."""
    global last_output, stop_after
    speed = 4 if args.fast else 1
    start, n, killed = time.monotonic(), 0, False
    while True:
        try:
            with Live(console=con, transient=True, refresh_per_second=12) as live:
                while (secs := (time.monotonic() - start) * speed) < task["secs"]:
                    line = [x for at, x in task["lines"] if at <= secs][-1]
                    live.update(footer(task["title"], line, secs, task.get("limit"), n))
                    n += 1
                    time.sleep(0.08)
            break
        except KeyboardInterrupt:
            try:
                interrupt_menu(task["title"])
            except Stop:
                stop_after = True
                con.print("   Will stop when this task is done")
            except InterruptedError:
                killed = True
                break
    secs = min((time.monotonic() - start) * speed, task["secs"])
    last_output = [x for at, x in task["lines"] if at <= secs] + task.get("show", [])
    ok = not task.get("fail") and not killed
    if ok:
        done_line("✔", "bold green", task["title"], task.get("tail", ""), secs)
        for x in task.get("show", []):
            con.print(f"    [dim]│[/] {escape(x)}")
        last_output += [task["tail"]] if task.get("tail") else []
    else:
        done_line("✘", "bold red", task["title"], "killed" if killed else "failed, exit code 2", secs)
        for x in last_output[-6:]:
            con.print(f"    [red]│[/] {escape(x)}")
    return ok


def do_backout(t):
    """True if it was confirmed and run."""
    b = backout_for(t)
    if gate("Backout: " + b["title"], "extreme", b["ask"], b["if_stopped"], confirm=b["confirm"], cmd=b["cmd"],
            skip=False, extra={"back": "don't back out, return to the choices"}) == "back":
        return False
    state[t] = "backed out" if run(b) else "failed"
    return True


def failure(t, tasks, i, changed):
    """The gate after a failure. Returns the index to go on from, or None."""
    task = tasks[i]
    while True:
        extra = {"retry": "run it again"}
        body = ["Done so far: " + ", ".join(x["title"] for x in tasks[:i]) + "."]
        if task.get("change"):
            extra["verify"] = "it may have worked anyway: run the checks that follow"
            body.append("A change that reports a failure may still have worked. [cyan]verify[/] asks the router itself.")
        if changed:
            extra["backout"] = "put RouterOS 7.24.4 back (asks first)"
            body.append("Backout available: put RouterOS 7.24.4 back.")
        extra["skip"] = "give up on this target, go to the next"
        extra["stop"] = "end the run here; it can be resumed"
        body.append(f"[dim]Log: {LOG}log.txt[/]")
        ans = gate(f"{task['title']} failed on {t}", "high", body, need_answer=True, extra=extra, cmd=task["cmd"])
        if ans == "stop":
            state[t] = "failed"
            raise Stop
        if ans == "skip":
            if gate(f"Leave {t} as failed?", "medium", skip=False, extra={"back": "to the choices"}) == "go":
                state[t] = "failed"
                return None
        elif ans == "retry":
            if run({**task, "fail": task.get("fail") and not task.get("change")}):
                return i + 1
        elif ans == "verify":
            j = i + 1
            while j < len(tasks) and tasks[j]["risk"] == "zero" and run(tasks[j]):
                j += 1
            if j < len(tasks) and tasks[j]["risk"] == "zero":
                con.print("   [red]✘[/] Not verified")
                continue
            if gate(f"{task['title']} reported a failure, but every check after it passed", "medium",
                    ["Going on records it as failed but verified."], skip=False,
                    extra={"back": "to the choices"}) == "go":
                return j
        elif ans == "backout":
            if do_backout(t):
                return None


def one_target(t):
    global stop_after
    tasks, i, changed = chain(t), 0, False
    while i < len(tasks):
        task = tasks[i]
        if args.rehearse and task.get("alt"):
            task = task["alt"]
        elif args.rehearse and task.get("rehearse") != "run":
            done_line("·", "yellow", task["title"], "would run: " + task["cmd"], 0)
            i += 1
            continue
        if task["risk"] != "zero":
            gate(f"{task['title']} {t}", task["risk"], task["ask"], task["if_stopped"], cmd=task["cmd"])
        changed = changed or bool(task.get("change"))
        if run(task):
            i += 1
        else:
            i = failure(t, tasks, i, changed)
            if i is None:
                return
        if stop_after and i < len(tasks):
            stop_after = False
            if changed and gate(f"Stopping partway through {t}", "high", ["The upgrade has already run on this target."],
                                need_answer=True, skip=False,
                                extra={"leave": "stop and leave it as it is", "backout": "put RouterOS 7.24.4 back (asks first)"}) == "backout":
                do_backout(t)
            raise Stop
    state[t] = "completed"
    con.print(f"  [bold green]✔ {t} is done[/]")


def main():
    con.print()
    con.print("[dim] Mock-up: nothing real happens, and nothing is logged.[/]")
    con.print(Text.assemble(" ", ("sage-flow", "bold cyan"), "  ", ("mikrotik-upgrade", "bold"),
                            "  Upgrade RouterOS and firmware, one router at a time"))
    con.print(f" [dim]Log: {LOG}[/]\n")
    t = None
    try:
        queue_gate(True)
        first = True
        while queue:
            if not first:
                # Asked again after any change to the queue: Enter has to mean the target it names.
                while queue and gate(f"Next: {queue[0]}", "low", ["Still to do: " + ", ".join(queue)],
                                     skip=False, queue_matters=True) == "again":
                    pass
                if not queue:
                    break
            first = False
            t = queue.pop(0)
            state[t] = "running"
            finished = sum(s in ("completed", "failed", "skipped", "backed out") for s in state.values())
            header(t, finished + 1, finished + 1 + len(queue))
            try:
                one_target(t)
            except Skip:
                state[t] = "skipped"
                con.print(f"  [yellow]○ {t} skipped[/]")
            t = None
            if stop_after and queue:
                raise Stop
        verdict = "Finished"
    except Stop:
        if t and state[t] == "running":
            state[t] = "stopped"
        verdict = "Stopped"
    con.print()
    con.print(Rule(style="dim"))
    con.print(f" [bold]{verdict}[/]")
    show_status()
    if any(s in ("queued", "failed", "stopped", "skipped", "backed out") for s in state.values()):
        con.print("\n   To continue later: [cyan]sage-flow resume[/]")
    con.print(f"   [dim]Log: {LOG}[/]\n")


main()
