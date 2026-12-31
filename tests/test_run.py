"""Running flows: the real program in a pseudo-terminal, with pretend commands."""
import json
import os
import re
import signal
import time
from pathlib import Path

import pytest
from conftest import PROMPT, Session

from sage_flow.gates import QUEUE_WORDS
from sage_flow.process import Command, Interactive, plain
from sage_flow.targets import Queue

THREE = """
name: t
targets: [a, b, c]
target_notes: {c: far away}
each:
  - {id: look, title: Look, risk: zero, output: show, run: [echo, "looking at {{ target }}"]}
  - id: change
    title: Change
    risk: high
    ask: Changes {{ target }}.
    if_stopped: nothing changed.
    run: echo "changing {{ target }}" && echo {{ target }} >> changed
  - {id: check, title: Check, risk: zero, run: [grep, "-qx", "{{ target }}", changed]}
"""


def one(settings, more=""):
    return "name: t\neach:\n  - {id: x, risk: zero, %s}\n%s" % (settings, more)


def test_whole_run(session):
    s = session(THREE).send("", "YES", "", "YES", "", "YES").end()
    assert s.code == 0 and s.changed == ["a", "b", "c"]
    assert s.state["result"] == "finished" and set(s.state["targets"].values()) == {"completed"}
    assert "isn't from the catalog" in s.text and "looking at b" in s.text
    assert s.dir.stat().st_mode & 0o777 == 0o700


def test_only_the_exact_answer_confirms(session):
    s = session(THREE, "--targets", "a").send("", "yes", "", "y", "YES.", "stop").end()
    assert s.code == 3 and s.changed == [] and s.state["targets"] == {"a": "stopped"}
    assert "typed: 'yes'" in s.log and "typed: 'YES.'" in s.log


def test_reorder_drop_restore(session):
    s = session(THREE).send("3 1 2", "drop b", "restore b", "restore z", "", "YES", "move 2 1", "", "YES", "drop 1").end()
    assert s.code == 0 and s.changed == ["c", "b"]
    assert "Next: b" in s.text
    assert s.state["targets"] == {"a": "dropped", "b": "completed", "c": "completed"}


def test_skip_and_commands(session):
    s = session(THREE).send("", "?", "show", "output", "status", "note odd fan noise", "reorder", "2 1", "", "skip", "stop").end()
    assert s.code == 3 and s.changed == []
    assert s.state["targets"] == {"a": "skipped", "b": "queued", "c": "queued"} and s.state["queue"] == ["c", "b"]
    assert "a/change  odd fan noise" in s.log


def test_failure_and_stop(session):
    s = session(THREE.replace("[grep, ", "[grep, nope, "), "--targets", "a,b").send("", "YES", "stop").end()
    assert s.code == 1 and s.changed == ["a"]
    assert s.state["targets"] == {"a": "failed", "b": "queued"} and "exit code" in s.text


def test_rehearsal(session):
    s = session(THREE.replace("id: check,", "id: check, rehearse: {run: [echo, instead]},"), "--targets", "a", rehearse=True).send("", "").end()
    assert s.code == 0 and s.changed == [] and s.state["rehearsal"]
    assert "would run" in s.text and "Would need YES" in s.text and "| instead" in s.log


SCROLL = """
name: t
each:
  - {id: a, title: Loud, risk: zero, output: scroll, run: "echo first; sleep 0.5; echo second; exit %s"}
  - {id: b, title: Calm, risk: zero, run: "echo hush; echo end"}
  - {id: c, title: Secret, risk: zero, sensitive: true, run: "echo hidden$((40 + 2))"}
"""


def test_scrolling_output(session):
    s = session(SCROLL % 0).send("")
    s.until("│ first")
    assert "│ second" not in s.text      # it was there before the task ended
    s.end()
    assert s.code == 0 and s.text.count("▸ Loud") == s.text.count("│ first") == s.text.count("│ second") == 1
    assert "│ hush" not in s.text


@pytest.mark.parametrize("make", [Command, lambda *a: Interactive(*a, lambda data: None)])
def test_last_lines_that_come_just_before_the_end(tmp_path, make):
    """Nothing to read yet, and by the time it's checked again the command has printed them and ended."""
    out = []
    assert make("sleep 0.15; echo last; exit 1", tmp_path, dict(os.environ)).run(out.append, lambda: time.sleep(0.4)) == 1
    assert out == ["last"]


def test_failure_after_scrolling(session):
    s = session(SCROLL % 1).send("", "stop").end()
    assert s.code == 1 and s.text.count("│ second") == 1


def test_verbose(session):
    s = session(SCROLL % 0, "-v").send("").end()
    assert s.code == 0 and "│ hush" in s.text and "hidden42" not in s.text + s.log


def test_the_menu_holds_back_scrolling(session):
    s = session("name: t\neach:\n  - {id: a, title: A, risk: zero, output: scroll, run: 'echo one; sleep 1; echo two; sleep 0.5'}\n").send("")
    s.until("│ one")
    os.write(s.fd, b"\x03")
    s.send("wait").end()
    assert s.code == 0 and s.text.index("still running") < s.text.index("│ two")


def test_the_prompt_blinks(session):
    s = session(THREE, "--targets", "a").send("stop").end()
    assert "\x1b[1;5m" in s.raw and s.raw.count("\x1b[1 q") == s.raw.count("\x1b[0 q") > 0
    # Each answered prompt is drawn again, steady; after a long answer from further up.
    s = session(THREE, "--targets", "a").send("note " + "x" * 100, "stop").end()
    assert re.findall(r"\x1b\[(\d)A\r\x1b\[6C\x1b\[1;\d+m▶\x1b\[0m\x1b\[\1B\r", s.raw) == ["2", "1"]
    s = session(THREE, "--targets", "a", "--no-color").send("stop").end()
    assert "\x1b[1;5m" not in s.raw and " q" not in s.raw and "▶" in s.raw


def test_typing_ahead_confirms_nothing(session):
    s = session("name: t\neach:\n  - {id: w, title: Wait, risk: zero, run: [sleep, '1']}\n  - {id: x, risk: low, run: [touch, ran]}\n")
    s.send("")
    s.until("Ctrl-C:")
    os.write(s.fd, b"\n\n\n")
    s.until(PROMPT, 2)
    for _ in range(6):
        s.pump(0.05)
    assert not (s.tmp / "ran").exists()
    s.send("stop").end()
    assert s.code == 3


@pytest.mark.parametrize("busy", [True, False])
def test_lost_terminal(tmp_path, busy):
    flow = "name: t\neach:\n  - {id: w, risk: %s, run: 'sleep 1; touch done'}\n  - {id: x, risk: zero, run: [touch, next]}\n"
    s = Session(tmp_path, flow % ("zero" if busy else "low")).send("")
    s.until("Ctrl-C:" if busy else "Enter to go on", 1 if busy else 2)
    os.kill(s.pid, signal.SIGHUP)
    os.close(s.fd)
    for _ in range(100):
        pid, st = os.waitpid(s.pid, os.WNOHANG)
        if pid:
            break
        time.sleep(0.05)
    assert pid and os.waitstatus_to_exitcode(st) == 3
    assert (tmp_path / "done").exists() is busy and not (tmp_path / "next").exists()
    assert s.state["result"] == "stopped" and "the terminal is gone" in s.log


def test_state_dir_starts_empty_and_passes_files(session):
    s = session("""
name: t
targets: [a, b/c]
each:
  - {id: x, risk: zero, run: 'ls -A "$SAGE_FLOW_STATE_DIR" | wc -l && echo {{ target }} > {{ state_dir | quote }}/f'}
  - {id: y, risk: zero, run: [grep, -x, "{{ target }}", "{{ state_dir }}/f"]}
""").send("", "").end()
    assert s.code == 0 and s.log.count("  | 0\n") == 2


@pytest.mark.parametrize("option, full", [((), False), (("--syslog", "full"), True)])
def test_system_log(session, option, full):
    s = session(THREE, "--targets", "a", *option).send("", "YES").end()
    kinds = {k for e in s.entries for k in re.findall(r"^SAGE_KIND=(.*)$", e, re.M)}
    assert {"run_start", "gate", "input", "task_start", "task_end", "run_end"} <= kinds
    assert ("output" in kinds) is full
    assert any("SAGE_TARGET=a\n" in e and "SAGE_TASK=change\n" in e for e in s.entries)


def test_sensitive_output_is_nowhere(session):
    s = session(one("sensitive: true, run: 'echo hun; echo ter2'"), "--syslog", "full").send("").end()
    everything = s.raw + "".join(s.entries) + "".join(p.read_text() for p in s.dir.iterdir() if p.is_file() and p.name != "flow.yml")
    assert s.code == 0 and not re.search(r"(\| |MESSAGE=.*: |^|\n)(hun|ter2)\b", everything)


def test_confirm_text(session):
    flow = "name: t\ntargets: [%s]\neach:\n  - {id: x, risk: extreme, confirm: '{{ target }}', run: [touch, ran]}\n"
    s = session(flow % "db1").send("", "YES", "db1").end()
    assert s.code == 0 and (s.tmp / "ran").exists()


def test_confirm_text_cannot_be_a_command(session):
    s = session("name: t\ntargets: [stop]\neach:\n  - {id: x, risk: extreme, confirm: '{{ target }}', run: [touch, ran]}\n").send("").end()
    assert s.code == 2 and "is also a command" in s.text


GROUP = THREE.replace("[a, b, c]", "{group: g}")


def pretend_ansible(tmp_path, code=0, old=False, **hosts):
    """Lists these hosts, and answers with their notes the way Ansible 2.20 does. An old one can't tell the files."""
    answers = ""
    for h, v in hosts.items():
        if isinstance(v, dict):
            msg = {"texts": v} | ({} if old else {"files": {k: f"{tmp_path}/inv/{h}.yml:3:19" for k in v}})
            answers += f"{h} | SUCCESS => {json.dumps({'msg': msg}, indent=4)}\n"
        else:
            answers += f"{h} | FAILED! => {json.dumps({'msg': v}, indent=4)}\n"
    (tmp_path / "answers").write_text(answers)
    fake = tmp_path / "bin/ansible"
    fake.parent.mkdir(exist_ok=True)
    fake.write_text(f"""#!/bin/bash
echo "$1 $2 $3 $4" >> asked
case $2 in
    --list-hosts) printf '  hosts ({len(hosts)}):\\n'; printf '    %s\\n' {' '.join(hosts)} ;;
    *) case "{old} $5" in True*_protomatter*) echo "no filter named 'ansible._protomatter.origin'" >&2; exit 2 ;; esac ;;&
    *) cat answers; [ -s answers ] || echo '[WARNING]: No hosts matched, nothing to do' >&2; exit {code} ;;
esac
""")
    fake.chmod(0o755)


def test_group_and_limit(session, tmp_path):
    pretend_ansible(tmp_path, h2={}, h1={})
    s = session(GROUP, "--limit", "h*").send("stop").end()
    assert s.state["queue"] == ["h2", "h1"]
    assert (tmp_path / "asked").read_text() == "g --list-hosts --limit h*\nh2,h1 -m debug -a\n"


def test_notes_from_the_inventory(session, tmp_path):
    pretend_ansible(tmp_path, a={"sage_flow_note_z": "second", "sage_flow_note_b": "first\n"}, b={}, c={"sage_flow_note": "slow"})
    s = session(GROUP).send("stop").end()
    assert """
  ┃   1  a
  ┃      • first
  ┃        ↳ inv/a.yml:3
  ┃      • second
  ┃        ↳ inv/a.yml:3
  ┃   2  b
  ┃   3  c
  ┃      • slow
  ┃        ↳ inv/c.yml:3
  ┃      • far away
  ┃        ↳ f.yml
""" in s.text
    assert "a: first (from inv/a.yml:3)" in s.log


def test_notes_without_their_files(session, tmp_path):
    pretend_ansible(tmp_path, old=True, a={"sage_flow_note": "slow"}, b={})
    s = session(GROUP).send("stop").end()
    assert "  ┃      • slow\n  ┃   2  b\n" in s.text


def test_notes_after_resume(session, tmp_path):
    pretend_ansible(tmp_path, a={}, b={"sage_flow_note": "old"})
    session(GROUP).send("stop").end()
    pretend_ansible(tmp_path, a={}, b={"sage_flow_note": "new"})
    s = Session(tmp_path, "", resume=True).send("queued", "stop").end()
    assert "2  b\n  ┃      • new\n" in s.text


def test_long_notes_stay_in_the_frame(session, tmp_path):
    s = session(THREE.replace("far away", "word " * 40)).send("stop").end()
    text = s.text[s.text.rindex("3  c"):s.text.rindex("↳ f.yml")]
    assert text.count("word") == 40 and all(x.startswith("  ┃ ") and len(x) <= 80 for x in text.splitlines()[1:])


@pytest.mark.parametrize("code, answer, message", [
    (2, "'nope' is undefined", "can't read the notes of a: 'nope' is undefined"),
    (0, {"sage_flow_note": ["x"]}, "sage_flow_note of a has to be text"),
    (0, {"sage_flow_note_x": 7}, "sage_flow_note_x of a has to be text"),
    (4, {}, "can't read the notes of the targets"),
])
def test_notes_that_cannot_be_read(session, tmp_path, code, answer, message):
    pretend_ansible(tmp_path, code, a=answer)
    s = session(GROUP).end()
    assert s.code == 2 and message in s.text and not (tmp_path / "state/sage/flow/runs").exists()


def test_targets_the_inventory_does_not_know(session, tmp_path):
    pretend_ansible(tmp_path)
    s = session(GROUP, "--targets", "x,y").send("stop").end()
    assert s.state["queue"] == ["x", "y"]


def test_same_target_twice_at_once(session, tmp_path):
    first = session(THREE, "--targets", "a")
    first.until(PROMPT)
    second = Session(tmp_path, THREE, "--targets", "a,b").end()
    assert second.code == 2 and "target a is being worked on" in second.text
    first.send("stop").end()


def test_variables(session):
    s = session(one("run: [echo, 'v={{ v }}']", "vars: {v: }\n"), "-e", "v=1=2").send("").end()
    assert s.code == 0 and "| v=1=2" in s.log


@pytest.mark.parametrize("options, message", [((), "needs -e v="), (("-e", "w=1"), "no variable 'w'"), (("-e", "v=1", "--targets", "a"), "no use for targets")])
def test_wrong_usage(session, options, message):
    s = session(one("run: [echo, '{{ v }}']", "vars: {v: }\n"), *options).end()
    assert s.code == 2 and message in s.text and not (s.tmp / "state/sage/flow/runs").exists()


def run_command(command):
    lines = []
    return Command(command, Path("/"), dict(os.environ)).run(lines.append, lambda: None), lines


def test_execute():
    assert run_command("echo a; printf 'b\\rc\\n\\033[31mred\\033[0m'; exit 3") == (3, ["a", "b", "c", "red"])
    assert run_command(["no-such-command"])[0] == 127
    assert run_command("echo one; false; echo two") == (1, ["one"])
    assert run_command("read x || echo no input") == (0, ["no input"])


def test_execute_ignores_what_stays_in_the_background():
    start = time.monotonic()
    assert run_command("sleep 20 & echo up") == (0, ["up"])
    assert time.monotonic() - start < 5


def test_plain():
    assert plain("\x1b]0;title\x07a\tb\x1b[1;32mc\x1b[0m\x07 ") == "a       bc�"


def test_queue():
    q = Queue(["a", "b", "c"])
    assert q.command("hello") is None and q.command("") is None
    assert q.command("1 2").problem and q.command("move 1 9").problem and q.command("drop").problem
    assert q.command("move c 1").changed and q.todo == ["c", "a", "b"]
    assert q.command("drop 1 b").changed and q.todo == ["a"] and q.dropped == ["c", "b"]


HOSTS = ["lab1.x", "echo.x", "echo2.x", "stone.x", "list.x", "Barn.x"]


@pytest.mark.parametrize("text, todo", [
    ("2", ["echo.x"]), ("lab1.x", ["lab1.x"]), ("lab1", ["lab1.x"]), ("la", ["lab1.x"]), ("echo", ["echo.x"]),
    ("barn", ["Barn.x"]), ("run list", ["list.x"]), ("run 3", ["echo2.x"]), ("ston", ["stone.x"]),
    ("3 lab1", ["echo2.x", "lab1.x"]), ("echo2,echo", ["echo2.x", "echo.x"]), ("6 5 4 3 2 1", HOSTS[::-1])])
def test_pick(text, todo):
    q = Queue(list(HOSTS))
    r = q.pick(text, QUEUE_WORDS)
    assert r.changed and r.start == (len(todo) == 1) and not q.dropped
    assert q.todo == todo + [t for t in HOSTS if t not in todo]


@pytest.mark.parametrize("text, why", [
    ("ec", "fits echo.x, echo2.x"), ("st", "could be status or stone.x"), ("7", "no number 7"), ("0", "no number 0"),
    ("ab1", "isn't a command or a target"), ("1 lab1", "twice"), ("run", "which one"), ("run x", "isn't|called"), ("1 zz", "'zz'")])
def test_pick_nothing(text, why):
    q = Queue(list(HOSTS))
    r = q.pick(text, QUEUE_WORDS)
    assert re.search(why, r.problem) and not r.changed and q == Queue(HOSTS)


def test_pick_leaves_commands_alone():
    q = Queue(list(HOSTS))
    assert all(q.pick(x, QUEUE_WORDS) is None for x in ("", "list", "stop", "drop 1", "note lab1", "skip"))
    assert q.command("drop lab1 ston").changed and q.command("restore sto").changed and q.todo[-1] == "stone.x"
    assert "restore it first" in q.pick("lab1", QUEUE_WORDS).problem and "fits" in q.command("drop ec").problem
    assert q.command("move barn 1").changed and q.todo[0] == "Barn.x"


def test_one_target_starts_right_away(session):
    s = session(THREE).send("zz", "b", "YES", "", "YES", "stop").end()
    assert s.code == 3 and s.changed == ["b", "a"] and "'zz' isn't a command or a target here" in s.text
    assert "b first, 2 more in the queue" in s.text and "Next: a" in s.text and "Next: c" in s.text
    assert s.state["targets"] == {"a": "completed", "b": "completed", "c": "queued"}


def test_several_targets_are_shown_first(session):
    s = session(THREE).send("3 1", "?", "", "YES", "", "YES", "", "YES").end()
    assert s.code == 0 and s.changed == ["c", "a", "b"]
    assert "the others stay in the queue" in s.text


def test_pick_between_targets(session):
    s = session(THREE.replace("[a, b, c]", "[a, b, c, d]")).send(
        "", "YES", "list", "zz", "?", "c", "YES", "2 1", "", "YES", "1", "YES").end()
    assert s.code == 0 and s.changed == ["a", "c", "d", "b"]
    assert "c first, 2 more in the queue" in s.text and "Next: d" in s.text


def test_after_a_failure_a_pick_still_needs_yes(session):
    s = session(THREE.replace("changed]}", "nofile]}")).send("", "YES", "skip", "yes", "c", "", "yes", "YES", "skip", "yes", "stop").end()
    assert s.changed == ["a", "c"] and "Next: b" in s.text and "Next: c" in s.text


def test_untouched_targets_are_one_line_in_the_end(session):
    s = session(THREE, "--targets", "a,b,c,d,e,f,g").send("d", "YES", "stop").end()
    end = s.text[s.text.rindex("Stopped"):]
    assert "d  completed" in end and "6 still queued" in end and "a  queued" not in end and "Still to do: 6 targets" in s.text
    assert "Queue: a, b, c, d, e, f, g" in s.log
