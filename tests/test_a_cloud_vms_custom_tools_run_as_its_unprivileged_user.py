"""In a cloud VM a project's custom tools run in a process of the image's unprivileged user, and still work.

igni stays root there, so a ``.igni/tools/*.py`` a person (or a repository) put in the project must not be
imported into igni's own process. A worker of the user imports it instead and igni registers proxies: the
model sees the same names, descriptions and schemas, and a call gives the same result or error. The
organisation's tools still load in igni's process. The real drop needs root: that test runs in CI's Linux
container and skips elsewhere.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import textwrap
from pathlib import Path
from unittest import mock

import pytest
from agno.exceptions import StopAgentRun
from agno.tools.function import FunctionCall, ToolResult

from igni_core.core.agent_user.exceptions import ToolWorkerError
from igni_core.core.agent_user.schemas import AgentIdentity
from igni_core.core.agent_user.spawn_policy import AgentSpawnPolicy
from igni_core.core.agent_user.tool_process import ToolProcess
from igni_core.core.tools.custom_loader import CustomToolkit, CustomToolLoader
from igni_core.core.tools.custom_loader_schemas import PluginToolDir

AGENT = AgentIdentity(
    name="igni-agent",
    uid=1000,
    gid=1000,
    groups=(1000,),
    home="/home/igni-agent",
    login_shell="/bin/sh",
)

TOOLS = textwrap.dedent(
    '''
    import os
    from agno.exceptions import StopAgentRun
    from agno.media import Image
    from agno.tools import tool
    from agno.tools.function import ToolResult

    CALLS = []

    @tool(description="Add two numbers", requires_confirmation=True)
    def add(a: int, b: int = 2) -> str:
        """Add them."""
        print("noise on stdout must not break the protocol")
        CALLS.append(a)
        return str(a + b)

    @tool
    async def shout(text: str) -> str:
        """Say it louder."""
        return text.upper()

    @tool
    def calls() -> list:
        """How often add ran in this process."""
        return CALLS

    @tool
    def whoami() -> str:
        """The user the tool runs as."""
        return f"{os.getuid()} {os.getpid()}"

    @tool
    def fail(why: str) -> str:
        """Raise."""
        raise ValueError(f"bad: {why}")

    @tool
    def stop() -> str:
        """Stop the run."""
        raise StopAgentRun("enough", agent_message="stopped by the tool")

    @tool
    def picture() -> ToolResult:
        """Return an image."""
        return ToolResult(content="here", images=[Image(content=b"\\x89PNG\\x00\\xff", id="i1")])

    @tool
    def count(n: int):
        """Stream."""
        for i in range(n):
            yield str(i)
    '''
)


@pytest.fixture(autouse=True)
def _clean():
    for name in [m for m in sys.modules if m.startswith("igni_custom_tools.")]:
        sys.modules.pop(name)
    yield
    ToolProcess.close_all()
    AgentSpawnPolicy.uninstall()


@pytest.fixture
def in_a_vm():
    with mock.patch.object(AgentSpawnPolicy, "identity", classmethod(lambda cls: AGENT)):
        yield


@pytest.fixture
def project(tmp_path: Path) -> Path:
    tools = tmp_path / "project" / ".igni" / "tools"
    tools.mkdir(parents=True)
    (tools / "kit.py").write_text(TOOLS)
    return tmp_path / "project"


@pytest.fixture
def trust():
    trust = mock.Mock()
    trust.is_trusted.return_value = True
    return trust


def _toolkit(loader: CustomToolLoader, project: Path) -> CustomToolkit:
    found = loader.discover(project)
    [toolkit] = [t for t in found.toolkits if t.name == "custom_kit"]
    return toolkit


def _all(toolkit: CustomToolkit):
    return {**toolkit.functions, **toolkit.async_functions}


def _call(function, **arguments):
    run = function._per_run_copy()
    run.process_entrypoint(strict=False)
    fc = FunctionCall(function=run, arguments=arguments)
    outcome = asyncio.run(fc.aexecute())
    return outcome, fc


def test_the_model_sees_exactly_what_it_would_see_in_igni_s_own_process(project, trust, tmp_path):
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        here = _all(_toolkit(CustomToolLoader(trust), project))
        with mock.patch.object(AgentSpawnPolicy, "identity", classmethod(lambda cls: AGENT)):
            there = _all(_toolkit(CustomToolLoader(trust), project))
    assert sorted(here) == sorted(there)
    for name, local in here.items():
        remote = there[name]
        assert (name in _toolkit_async_names(here)) == (name in _toolkit_async_names(there))
        for strict in (False, True):
            a, b = local._per_run_copy(), remote._per_run_copy()
            a.process_entrypoint(strict=strict)
            b.process_entrypoint(strict=strict)
            assert a.to_dict() == b.to_dict()
            for field in (
                "requires_confirmation",
                "show_result",
                "stop_after_tool_call",
                "instructions",
                "add_instructions",
                "external_execution",
                "cache_results",
            ):
                assert getattr(a, field) == getattr(b, field), field


def _toolkit_async_names(functions) -> set[str]:
    return {n for n, f in functions.items() if asyncio.iscoroutinefunction(f.entrypoint)}


def test_in_a_vm_a_project_s_tool_runs_in_another_process_and_gives_its_result(
    project, trust, in_a_vm, tmp_path
):
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        tools = _all(_toolkit(CustomToolLoader(trust), project))
    outcome, _ = _call(tools["add"], a=40)
    assert (outcome.status, outcome.result) == ("success", "42")
    assert _call(tools["shout"], text="hi")[0].result == "HI"
    assert int(_call(tools["whoami"])[0].result.split()[1]) != os.getpid()
    assert "igni_custom_tools.kit" not in sys.modules


def test_the_tool_s_module_keeps_its_state_between_calls(project, trust, in_a_vm, tmp_path):
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        tools = _all(_toolkit(CustomToolLoader(trust), project))
    _call(tools["add"], a=1)
    _call(tools["add"], a=2)
    assert _call(tools["calls"])[0].result == "[1, 2]"


def test_an_error_reads_as_it_would_in_igni_s_own_process(project, trust, in_a_vm, tmp_path):
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        tools = _all(_toolkit(CustomToolLoader(trust), project))
    outcome, fc = _call(tools["fail"], why="x")
    assert (outcome.status, outcome.error, fc.error) == ("failure", "bad: x", "bad: x")
    with pytest.raises(StopAgentRun) as stopped:
        _call(tools["stop"])
    assert (str(stopped.value), stopped.value.agent_message) == ("enough", "stopped by the tool")


def test_a_tool_result_keeps_its_media_and_a_generator_its_items(project, trust, in_a_vm, tmp_path):
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        tools = _all(_toolkit(CustomToolLoader(trust), project))
    result = _call(tools["picture"])[0].result
    assert isinstance(result, ToolResult)
    assert (result.content, result.images[0].content, result.images[0].id) == (
        "here",
        b"\x89PNG\x00\xff",
        "i1",
    )
    assert _call(tools["count"], n=3)[0].result == "012"


def test_a_worker_that_died_is_started_again_for_the_next_call(project, trust, in_a_vm, tmp_path):
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        tools = _all(_toolkit(CustomToolLoader(trust), project))
    first = int(_call(tools["whoami"])[0].result.split()[1])
    os.kill(first, 9)
    outcome, _ = _call(tools["whoami"])
    if outcome.status == "failure":
        assert "the tool's process ended" in outcome.error
        outcome, _ = _call(tools["whoami"])
    assert int(outcome.result.split()[1]) != first


def test_a_file_that_fails_to_import_is_a_failed_file(project, trust, in_a_vm, tmp_path):
    (project / ".igni" / "tools" / "broken.py").write_text("raise RuntimeError('nope')\n")
    (project / ".igni" / "tools" / "leaves.py").write_text("import sys\nsys.exit(3)\n")
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        found = CustomToolLoader(trust).discover(project)
    failed = {f.path.name: (f.error, f.error_type) for f in found.failed}
    assert failed == {"broken.py": ("nope", "RuntimeError"), "leaves.py": ("3", "SystemExit")}
    assert [t.name for t in found.toolkits] == ["custom_kit"]


def test_the_organisation_s_tools_and_root_s_own_still_load_in_igni_s_process(
    project, trust, in_a_vm, tmp_path
):
    group = tmp_path / "group"
    group.mkdir()
    (group / "org.py").write_text(TOOLS)
    home_tools = tmp_path / "home" / ".igni" / "tools"
    home_tools.mkdir(parents=True)
    (home_tools / "mine.py").write_text(TOOLS)
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "m.py").write_text(TOOLS)
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "p.py").write_text(TOOLS)
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        found = CustomToolLoader(trust).discover(
            project,
            group_tools_dir=group,
            plugin_tool_dirs=[
                PluginToolDir(plugin_name="org", tools_dir=managed, from_organisation=True),
                PluginToolDir(plugin_name="own", tools_dir=installed),
            ],
        )
    pids = {t.name: int(_call(_all(t)["whoami"])[0].result.split()[1]) for t in found.toolkits}
    assert pids["custom_mine"] == pids["custom_org"] == pids["custom_org_m"] == os.getpid()
    assert os.getpid() not in (pids["custom_kit"], pids["custom_own_p"])


def test_on_a_person_s_own_computer_nothing_changes(project, trust, tmp_path):
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        tools = _all(_toolkit(CustomToolLoader(trust), project))
    assert int(_call(tools["whoami"])[0].result.split()[1]) == os.getpid()


def test_an_unchanged_file_reuses_its_worker_and_a_changed_one_gets_a_new_one(
    project, trust, in_a_vm, tmp_path
):
    with mock.patch("pathlib.Path.home", return_value=tmp_path / "home"):
        first = _call(_all(_toolkit(CustomToolLoader(trust), project))["whoami"])[0].result
        again = _call(_all(_toolkit(CustomToolLoader(trust), project))["whoami"])[0].result
        (project / ".igni" / "tools" / "kit.py").write_text(TOOLS + "\n# changed\n")
        changed = _call(_all(_toolkit(CustomToolLoader(trust), project))["whoami"])[0].result
    assert first == again != changed


def test_a_failed_call_is_raised_as_the_worker_s_error_text():
    from igni_core.core.agent_user.tool_process import _result
    from igni_core.core.agent_user.tool_worker_schemas import WorkerAnswer

    with pytest.raises(ToolWorkerError, match="^bad$"):
        _result(WorkerAnswer(ok=False, error="bad"))


root_only = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="dropping to another user needs root on Linux",
)


@root_only
def test_as_root_a_project_s_tool_really_runs_as_the_user(trust):
    # a project the user can reach, as /workspace is in a VM (pytest's own temp folder is root's alone)
    top = Path(tempfile.mkdtemp(prefix="igni-agent-tools-", dir="/tmp"))
    try:
        project = top / "project"
        (project / ".igni" / "tools").mkdir(parents=True)
        (project / ".igni" / "tools" / "kit.py").write_text(TOOLS)
        home = top / "agent-home"
        home.mkdir()
        for path in (top, project, project / ".igni", project / ".igni" / "tools", home):
            path.chmod(0o755)
        etc = top / "etc"
        etc.mkdir()
        (etc / "passwd").write_text(
            f"root:x:0:0:root:/root:/bin/bash\nigni-agent:x:65534:65534::{home}:/bin/sh\n"
        )
        (etc / "group").write_text("root:x:0:\n")
        with mock.patch.dict(os.environ, {AgentSpawnPolicy.ENV: "igni-agent"}):
            assert AgentSpawnPolicy.from_environment(etc) is not None
        with mock.patch("pathlib.Path.home", return_value=top / "home"):
            tools = _all(_toolkit(CustomToolLoader(trust), project))
        assert _call(tools["whoami"])[0].result.split()[0] == "65534"
        assert _call(tools["add"], a=1)[0].result == "3"
    finally:
        ToolProcess.close_all()
        AgentSpawnPolicy.uninstall()
        shutil.rmtree(top, ignore_errors=True)
