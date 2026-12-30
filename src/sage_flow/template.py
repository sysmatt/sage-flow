"""{{ variables }} in a flow, with Jinja2 as in Ansible. Undefined is an error."""
from __future__ import annotations

import shlex

import jinja2

RESERVED = ("target", "targets", "state_dir")

_env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True, autoescape=False,
                          trim_blocks=True, lstrip_blocks=True)      # a line with only {% if %} leaves nothing behind
_env.filters["quote"] = lambda v: shlex.quote(str(v))


class TemplateError(ValueError):
    pass


def render(text: str, values: dict) -> str:
    try:
        return _env.from_string(text).render(values)
    except jinja2.TemplateSyntaxError as e:
        raise TemplateError(f"template: {e.message}") from None
    except jinja2.UndefinedError as e:
        raise TemplateError(f"undefined variable: {e.message}") from None
    except Exception as e:   # a filter can raise anything
        raise TemplateError(f"template: {type(e).__name__}: {e}") from None


def command_text(command: list[str] | str | None) -> str:
    """As it could be pasted into a shell."""
    return command.rstrip() if isinstance(command, str) else shlex.join(command or [])


def action_text(a) -> str:
    """What an action does, on a line or more."""
    if a.run is not None:
        return command_text(a.run)
    if a.manual is not None:
        return f"by hand: {a.manual}" + (f"\ndone when: {command_text(a.until)}" if a.until is not None else "")
    return f"flow {a.flow}" + "".join(f" {k}={shlex.quote(v)}" for k, v in a.pass_vars.items())


def render_command(command: list[str] | str, values: dict) -> list[str] | str:
    if isinstance(command, str):
        return render(command, values)
    return [render(a, values) for a in command]
