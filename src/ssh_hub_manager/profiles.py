"""Build a one-time remote Bash initialization command.

The profile is trusted operator configuration, never a client-supplied command.
No profile means the target's normal interactive login shell, including ash.
"""

from __future__ import annotations

import re
import shlex

from .models import InitProfile


class ProfileError(ValueError):
    pass


def _cwd_argument(cwd: str) -> str:
    if cwd == "~":
        return '"$HOME"'
    if cwd.startswith("~/"):
        return '"$HOME"/' + shlex.quote(cwd[2:])
    return shlex.quote(cwd)


def build_profile_command(profile: InitProfile | None) -> str | None:
    if profile is None:
        return None
    # The rcfile is read by the actual interactive Bash, not a disposable
    # setup shell. Non-exported variables, aliases, functions and cwd survive.
    lines = [
        'rm -f -- "${BASH_SOURCE[0]}"',
        'if [ -r "$HOME/.bashrc" ]; then . "$HOME/.bashrc"; fi',
    ]
    if profile.cwd is not None:
        if "\x00" in profile.cwd or not profile.cwd.strip():
            raise ProfileError("invalid initialization cwd")
        lines.append(
            f"cd -- {_cwd_argument(profile.cwd)} || "
            "{ printf '%s\\n' 'SSH Hub: initialization cd failed' >&2; exit 1; }"
        )
    for name, value in profile.environment.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or "\x00" in value:
            raise ProfileError("invalid initialization environment")
        lines.append(f"export {name}={shlex.quote(value)}")
    for index, command in enumerate(profile.commands, 1):
        if not command.strip() or "\x00" in command:
            raise ProfileError("invalid initialization command")
        # Trusted commands execute in the interactive shell. Abort on a
        # nonzero final status without silently leaving a partial environment.
        lines.extend(["if ! {", command, "}; then",
                      f"  printf '%s\\n' 'SSH Hub: initialization command {index} failed' >&2",
                      "  exit 1", "fi"])
    rc_text = "\n".join(lines) + "\n"
    wrapper = "\n".join([
        'rc=$(mktemp "${TMPDIR:-/tmp}/ssh-hub-rc.XXXXXXXXXX") || exit 1',
        'trap \'rm -f -- "$rc"\' EXIT',
        f"printf '%s' {shlex.quote(rc_text)} > \"$rc\" || exit 1",
        'bash --rcfile "$rc" -i',
    ])
    # The target's normal shell interprets only this quoted bash invocation.
    return "exec bash -c " + shlex.quote(wrapper)
