"""Going on with a run that stopped, failed or was cut off."""
import json
import os
import signal
import time

FLOW = """
name: t
targets: [a, b, c]
each:
  - {id: before, title: Before, risk: zero, baseline: true, run: "cat now > {{ state_dir }}/was; echo {{ target }} >> befores"}
  - {id: change, title: Change, risk: low, run: "echo {{ target }} >> changed; test ! -e broken"}
  - {id: after, title: After, risk: zero, run: "cmp now {{ state_dir }}/was"}
"""


def failed_run(session, tmp, *answers):
    (tmp / "now").write_text("good")
    (tmp / "broken").touch()
    s = session(FLOW).send("", *(answers or ("", "stop"))).end()
    (tmp / "broken").unlink()
    return s


def lines(tmp, name):
    return (tmp / name).read_text().split()


def test_continue_where_it_ended(session, tmp_path):
    first = failed_run(session, tmp_path)
    assert first.code == 1
    s = session(None, resume=True).send("continue", "", "retry", "", "", "", "", "").end()
    assert s.code == 0 and set(s.state["targets"].values()) == {"completed"}
    assert lines(tmp_path, "befores") == ["a", "b", "c"] and lines(tmp_path, "changed") == ["a", "a", "b", "c"]
    assert "a   from Change" in s.text and s.dir == first.dir and "RESUMED" in s.log


def test_retry_keeps_the_baseline(session, tmp_path):
    failed_run(session, tmp_path)
    (tmp_path / "now").write_text("bad")         # broken since: must not become the new normal
    s = session(None, resume=True).send("retry", "", "", "", "stop").end()
    assert s.code == 1 and s.state["targets"]["a"] == "failed" and lines(tmp_path, "befores") == ["a"]
    assert "kept from the first attempt" in s.text or "Already done: Before" in s.text


def test_retry_with_a_new_baseline(session, tmp_path):
    failed_run(session, tmp_path)
    (tmp_path / "now").write_text("different")
    s = session(None, resume=True).send("retry", "new", "drop 2 3", "", "").end()
    assert s.state["targets"] == {"a": "completed", "b": "dropped", "c": "dropped"} and lines(tmp_path, "befores") == ["a", "a"]
    assert (s.dir / "targets/a.old-1/was").read_text() == "good"


def test_only_the_queued_ones(session, tmp_path):
    failed_run(session, tmp_path)
    s = session(None, resume=True).send("queued", "", "", "", "").end()
    assert s.code == 1 and s.state["targets"] == {"a": "failed", "b": "completed", "c": "completed"}


def test_restore_one_that_was_left_out(session, tmp_path):
    failed_run(session, tmp_path)
    s = session(None, resume=True).send("queued", "restore a", "drop b c", "", "retry", "").end()
    assert s.state["targets"] == {"a": "completed", "b": "dropped", "c": "dropped"}


def test_cut_off(session, tmp_path):
    (tmp_path / "now").write_text("good")
    s = session(FLOW.replace("; test ! -e broken", "; sleep 0.8"), "--targets", "a").send("", "")
    s.until("Ctrl-C:", 2) if s.text.count("Ctrl-C:") else None
    while not (tmp_path / "changed").exists():
        s.pump(0.02)
    os.kill(s.pid, signal.SIGKILL)
    s.end()
    time.sleep(0.9)      # the task itself has a session of its own and carries on
    assert s.state["targets"] == {"a": "running"}
    r = session(None, resume=True).send("continue", "", "verify", "yes").end()
    assert r.code == 0 and "how Change ended is unknown" in r.text and lines(tmp_path, "changed") == ["a"]


def test_changed_flow_file(session, tmp_path):
    failed_run(session, tmp_path)
    f = tmp_path / "f.yml"
    f.write_text(f.read_text().replace("title: Change", "title: Better").replace("test ! -e broken", "touch fixed"))
    s = session(None, resume=True).send("new", "continue", "drop b c", "", "retry", "").end()
    assert s.code == 0 and (tmp_path / "fixed").exists() and "+  - {id: change, title: Better" in s.text
    assert (s.dir / "flow-1.yml").exists() and "Better" in (s.dir / "flow.yml").read_text()


def test_changed_flow_file_with_errors(session, tmp_path):
    failed_run(session, tmp_path)
    (tmp_path / "f.yml").write_text("name: [")
    s = session(None, resume=True).send("new", "old", "stop").end()
    assert "'new' isn't an answer here" in s.text and s.code == 1


def test_after_a_backout_it_starts_over(session, tmp_path):
    (tmp_path / "now").write_text("good")
    (tmp_path / "broken").touch()
    flow = FLOW.replace("targets: [a, b, c]", "targets: [a]\nbackout: {title: Undo, risk: medium, run: [rm, broken]}")
    session(flow).send("", "", "backout", "yes").end()
    s = session(None, resume=True).send("continue", "retry", "", "", "").end()
    assert "'continue' isn't an answer here" in s.text and s.code == 0 and lines(tmp_path, "befores") == ["a"]


def test_flow_without_targets(session, tmp_path):
    flow = "name: t\nvars: {v: }\neach:\n  - {id: x, risk: zero, run: [touch, x]}\n  - {id: y, risk: zero, run: [test, -e, '{{ v }}']}\n"
    session(flow, "-e", "v=no").send("", "stop").end()
    s = session(None, "-e", "v=x", resume=True).send("continue", "retry").end()
    assert s.code == 0 and s.state["values"]["v"] == "x" and s.state["once"] == ""


def test_nothing_to_resume(session, tmp_path):
    (tmp_path / "now").write_text("good")
    session(FLOW, "--targets", "a").send("", "").end()
    s = session(None, resume=True).end()
    assert s.code == 2 and "no run with work left" in s.text


def test_events_are_json(session, tmp_path):
    s = failed_run(session, tmp_path)
    events = [json.loads(x) for x in (s.dir / "events.jsonl").read_text().splitlines()]
    assert events[0]["event"] == "run_start" and events[-1]["result"] == "failed"
