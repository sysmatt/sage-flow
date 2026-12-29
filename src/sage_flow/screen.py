"""Everything that draws. The look comes from docs/mockup.py."""
from __future__ import annotations

import shlex

from rich.console import Console
from rich.table import Table
from rich.text import Text

from sage_flow.catalog import Catalog
from sage_flow.loader import Loaded
from sage_flow.model import ANSWERS, Action, Flow, Task
from sage_flow.template import render, render_command

RISK_STYLE = {"zero": "green", "low": "cyan", "medium": "yellow", "high": "bold red",
              "extreme": "bold white on red"}


def console(no_color: bool = False, stderr: bool = False) -> Console:
    """Rich honors NO_COLOR and drops the escapes by itself when piped."""
    return Console(no_color=True if no_color else None, highlight=False, stderr=stderr, soft_wrap=True)


def command_text(command: list[str] | str) -> str:
    return command.rstrip() if isinstance(command, str) else shlex.join(command)


def problems(con: Console, loaded: Loaded) -> None:
    for p in loaded.problems:
        sym, style = ("▲", "yellow") if p.warning else ("✘", "bold red")
        con.print(Text.assemble("  ", (sym, style), " ", (p.where + ": " if p.where else "", "bold"), p.text))


def verdict(con: Console, loaded: Loaded, quiet: bool = False) -> None:
    if quiet and not loaded.problems:
        return
    bad, meh = len(loaded.errors), len(loaded.warnings)
    count = ", ".join(f"{n} {word}{'s' if n > 1 else ''}" for n, word in ((bad, "error"), (meh, "warning")) if n)
    sym, style = ("✘", "bold red") if bad else ("▲", "yellow") if meh else ("✔", "bold green")
    con.print(Text.assemble((sym, style), " ", (str(loaded.path), "bold"), "  ", (count or "ok", style)))
    problems(con, loaded)


def catalog(con: Console, cat: Catalog) -> None:
    table = Table(box=None, padding=(0, 2, 0, 0), show_header=True, header_style="dim", pad_edge=False)
    for col in ("", "FLOW", "TARGETS", "DESCRIPTION"):
        table.add_column(col, overflow="fold")
    for e in sorted(cat.entries, key=cat.name_of):
        name = cat.name_of(e)
        if len(cat.twins(name)) > 1:
            table.add_row(Text("▲", "yellow"), Text(name, "bold"), "", Text(f"name used twice: {e.path}", "yellow"))
        elif e.flow is None:
            table.add_row(Text("✘", "bold red"), Text(name, "bold"), "", Text(f"has errors: sage-flow check {e.path}", "red"))
        else:
            table.add_row(Text("●", "green"), Text(name, "bold"), Text(targets_text(e.flow)), Text(e.flow.description))
    con.print(table, soft_wrap=False)


def targets_text(flow: Flow) -> str:
    if flow.group:
        return f"group {flow.group}"
    if flow.targets:
        return ", ".join(flow.targets) if len(flow.targets) < 4 else f"{len(flow.targets)} targets"
    return "given when run" if flow.uses_target else "none"


def flow_plan(con: Console, flow: Flow) -> None:
    con.print(Text.assemble((flow.name, "bold cyan"), "  ", flow.description))
    rows = [("File", str(flow.path)), ("Runs in", str(flow.workdir)), ("Targets", targets_text(flow))]
    rows += [("Variable", f"{k} = {v}" if v is not None else f"{k} (has to be given: -e {k}=...)")
             for k, v in flow.vars.items()]
    for k, v in rows:
        con.print(Text.assemble((f"  {k:<10}", "dim"), v))
    for t, n in flow.target_notes.items():
        con.print(Text.assemble((f"  {'Note':<10}", "dim"), t, ": ", "last; " if n.last else "", n.note))

    values = {k: f"<{k}>" if v is None else v for k, v in flow.vars.items()}
    values["targets"] = flow.targets or ["<target>"]
    titles = {"before": "Once, before the first target",
              "each": "For each target" if flow.uses_target or flow.targets or flow.group else "Once",
              "after": "Once, at the end"}
    if flow.backout:
        con.print()
        _action(con, flow.backout, {**values, "target": "<target>", "state_dir": "<state_dir>"},
                Text("  ↩ Backout: ", "bold"))
    for phase, title in titles.items():
        tasks = flow.phase(phase)
        if not tasks:
            continue
        con.print(f"\n[bold]{title}[/]")
        here = {**values, "target": "<target>", "state_dir": "<state_dir>"} if phase == "each" else values
        for n, t in enumerate(tasks, 1):
            _task(con, n, t, here)


def _task(con: Console, n: int, t: Task, values: dict) -> None:
    _action(con, t, values, Text(f"  {n:>2}  ", "dim"))
    if isinstance(t.rehearse, Action):
        _action(con, t.rehearse, values, Text("      In a rehearsal: ", "dim"), pad=8)
    elif t.rehearse == "run":
        con.print("      [dim]Also runs in a rehearsal[/]")
    if t.clears_backout:
        con.print("      [yellow]No way back from here on[/]")
    elif t.backout:
        _action(con, t.backout, values, Text("      ↩ Backout from here on: ", "bold"), pad=8)


def _action(con: Console, a: Action, values: dict, lead: Text, pad: int = 6) -> None:
    sp = " " * pad
    answer = {"zero": "runs without asking", "low": "Enter"}.get(a.risk) or \
        "type " + (render(a.confirm, values) if a.confirm else str(ANSWERS[a.risk]))
    con.print(Text.assemble(lead, (render(a.title, values), "bold"), "  ", (f" {a.risk} ", RISK_STYLE[a.risk]),
                            (f"  {answer}", "dim")))
    if a.run is not None:
        con.print(Text.assemble(sp, ("$ ", "dim"), command_text(render_command(a.run, values)).replace("\n", f"\n{sp}  ")))
    elif a.flow is not None:
        extra = "".join(f" {k}={render(v, values)}" for k, v in a.pass_vars.items())
        con.print(Text.assemble(sp, ("→ flow ", "dim"), a.flow, extra))
    else:
        con.print(Text.assemble(sp, ("by hand: ", "dim"), render(a.manual or "", values).replace("\n", f"\n{sp}")))
        if a.until is not None:
            con.print(Text.assemble(sp, ("done when: ", "dim"), command_text(render_command(a.until, values))))
