"""Which targets, in which order, and the human's changes to that order."""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from sage_flow.model import Flow


class TargetError(Exception):
    pass


def resolve(flow: Flow, names: str | None, limit: str | None, ansible_config: Path | None) -> list[str]:
    """--targets as given, else --limit within the flow's group, else the flow's own."""
    if names is not None:
        if limit is not None:
            raise TargetError("--targets and --limit don't go together")
        out = [n.strip() for n in names.split(",") if n.strip()]
        if not out:
            raise TargetError("--targets is empty")
    elif flow.group:
        out = _ansible_hosts(flow, limit, ansible_config)
    elif limit is not None:
        raise TargetError("--limit narrows down an Ansible group, and this flow has none. Use --targets")
    else:
        out = list(flow.targets or [])
    twice = sorted({t for t in out if out.count(t) > 1})
    if twice:
        raise TargetError(f"given twice: {', '.join(twice)}")
    if any(not t.isprintable() or t in (".", "..") for t in out):
        raise TargetError("a target's name has characters that can't be used")
    if out and not (flow.uses_target or flow.targets or flow.group):
        raise TargetError(f"{flow.name} has no use for targets")
    if not out and flow.uses_target:
        raise TargetError(f"{flow.name} needs targets: --targets a,b,c")
    return out


def _ansible_hosts(flow: Flow, limit: str | None, ansible_config: Path | None) -> list[str]:
    """Ansible's own answer, in inventory order. Contacts no host."""
    cmd = ["ansible", flow.group or "", "--list-hosts"] + (["--limit", limit] if limit is not None else [])
    env = dict(os.environ, ANSIBLE_NOCOLOR="1")
    if ansible_config:
        env.setdefault("ANSIBLE_CONFIG", str(ansible_config))
    try:
        p = subprocess.run(cmd, cwd=flow.workdir, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    except OSError as e:
        raise TargetError(f"can't run ansible: {e.strerror}") from None
    # "  hosts (2):", then one host per line.
    head, *hosts = [x.strip() for x in p.stdout.splitlines() if x.strip()] or [""]
    if p.returncode or not head.startswith("hosts ("):
        raise TargetError(f"{' '.join(cmd)}: " + ((p.stderr.strip() or p.stdout.strip()).splitlines() or ["failed"])[-1])
    if not hosts:
        raise TargetError(f"no hosts in group {flow.group}" + (f" match --limit {limit}" if limit else ""))
    return hosts


@dataclass
class Reply:
    """What came of a queue command."""

    problem: str = ""
    changed: bool = False


@dataclass
class Queue:
    """The targets still to do. Targets can leave and return, but none can be added."""

    todo: list[str]
    dropped: list[str] = field(default_factory=list)

    def command(self, text: str) -> Reply | None:
        """list, drop, restore, move, or a whole new order. None if it's none of these."""
        words = text.replace(",", " ").split()
        if not words:
            return None
        cmd, rest = words[0], words[1:]
        if cmd == "list" and not rest:
            return Reply()
        if cmd == "drop":
            found = [self._pick(w) for w in rest]
            if not found or None in found:
                return Reply("drop which one? Its number or its name")
            for t in dict.fromkeys(found):
                self.todo.remove(t)
                self.dropped.append(t)
            return Reply(changed=True)
        if cmd == "restore":
            if len(rest) != 1 or rest[0] not in self.dropped:
                return Reply("restore which one? Only a dropped target can come back" if self.dropped
                             else "nothing was dropped, and targets can't be added during a run")
            self.dropped.remove(rest[0])
            self.todo.append(rest[0])
            return Reply(changed=True)
        if cmd == "move":
            t = self._pick(rest[0]) if len(rest) == 2 else None
            if t is None or not rest[1].isdecimal() or not 1 <= int(rest[1]) <= len(self.todo):
                return Reply("move what where? 'move 3 1' makes number 3 the first")
            self.todo.remove(t)
            self.todo.insert(int(rest[1]) - 1, t)
            return Reply(changed=True)
        if all(w.isdecimal() for w in words):
            if sorted(map(int, words)) != list(range(1, len(self.todo) + 1)):
                return Reply("for a new order, give every number once")
            self.todo[:] = [self.todo[int(w) - 1] for w in words]
            return Reply(changed=True)
        return None

    def _pick(self, word: str) -> str | None:
        if word in self.todo:
            return word
        if word.isdecimal() and 1 <= int(word) <= len(self.todo):
            return self.todo[int(word) - 1]
        return None
