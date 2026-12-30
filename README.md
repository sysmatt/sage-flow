# sage-flow

Walks a human through a delicate operation: checks before, the change, checks
after, and a way back if it goes wrong. It goes through a list of targets, asks
for confirmation according to risk, and logs everything.

**Being built.** Flows run, with retry, verify, backout and resume. Tasks done by
hand, interactive commands and handoffs to other flows come next.
The design is in [docs/design.md](docs/design.md), a mock-up of the screen in
`docs/mockup.py`.

## Install

```sh
pipx install --editable .
```

## Try it

```sh
sage-flow plan examples/router-upgrade.yml     # tasks, risks and commands
sage-flow check examples/*.yml                 # validate
sage-flow list                                 # flows in the known places
```

None of these run anything from the flow. This does, though the example only
pretends:

```sh
sage-flow run examples/router-upgrade.yml              # the real thing
sage-flow run examples/router-upgrade.yml --rehearse
sage-flow resume                                       # go on with the latest
sage-flow runs                                         # earlier runs
sage-flow log                                          # the latest one's log
journalctl -t sage-flow                                # the system log
```

In the example, router2 and router3 go wrong on purpose. At any question, `?` lists
what else you can type, and `plan` shows where you are. Ctrl-C during a task opens a
menu. Logs are in
`~/.local/state/sage/flow/runs/`.

## Where flows live

`/etc/sage/flow/flows.d/`, plus the directories in `flow_paths`, which goes in
`/etc/sage/flow/config.yml` or `~/.config/sage/flow/config.yml`:

```yaml
flow_paths:
  - ~/workspace/sysmatt-deploy/flows
syslog: events        # or full, for command output too
```

Any other flow is run by giving its path.

## Tests

```sh
pytest
```
