"""Tasks done by hand, commands that get the terminal, and handoffs to other flows."""
import json
import os
import re
import signal
import time

import pytest
from conftest import PROMPT

# --- by hand ---

HAND = """
name: t
targets: [a]
backout: {title: Undo, risk: medium, run: [touch, undone]}
each:
  - {id: cable, title: Cable, risk: %s, manual: "Plug in {{ target }}."%s}
  - {id: check, title: Check, risk: zero, run: [touch, checked]}
"""


def test_by_hand(session):
    s = session(HAND % ("medium", "")).send("", "", "yes").end()
    assert s.code == 0 and (s.tmp / "checked").exists()
    assert "Plug in a." in s.text and "Type yes when it's done, or \"problem\" for more options" in s.text and "Enter alone isn't enough" in s.text


def test_by_hand_that_does_not_work(session):
    s = session(HAND % ("low", "")).send("", "problem", "retry", "problem", "backout", "yes").end()
    assert s.code == 1 and s.state["targets"] == {"a": "backed out"} and not (s.tmp / "checked").exists()
    assert "didn't work, as you said" in s.log


UNTIL = ", until: [test, -e, plugged]"


def test_until_goes_on_by_itself(session):
    s = session(HAND % ("zero", UNTIL)).send("")
    s.until("waiting until it's done")
    (s.tmp / "plugged").touch()
    s.end(8)
    assert s.code == 0 and (s.tmp / "checked").exists() and "By hand: Cable" in s.text


def test_until_with_nothing_to_do(session, tmp_path):
    (tmp_path / "plugged").touch()
    s = session(HAND % ("high", UNTIL)).send("").end()
    assert s.code == 0 and "it's done already" in s.text and "HIGH RISK" not in s.text


def waiting(session, risk, *answers):
    s = session(HAND % (risk, UNTIL)).send("", *(["YES"] if risk == "high" else []))
    s.until("waiting until it's done")
    os.write(s.fd, b"\x03")
    return s.send(*answers)


def test_stop_while_waiting(session):
    s = waiting(session, "zero", "stop").end()
    assert s.code == 3 and s.state["targets"] == {"a": "stopped"} and s.state["tasks"]["a"] == {}
    (s.tmp / "plugged").touch()
    assert session(None, resume=True).send("queued", "").end().code == 0


def test_stop_while_a_change_is_half_done(session):
    s = waiting(session, "high", "stop", "leave").end()
    assert s.code == 3 and s.state["tasks"]["a"]["cable"]["state"] == "unknown"
    s = session(None, resume=True).send("continue", "", "stop").end()
    assert "how it ended is unknown" in s.text


def test_problem_while_waiting(session):
    s = waiting(session, "zero", "problem", "skip", "yes").end()
    assert s.code == 1 and s.state["targets"] == {"a": "failed"}


def test_skip_while_waiting(session):
    s = waiting(session, "zero", "skip").end()
    assert s.code == 0 and s.state["targets"] == {"a": "skipped"}


def test_lost_terminal_ends_the_wait(session):
    s = session(HAND % ("zero", UNTIL)).send("")
    s.until("waiting until it's done")
    os.kill(s.pid, signal.SIGHUP)
    assert s.end().code == 3


# --- the real terminal ---

ASK = """
name: t
each:
  - {id: ask, title: Unlock, risk: zero, interactive: true%s, run: %s}
  - {id: next, risk: zero, run: [touch, next]}
"""
SECRET = "'read -rsp \"Passphrase: \" p; echo; echo \"$(wc -m <<<$p) letters\"; read -rp \"Name: \" n; echo \"$n\" > name; test -t 0'"


def line(text):
    """At the start of a line: printed by the command, not part of the plan."""
    return re.compile(f"^{text}", re.M)


def journal(s):
    return "".join(s.entries)


def test_passphrase_stays_out_of_the_log(session):
    s = session(ASK % ("", SECRET), "--syslog", "full").send("")
    s.until(line("Passphrase: "))
    time.sleep(0.2)
    os.write(s.fd, b"hunter22\r")
    s.until(line("(9 letters\n)?Name: "))
    os.write(s.fd, b"matt\r")
    s.end()
    assert s.code == 0 and (s.tmp / "next").exists() and (s.tmp / "name").read_text() == "matt\n"
    everything = s.text + journal(s) + "".join(f.read_text() for f in s.dir.iterdir() if f.is_file())
    assert "hunter22" not in everything
    assert "| 9 letters" in s.log and "| Name: matt" in s.log


def test_ctrl_c_goes_to_the_command(session):
    s = session(ASK % ("", "'trap \"echo caught; exit 3\" INT; echo ready; while :; do sleep 0.1; done'")).send("")
    s.until(line("ready"))
    os.write(s.fd, b"\x03")
    s.send("stop").end()
    assert s.code == 1 and "caught" in s.log and "failed, exit code 3" in s.text


def test_menu_of_an_interactive_command(session):
    s = session(ASK % ("", "'echo ready; sleep 0.8; echo later; read -r x; echo got $x'")).send("")
    s.until(line("ready"))
    os.write(s.fd, b"\x1d")
    s.until(PROMPT, 2)
    time.sleep(1.2)
    assert not line("later").search(s.text)          # kept back while the menu is open
    s.send("")
    s.until(line("later"))
    time.sleep(0.2)
    os.write(s.fd, b"it\r")
    s.end()
    assert s.code == 0 and "got it" in s.text


def test_kill_an_interactive_command(session):
    s = session(ASK % (", timeout: 1s", "'echo ready; sleep 30'")).send("", "kill", "YES", "stop").end(8)
    assert s.code == 1 and "longer than expected" in s.text and s.state["tasks"][""]["ask"]["state"] == "killed"


def test_a_lost_terminal_ends_the_question(session):
    s = session(ASK % ("", "'read -rp \"Name: \" n || echo nobody; touch tidied'")).send("")
    s.until(line("(9 letters\n)?Name: "))
    os.kill(s.pid, signal.SIGHUP)
    s.end()
    assert s.code == 3 and (s.tmp / "tidied").exists() and "nobody" in s.log and not (s.tmp / "next").exists()


# --- another flow ---

OUTER = """
name: outer
targets: [a, b]
backout: {title: Undo, risk: medium, run: [touch, undone]}
each:
  - {id: first, risk: zero, run: [echo, "{{ target }}"]}
  - {id: hand, title: Restore, risk: medium, flow: inner.yml, rehearse: run, with: {word: "for-{{ target }}"}}
  - {id: last, title: Last, risk: zero, rehearse: run, run: "echo {{ target }} >> last"}
"""
INNER = """
name: inner
description: The other one
vars: {word: }
each:
  - {id: x, title: X, risk: low, rehearse: run, run: "echo {{ word }} {{ target }} >> changed"}
  - {id: y, title: Y, risk: zero, rehearse: run, run: "test ! -e broken"}
"""


@pytest.fixture
def nested(session, tmp_path):
    def start(*options, inner=INNER, outer=OUTER, **kw):
        resume = kw.get("resume")
        if not resume:
            (tmp_path / "inner.yml").write_text(inner)
        return session(None if resume else outer, *options, **kw)
    return start


def state(s, name):
    d = min(d for d in (s.tmp / "state/sage/flow/runs").iterdir() if d.name.endswith(name))      # the first of them
    return json.loads((d / "state.json").read_text()), d.name


def test_handoff(nested):
    s = nested().send("", "yes", "", "", "yes", "").end()
    assert s.code == 0 and s.changed == ["for-a", "a", "for-b", "b"] and (s.tmp / "last").read_text() == "a\nb\n"
    inner, name = state(s, "inner")
    outer, parent = state(s, "outer")
    assert inner["parent"] == parent and outer["tasks"]["a"]["hand"]["run"] == name
    assert "Hands over to the flow inner" in s.text and "Back in outer: b" in s.text


def test_the_plan_shows_the_other_flow(nested):
    s = nested().send("stop").end()
    assert "echo for-<target> <target> >> changed" in s.text


def test_handoff_is_rehearsed_too(nested):
    inner = INNER.replace("risk: low, rehearse: run", "risk: low")
    s = nested("--targets", "a", inner=inner, rehearse=True).send("", "yes", "").end()
    assert s.code == 0 and s.changed == [] and state(s, "inner")[0]["rehearsal"] is True


def test_failure_in_the_other_flow(nested, tmp_path):
    (tmp_path / "broken").touch()
    s = nested("--targets", "a").send("", "yes", "", "stop")
    s.until(PROMPT, 5)
    assert "inner failed" in s.text and "Backout available: Undo" in s.text
    (tmp_path / "broken").unlink()
    s.send("continue", "continue", "retry").end()
    assert s.code == 0 and s.state["targets"] == {"a": "completed"} and s.changed == ["for-a", "a"]


def test_retry_starts_a_new_run(nested, tmp_path):
    (tmp_path / "broken").touch()
    s = nested("--targets", "a").send("", "yes", "", "stop")
    s.until(PROMPT, 5)
    (tmp_path / "broken").unlink()
    s.send("retry", "yes", "").end()
    assert s.code == 0 and s.changed == ["for-a", "a"] * 2
    assert len(list((tmp_path / "state/sage/flow/runs").iterdir())) == 3


def test_stop_in_the_other_flow_stops_everything(nested, tmp_path):
    s = nested().send("", "yes", "stop", "leave").end()
    assert s.code == 3 and s.changed == []
    outer = state(s, "outer")[0]
    assert outer["targets"] == {"a": "stopped", "b": "queued"} and outer["tasks"]["a"]["hand"]["state"] == "stopped"
    r = nested(resume=True).send("continue", "drop b", "", "continue", "").end()
    assert r.code == 0 and r.changed == ["for-a", "a"] and "was stopped partway" in r.text


def test_skip_in_the_other_flow_is_not_a_pass(nested):
    s = nested("--targets", "a").send("", "yes", "skip", "skip", "yes").end()
    assert s.code == 1 and state(s, "outer")[0]["targets"] == {"a": "failed"} and "a skipped" in s.text


def test_cut_off_in_the_other_flow(nested, tmp_path):
    s = nested("--targets", "a", inner=INNER.replace(">> changed", ">> changed; sleep 0.8")).send("", "yes", "")
    while not (tmp_path / "changed").exists():
        s.pump(0.02)
    os.kill(s.pid, signal.SIGKILL)
    s.end()
    time.sleep(0.9)
    r = nested(resume=True).send("continue", "", "continue", "continue", "verify", "yes").end()
    assert r.code == 0 and r.changed == ["for-a", "a"]


def test_terminal_lost_in_the_other_flow(nested, tmp_path):
    s = nested("--targets", "a", inner=INNER.replace(">> changed", ">> changed; sleep 0.8")).send("", "yes", "")
    while not (tmp_path / "changed").exists():
        s.pump(0.02)
    os.kill(s.pid, signal.SIGHUP)
    s.end()
    assert s.code == 3 and state(s, "inner")[0]["tasks"]["a"]["x"]["state"] == "passed"
    assert state(s, "outer")[0]["targets"] == {"a": "stopped"}


def test_menu_in_the_other_flow(nested):
    s = nested("--targets", "a", inner=INNER.replace(">> changed", ">> changed; sleep 1")).send("", "yes", "")
    s.until("X", 1)
    while not (s.tmp / "changed").exists():
        s.pump(0.02)
    os.write(s.fd, b"\x03")
    s.send("stop", "leave").end()
    assert s.code == 3 and state(s, "inner")[0]["result"] == "stopped"


def test_backout_by_another_flow(nested, tmp_path):
    outer = OUTER.replace("run: [touch, undone]}", "flow: inner.yml, with: {word: back}}").replace('risk: zero, run: [echo, "{{ target }}"]', "risk: zero, run: ['false']")
    s = nested("--targets", "a", outer=outer).send("", "backout", "yes", "").end()
    assert s.code == 1 and s.changed == ["back", "a"] and state(s, "outer")[0]["targets"] == {"a": "backed out"}


def test_backout_flow_that_stops_can_be_resumed(nested, tmp_path):
    outer = OUTER.replace("run: [touch, undone]}", "flow: inner.yml, with: {word: back}}").replace('risk: zero, run: [echo, "{{ target }}"]', "risk: zero, run: ['false']")
    s = nested("--targets", "a", outer=outer).send("", "backout", "yes", "stop").end()
    assert s.code == 1 and state(s, "outer")[0]["targets"] == {"a": "backout failed"}
    name = state(s, "inner")[1]
    assert f"sage-flow resume {name}" in s.text
    r = nested(name, resume=True).send("").end()
    assert r.code == 0 and r.changed == ["back", "a"]


def test_mistakes_in_the_other_flow_show_up_first(nested):
    inner = INNER.replace("risk: low,", "risk: extreme, confirm: '{{ word }}',")
    s = nested("--targets", "a", inner=inner, outer=OUTER.replace("for-{{ target }}", "stop")).send("").end()
    assert s.code == 2 and "hand → inner › x" in s.text and "is also a command" in s.text


def test_the_other_flow_uses_its_own_targets(nested):
    outer = "name: outer\neach:\n  - {id: hand, risk: low, flow: inner.yml, with: {word: w}}\n"
    s = nested(inner=INNER + "targets: [p, q]\n", outer=outer).send("", "", "", "", "", "").end()
    assert s.code == 0 and s.changed == ["w", "p", "w", "q"]


def test_state_dir_does_not_need_targets(session):
    s = session("name: t\neach:\n  - {id: x, risk: zero, run: 'touch {{ state_dir }}/x'}\n").send("").end()
    assert s.code == 0 and (s.dir / "targets/none/x").exists()


# --- not needed ---

UNLESS = """
name: t
targets: [a, b]
each:
  - id: boot
    title: Reboot
    risk: high
    ask: Reboots it.
    unless: |
      %s
    run: echo {{ target }} >> changed
  - {id: check, title: Check, risk: zero, run: [echo, fine]}
"""


def test_not_needed(session):
    s = session(UNLESS % "echo looking; echo 'newest kernel'").send("", "").end()
    assert s.code == 0 and s.changed == [] and "HIGH RISK" not in s.text and s.text.count("not needed: newest kernel") == 2
    assert s.state["targets"] == {"a": "completed", "b": "completed"} and s.state["tasks"]["a"]["boot"]["needed"] is False


def test_needed_says_why_first(session):
    s = session(UNLESS % "echo; echo 'new kernel for {{ target }}'; echo; false", "--targets", "a").send("", "YES").end()
    assert s.code == 0 and s.changed == ["a"]
    assert "Reboot a\n  ┃ new kernel for a\n  ┃ \n  ┃ Reboots it.\n" in s.text


@pytest.mark.parametrize("broken", ["exit 3", "no-such-command", "kill $$"])
def test_unless_that_breaks_asks(session, broken):
    s = session(UNLESS % broken, "--targets", "a").send("", "stop").end()
    assert s.code == 3 and s.changed == [] and "HIGH RISK" in s.text and "can't tell" in s.log


def test_unless_runs_again_on_retry(session):
    flow = (UNLESS % "test -e up").replace("run: echo {{ target }} >> changed", "run: touch up; false")
    s = session(flow, "--targets", "a").send("", "YES", "retry").end()
    assert s.code == 0 and "not needed" in s.text


def test_unless_with_a_long_answer(session):
    flow = (UNLESS % "seq -f 'line %g' 50; false").replace("run: echo {{ target }} >> changed", "manual: Look at it.").replace("    ask: Reboots it.\n", "")
    s = session(flow, "--targets", "a").send("", "YES").end()
    assert s.code == 0 and "┃ (10 earlier lines are in the log)\n  ┃ line 11\n" in s.text
    assert "┃ line 50\n  ┃ \n  ┃ Look at it.\n" in s.text and "By hand" not in s.text


def test_unless_in_a_rehearsal(session):
    s = session(UNLESS % "touch looked", "--targets", "a", rehearse=True).send("", "").end()
    assert s.code == 0 and not (s.tmp / "looked").exists() and "not needed if: touch looked" in s.text


@pytest.mark.parametrize("what", ["manual: Do it.", "flow: other.yml"])
def test_unless_with_other_kinds(session, tmp_path, what):
    flow = (UNLESS % "echo no").replace("run: echo {{ target }} >> changed", what)
    (tmp_path / "other.yml").write_text("name: other\neach:\n  - {id: x, risk: zero, run: [touch, ran]}\n")
    s = session(flow, "--targets", "a").send("").end()
    assert s.code == 0 and "not needed: no" in s.text and not (s.tmp / "ran").exists()
