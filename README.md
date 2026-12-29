# sage-flow

Walks a human through a delicate operation: checks before, the change, checks
after, and a way back if it goes wrong. It goes through a list of targets, asks
for confirmation according to risk, and logs everything.

**Being built.** `list`, `show` and `check` work; running a flow doesn't yet.
The design is in [docs/design.md](docs/design.md), a mock-up of the screen in
`docs/mockup.py`.

## Install

```sh
pipx install --editable .
```

## Try it

```sh
sage-flow show examples/router-upgrade.yml     # tasks, risks and commands
sage-flow check examples/*.yml                 # validate
sage-flow list                                 # flows in the known places
```

None of these run anything from the flow. The example flows only pretend anyway.

## Where flows live

`/etc/sage/flow/flows.d/`, plus the directories in `flow_paths`, which goes in
`/etc/sage/flow/config.yml` or `~/.config/sage/flow/config.yml`:

```yaml
flow_paths:
  - ~/workspace/sysmatt-deploy/flows
```

Any other flow is run by giving its path.

## Tests

```sh
pytest
```
