"""In a cloud VM an eval suite's fixtures are copied, and its setup hook run, by the image's unprivileged user.

The hook is the project's code and a fixture can be a link, while igni is root there. So both run in a process of
the user, into a work folder that is the user's, and still do what they do on a person's own computer. The real
drop needs root: that test runs in CI's Linux container and skips elsewhere.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import textwrap
from pathlib import Path
from unittest import mock

import pytest

from igni_core.core.agent_user.schemas import AgentIdentity
from igni_core.core.agent_user.spawn_policy import AgentSpawnPolicy
from igni_core.core.evals.schemas import FixtureSpec
from igni_core.core.evals.workspace import EvalWorkspace

AGENT = AgentIdentity(
    name="igni-agent",
    uid=1000,
    gid=1000,
    groups=(1000,),
    home="/home/igni-agent",
    login_shell="/bin/sh",
)

HOOK = """
import os
def setup(work_dir, project_dir):
    print("noise on stdout")
    (work_dir / "seen.txt").write_text(f"{os.getuid()} {os.getpid()} {project_dir}")
"""


@pytest.fixture
def in_a_vm():
    with mock.patch.object(AgentSpawnPolicy, "identity", classmethod(lambda cls: AGENT)):
        yield


def _roots(top: Path) -> tuple[Path, Path]:
    fixtures, project = top / "fixtures", top / "project"
    fixtures.mkdir()
    project.mkdir()
    (fixtures / "data.txt").write_text("fixture")
    return fixtures, project


async def test_in_a_vm_the_hook_runs_in_another_process_after_the_fixtures_are_copied(
    tmp_path, in_a_vm
):
    fixtures, project = _roots(tmp_path)
    (project / "vm_hook.py").write_text(textwrap.dedent(HOOK))
    ws = EvalWorkspace(
        [FixtureSpec(source="data.txt", target="in/data.txt")], fixtures, "vm_hook", project
    )
    work = await ws.setup()
    try:
        assert (work / "in" / "data.txt").read_text() == "fixture"
        uid, pid, seen_project = (work / "seen.txt").read_text().split()
        assert int(pid) != os.getpid() and seen_project == str(project)
        assert "vm_hook" not in sys.modules and str(project) not in sys.path
    finally:
        await ws.teardown()
    assert not work.exists()


async def test_in_a_vm_a_failed_hook_raises_its_text_and_leaves_no_work_folder(tmp_path, in_a_vm):
    fixtures, project = _roots(tmp_path)
    (project / "vm_bad.py").write_text(
        "def setup(work_dir, project_dir):\n"
        "    (project_dir / 'was.txt').write_text(str(work_dir))\n"
        "    raise ValueError('bad seed')\n"
    )
    (project / "vm_none.py").write_text("X = 1\n")
    with pytest.raises(RuntimeError, match="^bad seed$"):
        await EvalWorkspace(None, fixtures, "vm_bad", project).setup()
    assert not Path((project / "was.txt").read_text()).exists()
    with pytest.raises(RuntimeError, match="has no ``setup`` callable"):
        await EvalWorkspace(None, fixtures, "vm_none", project).setup()
    with pytest.raises(RuntimeError, match="No module named"):
        await EvalWorkspace(None, fixtures, "vm_missing", project).setup()


async def test_on_a_person_s_own_computer_the_hook_runs_in_igni_s_process(tmp_path):
    fixtures, project = _roots(tmp_path)
    (project / "own_hook.py").write_text(textwrap.dedent(HOOK))
    ws = EvalWorkspace(None, fixtures, "own_hook", project)
    work = await ws.setup()
    try:
        assert int((work / "seen.txt").read_text().split()[1]) == os.getpid()
    finally:
        await ws.teardown()
        sys.modules.pop("own_hook", None)


root_only = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="dropping to another user needs root on Linux",
)


@root_only
async def test_as_root_the_hook_runs_as_the_user_and_a_fixture_link_to_root_s_file_is_not_copied():
    top = Path(tempfile.mkdtemp(prefix="igni-agent-evals-", dir="/tmp"))
    try:
        fixtures, project = _roots(top)
        (project / "root_hook.py").write_text(textwrap.dedent(HOOK))
        secret = top / "root-only"
        secret.write_text("root's")
        secret.chmod(0o600)
        (fixtures / "link.txt").symlink_to(secret)
        home = top / "agent-home"
        home.mkdir()
        for path in (top, fixtures, project, home):
            path.chmod(0o755)
        (fixtures / "data.txt").chmod(0o644)
        (project / "root_hook.py").chmod(0o644)
        etc = top / "etc"
        etc.mkdir()
        (etc / "passwd").write_text(
            f"root:x:0:0:root:/root:/bin/bash\nigni-agent:x:65534:65534::{home}:/bin/sh\n"
        )
        (etc / "group").write_text("root:x:0:\n")
        with mock.patch.dict(os.environ, {AgentSpawnPolicy.ENV: "igni-agent"}):
            assert AgentSpawnPolicy.from_environment(etc) is not None
        ws = EvalWorkspace(
            [FixtureSpec(source="data.txt", target="data.txt")], fixtures, "root_hook", project
        )
        work = await ws.setup()
        try:
            assert (work / "seen.txt").read_text().split()[0] == "65534"
            assert work.stat().st_uid == 65534
        finally:
            await ws.teardown()
        leaky = EvalWorkspace(
            [FixtureSpec(source="link.txt", target="got.txt")], fixtures, None, project
        )
        with pytest.raises(RuntimeError, match="Permission denied"):
            await leaky.setup()
    finally:
        AgentSpawnPolicy.uninstall()
        shutil.rmtree(top, ignore_errors=True)
