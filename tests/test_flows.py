"""Flow files: what's accepted, what's refused, and what the command line says."""
import textwrap
from pathlib import Path

import pytest

from sage_flow.catalog import Catalog, check_handoffs, read_config
from sage_flow.cli import main
from sage_flow.loader import load
from sage_flow.model import BASH

EXAMPLES = sorted((Path(__file__).parent.parent / "examples").glob("*.yml"))
GOOD = """
name: t
each:
  - {id: a, risk: zero, run: ["true"]}
"""


@pytest.fixture(autouse=True)
def places(tmp_path, monkeypatch):
    """No test reads the real /etc or home."""
    monkeypatch.setenv("SAGE_FLOW_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    (tmp_path / "etc/flows.d").mkdir(parents=True)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return path


def errors(tmp_path, text):
    return [f"{p.where}: {p.text}" for p in load(write(tmp_path / "f.yml", text)).errors]


def task(settings):
    return "name: t\neach:\n  - {id: a, %s}\n" % settings


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.stem)
def test_examples_are_clean(path):
    assert load(path).problems == []


@pytest.mark.parametrize("settings, expected", [
    ("run: ['true']", "'risk' is missing"),
    ("risk: none, run: ['true']", "'none' isn't a risk"),
    ("risk: zero, runn: ['true']", "did you mean 'run'?"),
    ("risk: zero", "needs one of 'run', 'manual' and 'flow'"),
    ("risk: zero, run: ['true'], manual: x", "not run and manual"),
    ("risk: zero, run: [echo, yes]", "in quotes"),
    ("risk: zero, run: [no-such-command-here]", "command not found"),
    ("risk: zero, run: [bin/missing]", "doesn't exist"),
    ("risk: zero, run: 'if true'", "bash:"),
    ("risk: zero, run: [echo, '{{ tarqet }}']", "'tarqet' is undefined"),
    ("risk: zero, run: [echo, '{{ target']", "template:"),
    ("risk: extreme, run: ['true']", "needs 'confirm'"),
    ("risk: high, confirm: x, run: ['true']", "only goes with risk extreme"),
    ("risk: extreme, confirm: yes, run: ['true']", "in quotes"),
    ("risk: extreme, confirm: '{{ \"\" }}', run: ['true']", "not empty"),
    ("risk: zero, timeout: 1:30, run: ['true']", "20m"),
    ("risk: zero, until: ['true'], run: ['true']", "only goes with 'manual'"),
    ("risk: low, manual: x, until: ['true'], unless: ['true']", "leave out 'unless'"),
    ("risk: low, unless: [/no/such/thing], run: ['true']", "doesn't exist"),
    ("risk: zero, manual: do it", "nobody would be asked"),
    ("risk: zero, interactive: true, output: show, run: ['true']", "always on screen"),
    ("risk: zero, interactive: true, output: scroll, run: ['true']", "always on screen"),
    ("risk: zero, sensitive: true, output: scroll, run: ['true']", "can't be shown"),
    ("risk: zero, output: all, run: ['true']", "show, scroll or log"),
    ("risk: zero, sensitive: true, output: show, run: ['true']", "can't be shown"),
    ("risk: zero, run: ['true'], backout: {title: b, risk: low, run: ['true']}", "medium or higher"),
    ("risk: zero, run: ['true'], backout:", "has to be none"),
    ("risk: zero, run: ['true'], rehearse: maybe", "'rehearse' has to be"),
])
def test_refused(tmp_path, settings, expected):
    assert expected in "\n".join(errors(tmp_path, task(settings)))


@pytest.mark.parametrize("text, expected", [
    ("", "not a flow"),
    ("name: t", "no tasks"),
    ("name: t\nname: u\n", "'name' is given twice"),
    ("name: [", "line "),
    (GOOD + "  - {id: a, risk: zero, run: ['true']}\n", "same id"),
    (GOOD + "targets: [x, x]\n", "twice"),
    (GOOD + "targets: [x]\ntarget_notes: {y: far}\n", "isn't one of the targets"),
    (GOOD + "vars: {target: x}\n", "set by sage-flow"),
    (GOOD + "workdir: /no/such/place\n", "doesn't exist"),
    (GOOD + "between: zero\n", "low or higher"),
])
def test_refused_flow(tmp_path, text, expected):
    assert expected in "\n".join(errors(tmp_path, text))


def test_unquoted_variable_in_bash(tmp_path):
    assert errors(tmp_path, task("risk: zero, run: 'echo {{ target }} | cat'")) == []


def test_bash_stops_at_the_first_failure():
    import subprocess
    assert subprocess.run([*BASH, "false\necho fine"], capture_output=True).returncode != 0
    assert subprocess.run([*BASH, "false | cat"], capture_output=True).returncode != 0


def test_all_problems_at_once(tmp_path):
    assert len(errors(tmp_path, task("runn: x"))) >= 3


def test_target_is_unknown_outside_each(tmp_path):
    text = GOOD + "before:\n  - {id: b, risk: zero, run: [echo, '{{ target }}']}\n"
    assert "'target' is undefined" in errors(tmp_path, text)[0]


def test_unverified_change_is_a_warning(tmp_path):
    out = load(write(tmp_path / "f.yml", task("risk: high, run: ['true']")))
    assert out.flow and "nothing verifies" in out.warnings[0].text


def test_backout_in_force(tmp_path):
    flow = load(write(tmp_path / "f.yml", """
        name: t
        backout: {title: global, risk: medium, run: ["true"]}
        each:
          - {id: a, risk: zero, run: ["true"]}
          - {id: b, risk: zero, run: ["true"], backout: {title: own, risk: medium, run: ["true"]}}
          - {id: c, risk: zero, run: ["true"]}
          - {id: d, risk: zero, run: ["true"], backout: none}
          - {id: e, risk: zero, run: ["true"]}
        after:
          - {id: z, risk: zero, run: ["true"]}
        """)).flow
    found = [b.title if (b := flow.backout_at(t)) else None for t in flow.tasks]
    assert found == ["global", "own", "own", None, None, None]


def handoff(tmp_path, first, **others):
    for name, text in others.items():
        write(tmp_path / f"etc/flows.d/{name}.yml", text)
    loaded = load(write(tmp_path / "f.yml", first))
    check_handoffs(loaded, Catalog(read_config()))
    return "\n".join(p.text for p in loaded.errors)


def test_handoffs(tmp_path):
    to = "name: %s\neach:\n  - {id: a, risk: low, flow: %s}\n"
    assert handoff(tmp_path, to % ("t", "good"), good=GOOD.replace("name: t", "name: good")) == ""
    assert "no flow called" in handoff(tmp_path, to % ("t", "nope"))
    assert "in circles: t → x → y → x" in handoff(tmp_path, to % ("t", "x"), x=to % ("x", "y"), y=to % ("y", "x"))
    assert "needs the variable 'v'" in handoff(tmp_path, to % ("t", "w"), w=GOOD.replace("name: t", "name: w\nvars: {v: }"))


def test_list_and_twins(tmp_path, capsys):
    write(tmp_path / "etc/flows.d/one.yml", GOOD)
    write(tmp_path / "more/two.yml", GOOD)
    write(tmp_path / "more/broken.yml", "name: [")
    write(tmp_path / "config/sage/flow/config.yml", f"flow_paths: [{tmp_path}/more]")
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert out.count("name used twice") == 2 and "broken" in out
    assert main(["show", "t"]) == 2
    err = capsys.readouterr().err
    assert "one.yml" in err and "two.yml" in err


def test_check_exit_codes(tmp_path, capsys):
    good, bad = write(tmp_path / "g.yml", GOOD), write(tmp_path / "b.yml", "name: t")
    assert main(["check", "-q", str(good)]) == 0
    assert capsys.readouterr().out == ""
    assert main(["check", str(good), str(bad)]) == 2
    assert main(["check", str(tmp_path / "missing.yml")]) == 2


def test_show_runs_nothing(tmp_path, capsys):
    f = write(tmp_path / "f.yml", task("risk: zero, run: [touch, '%s/ran']" % tmp_path))
    assert main(["plan", str(f)]) == 0
    assert "touch" in capsys.readouterr().out and not (tmp_path / "ran").exists()


def test_the_plan_lines_up(tmp_path, capsys):
    (tmp_path / "f.yml").write_text("""
name: t
backout: {title: Undo, risk: medium, run: ['true']}
each:
  - {id: a, title: A, risk: zero, run: ['true']}
  - id: b
    title: A longer title
    risk: extreme
    confirm: erase it
    run: ['true']
    rehearse: {title: Something else, risk: low, run: ['true']}
""")
    assert main(["plan", "--no-color", str(tmp_path / "f.yml")]) == 0
    lines = capsys.readouterr().out.splitlines()
    risks = [(x, r) for x in lines for r in (" medium ", " zero ", " extreme ", " low ") if r in x]
    assert len(risks) == 4 and len({x.index(r) for x, r in risks}) == 1
    heads = [x for x in lines if "Risk" in x]
    assert len(heads) == 2 and {x.index("Risk") for x in heads} == {risks[0][0].index("medium")}
    assert {x.index("To go on") for x in heads} == {next(x for x, _ in risks if "erase it" in x).index("type erase it")}
