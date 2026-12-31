"""Go on with an earlier run: the same directory, log and state."""
from __future__ import annotations

import difflib
from pathlib import Path

from sage_flow.catalog import Catalog, CatalogError, check_handoffs, variables
from sage_flow.engine import Engine
from sage_flow.gates import Gate, Stop
from sage_flow.loader import Loaded, load
from sage_flow.model import Flow
from sage_flow.record import Locks, Record, lock_names, past_runs, read_state, run_folder, unfinished
from sage_flow.targets import host_notes


def state_of(name: str) -> dict:
    state = read_state(run_folder(name))
    if not state:
        raise CatalogError(f"{run_folder(name)}/state.json can't be read")
    return state


def reopen(name: str, catalog: Catalog, screen, held: set[str] = frozenset(), given: list[str] = (), syslog: str | None = None):
    """An engine for that run, its locks, and what's left to ask once the screen has started."""
    folder, state = run_folder(name), state_of(name)
    old, new, diff = flows(folder, state, catalog)
    flow = old.flow or (new.flow if new else None)
    if flow is None:
        bad = new or old
        raise CatalogError(f"{bad.path} has errors:\n" + "\n".join(f"  {p.where + ': ' if p.where else ''}{p.text}" for p in bad.errors))
    locks = Locks(lock_names(flow, list(state["targets"])), held)
    state = state_of(name)        # nobody else can change it any more
    engine = Engine(flow, [], {}, screen, Record(folder, flow.name, syslog or flow.syslog or catalog.cfg.syslog), state["rehearsal"])
    engine.catalog, engine.parent, engine.held = catalog, state.get("parent", ""), held | locks.names
    restore(engine, state)

    def choose():
        """Which version of the flow to use, and its variables."""
        flow = choose_flow(engine, old, new, diff) if new is not None else old.flow
        engine.flow = flow
        engine.values |= variables(flow, given, state["values"])
        flow.host_notes = host_notes(flow, list(state["targets"]), catalog.cfg.ansible_config)
        if flow is not old.flow:
            engine.record.replace_flow(flow.path)

    return engine, locks, choose


def choose_flow(engine: Engine, old: Loaded, new: Loaded, diff: list[str]) -> Flow:
    """The flow file changed since the run started, maybe to fix what failed."""
    engine.screen.diff(diff)
    body, options = [f"File: {new.path}"], {}
    if new.flow:
        options["new"] = "go on with the file as it is now"
    else:
        engine.screen.problems(new)
        body.append("The new version has errors, so it can't be used yet.")
    if old.flow:
        options["old"] = "go on with the flow as it was in this run"
    options["stop"] = "do nothing"
    choice = engine.ask(Gate("The flow file has changed since this run started", "medium", None, body, badge=False,
                             options=options, commands=["note TEXT"]))
    if choice == "stop":
        raise Stop
    return new.flow if choice == "new" else old.flow


def find(name: str | None) -> tuple[Path, dict]:
    """The run by name, or the latest with work left. A run that's part of another
    is only found by name: normally the one above it goes on with it."""
    runs = past_runs()
    if name:
        for d, state in runs:
            if d.name == name:
                if not state:
                    raise CatalogError(f"{d}/state.json can't be read")
                if not unfinished(state):
                    raise CatalogError(f"{name} has nothing left to do")
                return d, state
        raise CatalogError(f"no run called '{name}'. sage-flow runs lists them")
    for d, state in runs:
        if state and unfinished(state) and not state.get("parent"):
            return d, state
    raise CatalogError("no run with work left")


def flows(folder: Path, state: dict, catalog: Catalog) -> tuple[Loaded, Loaded | None, list[str]]:
    """The run's own copy of its flow, the file as it is now if that differs, and the diff."""
    file = Path(state["file"])
    old = load(folder / "flow.yml", original=file)
    check_handoffs(old, catalog)
    try:
        before, now = (folder / "flow.yml").read_text(encoding="utf-8"), file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return old, None, []
    if before == now:
        return old, None, []
    new = load(file)
    check_handoffs(new, catalog)
    diff = difflib.unified_diff(before.splitlines(), now.splitlines(), "in this run", "now", lineterm="")
    return old, new, list(diff)


def restore(engine: Engine, state: dict) -> None:
    """Put the engine back where the run ended, and have it ask how to go on."""
    engine.started = state["started"]
    engine.states = dict(state["targets"])
    engine.tasks = {t: {k: dict(v) for k, v in done.items()} for t, done in state["tasks"].items()}
    engine.once = state.get("once", "").replace("backing out", "backout failed")
    if "targets" in state["values"]:
        engine.values["targets"] = state["values"]["targets"]
    for t, s in engine.states.items():
        if s == "running":
            engine.states[t] = "interrupted"
        elif s == "backing out":        # cut off halfway: only a human can tell how it went
            engine.states[t] = "backout failed"
    for done in engine.tasks.values():
        for entry in done.values():
            if entry["state"] == "running":     # sage-flow died before it could note the result
                entry["state"] = "unknown"
    engine.queue.todo = []
    engine.queue.dropped = []
    engine.before_start = lambda: _choose(engine)


def _choose(e: Engine) -> None:
    left = [t for t, s in e.states.items() if s not in ("completed", "dropped")]
    begun = [t for t in left if e.tasks.get(t)]
    # After a backout the target is back at the start, so there's nothing to continue.
    halfway = [t for t in begun if e.states[t] not in ("backed out", "backout failed", "skipped")]
    fresh = [t for t in left if t not in begun]
    options = {}
    if not e.states:
        if e.once not in ("backed out", "backout failed"):
            options["continue"] = "where it ended"
        options["retry"] = "everything from the start"
    else:
        if halfway or not left:
            options["continue"] = "where it ended" + (f": {_names(halfway)}, then {_names(fresh)}" if halfway and fresh
                                                      else f": {_names(halfway)}" if halfway else "")
        if begun:
            options["retry"] = f"from the start: {_names(begun)}" + (f", then {_names(fresh)}" if fresh else "")
        if fresh:
            options["queued"] = f"only what was never started: {_names(fresh)}"
    e.screen.status(e)
    body = [f"{t}: how {_title(e, t)} ended is unknown, sage-flow was cut off" for t in left if e.states[t] == "interrupted"]
    if e.parent and list(options) == ["queued"]:
        choice = "queued"        # nothing had been done yet, so it just starts
    else:
        choice = e.ask(Gate("How to go on?", "low", None, body, options=options, badge=False,
                            commands=["plan", "status", "stop", "note TEXT"] if e.states else ["plan", "stop", "note TEXT"]))
    todo = {"continue": halfway + fresh, "retry": begun + fresh, "queued": fresh}[choice] if e.states else []
    over = (begun if choice == "retry" else [t for t in begun if e.states[t] in ("backed out", "backout failed")]) if e.states \
        else [""] if choice == "retry" else []
    _start_over(e, over, ask=choice == "retry")
    if e.states and e.once in ("backed out", "backout failed"):
        e.tasks[""] = {}         # that was in "before"
    e.once = ""
    # Everything else can still be put back in with "restore".
    e.queue.todo = todo
    e.queue.dropped = [t for t, s in e.states.items() if t not in todo and s != "completed"]
    for t in todo:
        e.states[t] = "queued"
    e.save()


def _start_over(e: Engine, targets: list[str], ask: bool) -> None:
    """Forget what was done, except a baseline: taken now, it could record a broken state as normal."""
    ids = [t.id for t in e.flow.tasks if t.baseline]
    have = {t: [i for i in ids if e.tasks.get(t, {}).get(i, {}).get("state") == "passed"] for t in targets}
    keep = True
    if ask and any(have.values()):
        when = min(e.tasks[t][i]["time"] for t, found in have.items() for i in found)
        keep = e.ask(Gate("Keep the baseline from the first attempt?", "low", "",
                          [f"It was recorded before anything was changed ({when}).",
                           "A new one would take the state of right now as normal, broken or not."], badge=False,
                          options={"new": "record a new baseline"}, commands=["status", "stop", "note TEXT"] if e.states else ["stop", "note TEXT"])) == "go"
    for t in targets:
        kept = have[t] if keep else []
        e.tasks[t] = {i: {**e.tasks[t][i], "kept": True} for i in kept}
        if not kept:
            e.record.retire_state_dir(t or None)
        e.log("start_over", "from the start" + (f", keeping {', '.join(kept)}" if kept else ", with an empty state_dir"), t or None)


def _names(targets: list[str]) -> str:
    return ", ".join(targets)


def _title(e: Engine, target: str) -> str:
    done = e.tasks.get(target, {})
    return next((t.title for t in e.flow.tasks if done.get(t.id, {}).get("state") == "unknown"), "the last task")
