"""The command line. Exit codes: 0 fine, 2 wrong usage or an invalid flow."""
from __future__ import annotations

import argparse
import os
import sys

from sage_flow import screen
from sage_flow.catalog import Catalog, CatalogError, check_handoffs, read_config


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--no-color", action="store_true", help="plain text (also: NO_COLOR)")
    common.add_argument("-q", "--quiet", action="store_true", help="only problems")
    p = argparse.ArgumentParser(prog="sage-flow", description="Walk through a delicate operation, one confirmed step at a time.")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")
    sub.add_parser("list", parents=[common], help="known flows, from all the known places")
    s = sub.add_parser("show", parents=[common], help="a flow's tasks, risks and commands; runs nothing")
    s.add_argument("flow", help="a name from the list, or a file")
    s = sub.add_parser("check", parents=[common], help="validate flows; runs nothing")
    s.add_argument("flow", nargs="+", help="names from the list, or files")
    return p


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


def cmd_show(args, con, err) -> int:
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
        return {"list": cmd_list, "show": cmd_show, "check": cmd_check}[args.command](args, con, err)
    except CatalogError as e:
        err.print("[bold red]✘[/] ", end="")
        err.print(str(e), markup=False)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # Piped into head or less that has quit. Keep Python from complaining at exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141
