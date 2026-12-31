"""Read a flow file and report everything wrong with it at once."""
from __future__ import annotations

import difflib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from sage_flow.model import PHASES, RISKS, SYSLOG, Action, Flow, Note, Task, riskier, short_path
from sage_flow.template import RESERVED, TemplateError, render, render_command

ACTION_KEYS = {"title", "risk", "run", "manual", "until", "flow", "with", "confirm", "ask", "if_stopped",
               "timeout", "output", "interactive", "sensitive"}
TASK_KEYS = ACTION_KEYS | {"id", "unless", "rehearse", "backout", "baseline"}
BACKOUT_KEYS = (ACTION_KEYS | {"rehearse"}) - {"manual", "until"}
FLOW_KEYS = {"name", "description", "workdir", "targets", "target_notes", "between", "vars", "syslog", "backout", *PHASES}
NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
UNITS = {"s": 1, "m": 60, "h": 3600}
STANDIN = "__{}__"     # for values not known yet; means nothing special to bash


@dataclass
class Problem:
    where: str
    text: str
    warning: bool = False


@dataclass
class Loaded:
    path: Path
    flow: Flow | None = None      # None if the file can't be used
    problems: list[Problem] = field(default_factory=list)

    @property
    def errors(self) -> list[Problem]:
        return [p for p in self.problems if not p.warning]

    @property
    def warnings(self) -> list[Problem]:
        return [p for p in self.problems if p.warning]


class _Yaml(yaml.SafeLoader):
    """SafeLoader that refuses a key given twice; PyYAML silently keeps the last."""


def _mapping(loader, node, deep=False):
    seen = set()
    for key, _ in node.value:
        k = loader.construct_object(key, deep=True)
        if isinstance(k, (str, int, bool)):
            if k in seen:
                raise yaml.constructor.ConstructorError(None, None, f"'{k}' is given twice", key.start_mark)
            seen.add(k)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_Yaml.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
                      lambda loader, node: _mapping(loader, node, deep=True))


def read_yaml(path: Path):
    """The file's content. ValueError with a readable text if that fails."""
    try:
        return yaml.load(path.read_text(encoding="utf-8"), _Yaml)
    except OSError as e:
        raise ValueError(e.strerror or str(e)) from None
    except UnicodeDecodeError:
        raise ValueError("not a UTF-8 text file") from None
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        text = getattr(e, "problem", None) or str(e).splitlines()[0]
        raise ValueError(f"line {mark.line + 1}: {text}" if mark else text) from None


def load(path: Path, original: Path | None = None) -> Loaded:
    """original: where the file comes from, if this is a run's copy of it."""
    path = Path(path).expanduser()
    try:
        data = read_yaml(path)
    except ValueError as e:
        return Loaded(path, problems=[Problem("", str(e))])
    return _Reader(original or path).read(data)


class _Reader:
    def __init__(self, path: Path):
        self.path = path
        self.out = Loaded(path)

    # --- small helpers: each reports a problem and returns something usable ---

    def error(self, where, text):
        self.out.problems.append(Problem(where, text))

    def warn(self, where, text):
        self.out.problems.append(Problem(where, text, warning=True))

    def keys(self, data, allowed, where):
        for k in data:
            if k not in allowed:
                near = difflib.get_close_matches(str(k), allowed, 1)
                self.error(where, f"unknown setting '{k}'" + (f", did you mean '{near[0]}'?" if near else ""))

    def text(self, data, key, where, default=""):
        v = data.get(key, default)
        if v is default or isinstance(v, str):
            return v
        # YAML turns a bare yes, no, on or 7.10 into something else.
        self.error(where, f"'{key}' has to be text" + ("" if isinstance(v, (dict, list)) else ": put it in quotes"))
        return default

    def flag(self, data, key, where):
        v = data.get(key, False)
        if not isinstance(v, bool):
            self.error(where, f"'{key}' has to be true or false")
            return False
        return v

    def risk(self, data, where, default=None, least="zero", key="risk"):
        v = data.get(key, default)
        if v is None:
            self.error(where, f"'{key}' is missing: one of {', '.join(RISKS)}")
        elif v not in RISKS:
            self.error(where, f"'{v}' isn't a risk: one of {', '.join(RISKS)}")
        elif riskier(least, v):
            self.error(where, f"'{key}' has to be {least} or higher")
        else:
            return v
        return "extreme"

    def command(self, v, where, key):
        if isinstance(v, str) and v.strip():
            return v
        if isinstance(v, list) and v:
            if all(isinstance(a, (str, int, float)) and not isinstance(a, bool) for a in v):
                return [str(a) for a in v]
            self.error(where, f"every part of '{key}' has to be text: put yes, no, true and false in quotes")
        else:
            self.error(where, f"'{key}' has to be a command: a list, or a string for bash")
        return ["false"]

    def seconds(self, data, where):
        v = data.get("timeout")
        if v is None:
            return None
        m = re.fullmatch(r"(\d+)([smh])", str(v))
        if not m or int(m[1]) == 0:
            self.error(where, "'timeout' has to look like 90s, 20m or 1h")
            return None
        return int(m[1]) * UNITS[m[2]]

    # --- the parts of a flow ---

    def read(self, data) -> Loaded:
        if not isinstance(data, dict):
            self.error("", "not a flow: the file has to hold settings such as 'name' and 'each'")
            return self.out
        self.keys(data, FLOW_KEYS, "")
        name = self.text(data, "name", "")
        if not NAME.fullmatch(name):
            self.error("", "'name' is missing" if not name else f"name '{name}': use a-z, 0-9, - and _")
        # A relative workdir starts at the flow file, never where you're standing.
        here = self.path.resolve().parent
        workdir = here / Path(self.text(data, "workdir", "", ".")).expanduser()
        flow = Flow(name=name, path=self.path.resolve(), workdir=Path(os.path.normpath(workdir)),
                    description=self.text(data, "description", ""))
        if not flow.workdir.is_dir():
            self.error("", f"workdir {flow.workdir} doesn't exist")
        self.targets(data, flow)
        self.variables(data, flow)
        flow.syslog = data.get("syslog")
        if flow.syslog is not None and flow.syslog not in SYSLOG:
            self.error("", f"'syslog' has to be {' or '.join(SYSLOG)}")
        flow.between = self.risk(data, "", "low", "low", key="between")
        if flow.between == "extreme" and data.get("between") == "extreme":
            self.error("", "'between' can't be extreme: there's no text to type")
        if "backout" in data and data["backout"] != "none":
            flow.backout = self.backout(data["backout"], "backout")
        for phase in PHASES:
            self.phase(data, phase, flow)
        if not flow.tasks and not self.out.errors:
            self.error("", "no tasks: 'each' is empty")
        self.values(flow)
        self.verified(flow)
        if self.out.errors:
            self.out.problems = self.out.errors   # warnings about a broken flow only mislead
        else:
            self.out.flow = flow
        return self.out

    def targets(self, data, flow):
        v = data.get("targets")
        if isinstance(v, dict) and set(v) == {"group"} and isinstance(v["group"], str) and v["group"]:
            flow.group = v["group"]
        elif isinstance(v, list) and v and all(isinstance(t, str) and t.strip() for t in v):
            flow.targets = v
            for t in sorted({t for t in v if v.count(t) > 1}):
                self.error("targets", f"{t} is in the list twice")
        elif v is not None:
            self.error("targets", "has to be a list of names, or {group: <Ansible group>}")
        notes = data.get("target_notes", {})
        if not isinstance(notes, dict):
            self.error("target_notes", "has to be {target: text}")
            return
        for t, n in notes.items():
            if not isinstance(n, str) or not n.strip():
                self.error(f"target_notes › {t}", "has to be text")
                continue
            flow.target_notes[str(t)] = [Note(" ".join(n.split()), short_path(flow.path, flow.workdir))]
            if flow.targets is not None and t not in flow.targets:
                self.error(f"target_notes › {t}", "isn't one of the targets")

    def variables(self, data, flow):
        v = data.get("vars", {})
        if not isinstance(v, dict):
            self.error("vars", "has to be {name: value}")
            return
        for k, x in v.items():
            if not isinstance(k, str) or not VAR_NAME.fullmatch(k):
                self.error("vars", f"'{k}' can't be a variable name")
            elif k in RESERVED:
                self.error("vars", f"'{k}' is set by sage-flow")
            elif isinstance(x, (dict, list, bool)):
                self.error("vars", f"'{k}' has to be text or a number: put yes, no, true and false in quotes")
            else:
                flow.vars[k] = None if x is None else str(x)

    def phase(self, data, phase, flow):
        v = data.get(phase)
        if v is None:
            return
        if not isinstance(v, list):
            self.error(phase, "has to be a list of tasks")
            return
        for n, t in enumerate(v, 1):
            where = f"{phase} › task {n}"
            if not isinstance(t, dict):
                self.error(where, "has to be a task with settings such as 'id' and 'run'")
                continue
            tid = self.text(t, "id", where)
            if not NAME.fullmatch(tid):
                self.error(where, "'id' is missing" if not tid else f"id '{tid}': use a-z, 0-9, - and _")
            else:
                where = f"{phase} › {tid}"
                if any(x.id == tid for x in flow.tasks):
                    self.error(where, "another task has the same id")
            self.keys(t, TASK_KEYS, where)
            task = Task(id=tid, phase=phase, **self.action(t, where, title=tid))
            task.rehearse = self.rehearse(t, where, task)
            if "unless" in t:
                task.unless = self.command(t["unless"], where, "unless")
                if "until" in t:
                    self.error(where, "'until' already looks first whether it's done: leave out 'unless'")
            task.baseline = self.flag(t, "baseline", where)
            if task.baseline and phase != "each":
                self.error(where, "'baseline' only works in 'each'")
            if "backout" in t:
                if t["backout"] == "none":
                    task.clears_backout = True
                else:
                    task.backout = self.backout(t["backout"], f"{where} › backout")
            flow.tasks.append(task)

    def action(self, d, where, title="", risk=None, least="zero") -> dict:
        """The settings shared by a task, a backout and a rehearsal alternate."""
        a = dict(title=self.text(d, "title", where) or title, risk=self.risk(d, where, risk, least),
                 ask=self.text(d, "ask", where).strip(), if_stopped=self.text(d, "if_stopped", where).strip(),
                 timeout=self.seconds(d, where), interactive=self.flag(d, "interactive", where),
                 sensitive=self.flag(d, "sensitive", where))
        what = [k for k in ("run", "manual", "flow") if k in d]
        if len(what) != 1:
            self.error(where, "needs one of 'run', 'manual' and 'flow'" + (f", not {' and '.join(what)}" if what else ""))
        elif what[0] == "run":
            a["run"] = self.command(d["run"], where, "run")
        else:
            a[what[0]] = self.text(d, what[0], where).strip()
            if not a[what[0]] and isinstance(d[what[0]], str):
                self.error(where, f"'{what[0]}' is empty")
        if "until" in d:
            a["until"] = self.command(d["until"], where, "until")
            if "manual" not in d:
                self.error(where, "'until' only goes with 'manual'")
        elif "manual" in d and d.get("risk", risk) == "zero":
            self.error(where, "'manual' needs risk low or higher, or an 'until': nobody would be asked whether it's done")
        if "with" in d:
            if "flow" not in d:
                self.error(where, "'with' only goes with 'flow'")
            elif not isinstance(d["with"], dict) or any(isinstance(x, (dict, list, bool, type(None))) for x in d["with"].values()):
                self.error(where, "'with' has to be {name: text}")
            else:
                a["pass_vars"] = {str(k): str(x) for k, x in d["with"].items()}
        for key in ("timeout", "output", "interactive", "sensitive"):
            if key in d and "run" not in d:
                self.error(where, f"'{key}' only goes with 'run'")
        if "output" in d:
            if d["output"] not in ("show", "scroll", "log"):
                self.error(where, "'output' has to be show, scroll or log")
            a["show_output"], a["scroll"] = d["output"] == "show", d["output"] == "scroll"
        on_screen = a.get("show_output") or a.get("scroll")
        if a["interactive"] and on_screen:
            self.error(where, "what an 'interactive' command prints is always on screen: leave out 'output'")
        if a["sensitive"] and on_screen:
            self.error(where, "'sensitive' output can't be shown")
        if "confirm" in d:
            a["confirm"] = self.text(d, "confirm", where)
            if d.get("risk", risk) != "extreme":
                self.error(where, "'confirm' only goes with risk extreme")
        elif d.get("risk", risk) == "extreme":
            self.error(where, "risk extreme needs 'confirm', the text to type")
        return a

    def rehearse(self, d, where, action):
        v = d.get("rehearse", "show")
        if v in ("show", "run"):
            if v == "run" and action.risk != "zero" and action.flow is None:     # another flow is rehearsed too
                self.warn(where, f"a rehearsal really runs this, and its risk is {action.risk}")
            return v
        if not isinstance(v, dict):
            self.error(where, "'rehearse' has to be show, run, or something to do instead ({run: ...})")
            return "show"
        where += " › rehearse"
        self.keys(v, ACTION_KEYS, where)
        if "risk" not in v and action.risk == "extreme" and "confirm" not in v and action.confirm:
            v = {**v, "confirm": action.confirm}
        return Action(**self.action(v, where, title=action.title, risk=action.risk))

    def backout(self, v, where):
        if not isinstance(v, dict):
            self.error(where, "has to be none, or have settings such as 'title', 'risk' and 'run'")
            return None
        self.keys(v, BACKOUT_KEYS, where)
        if "manual" in v or "until" in v:
            return None
        b = Action(**self.action(v, where, title="Backout", least="medium"))
        b.rehearse = self.rehearse(v, where, b)
        return b

    # --- the whole flow, with stand-in values ---

    def values(self, flow):
        """Work out every template, so that a typo shows up now and not halfway."""
        given = {k: STANDIN.format(k) if v is None else v for k, v in flow.vars.items()}
        once = {**given, "targets": [STANDIN.format("target")]}
        each = {**once, "target": STANDIN.format("target"), "state_dir": STANDIN.format("state_dir")}
        for t in flow.tasks:
            where = f"{t.phase} › {t.id}"
            values = each if t.phase == "each" else once
            self.action_values(t, where, values, flow)
            if t.backout:
                self.action_values(t.backout, f"{where} › backout", values, flow)
        if flow.backout:
            self.action_values(flow.backout, "backout", each, flow)

    def action_values(self, a, where, values, flow):
        def fill(text):
            try:
                out = render(text, values)
            except TemplateError as e:
                self.error(where, str(e))
                return None
            if "target" in values and not flow.uses_target:
                try:
                    render(text, {k: v for k, v in values.items() if k != "target"})
                except TemplateError:
                    flow.uses_target = True
            return out

        for text in (a.title, a.ask, a.if_stopped, a.manual or "", a.flow or "", *a.pass_vars.values()):
            fill(text)
        if a.confirm is not None:
            text = fill(a.confirm)
            if text is not None and (not text.strip() or text != text.strip() or "\n" in text):
                self.error(where, "'confirm' has to be one line, not empty, without spaces around it")
        for command in (a.run, a.until, a.unless):
            if command is None:
                continue
            parts = [command] if isinstance(command, str) else command
            if None not in [fill(p) for p in parts]:
                self.runnable(render_command(command, values), where, flow)
        if isinstance(a.rehearse, Action):
            self.action_values(a.rehearse, f"{where} › rehearse", values, flow)

    def runnable(self, command, where, flow):
        if isinstance(command, str):
            p = subprocess.run(["bash", "-n", "-c", command], capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if p.returncode:
                self.error(where, "bash: " + (p.stderr.strip().splitlines() or ["syntax error"])[0].removeprefix("bash: "))
            return
        prog = command[0]
        if "__" in prog:
            return       # only known when it runs
        if "/" not in prog:
            if not shutil.which(prog):
                self.error(where, f"command not found: {prog}")
            return
        path = flow.workdir / Path(prog).expanduser()
        if not path.is_file():
            self.error(where, f"{path} doesn't exist")
        elif not os.access(path, os.X_OK):
            self.error(where, f"{path} isn't executable")

    def verified(self, flow):
        for phase in PHASES:
            tasks = flow.phase(phase)
            for t, following in zip(tasks, tasks[1:] + [None]):
                if (t.kind == "run" or (t.kind == "manual" and t.until is None)) and t.risk not in ("zero", "low") and not (following and following.risk == "zero"):
                    self.warn(f"{phase} › {t.id}", "no zero-risk check follows: nothing verifies this change")
