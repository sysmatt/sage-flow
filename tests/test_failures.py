"""A task that fails: retry, verify, backout, and the menu while a task runs."""
import os

import pytest
from conftest import PROMPT

BACKOUT = "backout: {title: Undo, risk: medium, run: [touch, undone]}"


def flow(change="false", check="true", more="", targets="[a]"):
    return f"""
name: t
targets: {targets}
{more}
each:
  - {{id: look, title: Look, risk: zero, run: ["true"]}}
  - {{id: change, title: Change, risk: low, run: "{change}"}}
  - {{id: check, title: Check, risk: zero, run: "{check}"}}
"""


def states(s):
    return {k: v["state"] for k, v in s.state["tasks"]["a"].items()}


def test_retry(session):
    s = session(flow("test -e again || { touch again; false; }")).send("", "", "retry", "").end()
    assert s.code == 0 and states(s) == {"look": "passed", "change": "passed", "check": "passed"}


def test_verify_lets_a_failed_change_go_on(session):
    s = session(flow("echo hung up; false")).send("", "", "verify", "yes").end()
    assert s.code == 0 and states(s) == {"look": "passed", "change": "verified", "check": "passed"}
    assert s.state["targets"] == {"a": "completed"} and "failed, but verified by check" in s.log


def test_verify_that_fails(session):
    s = session(flow(check="false")).send("", "", "verify", "stop").end()
    assert s.code == 1 and s.state["targets"] == {"a": "failed"} and "Not verified" in s.text


def test_failed_check_cannot_be_verified(session):
    s = session(flow("true", "false")).send("", "", "verify", "stop").end()
    assert s.code == 1 and "'verify' isn't an answer here" in s.text


def test_backout(session):
    s = session(flow(more=BACKOUT, targets="[a, b]")).send("", "", "backout", "back", "backout", "yes", "", "stop").end()
    assert s.code == 1 and (s.tmp / "undone").exists()
    assert s.state["targets"] == {"a": "backed out", "b": "queued"}
    assert "Enter alone isn't enough" in s.text      # Next: b takes a yes after this


def test_backout_that_fails_ends_everything(session):
    s = session(flow(more="backout: {title: Undo, risk: medium, run: ['false']}", targets="[a, b]")).send("", "", "backout", "yes").end()
    assert s.code == 1 and s.state["targets"] == {"a": "backout failed", "b": "queued"} and "needs a human" in s.text


def test_no_way_back(session):
    s = session(flow(more=BACKOUT).replace("risk: low,", "risk: low, backout: none,")).send("", "", "backout", "stop").end()
    assert "There's no way back from here on" in s.text and "There's no backout from here" in s.text
    assert not (s.tmp / "undone").exists()


def test_skip_needs_yes(session):
    s = session(flow(targets="[a, b]") + "after:\n  - {id: z, title: Tidy, risk: zero, run: [touch, tidy]}\n")
    s.send("", "", "skip", "back", "skip", "yes", "yes", "skip", "yes").end()
    assert s.code == 1 and s.state["targets"] == {"a": "failed", "b": "skipped"} and (s.tmp / "tidy").exists()


SECOND = "  - {id: more, title: More, risk: medium, run: [touch, more]}\n"


@pytest.mark.parametrize("answer, state", [(["leave"], "stopped"), (["backout", "yes"], "backed out")])
def test_stopping_partway_offers_the_backout(session, answer, state):
    s = session(flow("true", more=BACKOUT) + SECOND).send("", "", "stop", *answer).end()
    assert s.state["targets"] == {"a": state} and (s.tmp / "undone").exists() is (state == "backed out")
    assert not (s.tmp / "more").exists()


def test_stopping_before_any_change_offers_nothing(session):
    s = session(flow(more=BACKOUT)).send("", "stop").end()
    assert s.code == 3 and s.state["targets"] == {"a": "stopped"}


def test_backout_word_cannot_be_the_confirmation(session):
    more = "backout: {title: Undo, risk: extreme, confirm: '{{ target }}', run: ['true']}"
    s = session(flow(more=more, targets="[back]")).send("").end()
    assert s.code == 2 and "is also a command" in s.text


def test_plan_shows_where_we_are(session):
    s = session(flow()).send("", "plan", "stop").end()
    assert "✔  1  Look" in s.text and "▶  2  Change" in s.text


def slow(more=""):
    return "name: t\neach:\n  - {id: w, title: Slow, risk: zero, run: 'echo one; sleep 1.2; touch done; echo two'%s}\n" \
           "  - {id: x, risk: zero, run: [touch, next]}\n" % more


def menu(session, *answers, text=None):
    s = session(text or slow()).send("")
    s.until("Ctrl-C:")
    os.write(s.fd, b"\x03")
    return s.send(*answers)


def test_menu_stop(session):
    s = menu(session, "stop").end()
    assert s.code == 3 and (s.tmp / "done").exists() and not (s.tmp / "next").exists()


def test_menu_wait(session):
    s = menu(session, "output", "wait").end()
    assert s.code == 0 and (s.tmp / "next").exists() and "| two" in s.log


def test_menu_kill(session):
    s = menu(session, "kill", "yes", "back", "kill", "YES", "stop", text=slow().replace("1.2", "3")).end()
    assert s.code == 1 and not (s.tmp / "done").exists() and "killed" in s.text
    assert s.state["tasks"][""]["w"]["state"] == "killed"


def test_menu_closes_when_the_task_ends(session):
    s = menu(session).end()
    assert s.code == 0 and "The task has ended" in s.text and (s.tmp / "next").exists()


def test_timeout_asks(session):
    s = session(slow(", timeout: 1s").replace("1.2", "1.8")).send("")
    s.until(PROMPT, 2)
    assert "longer than expected" in s.text
    s.send("").end()
    assert s.code == 0 and (s.tmp / "next").exists()
