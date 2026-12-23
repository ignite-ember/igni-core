"""In a cloud VM, every command igni starts runs as the image's unprivileged user; igni stays root.

The image names the user (``IGNI_AGENT_USER``) and keeps igni's settings, credentials, token and policy
root's, so a command a person approves cannot change them (docs/design/non-root-agent-commands.md). Every
child goes through ``subprocess.Popen`` (asyncio's included), so the policy is asserted there: the ids, groups
and environment a child is given, the services igni keeps as itself, and that nothing changes where no user
is named. The real drop needs root: those tests run in CI's Linux container and skip elsewhere.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from igni_core.core.agent_user.lookup import AgentUserLookup
from igni_core.core.agent_user.schemas import AgentIdentity
from igni_core.core.agent_user.spawn_policy import AgentSpawnPolicy

PASSWD = "root:x:0:0:root:/root:/bin/bash\nigni-agent:x:1000:1000:igni agent:/home/igni-agent:/bin/bash\n"
GROUP = "root:x:0:\ndocker:x:999:igni-agent\nigni-agent:x:1000:\nstaff:x:50:a,igni-agent\nwheel:x:0:igni-agent\n"
AGENT = AgentIdentity(
    name="igni-agent",
    uid=1000,
    gid=1000,
    groups=(1000, 999),
    home="/home/igni-agent",
    login_shell="/bin/bash",
)


@pytest.fixture(autouse=True)
def _no_policy_left_behind():
    yield
    AgentSpawnPolicy.uninstall()


def _etc(tmp_path: Path, passwd: str = PASSWD, group: str = GROUP) -> Path:
    etc = tmp_path / "etc"
    etc.mkdir(exist_ok=True)
    (etc / "passwd").write_text(passwd)
    (etc / "group").write_text(group)
    return etc


def test_the_user_is_read_from_the_images_own_files_with_its_groups_and_never_group_zero(tmp_path):
    found = AgentUserLookup(_etc(tmp_path)).find("igni-agent")
    assert found == AgentIdentity(
        name="igni-agent",
        uid=1000,
        gid=1000,
        groups=(1000, 999, 50),
        home="/home/igni-agent",
        login_shell="/bin/bash",
    )


def test_a_root_or_missing_user_is_no_user(tmp_path):
    assert (
        AgentUserLookup(_etc(tmp_path, "igni-agent:x:0:1000::/h:/bin/sh\n")).find("igni-agent")
        is None
    )
    assert (
        AgentUserLookup(_etc(tmp_path, "igni-agent:x:1000:0::/h:/bin/sh\n")).find("igni-agent")
        is None
    )
    assert AgentUserLookup(_etc(tmp_path, "root:x:0:0::/root:/bin/sh\n")).find("igni-agent") is None
    assert AgentUserLookup(tmp_path / "nowhere").find("igni-agent") is None


def test_a_child_gets_the_users_home_name_and_path_and_keeps_its_own_values():
    env = AGENT.child_env({"HOME": "/root", "PATH": "/usr/bin:/bin", "X": "1"}, igni_home="/root")
    assert env["HOME"] == "/home/igni-agent"
    assert (env["USER"], env["LOGNAME"]) == ("igni-agent", "igni-agent")
    assert env["PATH"] == "/usr/lib/igni/agent-bin:/home/igni-agent/.local/bin:/usr/bin:/bin"
    assert env["NPM_CONFIG_PREFIX"] == "/home/igni-agent/.local"
    assert env["X"] == "1"
    # A caller that chose a HOME of its own keeps it, and the PATH is never doubled.
    again = AGENT.child_env(
        {"HOME": "/tmp/sandbox", "PATH": env["PATH"], "NPM_CONFIG_PREFIX": "/x"}, "/root"
    )
    assert again["HOME"] == "/tmp/sandbox"
    assert again["PATH"] == env["PATH"]
    assert again["NPM_CONFIG_PREFIX"] == "/x"


def test_with_the_policy_every_child_gets_the_users_ids_groups_and_environment():
    AgentSpawnPolicy.install(AGENT)
    kwargs: dict[str, Any] = {"env": {"HOME": os.environ.get("HOME", ""), "PATH": "/bin"}}
    AgentSpawnPolicy.apply(kwargs)
    assert (kwargs["user"], kwargs["group"], kwargs["extra_groups"]) == (1000, 1000, [1000, 999])
    assert kwargs["env"]["HOME"] == "/home/igni-agent"
    # No env given: igni's own, as the user's.
    bare: dict[str, Any] = {}
    AgentSpawnPolicy.apply(bare)
    assert bare["env"]["USER"] == "igni-agent"
    assert bare["user"] == 1000


def test_igni_s_own_services_and_a_callers_chosen_identity_are_left_alone():
    AgentSpawnPolicy.install(AGENT)
    with AgentSpawnPolicy.privileged():
        assert not AgentSpawnPolicy.applies()
        kwargs: dict[str, Any] = {}
        AgentSpawnPolicy.apply(kwargs)
        assert kwargs == {}
    assert AgentSpawnPolicy.applies()
    chosen: dict[str, Any] = {"user": 0}
    AgentSpawnPolicy.apply(chosen)
    assert chosen == {"user": 0}


def test_without_the_policy_nothing_changes():
    kwargs: dict[str, Any] = {"env": {"HOME": "/root"}}
    AgentSpawnPolicy.apply(kwargs)
    assert kwargs == {"env": {"HOME": "/root"}}
    assert subprocess.Popen.__name__ == "Popen"


def test_installing_routes_subprocess_and_asyncio_through_the_policy():
    seen: list[dict[str, Any]] = []
    real_apply = AgentSpawnPolicy.apply.__func__  # type: ignore[attr-defined]

    def spy(cls, kwargs):
        real_apply(cls, kwargs)
        seen.append({k: kwargs.get(k) for k in ("user", "group")})
        # The test process may not drop: run the child as itself, after recording what it was given.
        kwargs.pop("user", None), kwargs.pop("group", None), kwargs.pop("extra_groups", None)

    me = AgentIdentity(
        name="me",
        uid=os.getuid(),
        gid=os.getgid(),
        groups=(os.getgid(),),
        home="/tmp",
        login_shell="/bin/sh",
    )
    with mock.patch.object(AgentSpawnPolicy, "apply", classmethod(spy)):
        AgentSpawnPolicy.install(me)
        assert (
            subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True).returncode == 0
        )

        async def child() -> int:
            p = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
            return await p.wait()

        assert asyncio.run(child()) == 0
    assert seen == [{"user": os.getuid(), "group": os.getgid()}] * 2
    AgentSpawnPolicy.uninstall()
    assert subprocess.Popen.__name__ == "Popen"


def test_no_user_named_means_no_policy(monkeypatch, tmp_path):
    monkeypatch.delenv(AgentSpawnPolicy.ENV, raising=False)
    assert AgentSpawnPolicy.from_environment(_etc(tmp_path)) is None
    assert AgentSpawnPolicy.identity() is None


def test_a_named_user_igni_cannot_drop_to_is_one_warning_and_no_policy(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv(AgentSpawnPolicy.ENV, "igni-agent")
    with mock.patch.object(os, "geteuid", return_value=1000):
        assert AgentSpawnPolicy.from_environment(_etc(tmp_path)) is None
    assert "not root" in caplog.text
    caplog.clear()
    with mock.patch.object(os, "geteuid", return_value=0):
        assert (
            AgentSpawnPolicy.from_environment(_etc(tmp_path, "root:x:0:0::/root:/bin/sh\n")) is None
        )
    assert "no such unprivileged user" in caplog.text
    assert AgentSpawnPolicy.identity() is None


def test_a_named_user_as_root_installs_the_policy(monkeypatch, tmp_path):
    monkeypatch.setenv(AgentSpawnPolicy.ENV, "igni-agent")
    with mock.patch.object(os, "geteuid", return_value=0):
        found = AgentSpawnPolicy.from_environment(_etc(tmp_path))
    assert found is not None and found.uid == 1000
    assert AgentSpawnPolicy.identity() == found
    assert subprocess.Popen.__name__ == "_AgentPopen"


def test_the_decisions_service_is_started_as_igni_itself():
    from igni_core.core.decisions import endpoints

    source = Path(endpoints.__file__).read_text()
    start = source.index("with AgentSpawnPolicy.privileged():")
    assert "subprocess.Popen(" in source[start : start + 300]


root_only = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="dropping to another user needs root on Linux",
)


@root_only
def test_as_root_a_command_really_runs_as_the_user_and_igni_s_own_as_root(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o777)
    etc = _etc(
        tmp_path,
        f"root:x:0:0:root:/root:/bin/bash\nigni-agent:x:65534:65534::{home}:/bin/sh\n",
        "root:x:0:\nextra:x:4242:igni-agent\n",
    )
    with mock.patch.dict(os.environ, {AgentSpawnPolicy.ENV: "igni-agent"}):
        assert AgentSpawnPolicy.from_environment(etc) is not None
    out = subprocess.run(
        ["sh", "-c", 'echo "$(id -u) $(id -G) $HOME"'], capture_output=True, text=True, cwd=home
    )
    assert out.stdout.split() == ["65534", "65534", "4242", str(home)]

    async def child() -> str:
        p = await asyncio.create_subprocess_exec("id", "-u", stdout=asyncio.subprocess.PIPE)
        return (await p.communicate())[0].decode().strip()

    assert asyncio.run(child()) == "65534"
    with AgentSpawnPolicy.privileged():
        assert subprocess.run(["id", "-u"], capture_output=True, text=True).stdout.strip() == "0"
    # The user cannot write what root keeps.
    secret = tmp_path / "root-only"
    secret.write_text("x")
    secret.chmod(0o600)
    assert subprocess.run(["sh", "-c", f"cat {secret}"], capture_output=True).returncode != 0
