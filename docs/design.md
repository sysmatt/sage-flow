# sage-flow: design

Status: 2026-12-29. The screen is approved (`docs/mockup.py`), and flow files can be
read, checked and run, with everything described here. The first real flow comes
next.

Each section says what's settled: **[Matt]** is a decision by Matt,
**[proposed]** is a suggestion waiting for a yes. Open questions are at the end.

Background, and the first real job: `docs/handoff-wizard-ui.md` in
`sysmatt-deploy`. Where the two disagree, this document wins.

## What it is

sage-flow walks a human through a delicate operation: preparation, checks before,
the change, checks after, and a way back if it goes wrong. It goes through a list
of targets, asks for confirmation according to risk, and logs everything.
**[Matt]**

What it isn't:

- **Not for unattended runs.** A human always operates it. **[Matt]** So it
  refuses to start without a terminal, and has no "yes to everything" option.
  **[proposed]** Jobs that also run on a timer, like the weekly headscale drill,
  keep their steps in scripts and playbooks that work without sage-flow.
- **Not a replacement for Ansible or pew.** Tasks call them.
- **Not parallel.** One task on one target at a time. A task may do parallel work
  inside, e.g. a playbook over many hosts. **[proposed]**

## Glossary

| Term | Meaning |
|---|---|
| **flow** | A chain of tasks plus its settings, in one config file |
| **chain** | The ordered tasks of a flow |
| **task** | One step: a command, something the human does, or a handoff to another flow |
| **target** | What the chain is applied to, usually a host |
| **queue** | The targets still to do, in order. The human can change it |
| **risk** | A task's tag that decides how it's confirmed |
| **gate** | Any point where sage-flow waits for the human |
| **backout** | The way back when a task fails: a command or another flow |
| **run** | One execution of a flow, with its own directory of state and logs. Resuming continues the same run |

## Risk and confirmation

**[Matt]**

| Risk | For | To go on |
|---|---|---|
| `zero` | Read-only checks, showing state, non-disruptive backups | nothing, it just runs |
| `low` | | Enter |
| `medium` | | `yes` |
| `high` | | `YES` |
| `extreme` | | text defined by the flow, e.g. the full hostname or the name of what gets deleted |

Rules around it, **[proposed]** unless marked:

- `risk` is required on every task. A missing tag is an error, not `zero`.
- Matching is exact: `yes` doesn't pass a `high` gate.
- **Input that doesn't match does nothing**: the gate repeats until it gets a real
  answer or command. Stopping is an explicit `stop`. **[Matt]**
- Keys pressed before a gate appears are thrown away. Otherwise an extra Enter
  during a long task would confirm the next `low` gate.
- `extreme` text may use variables. If it comes out empty, the run refuses to
  start, because Enter would then confirm it.
- A gate shows the facts the decision depends on, what will happen, and **what
  stopping here means**. For a router that's "only backed up"; for a headscale
  promote it's "the control plane stays down".

Every gate also takes commands, and `?` lists the ones that work at that gate.
**[Matt]** The usual ones:

| Command | Does |
|---|---|
| `list` | The queue |
| `reorder` | Change the order of the remaining targets |
| `drop`, `restore` | Take a target out of the queue, or put a dropped one back |
| `skip` | Leave this target and go to the next |
| `stop` | End the run here; it can be resumed |
| `plan` | The whole flow, with a mark for what's done and where we are **[Matt]** |
| `status` | Every target so far |
| `show` | The exact command the next task runs |
| `output` | Full output of the last task |
| `note <text>` | Put a remark in the log |

**Targets can't be added during a run.** That's done before starting it. **[Matt]**

## Targets and the queue

sage-flow is **handed** the order; the human can override it, since they may know
something the flow's author didn't. **[Matt]**

Targets come from, first one that's set **[proposed]**:

1. `--targets a,b,c`: that order
2. `--limit <pattern>`: narrows down the flow's group, in the group's order
3. the flow's own `targets`: a list, or an Ansible group whose order counts

Ansible keeps the order of the inventory file (checked with `mikrotik_routers`).
Which inventory to use is a setting, like pew's `ansible_config`.

A flow may also have no targets. Its chain then runs once.

**The first gate of every run is the queue.** **[Matt]** Enter accepts it:

```
  ┏━━ Queue
  ┃   1  router1
  ┃   2  router2
  ┃   3  router3
  ┃      • Do the others first. They're reached through it
  ┃        ↳ inventory/host_vars/router3.yml:4
  ┃
  ┃ Hit Enter to start, or a number or name to do that one now · drop 2 · ?
  ┗━━ ▶
```

**A number or a name means: this one now, the others stay in the queue.** **[Matt]**
It works here and at the gate between targets, so the human can go through the list
in any order, one pick at a time. `2` or `router2` starts right away; until the first
task with a risk nothing asks again, but that one names the target. `3 1` puts these
two first, and the new queue is shown and asked about again. After a target that
went wrong, the pick becomes the next one, and still needs `yes`.

A name can be shortened, for a pick and in `drop`, `move` and `restore`. The first that
fits: the full name, the part before the first dot, the start of just one name.
Never the middle of a name. If it fits several, or could be the start of a command,
nothing happens and it's asked again. Commands win over names; `run NAME` takes a
target that's called like one.

`reorder`, later in the run, only changes the order: there a number doesn't start
anything.

**Notes tell the human what to know about a target**, each with the file it comes
from. **[Matt]** They're in the queue, and in the question before that target. They
come from the flow's `target_notes`, and if its targets are a group, also from the
Ansible inventory. What's true of a host whatever the operation goes there;
`target_notes` is for what only matters to one flow.

```yaml
# group_vars/data_disks.yml
sage_flow_note_disks: Has a data disk to unlock after a reboot
# host_vars/router3.yml
sage_flow_note_order: Do the others first. They're reached through it
```

There's no setting for the order, only notes. **[Matt]** An order is always before or
after something specific, and the human knows the situation.

- Every variable called `sage_flow_note` or `sage_flow_note_<anything>` counts, in the
  order of their names, and then the flow's own note. Ansible doesn't merge variables:
  if two groups set the same name, one of them is lost. So each note gets its own name.
- The file and line come from a part of Ansible (2.19 and later) that isn't meant for
  others. If it's missing, the notes are shown without them.
- They're read with Ansible's `debug` module, which contacts no host. Only these
  variables are asked for: `ansible-inventory` would hand over all of them, decrypted
  secrets included. Jinja works in them, without facts.
- If they can't be read, the run doesn't start: a missing warning would go unnoticed.
- They're read again on resume. `sage-flow plan` runs nothing, so it doesn't show them;
  `plan` during a run does.

**There's always a gate between targets**, `Next: <target>`, so there is a regular
moment to list, reorder, drop or stop, even in a chain of `zero` tasks. **[Matt]**
It's `low` unless the flow says otherwise. **[proposed]** After a change to the queue
it's asked again, so that Enter always means the target it names. **[proposed]**

### Target states

| State | Meaning | On resume |
|---|---|---|
| `queued` | Not started | runs |
| `running` | Being worked on | |
| `completed` | Chain finished | left alone |
| `skipped` | The human skipped it, before or during its chain, e.g. because it was already up to date | offered |
| `failed` | A task failed, and no backout was run | offered |
| `stopped` | The human stopped partway through its chain | offered |
| `interrupted` | sage-flow itself died; the last task's outcome is **unknown** | offered, with a warning |
| `backed out` | Failed, and the backout worked | offered, from the start |
| `backing out` | The backout is running | becomes `backout failed` |
| `backout failed` | Needs a human | offered, from the start |

Dropped targets leave the queue but stay in the log. In the summary at the end, more
than three that are still queued, or dropped, are one line: "38 still queued".

## The flow file

One YAML file per flow. **[Matt: a single conf file; proposed: YAML]** Flows are
written by hand or by an agent, so they need comments and readable nesting, and
PyYAML is on every Ansible control node.

The chain has three parts **[proposed]**:

- `before`: once, before the first target (preparation)
- `each`: for every target
- `after`: once, when the queue is done

One target goes through all of `each` before the next one starts. Work that should
cover all targets first, e.g. backing up everything, goes in `before`, where
`{{ targets }}` is the whole queue.

A sketch of the MikroTik upgrade:

```yaml
name: mikrotik-upgrade
description: Upgrade RouterOS and firmware, one router at a time
workdir: ~/workspace/sysmatt-deploy     # relative paths start here

targets: { group: mikrotik_routers }
target_notes:
  router3: Do the others first. They're reached through it

each:
  - id: versions
    title: Versions
    risk: zero
    output: show                        # the human reads this before the gate
    rehearse: run
    run: [./ap, playbooks/mikrotik_status.yml, --limit, "{{ target }}"]

  - id: before
    title: Tests before
    risk: zero
    rehearse: run
    baseline: true                      # not repeated on a retry, see Resume
    run: [./ap, playbooks/mikrotik_check.yml, --limit, "{{ target }}",
          -e, "save_baseline={{ state_dir }}/baseline.json"]

  - id: backup
    title: Backup
    risk: zero
    run: [./ap, playbooks/mikrotik_backup.yml, --limit, "{{ target }}", -e, mikrotik_backup_tag=pre-upgrade]

  - id: upgrade
    title: Upgrade
    risk: high
    ask: |
      Installs the newest RouterOS (see Versions above) and reboots twice.
      The router's network goes down, and everything behind it.
    if_stopped: The router is backed up, nothing else was changed.
    timeout: 20m
    run: [./ap, playbooks/mikrotik_upgrade_one.yml, --limit, "{{ target }}"]
    rehearse:                           # an alternate, with its own risk
      risk: medium
      run: [./ap, playbooks/mikrotik_reboot_one.yml, --limit, "{{ target }}"]

  - id: versions-after
    title: Versions after               # asks the router; fails if it isn't current
    risk: zero
    run: [./ap, playbooks/mikrotik_status.yml, --limit, "{{ target }}", -e, require_current=true]

  - id: after
    title: Tests after
    risk: zero
    rehearse: run
    timeout: 12m
    run: [./ap, playbooks/mikrotik_check.yml, --limit, "{{ target }}",
          -e, "baseline={{ state_dir }}/baseline.json"]
```

This was the sketch. The real one is `sysmatt-deploy/flows/mikrotik-upgrade.yml`, with
playbooks of its own.

### Task settings

| Key | Meaning |
|---|---|
| `id`, `title` | Name in config and log; name on screen |
| `risk` | Required |
| `confirm` | The text to type; required for `extreme`, not allowed elsewhere |
| `run` | The command. A list runs as is; a string goes through `bash -euo pipefail -c`, so any failing line fails the task |
| `manual` | Instead of `run`: instructions for the human, see below |
| `until` | With `manual`: a command that passes when it's done |
| `unless` | A command that passes when the task isn't needed, see below |
| `flow` | Instead of `run`: hand off to another flow; `with` passes it variables |
| `ask`, `if_stopped` | Text for the gate |
| `output` | `scroll` puts the output on screen while it runs, `show` when it has ended; default is only the last line, the rest in the log |
| `backout` | See below. Also a setting of the whole flow |
| `rehearse` | `show` (default), `run`, or an alternate, see Rehearsal |
| `timeout` | After this, ask the human: keep waiting, or kill it |
| `baseline` | Records the state before the change: not repeated on a retry |
| `interactive` | Give the command the real terminal, for passphrases |
| `sensitive` | Don't record the output; the log says it was withheld |

Variables use Jinja2, the same as Ansible: `target`, `targets`, `state_dir` and
each of the flow's `vars` by name. `-e key=value` overrides a var, and one without a
value in the flow has to be given that way. All of them are known before the first
task, so every command and every `extreme` text is worked out, and any mistake
found, before anything runs.

`sage-flow check <file>` validates everything that can be checked without running:
unknown keys, missing risk, missing scripts, loops between flows. It warns about a
`medium` or higher task that no `zero` task follows: a change nobody verifies.

### A task that may not be needed

Nobody should have to type `YES` for something that then does nothing. **[Matt]**
`unless` is a quick, read-only command that runs just before the question:

```yaml
  - id: reboot
    risk: high
    unless: [scripts/reboot-not-due.sh, "{{ target }}"]
    run: [scripts/reboot.sh, "{{ target }}"]
```

- **If it passes, the task counts as passed** without asking, and its last line says why:
  `✔ Reboot   not needed: running the newest kernel`.
- **If it fails, for whatever reason, the human is asked**, and what it printed comes
  first in the question. So one that's broken never leaves out a task.
- It runs again on a retry and on resume. In a rehearsal it only runs if the task does.
- `skip` isn't for this: it leaves the whole target.

### Waiting for a person

A `manual` task shows what to do and waits: unlock a disk, power-cycle a router,
change a DNS record by hand. With `until:` (a command that's tried every few
seconds) it goes on by itself once it's done, or straight away if there was nothing
to do; without it, the human confirms according to the task's risk. **[proposed]**

Details **[proposed]**:

- With `until`, a risk above `zero` is confirmed before the human starts. Without
  `until`, the risk can't be `zero`, since nobody would be asked whether it's done.
- `problem` says that it can't be done or didn't work, and leads to the usual gate
  after a failure. Without `until` it's a choice at the gate; while waiting, it's in
  the Ctrl-C menu, along with `stop` and `skip`.
- The output of `until` is logged only when it differs from the try before.
- Stopping while waiting for a change leaves it `unknown`: it may be half done.

### Commands that ask something themselves

An `interactive` task gets the real terminal: for a passphrase, or a program with
its own questions. Every key goes to the command, Ctrl-C too, so **Ctrl-]** opens
sage-flow's menu instead. What the command prints while the menu is open is shown
afterwards. If the terminal is lost, the command gets an end of input (Ctrl-D), so
that it doesn't wait for an answer forever. **[proposed]**

## Pass or fail, and nothing else

**A task passes or fails: exit code 0, or anything else.** sage-flow reads no other
result. **[Matt]**

**A change is never trusted on its own word.** That it worked is established by a
separate check task, which asks the target itself. **[Matt]** The router upgrade
passing means only that the playbook ended well; "Versions after" and "Tests after"
decide whether the router is upgraded and healthy.

An earlier draft let tasks hand data back in a JSON file (`SAGE_FLOW_RESULT`). It's
dropped, because each use has a simpler answer:

| It was for | Instead |
|---|---|
| Facts in a gate, like the new version number | The check before it has `output: show`, so its own output is on screen right above the gate |
| "Nothing to do for this target" | The human sees that in the check's output and types `skip` |
| Comparing after with before | A directory for files, below |

**`state_dir`** is where tasks pass data to later tasks of the same target, such as
the state before a change, to compare with the state after. It's a directory on the
machine sage-flow runs on, also in the environment as `SAGE_FLOW_STATE_DIR`.
**[Matt]**

- Each target has its own, and it's **empty when the target starts**. Nothing carries
  over from an earlier run. **[Matt]**
- `resume` continues the same run, so it finds the files still there. Asking for a new
  baseline starts with an empty directory again. **[proposed]**
- sage-flow never reads what's in it, and keeps it with the run's logs.

For progress, sage-flow shows the command's latest line and the elapsed time, which
moves every second. A script that prints what it's waiting for gets that on screen
without doing anything special.

## When a task fails

Everything stops at a gate (from the handoff doc: the first failure stops the run). It
shows the last lines of output, where the full log is, and what has and hasn't been
done, then offers:

| Choice | |
|---|---|
| `retry` | Run the task again |
| `verify` | Run the check tasks that follow, see below |
| `backout` | If one applies; needs its own confirmation |
| `skip` | Mark the target failed, go on to the next. Needs `yes` |
| `stop` | End the run, resume later |

**`verify`** **[Matt]**: if a change's "it worked" isn't trusted, neither is its
"it failed". One router's upgrade was reported as failed because the reboot cut the
SSH session, though it had worked. `verify` runs the `zero` tasks right after the
failed one. If they all pass, `yes` continues the chain from there, and the log says
the task failed but was verified. If any fails, we're back at this gate.

It's offered only when a change failed. A failed check can't be waved through: if
the check is wrong, fix the flow, then resume.

### Backout

A backout is a command, or a handoff to another flow. It's always offered, never
automatic: the human confirms that we're diverting to it. **[Matt]**

What the right way back is depends on how far the chain got. So the flow can have a
global backout, and any task can replace it, for itself and the tasks after it.
`backout: none` means there's no way back from here on. **[Matt]**

```yaml
backout:                # global
  title: Start the old primary again
  risk: medium
  run: [...]            # or  flow: headscale-restore

each:
  - id: check-spare     # global
  - id: fence-old       # global
  - id: restore         # global
  - id: start-new
    backout: {title: Stop the new one, start the old one, risk: high, run: [...]}
  - id: move-dns
    backout: none       # past the point of no return
  - id: verify          # still none
```

| Fails at | Offered |
|---|---|
| `check-spare`, `fence-old`, `restore` | the global one |
| `start-new` | its own |
| `move-dns`, `verify` | none; the gate says we're past the point of no return |

- The global backout covers `each`. A task in `before` or `after` can have its own.
  **[proposed]**
- Each target starts with the global backout again. **[proposed]**
- The gate lists what has been done so far, so the human can tell whether there's
  anything to undo. **[proposed]**
- The same backout is offered when the human types `stop` partway through a chain,
  since that can leave things just as broken as a failure. **[proposed]**
- A gate whose task sets `backout: none` says so before asking. **[proposed]**
- A backout is never `zero` or `low`.
- If it fails, everything stops. A backout has no backout of its own.
- After it works, the target is `backed out`, and going on to the next one takes a
  `yes`.

### Handing off to another flow

The other flow gets the target and any variables passed to it, and runs with its own
gates and its own run directory, linked from the parent's log. The parent waits, and
takes over its result. **[proposed]**

Details **[proposed]**:

- It gets the current target if it uses targets at all. Without a current target it
  uses its own.
- A handoff passes only if the other flow completed every target. A target skipped
  there counts as a failure here.
- When it fails, the parent's gate also offers `continue`: go on with the other
  flow's run where it ended. `retry` starts a new one.
- `stop` in the other flow stops the parent too. After a failure there, the parent's
  gate comes first, since it may have a backout of its own.
- `sage-flow resume` picks the parent, which offers `continue` for the other run. A
  backout's run isn't reachable that way, so it's resumed by name.
- `plan` shows the other flow's tasks too, and mistakes in it are found before the
  parent's first task.

## Stopping, dying and resuming

- **Ctrl-C** never kills a task straight away. Killing an upgrade halfway is the
  worst outcome, so it opens a menu while the task keeps running: `wait`, `stop`
  (after this task), or `kill` (needs `YES`). It takes the queue commands too, so
  `reorder` is possible at any time. The menu closes by itself when the task ends.
  Tasks run in their own session, so the terminal's Ctrl-C doesn't reach them.
- **A task over its `timeout`** opens the same menu, and again after the same time.
- **Lost connection** (SSH drops, terminal closed): sage-flow finishes the current
  task, saves its result, and stops before the next one. Running in `tmux` is still
  better.
- **sage-flow killed, or a power cut**: the target is `interrupted`. The state file
  is written before and after every task, so we know which one was running, but not
  how it ended.

`sage-flow resume` continues a run. **[Matt]** It shows every target's state, then
starts with the queue gate as always:

```
  router1   completed
  router2   failed at "Upgrade", 14 minutes ago
  router3   queued

  1  pick up where we left off: router2 from "Upgrade", then router3
  2  retry the failed ones from the start, then the rest
  3  only the ones never tried: router3
```

Details **[proposed]**:

- A target that failed goes on at the same gate as before: `retry`, `verify`,
  `backout`. Often that's `retry` with a fixed flow, or `verify` after a power cut.
- After a backout the target starts from the beginning.
- Targets that aren't chosen can still be put back with `restore`.

Two traps **[proposed]**:

- **The baseline.** Starting router2 over would run "Tests before" on a router that
  may be broken, and the broken state would become what "after" is compared with. So
  a `baseline` task that passed isn't run again, unless the human asks for a new
  baseline.
- **The flow file changed**, often because fixing it was the point. Every run keeps a
  copy of its flow. If the current file differs, resume shows the diff and asks
  which one to use.

Two runs can't work on the same target at once on one machine (a lock per target).
Nothing prevents it across machines.

## Rehearsal

**`sage-flow run` is the real thing, `sage-flow rehearse` the practice run**, mainly for
developing a flow. Flows are meant to be tested and trusted, and the gates and checks
protect a real run. **[Matt]** (This reverses the handoff doc, where rehearsal was the
default.)

What a rehearsal does is set for each task **[Matt]**:

| `rehearse` | In a rehearsal |
|---|---|
| `show` (default) | Prints what it would have done, runs nothing |
| `run` | Runs it for real; meant for checks |
| an alternate | Runs that instead, e.g. a plain reboot in place of an upgrade |

Details **[proposed]**:

- A task that's only shown says what it would have asked ("would need YES"), and
  Enter goes on.
- `run` and alternates are confirmed as usual. An alternate may have its own `risk`;
  otherwise it has the task's. It can be disruptive too: the router one reboots.
- A handoff with `rehearse: run` rehearses the other flow.
- A backout is only shown, unless it has its own `rehearse`.
- `check` warns about `rehearse: run` on a task above `zero`.
- The header shows `REHEARSAL` or `REAL RUN` for the whole run, and so does the log.

## Logging

**Everything is logged: every line of output and every input from the user.**
**[Matt]**

Each run has a directory, readable only by its user:

```
~/.local/state/sage/flow/runs/20261229-141502-mikrotik-upgrade/
  flow.yml        the flow as it was at the start
  state.json      targets, tasks, pass or fail: what resume reads
  log.txt         for humans: plain text, every line with a timestamp
  events.jsonl    the same for programs: gates, answers, commands, exit codes
  targets/        a state_dir for each target
```

- Every gate is logged with what was shown, what was typed and when, input that
  didn't match included.
- **One exception: secrets.** For an `interactive` task, what appears on screen is
  logged, but not keys that aren't echoed. That's how a passphrase stays out of the
  log. Output of a `sensitive` task is left out, and the log says so.
- Nothing is deleted automatically. `sage-flow runs` lists them.

### System log

Runs are also logged to the system log. **[Matt]** How **[proposed]**:

- Native journald entries like those of sage-vitals (`SYSLOG_IDENTIFIER=sage-flow`),
  with `SAGE_FLOW`, `SAGE_RUN`, `SAGE_TARGET` and `SAGE_TASK` as fields. Plain syslog
  where there's no journald; rsyslog picks it up either way.
- It gets every event: start and end of the run, each gate, what was typed, each
  command, pass or fail, backouts. Failures at a higher priority.
- Whether command output goes there too is a setting, `syslog`: `events` (default) or
  `full`. **[Matt: configurable]** It can be set for one run (`--syslog full`), in a
  flow, or in the config files; the first of these that's set wins. The default leaves
  it out, since it can be long and more people and machines can read the system log.
- The first entry says where the run's own log is. That one always has everything.
- Output of `sensitive` tasks is in neither.

## On screen

A normal scrolling terminal with a live status area at the bottom, not full screen.
**[Matt]** It should look like a sibling of pew and sage-vitals: pew's footer,
spinner and symbols (`✔ ✘ ▲ ◌`), sage-vitals' brackets and colors.

```
 mikrotik-upgrade   REAL RUN                                target 2 of 3: router2

  ✔ Versions                                                                 4s
    │ ROUTER    ROUTEROS   NEWEST    FIRMWARE   UPTIME   RESULT
    │ router2   7.24.4     7.25.3    7.24.4     11w6d    upgrade waiting
  ✔ Tests before    Everything passed after 8s                               9s
  ✔ Backup                                                                  12s

  ┏━━ HIGH RISK · Upgrade router2
  ┃ Installs the newest RouterOS (see Versions above) and reboots twice.
  ┃ The router's network goes down, and everything behind it.
  ┃
  ┃ If you stop here: the router is backed up, nothing else was changed.
  ┗━━ Type YES to go on, ? for other commands: YES

 ─────────────────────────────────────────────────────────────────────────────
  ⠹ Upgrade         waiting for the router to come back           0:42 of 20:00
  ✔ 1 done  ⠹ 1 running  ◌ 1 queued                 log: ~/.local/state/sage/...
```

- Finished tasks scroll up as one line each, plus their output if the task has
  `output: show`. With `output: scroll` it scrolls by while the task runs, one row for
  each line, above the footer. Everything goes to the log; `--verbose` scrolls all of it.
- The prompt is a triangle that blinks, with a blinking cursor. **[Matt]** A terminal
  that can't blink shows a steady one.
- For that, checks should print something short and readable. Plain Ansible output
  is too noisy, so a flow is better off calling the script behind a playbook, or a
  wrapper that prints only the result.
- Each risk has its own color, and its name is always spelled out.
- `--quiet`, `--no-color`, `NO_COLOR`. Files are plain text.
- The look gets a throwaway mock-up before anything is built.

## Commands

```
sage-flow list                    known flows, from all the known places
sage-flow plan <flow>             its chain, risks and commands (also: show)
sage-flow check <file>            validate
sage-flow rehearse <flow|file>    practice, see Rehearsal; takes the same options as run
sage-flow run <flow|file>         the real thing
    --targets a,b  --limit PATTERN  -e key=value  --syslog full  --verbose
sage-flow runs                    earlier runs and how they ended
sage-flow resume [run]            the latest unfinished one by default
sage-flow log [run]               read a run's log
```

`list` and running a one-off file from the command line: **[Matt]**. The rest is
proposed.

Exit codes: 0 finished and nothing failed, 1 something failed, 2 wrong usage or an invalid
flow, 3 stopped by the human with work left.

## Files

| What | Where |
|---|---|
| Global config | `/etc/sage/flow/config.yml` **[Matt: /etc/sage/flow/]** |
| Catalog | `/etc/sage/flow/flows.d/*.yml`, plus the directories in `flow_paths` |
| User preferences | `~/.config/sage/flow/config.yml` |
| Runs | `~/.local/state/sage/flow/runs/` |

- `flow_paths` lets a repo carry its own flows. The router flow then lives in
  `sysmatt-deploy/flows/` next to the playbooks it calls and is versioned with them.
  **[Matt]**
  This repo holds only the engine and made-up examples, no real hostnames.
- The current directory isn't searched: a flow is code, and shouldn't turn up in the
  catalog because of where you happen to be standing. Pass the file instead.
- Two flows with the same name are an error that names both files. Neither silently
  wins.

### Flows written by an agent

An agent can write a one-off flow, and the human runs it. The risk tags are then only
as good as the agent's judgment. So the first gate of a flow that isn't from the
catalog shows the plan (every command with its risk) before the queue. An agent
can't operate sage-flow itself, since that takes a terminal. **[proposed]**

## Building it

**[proposed]** unless marked.

- Python 3.10+, its own package, installed with pipx like pew.
- Dependencies: PyYAML, Jinja2 and **Rich** **[Matt]** for the live area, tables and wrapping.
  pew draws its own footer to stay free of dependencies, but pipx makes them
  harmless, and gates that interrupt a live area are fiddly to do by hand.
- The engine knows nothing about the screen: it emits events, and the screen and the
  log each consume them. So the log can't miss anything the screen shows.
- **No special playback mode.** Fake flows in `examples/` call a small script that
  prints recorded lines at a set speed and then succeeds or fails. That tests the
  real engine without any real host.

### Test cases from real failures

| What happened | What sage-flow has to do |
|---|---|
| The reboot cut the SSH session, and the run ended although it had worked | `verify` at the failure gate asks the router itself, then the chain goes on |
| Services waited for a disk to be unlocked | A `manual` task with `until` |
| Headscale promote fails after fencing the old primary (a case from its design, not a real failure) | The global backout is offered |
| A problem surfaced nine hours later | Logs are complete and kept |

### Steps

1. Agree on this document
2. Mock-up of the screen: done, `docs/mockup.py`
3. Flow file: loading, validation, `list`, `show`, `check`: built
4. Engine: chain, gates, queue, rehearsal, log and state, with fake flows: built
5. Failures: retry, verify, backout, Ctrl-C, resume: built
6. `manual`, `interactive`, handoff to another flow: built
7. First real flow: the MikroTik upgrade, `flows/mikrotik-upgrade.yml` in
   `sysmatt-deploy`: rehearsed on test1, a real upgrade is still to come
8. A role that installs it, `deploy_sage_flow` in `sysmatt-deploy`: built

## Open questions

None right now.

## Decisions

| Date | Decision |
|---|---|
| 2026-12-29 | Named sage-flow, in its own repo |
| 2026-12-29 | General runner for delicate operations; always operated by a human |
| 2026-12-29 | Five risk levels decide the confirmation |
| 2026-12-29 | Target order is handed in; the human can reorder or drop at any gate |
| 2026-12-29 | Scrolling terminal, not full screen |
| 2026-12-29 | Everything is logged, input included |
| 2026-12-29 | A gate repeats until it gets a real answer; a typo never stops the run |
| 2026-12-29 | Always a gate between targets. Targets can be dropped, never added, during a run |
| 2026-12-29 | `yes` for medium and `YES` for high are different enough |
| 2026-12-29 | A global backout, which tasks can replace from their point on, or end with `none` |
| 2026-12-29 | Tasks only pass or fail; separate checks verify the target itself |
| 2026-12-29 | A real run is the default. `--rehearse` is for developing flows; a task is only shown, unless it says `run` or has an alternate |
| 2026-12-29 | Rich for the screen; `sysmatt-deploy/flows/` is a catalog path |
| 2026-12-29 | `verify`: a failed change may continue if the checks after it pass |
| 2026-12-29 | `state_dir`: per target, empty at the start, for passing data between tasks |
| 2026-12-29 | `plan` shows the whole flow, at every gate and on the command line |
| 2026-12-29 | The screen looks like the mock-up |
| 2026-12-29 | Runs also go to the system log; whether with full output is configurable |
| 2026-12-29 | `rehearse` is a command next to `plan` and `run`, not an option: you choose before naming the flow |
| 2026-12-29 | `problem` is the answer when a job by hand can't be done or didn't work |
| 2026-12-29 | What a flow calls is named `sage-flow-<subject>-<step>`, `.yml` or `.sh`; flow files have no prefix |
| 2026-12-29 | `output: scroll` per task, `--verbose` for all; the prompt and its cursor blink |
| 2026-12-31 | `unless` per task: a check just before the question. If it passes, the task isn't needed and nobody is asked |
