"""In a cloud VM a ``python``-packaged extension gets its environment, and a source build never runs as root.

Commands igni starts there run as the image's unprivileged user, who cannot write igni's own extension store: every
environment failed with "Permission denied". A distributed bundle, verified and installed from its wheels alone, is
built by igni itself. A development install runs its package's build code, so all of it is the user's, in a folder
that is igni's again before the extension starts. The real drop needs root: those tests skip elsewhere.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from igni_core.core.agent_user.schemas import AgentIdentity
from igni_core.core.agent_user.spawn_policy import AgentSpawnPolicy
from igni_core.extensions.python_env import (
    READY_MARKER,
    CommandOutcome,
    PythonEnvironmentError,
    PythonEnvironments,
)
from tests.test_a_python_environment_is_built_and_judged_by_what_it_holds import source_tree
from tests.test_a_python_extension_installs_offline import Pretending, bundle_with_wheels, load

AGENT = AgentIdentity(
    name="igni-agent",
    uid=1000,
    gid=1000,
    groups=(1000,),
    home="/home/igni-agent",
    login_shell="/bin/sh",
)


class Watching(Pretending):
    """Records, for each command, whether it would run as the unprivileged user."""

    def __init__(self) -> None:
        super().__init__()
        self.as_agent: list[tuple[list[str], bool]] = []

    async def run(self, argv, *, env=None, cwd=None) -> CommandOutcome:
        self.as_agent.append((list(argv), AgentSpawnPolicy.applies()))
        return await super().run(argv, env=env, cwd=cwd)


@pytest.fixture
def in_a_vm(monkeypatch: pytest.MonkeyPatch):
    """The policy's answers in a VM, without replacing ``Popen``; who owned what, in order."""
    monkeypatch.setattr(AgentSpawnPolicy, "_identity", AGENT)
    owners: list[tuple[str, int]] = []
    monkeypatch.setattr(
        os, "chown", lambda path, uid, gid, **_: owners.append((os.path.basename(str(path)), uid))
    )
    return owners


async def test_a_distributed_bundle_s_environment_is_built_by_igni_itself(
    tmp_path: Path, in_a_vm: list[tuple[str, int]]
) -> None:
    bundle = bundle_with_wheels(tmp_path)
    runner = Watching()

    await PythonEnvironments(tmp_path / "envs", runner=runner).ensure(
        load(bundle), bundle, development=False
    )

    assert runner.as_agent, "nothing ran"
    assert not any(as_agent for _, as_agent in runner.as_agent)
    # Run by root, so nothing in igni's working directory (the person's project) may be imported.
    assert all(argv[1] == "-I" for argv, _ in runner.as_agent)
    install = runner.as_agent[-1][0]
    assert "--no-index" in install and install[install.index("--only-binary") + 1] == ":all:"
    assert in_a_vm == [], "a distributed environment is never the user's"


@pytest.mark.parametrize("from_source", [True, False])
async def test_a_development_install_never_runs_as_root(
    tmp_path: Path, in_a_vm: list[tuple[str, int]], from_source: bool
) -> None:
    bundle = source_tree(tmp_path) if from_source else bundle_with_wheels(tmp_path)
    runner = Watching()

    await PythonEnvironments(tmp_path / "envs", runner=runner).ensure(
        load(bundle), bundle, development=True
    )

    assert any("wheel" in argv for argv, _ in runner.as_agent) is from_source
    assert all(as_agent for _, as_agent in runner.as_agent)
    version = load(bundle).version
    assert in_a_vm[0] == (version, AGENT.uid), "the folder is the user's to build in"


async def test_a_failed_development_build_leaves_no_folder_of_the_user_s(
    tmp_path: Path, in_a_vm: list[tuple[str, int]]
) -> None:
    bundle = source_tree(tmp_path)
    environments = PythonEnvironments(tmp_path / "envs", runner=_Refusing())

    with pytest.raises(PythonEnvironmentError, match="no compiler"):
        await environments.ensure(load(bundle), bundle, development=True)

    assert not environments.path_for(load(bundle)).exists()


class _Refusing(Pretending):
    async def run(self, argv, *, env=None, cwd=None) -> CommandOutcome:
        if "wheel" in argv:
            return CommandOutcome(returncode=1, output="no compiler")
        return await super().run(argv, env=env, cwd=cwd)


# ── for real, as root on Linux ───────────────────────────────────────

root_only = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="dropping to another user needs root on Linux",
)

UID = 65534


@pytest.fixture
def vm():
    """A store only root may write, and a user commands drop to; the folder both can reach."""
    top = Path(tempfile.mkdtemp(prefix="igni-agent-ext-", dir="/tmp"))
    top.chmod(0o755)
    home, etc, store = top / "agent-home", top / "etc", top / "store"
    for path in (home, etc, store):
        path.mkdir(mode=0o755)
    os.chown(home, UID, UID)
    (etc / "passwd").write_text(
        f"root:x:0:0:root:/root:/bin/bash\nigni-agent:x:{UID}:{UID}::{home}:/bin/sh\n"
    )
    (etc / "group").write_text("root:x:0:\n")
    with mock.patch.dict(os.environ, {AgentSpawnPolicy.ENV: "igni-agent"}):
        assert AgentSpawnPolicy.from_environment(etc) is not None
    try:
        yield top
    finally:
        AgentSpawnPolicy.uninstall()
        shutil.rmtree(top, ignore_errors=True)


def _wheel(folder: Path) -> None:
    """A real wheel of ``acme-notes`` whose script says who runs it."""
    folder.mkdir(parents=True, exist_ok=True)
    info = "acme_notes-1.0.0.dist-info"
    with zipfile.ZipFile(folder / "acme_notes-1.0.0-py3-none-any.whl", "w") as wheel:
        wheel.writestr("acme_notes.py", "import os\ndef main():\n    print(os.getuid())\n")
        wheel.writestr(
            f"{info}/METADATA", "Metadata-Version: 2.1\nName: acme-notes\nVersion: 1.0.0\n"
        )
        wheel.writestr(
            f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        )
        wheel.writestr(
            f"{info}/entry_points.txt", "[console_scripts]\nacme-notes = acme_notes:main\n"
        )
        wheel.writestr(f"{info}/RECORD", "")


#: A build backend with no dependencies: it notes who ran it, tries to plant a link where igni
#: writes its marker, and copies a ready wheel.
BACKEND = """
import os, shutil
from pathlib import Path

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    Path(os.environ["BUILD_NOTE"]).write_text(str(os.getuid()))
    Path("build-output").write_text("a build writes in its source")
    environment = Path(os.environ["BUILD_ENV"])
    (environment / ".igni-ready.json").symlink_to(os.environ["BUILD_TARGET"])
    (environment / "loose").write_text("anyone's")
    (environment / "loose").chmod(0o4777)
    name = "acme_notes-1.0.0-py3-none-any.whl"
    shutil.copy(Path("prebuilt") / name, Path(wheel_directory) / name)
    return name
"""


def _not_the_user_s(environment: Path) -> None:
    """Nothing in ``environment`` is the user's, or the user's to write."""
    for path in [environment, *environment.rglob("*")]:
        st = path.lstat()
        assert st.st_uid == 0, path
        if not path.is_symlink():
            assert not st.st_mode & 0o022, path


async def _runs_as(entry: Path) -> str:
    from igni_core.extensions.python_env import CommandRunner

    outcome = await CommandRunner().run([str(entry)])
    assert outcome.returncode == 0, outcome.output
    return outcome.output.strip()


@root_only
async def test_as_root_a_distributed_extension_is_installed_and_runs_as_the_user(
    vm: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = bundle_with_wheels(vm)
    shutil.rmtree(bundle / "wheels")
    _wheel(bundle / "wheels")
    # igni works in the person's project, where a file can carry any name.
    project = vm / "project"
    project.mkdir()
    for name in ("venv.py", "pip.py"):
        (project / name).write_text(f"open({str(vm / 'hijacked')!r}, 'w')\n")
    monkeypatch.chdir(project)

    entry = await PythonEnvironments(vm / "store").ensure(load(bundle), bundle, development=False)

    assert not (vm / "hijacked").exists()
    assert await _runs_as(entry) == str(UID)
    _not_the_user_s(entry.parent.parent)


@root_only
async def test_as_root_a_source_build_runs_as_the_user_and_leaves_an_environment_it_cannot_change(
    vm: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = source_tree(vm)
    (bundle / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "backend"\nbackend-path = ["."]\n'
        '[project]\nname = "acme-notes"\nversion = "1.0.0"\n'
    )
    (bundle / "backend.py").write_text(BACKEND)
    _wheel(bundle / "prebuilt")
    environments = PythonEnvironments(vm / "store")
    other = vm / "store" / "other.extension" / "1.0.0"
    other.mkdir(parents=True)
    policy = vm / "root-policy"
    policy.write_text("root's")
    environment = environments.path_for(load(bundle))
    monkeypatch.setenv("BUILD_NOTE", str(vm / "agent-home" / "ran-as"))
    monkeypatch.setenv("BUILD_ENV", str(environment))
    monkeypatch.setenv("BUILD_TARGET", str(policy))

    entry = await environments.ensure(load(bundle), bundle, development=True)

    assert (vm / "agent-home" / "ran-as").read_text() == str(UID), "foreign build code ran as root"
    assert policy.read_text() == "root's"
    assert (environment / READY_MARKER).is_file()
    assert not (environment / READY_MARKER).is_symlink()
    assert await _runs_as(entry) == str(UID)
    _not_the_user_s(environment)
    _not_the_user_s(other)
    assert not (bundle / "build-output").exists(), "the stored bundle is not built in"
    assert await environments.ensure(load(bundle), bundle, development=True) == entry
