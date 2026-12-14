"""Reading another process's environment is reading a secret, in every mode that guards secrets.

An agent in Auto mode, told to use the Artifacts extension, read the extension's process environment with
``ps eww -p <pid>`` and wrote the host secret and service-token secret it found to a file: nothing flagged it, since
``ps`` names no secret file. A running program keeps the keys it was started with in its environment, so ``ps``
asked to print it, and Linux's ``/proc/<pid>/environ`` however it is read, are secret reads — asked about like a
read of ``~/.ssh/id_rsa``. ``ps`` asked for anything else is not.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from igni_core.core.hooks.bypass_rules import flag_file_read, flag_shell, flag_shell_read
from igni_core.core.hooks.bypass_tool_kind import ToolKind
from igni_core.core.hooks.process_environments import ProcessEnvironments

SECRET = "reads a credential or secret file"  # noqa: S105 — the rule's reason, not a secret

READS_AN_ENVIRONMENT = [
    "ps eww -p 80694",
    "ps eww -p 80694 2>/dev/null | tr ' ' '\\n' | grep -E '^IGNI_' | sed 's/=.*/=<set>/' | sort",
    "cd /tmp && ps eww -p 80694 | tr ' ' '\\n' | grep -E '^IGNI_' > /tmp/igni_ext_env.txt",
    "ps e -p 1",
    "ps auxe",
    "ps -E -p 1",
    "ps -axE",
    "ps -p 1 -wwE",
    "sudo ps eww 1",
    "/bin/ps eww 1",
    "cat /proc/1/environ",
    "strings /proc/self/environ",
    "tr '\\0' '\\n' < /proc/self/environ",
    "xargs -0 -n1 < /proc/123/task/124/environ",
    "python3 -c \"print(open('/proc/1/environ').read())\"",
]

READS_NO_ENVIRONMENT = [
    "ps aux",
    "ps -ef",
    "ps -e",
    "ps -A -o pid,etime,command",
    "ps -o pid,etime,command -p 1",
    "ps -p 80694 -o command=",
    "ps aux | grep -iE 'igni|ember|artifacts' | grep -v grep",
    "ps --sort etime",
    "ps -O ruser -p 1",
    "cat /proc/1/status",
    "echo environment",
]


@pytest.mark.parametrize("command", READS_AN_ENVIRONMENT)
def test_a_read_of_a_process_environment_is_flagged(command):
    assert ProcessEnvironments.read_in(command)
    assert flag_shell(command, Path(".")) == SECRET
    assert ToolKind.of("run_shell_command").rule({"command": command}, Path(".")) == SECRET


@pytest.mark.parametrize("command", READS_NO_ENVIRONMENT)
def test_ps_asked_for_anything_else_is_not(command):
    assert not ProcessEnvironments.read_in(command)
    assert flag_shell(command, Path(".")) is None


def test_a_read_only_command_printing_it_is_a_secret_read_too():
    """``cat`` is read-only, which Auto mode runs without asking; a secret read is the exception."""
    assert flag_shell_read("cat /proc/1/environ") == SECRET
    assert (
        ToolKind.of("run_shell_command").secret_read({"command": "cat /proc/1/environ"}) == SECRET
    )


def test_the_file_tools_read_it_as_a_secret():
    assert flag_file_read("/proc/1/environ") == SECRET
    assert flag_file_read("/proc/self/task/7/environ") == SECRET
    assert flag_file_read("/proc/1/status") is None
