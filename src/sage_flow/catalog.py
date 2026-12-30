"""Settings, and the flows in the known places."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from sage_flow.loader import Loaded, Problem, load, read_yaml
from sage_flow.model import SYSLOG, Action, Flow

SUFFIXES = (".yml", ".yaml")


class CatalogError(Exception):
    pass


@dataclass
class Config:
    flow_paths: list[Path] = field(default_factory=list)
    ansible_config: Path | None = None
    syslog: str = "events"


def _dirs() -> tuple[Path, Path]:
    """The global and the user's directory. SAGE_FLOW_ETC is for tests."""
    user = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    return Path(os.environ.get("SAGE_FLOW_ETC") or "/etc/sage/flow"), user / "sage" / "flow"


def read_config() -> Config:
    """Both config files. The user's flow_paths are added; other settings win."""
    etc, user = _dirs()
    cfg = Config(flow_paths=[etc / "flows.d"])
    for path in (etc / "config.yml", user / "config.yml"):
        if not path.exists():
            continue
        try:
            data = read_yaml(path) or {}
        except ValueError as e:
            raise CatalogError(f"{path}: {e}") from None
        if not isinstance(data, dict):
            raise CatalogError(f"{path}: has to hold settings such as flow_paths")
        for k in data:
            if k not in ("flow_paths", "ansible_config", "syslog"):
                raise CatalogError(f"{path}: unknown setting '{k}'")
        dirs = data.get("flow_paths", [])
        if not isinstance(dirs, list) or not all(isinstance(d, str) for d in dirs):
            raise CatalogError(f"{path}: flow_paths has to be a list of directories")
        cfg.flow_paths += [_absolute(d, path, "flow_paths") for d in dirs]
        if data.get("ansible_config") is not None:
            cfg.ansible_config = _absolute(str(data["ansible_config"]), path, "ansible_config")
        cfg.syslog = data.get("syslog", cfg.syslog)
        if cfg.syslog not in SYSLOG:
            raise CatalogError(f"{path}: syslog has to be {' or '.join(SYSLOG)}")
    return cfg


def _absolute(text: str, path: Path, key: str) -> Path:
    p = Path(text).expanduser()
    if not p.is_absolute():
        raise CatalogError(f"{path}: {key}: '{text}' has to be a full path, or start with ~")
    return p


class Catalog:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.missing = [d for d in cfg.flow_paths[1:] if not d.is_dir()]
        self.entries: list[Loaded] = []
        seen = set()
        for d in cfg.flow_paths:
            for f in sorted(d.iterdir()) if d.is_dir() else []:
                if f.suffix in SUFFIXES and not f.name.startswith(".") and f.is_file() and f.resolve() not in seen:
                    seen.add(f.resolve())
                    self.entries.append(load(f))

    def name_of(self, entry: Loaded) -> str:
        """Also for a broken file, so that it can still be found by name."""
        return entry.flow.name if entry.flow else entry.path.stem

    def twins(self, name: str) -> list[Loaded]:
        return [e for e in self.entries if self.name_of(e) == name]

    def has(self, loaded: Loaded) -> bool:
        return any(e.path.resolve() == loaded.path.resolve() for e in self.entries)

    def get(self, what: str) -> Loaded:
        """A flow by name, or by file if it looks like one."""
        if "/" in what or what.endswith(SUFFIXES):
            return load(Path(what))
        found = self.twins(what)
        if not found:
            raise CatalogError(f"no flow called '{what}'. sage-flow list shows them all; for a file, give its path")
        if len(found) > 1:
            raise CatalogError(f"more than one flow is called '{what}':\n" + "\n".join(f"  {e.path}" for e in found)
                               + "\nRename one, or give the path")
        return found[0]


def variables(flow: Flow, given: list[str], earlier: dict | None = None) -> dict[str, str]:
    """The flow's own, then those of the run being resumed, then the given KEY=VALUE."""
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


def check_handoffs(loaded: Loaded, catalog: Catalog) -> None:
    """Follow every handoff: the other flow has to exist, be valid and not lead back.
    Leaves each one that's found in its action, so that it's looked up only once."""
    if loaded.flow:
        _follow(loaded.flow, [loaded.flow], catalog, loaded.problems)
        if loaded.errors:
            loaded.flow = None


def handoffs(flow: Flow) -> list[tuple[str, Action]]:
    out = []

    def add(where: str, a: Action | None):
        if a is None:
            return
        if a.flow is not None:
            out.append((where, a))
        if isinstance(a.rehearse, Action):
            add(f"{where} › rehearse", a.rehearse)

    add("backout", flow.backout)
    for t in flow.tasks:
        add(f"{t.phase} › {t.id}", t)
        add(f"{t.phase} › {t.id} › backout", t.backout)
    return out


def _follow(flow: Flow, trail: list[Flow], catalog: Catalog, problems: list[Problem]) -> None:
    for where, action in handoffs(flow):
        ref = action.flow or ""
        if len(trail) > 1:
            where = " → ".join(f.name for f in trail[1:]) + f" › {where}"
        if "{{" in ref:
            problems.append(Problem(where, "'flow' can't have variables: it couldn't be checked beforehand"))
            continue
        # A path starts at the flow's workdir, like a command.
        is_file = "/" in ref or ref.endswith(SUFFIXES)
        try:
            other = catalog.get(str(flow.workdir / Path(ref).expanduser()) if is_file else ref)
        except CatalogError as e:
            problems.append(Problem(where, str(e).splitlines()[0]))
            continue
        if other.flow is None:
            problems.append(Problem(where, f"flow '{ref}' has errors: sage-flow check {other.path}"))
            continue
        for k in action.pass_vars:
            if k not in other.flow.vars:
                problems.append(Problem(where, f"flow '{ref}' has no variable '{k}'"))
        for k, v in other.flow.vars.items():
            if v is None and k not in action.pass_vars:
                problems.append(Problem(where, f"flow '{ref}' needs the variable '{k}': pass it with 'with'"))
        if any(f.path == other.flow.path for f in trail):
            names = " → ".join([f.name for f in trail] + [other.flow.name])
            problems.append(Problem(where, f"goes round in circles: {names}"))
            continue
        action.other = other.flow
        _follow(other.flow, trail + [other.flow], catalog, problems)
