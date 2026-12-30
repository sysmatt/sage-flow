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
    if out and not flow.takes_targets:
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
    start: bool = False      # one target was picked: no need to ask again


class NoTarget(Exception):
    """What was typed doesn't mean exactly one target. The text says why."""


@dataclass
class Queue:
    """The targets still to do. Targets can leave and return, but none can be added."""

    todo: list[str]
    dropped: list[str] = field(default_factory=list)

    def pick(self, text: str, commands: set[str]) -> Reply | None:
        """Only these targets, in this order. None if it starts with a command.

        'run' in front takes any name, also one that's a command.
        """
        words = text.replace(",", " ").split()
        run = words[:1] == ["run"]
        if run:
            words = words[1:]
            if not words:
                return Reply("run which one? Its number or its name")
        elif not words or words[0] in commands:
            return None
        try:
            found = [self._pick(w, set() if run else commands) for w in words]
        except NoTarget as e:
            return Reply(str(e))
        if len(set(found)) < len(found):
            return Reply("the same target twice")
        self.dropped += [t for t in self.todo if t not in found]
        self.todo[:] = found
        return Reply(changed=True, start=len(found) == 1)

    def command(self, text: str) -> Reply | None:
        """list, drop, restore, move, or a whole new order. None if it's none of these."""
        words = text.replace(",", " ").split()
        if not words:
            return None
        cmd, rest = words[0], words[1:]
        if cmd == "list" and not rest:
            return Reply()
        try:
            if cmd == "drop":
                if not rest:
                    return Reply("drop which one? Its number or its name")
                for t in dict.fromkeys([self._pick(w) for w in rest]):
                    self.todo.remove(t)
                    self.dropped.append(t)
                return Reply(changed=True)
            if cmd == "restore":
                if not self.dropped:
                    return Reply("nothing was dropped, and targets can't be added during a run")
                if len(rest) != 1:
                    return Reply("restore which one? Only a dropped target can come back")
                t = _by_name(rest[0], self.dropped)
                self.dropped.remove(t)
                self.todo.append(t)
                return Reply(changed=True)
            if cmd == "move":
                if len(rest) != 2 or not rest[1].isdecimal() or not 1 <= int(rest[1]) <= len(self.todo):
                    return Reply("move what where? 'move 3 1' makes number 3 the first")
                t = self._pick(rest[0])
                self.todo.remove(t)
                self.todo.insert(int(rest[1]) - 1, t)
                return Reply(changed=True)
        except NoTarget as e:
            return Reply(str(e))
        if all(w.isdecimal() for w in words):
            if sorted(map(int, words)) != list(range(1, len(self.todo) + 1)):
                return Reply("for a new order, give every number once")
            self.todo[:] = [self.todo[int(w) - 1] for w in words]
            return Reply(changed=True)
        return None

    def _pick(self, word: str, commands: set[str] = frozenset()) -> str:
        """A target by its number or name. The start of a command isn't taken for the start of a name."""
        if word.isdecimal() and word not in self.todo:
            if 1 <= int(word) <= len(self.todo):
                return self.todo[int(word) - 1]
            raise NoTarget(f"there's no number {word}")
        try:
            return _by_name(word, self.todo, commands)
        except NoTarget:
            if any(_starts(word, t) for t in self.dropped) and not any(_starts(word, t) for t in self.todo):
                raise NoTarget(f"'{word}' isn't in the queue now: restore it first") from None
            raise


def _starts(word: str, target: str) -> bool:
    return target.lower().startswith(word.lower())


def _by_name(word: str, targets: list[str], commands: set[str] = frozenset()) -> str:
    """The full name, else the part before the first dot, else the start of just one name."""
    if word in targets:
        return word
    found = [t for t in targets if t.split(".")[0].lower() == word.lower()]
    if not found:
        found = [t for t in targets if _starts(word, t)]
        like = sorted(c for c in commands if c.startswith(word.lower()))
        if found and like:
            raise NoTarget(f"'{word}' could be {like[0]} or {found[0]}: type more of it")
    if not found:
        raise NoTarget(f"'{word}' isn't a command or a target here" if commands else f"no target here is called '{word}'")
    if len(found) > 1:
        raise NoTarget(f"'{word}' fits {', '.join(found[:5])}{' and more' if len(found) > 5 else ''}: type more of it")
    return found[0]
