"""The command line. Exit codes: 0 fine, 1 a task failed, 2 wrong usage or
an invalid flow, 3 stopped with work left."""
from __future__ import annotations

import argparse
import os
import signal
import sys

from sage_flow import resume, screen
from sage_flow.catalog import Catalog, CatalogError, check_handoffs, read_config, variables
from sage_flow.engine import Engine, PlanError
from sage_flow.gates import Interrupted, Stop
from sage_flow.model import SYSLOG
from sage_flow.record import Locked, Locks, Record, lock_names, past_runs
from sage_flow.targets import TargetError, host_notes, resolve
from sage_flow.terminal import Terminal


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--no-color", action="store_true", help="plain text (also: NO_COLOR)")
    common.add_argument("-q", "--quiet", action="store_true", help="only problems")
    loud = argparse.ArgumentParser(add_help=False)
    loud.add_argument("-v", "--verbose", action="store_true", help="show the output of every task while it runs")
    p = argparse.ArgumentParser(prog="sage-flow", description="Walk through a delicate operation, one confirmed step at a time.")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")
    sub.add_parser("list", parents=[common], help="known flows, from all the known places")
    s = sub.add_parser("plan", aliases=["show"], parents=[common], help="a flow's tasks, risks and commands; runs nothing")
    s.add_argument("flow", help="a name from the list, or a file")
    s = sub.add_parser("check", parents=[common], help="validate flows; runs nothing")
    s.add_argument("flow", nargs="+", help="names from the list, or files")
    for name, text in (("rehearse", "practice a flow: do only what it allows in a rehearsal, show the rest"),
                       ("run", "run a flow for real")):
        s = sub.add_parser(name, parents=[common, loud], help=text)
        s.add_argument("flow", help="a name from the list, or a file")
        s.add_argument("--targets", metavar="A,B,C", help="these targets, in this order")
        s.add_argument("--limit", metavar="PATTERN", help="only these hosts of the flow's Ansible group")
        s.add_argument("-e", "--var", action="append", default=[], metavar="KEY=VALUE", help="set one of the flow's variables")
        s.add_argument("--syslog", choices=SYSLOG, help="what the system log gets: events, or full with all output")
    s = sub.add_parser("resume", parents=[common, loud], help="go on with an earlier run")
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
    values = variables(flow, args.var)
    targets = resolve(flow, args.targets, args.limit, cfg.ansible_config)
    need_terminal()
    flow.host_notes = host_notes(flow, targets, cfg.ansible_config)
    locks = Locks(lock_names(flow, targets))
    record = Record.new(flow.name, flow.path, args.syslog or flow.syslog or cfg.syslog)
    term = Terminal(con, args.quiet, args.verbose)
    engine = Engine(flow, targets, values, term, record, args.command == "rehearse")
    engine.catalog, engine.held = cat, locks.names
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
    folder, _ = resume.find(args.run)
    term = Terminal(con, args.quiet, args.verbose)
    engine, locks, choose = resume.reopen(folder.name, cat, term, given=args.var, syslog=args.syslog)
    signals(engine, term)
    term.start(engine)
    try:
        choose()
    except (Stop, CatalogError, TargetError) as e:
        engine.record.close()
        locks.release()
        if isinstance(e, Stop):
            return 3
        raise
    return operate(engine, term, locks)


def need_terminal() -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise CatalogError("a run needs a terminal: a human always operates it")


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
        at_work = engine.chain_of_runs()[-1]
        if not at_work.running:
            raise KeyboardInterrupt
        at_work.menu_wanted = True

    def end(why: Interrupted):
        for e in engine.chain_of_runs():
            e.stop_after = why

    def hangup(*_):
        term.lost()
        end(Interrupted("the terminal is gone"))

    def terminate(*_):
        why = Interrupted("sage-flow was told to end")
        end(why)
        if not engine.chain_of_runs()[-1].running:
            raise why

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGHUP, hangup)
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGUSR1, term.on_task_ended)


def cmd_runs(args, con, err) -> int:
    runs = past_runs()
    if runs:
        screen.past_runs(con, runs)
    elif not args.quiet:
        con.print("No runs yet")
    return 0


def cmd_log(args, con, err) -> int:
    found = [d for d, state in past_runs() if (d.name == args.run if args.run else not state.get("parent"))][:1]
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
    p = parser()
    args = p.parse_args(argv)
    if args.quiet and getattr(args, "verbose", False):
        p.error("--quiet and --verbose don't go together")
    con, err = screen.console(args.no_color), screen.console(args.no_color, stderr=True)
    try:
        return {"list": cmd_list, "plan": cmd_plan, "show": cmd_plan, "check": cmd_check, "rehearse": cmd_run, "run": cmd_run, "resume": cmd_resume,
                "runs": cmd_runs, "log": cmd_log}[args.command](args, con, err)
    except (CatalogError, TargetError, PlanError) as e:
        err.print("[bold red]✘[/] ", end="")
        err.print(str(e), markup=False)
        return 2
    except Locked as e:
        err.print("[bold red]✘[/] ", end="")
        err.print(f"{e} is being worked on by another run", markup=False)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # Piped into head or less that has quit. Keep Python from complaining at exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141
