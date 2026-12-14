"""A secret file fed to a command through a redirect is read, whatever the command.

The secret-read check knew the commands that print a file named as an argument (``cat``, ``sort``, ``base64``…),
so ``tr a b < ~/.aws/credentials``, ``xargs -0 < ~/.ssh/id_rsa`` and a loop ending ``done < .env`` read a secret
without being asked about: the command was not one of them, and the file was not its argument. An input redirect
hands the file's bytes to the command whatever it is — so it is a read, unless the command only reports on what it
was given (``wc -c``), as a lister never reads.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from igni_core.core.hooks.bypass_rules import flag_shell, flag_shell_read
from igni_core.core.hooks.bypass_tool_kind import ToolKind
from igni_core.core.hooks.secret_files import SecretFiles

SECRET = "reads a credential or secret file"  # noqa: S105 — the rule's reason, not a secret

THROUGH_A_REDIRECT = [
    "tr a b < ~/.aws/credentials",
    "tr a b <~/.aws/credentials",
    "xargs -0 < ~/.ssh/id_rsa",
    "while read line; do echo $line; done < .env",
    'python3 script.py < "$HOME/.netrc"',
    "node read.js 0< ~/.npmrc",
    "cd app && awkward-tool --quiet < ./secrets/credentials.json",
]

NOT_A_SECRET_READ = [
    "wc -c < ~/.ssh/id_rsa",
    "tr a b < notes.txt",
    "sort < .env.example",
    "cat <<EOF",
    "exec 3<&0",
    "diff <(ls) <(ls -a)",
    "tr a b < README.md > out.txt",
]


@pytest.mark.parametrize("command", THROUGH_A_REDIRECT)
def test_a_secret_handed_to_any_command_is_read(command):
    assert SecretFiles.read_in(command)
    assert flag_shell(command, Path(".")) == SECRET
    assert ToolKind.of("run_shell_command").rule({"command": command}, Path(".")) == SECRET


@pytest.mark.parametrize("command", NOT_A_SECRET_READ)
def test_neither_is_anything_else(command):
    assert not SecretFiles.read_in(command)
    assert flag_shell(command, Path(".")) is None


def test_a_reader_fed_a_secret_is_asked_about_too():
    """A redirect makes no command read-only, so the shell rules see it: a reader, and not a lister."""
    assert flag_shell("head -c 40 < ~/.aws/credentials", Path(".")) == SECRET
    assert flag_shell("wc -l < ~/.aws/credentials", Path(".")) is None
    assert flag_shell_read("head -c 40 < ~/.aws/credentials") is None, (
        "not read-only: the shell rules decide"
    )
