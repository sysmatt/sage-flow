"""The command line. Exit codes: 0 fine, 1 a task failed, 2 wrong usage or
an invalid flow, 3 stopped with work left."""
from __future__ import annotations

import argparse
import os
import signal
import sys

from sage_flow import resume, screen
from sage_flow.catalog import Catalog, CatalogError, check_handoffs, read_config
from sage_flow.engine import Engine, PlanError
from sage_flow.gates import Gate, Interrupted, Stop
from sage_flow.model import SYSLOG, Flow
from sage_flow.record import Locked, Locks, Record, past_runs
from sage_flow.targets import TargetError, resolve
from sage_flow.terminal import Terminal


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--no-color", action="store_true", help="plain text (also: NO_COLOR)")
    common.add_argument("-q", "--quiet", action="store_true", help="only problems")
    p = argparse.ArgumentParser(prog="sage-flow", description="Walk through a delicate operation, one confirmed step at a time.")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")
    sub.add_parser("list", parents=[common], help="known flows, from all the known places")
    s = sub.add_parser("plan", aliases=["show"], parents=[common], help="a flow's tasks, risks and commands; runs nothing")
    s.add_argument("flow", help="a name from the list, or a file")
    s = sub.add_parser("check", parents=[common], help="validate flows; runs nothing")
    s.add_argument("flow", nargs="+", help="names from the list, or files")
    s = sub.add_parser("run", parents=[common], help="run a flow, or rehearse it")
    s.add_argument("flow", help="a name from the list, or a file")
    s.add_argument("--rehearse", action="store_true", help="only do what the flow allows in a rehearsal, show the rest")
    s.add_argument("--targets", metavar="A,B,C", help="these targets, in this order")
    s.add_argument("--limit", metavar="PATTERN", help="only these hosts of the flow's Ansible group")
    s.add_argument("-e", "--var", action="append", default=[], metavar="KEY=VALUE", help="set one of the flow's variables")
    s.add_argument("--syslog", choices=SYSLOG, help="what the system log gets: events, or full with all output")
    s = sub.add_parser("resume", parents=[common], help="go on with an earlier run")
    s.add_argument("run", nargs="?", help="a name from 'runs'; by default the latest with work left")
    s.add_argument("-e", "--var", action="append", default=[], metavar="KEY=VALUE", help="change one of the flow's variables")
    s.add_argument("--syslog", choices=SYSLOG, help="what the system log gets: events, or full with all output")
    sub.add_parser("runs", parents=[common], help="earlier runs, newest first")
    s = sub.add_parser("log", parents=[common], help="print a run's log")
    s.add_argument("run", nargs="?", help="a name from 'runs'; the latest by default")
    return p


def cmd_run(args, con, err) -> int:
    cfg = read_config()
    cat = Catalog(cfg)
    loaded = cat.get(args.flow)
    check_handoffs(loaded, cat)
    flow = loaded.flow
    if flow is None:
        screen.verdict(err, loaded)
        return 2
    not_yet(flow)
    values = variables(flow, args.var)
    targets = resolve(flow, args.targets, args.limit, cfg.ansible_config)
    need_terminal()
    locks = lock(flow, targets)
    record = Record.new(flow.name, flow.path, args.syslog or flow.syslog or cfg.syslog)
    term = Terminal(con, str(record.dir / "log.txt"), args.quiet)
    engine = Engine(flow, targets, values, term, record, args.rehearse)
    term.start(engine)
    if not cat.has(loaded):
        term.warn("This flow isn't from the catalog. Read what it does first:\n")
        screen.flow_plan(con, flow)
    if loaded.warnings:
        screen.problems(con, loaded)
    return operate(engine, term, locks)


def cmd_resume(args, con, err) -> int:
    cfg = read_config()
    cat = Catalog(cfg)
    need_terminal()
    folder, state = resume.find(args.run)
    old, new, diff = resume.flows(folder, state, cat)
    flow = old.flow or (new.flow if new else None)
    if flow is None:
        screen.verdict(err, new or old)
        return 2
    locks = lock(flow, list(state["targets"]))
    state = resume.find(folder.name)[1]        # nobody else can change it any more
    record = Record(folder, flow.name, args.syslog or flow.syslog or cfg.syslog)
    term = Terminal(con, str(record.dir / "log.txt"), args.quiet)
    engine = Engine(flow, [], {}, term, record, state["rehearsal"])
    resume.restore(engine, state)
    signals(engine, term)
    term.start(engine)
    try:
        if new is not None:
            flow = choose_flow(engine, term, con, old, new, diff)
        not_yet(flow)
        engine.flow = flow
        engine.values |= variables(flow, args.var, state["values"])
        if flow is not old.flow:
            record.replace_flow(flow.path)
    except (Stop, CatalogError) as e:
        record.close()
        locks.release()
        if isinstance(e, Stop):
            return 3
        raise
    return operate(engine, term, locks)


def choose_flow(engine: Engine, term, con, old, new, diff: list[str]) -> Flow:
    """The flow file changed since the run started, maybe to fix what failed."""
    screen.show_diff(con, diff)
    body, options = [f"File: {new.path}"], {}
    if new.flow:
        options["new"] = "go on with the file as it is now"
    else:
        screen.problems(con, new)
        body.append("The new version has errors, so it can't be used yet.")
    if old.flow:
        options["old"] = "go on with the flow as it was in this run"
    options["stop"] = "do nothing"
    choice = engine.ask(Gate("The flow file has changed since this run started", "medium", None, body, badge=False,
                             options=options, commands=["note TEXT"]))
    if choice == "stop":
        raise Stop
    return new.flow if choice == "new" else old.flow


def need_terminal() -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise CatalogError("a run needs a terminal: a human always operates it")


def lock(flow: Flow, targets: list[str]) -> Locks:
    try:
        return Locks([f"target {t}" for t in targets] or [f"flow {flow.name}"])
    except Locked as e:
        raise CatalogError(f"{e} is being worked on by another run") from None


def operate(engine: Engine, term, locks: Locks) -> int:
    signals(engine, term)
    try:
        result = engine.run()
    finally:
        engine.record.close()
        locks.release()
    return {"finished": 0, "failed": 1}.get(result, 3)


def signals(engine: Engine, term) -> None:
    """A task is never interrupted. Ctrl-C opens a menu; the rest stops the run when it has ended."""
    def interrupt(*_):
        if not engine.running:
            raise KeyboardInterrupt
        engine.menu_wanted = True

    def hangup(*_):
        term.lost()
        engine.stop_after = Interrupted("the terminal is gone")

    def terminate(*_):
        why = Interrupted("sage-flow was told to end")
        if not engine.running:
            raise why
        engine.stop_after = why

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGHUP, hangup)
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGUSR1, term.on_task_ended)


def not_yet(flow: Flow) -> None:
    for t in flow.tasks:
        for a in (t, t.rehearse):
            if not isinstance(a, str) and (a.kind != "run" or a.interactive):
                what = "interactive tasks" if a.kind == "run" else f"'{a.kind}' tasks"
                raise CatalogError(f"{t.phase} › {t.id}: sage-flow can't run {what} yet")


def variables(flow: Flow, given: list[str], earlier: dict | None = None) -> dict[str, str]:
    """The flow's own, then those of the run being resumed, then -e."""
    values = {k: (earlier or {}).get(k, v) for k, v in flow.vars.items()}
    for item in given:
        k, eq, v = item.partition("=")
        if not eq:
            raise CatalogError(f"-e {item}: has to be KEY=VALUE")
        if k not in values:
            raise CatalogError(f"-e {item}: {flow.name} has no variable '{k}'"
                               + (f", only {', '.join(values)}" if values else ""))
        values[k] = v
    missing = [k for k, v in values.items() if v is None]
    if missing:
        raise CatalogError(f"{flow.name} needs " + " ".join(f"-e {k}=..." for k in missing))
    return values


def cmd_runs(args, con, err) -> int:
    runs = past_runs()
    if runs:
        screen.past_runs(con, runs)
    elif not args.quiet:
        con.print("No runs yet")
    return 0


def cmd_log(args, con, err) -> int:
    runs = [d for d, _ in past_runs()]
    found = [d for d in runs if d.name == args.run] if args.run else runs[:1]
    if not found:
        raise CatalogError(f"no run called '{args.run}'. sage-flow runs lists them" if args.run else "no runs yet")
    with open(found[0] / "log.txt", encoding="utf-8") as f:
        for line in f:
            sys.stdout.write(line)
    return 0


def cmd_list(args, con, err) -> int:
    cfg = read_config()
    cat = Catalog(cfg)
    if cat.entries:
        screen.catalog(con, cat)
    elif not args.quiet:
        con.print("No flows in:")
        for d in cfg.flow_paths:
            con.print(f"  {d}", markup=False)
    for d in cat.missing:
        err.print(f"[yellow]▲[/] flow_paths: {d} doesn't exist")
    return 0


def cmd_plan(args, con, err) -> int:
    cat = Catalog(read_config())
    loaded = cat.get(args.flow)
    check_handoffs(loaded, cat)
    if loaded.flow is None:
        screen.verdict(err, loaded)
        return 2
    screen.flow_plan(con, loaded.flow)
    if loaded.warnings:
        err.print()
        screen.problems(err, loaded)
    return 0


def cmd_check(args, con, err) -> int:
    cat = Catalog(read_config())
    bad = False
    for what in args.flow:
        loaded = cat.get(what)
        check_handoffs(loaded, cat)
        screen.verdict(con, loaded, args.quiet)
        bad = bad or bool(loaded.errors)
    return 2 if bad else 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    con, err = screen.console(args.no_color), screen.console(args.no_color, stderr=True)
    try:
        return {"list": cmd_list, "plan": cmd_plan, "show": cmd_plan, "resume": cmd_resume, "check": cmd_check, "run": cmd_run,
                "runs": cmd_runs, "log": cmd_log}[args.command](args, con, err)
    except (CatalogError, TargetError, PlanError) as e:
        err.print("[bold red]✘[/] ", end="")
        err.print(str(e), markup=False)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # Piped into head or less that has quit. Keep Python from complaining at exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141
