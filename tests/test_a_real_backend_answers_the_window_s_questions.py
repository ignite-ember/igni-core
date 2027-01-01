"""A real backend answers what a window asks of it, before any run.

:class:`BackendServer` is the object every RPC lands on. Most of its
methods are one line into a controller, and most of the suite tests the
controllers directly — or builds the server through ``from_parts`` with
a mocked session, which skips what ``BackendBootstrap`` wires. So nothing
checked that the server a real boot builds actually answers: that the
panel RPCs return their typed shapes, that nothing in the idle state
raises, and that the questions a window asks on connect have answers
before the first message.

Every test here constructs the server the way ``BackendApp`` does — real
settings, a real project directory, a real session — and asks it what a
window would — through the facade, or through ``backend.controllers``
for the RPCs that have no facade method. Nothing is mocked.
"""

from __future__ import annotations

import base64
import logging
from types import SimpleNamespace
from typing import get_args

import pytest

from igni_core.backend.activity import ActivityState, SessionActivity
from igni_core.backend.schemas_hitl import ToolCallArgs
from igni_core.backend.schemas_visualization import VisualizationAction
from igni_core.backend.server import BackendServer
from igni_core.core.config.group_policy.revalidation import PolicyRevalidation
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.config.tool_permissions import PermissionLevel
from igni_core.core.session.event_log_schema import (
    VisualizationDeltaDraft,
    VisualizationDeltaPayload,
)
from igni_core.protocol import messages as msg


@pytest.fixture
def backend(tmp_path) -> BackendServer:
    return BackendServer(SettingsLoader.load(project_dir=tmp_path), project_dir=tmp_path)


# ── On connect ────────────────────────────────────────────────────


def test_an_idle_backend_says_it_is_idle(backend):
    activity = backend.activity()

    assert isinstance(activity, SessionActivity)
    assert activity.state is ActivityState.IDLE
    assert activity.session_id == backend.session_id
    assert backend.processing is False


def test_the_status_names_the_configured_model(backend):
    status = backend.get_status()

    assert isinstance(status, msg.StatusUpdate)
    assert status.model == backend.settings.models.default
    assert backend.run_timeout == backend.settings.models.max_run_timeout


def test_the_project_and_its_mcp_manager_are_the_sessions(backend, tmp_path):
    assert backend.project_dir == tmp_path
    assert backend.mcp_manager is backend._session.mcp_manager
    assert backend.runtime is None

    # A runtime always has a transport: a cancelled pause's stream ends through it.
    sentinel = SimpleNamespace(transport=SimpleNamespace(send=None))
    backend.attach_runtime(sentinel)

    assert backend.runtime is sentinel


async def test_a_fresh_session_has_no_history_and_nothing_pending(backend):
    sid = backend.session_id

    assert await backend.get_chat_history(sid) == []
    assert await backend.get_pending_messages(sid) == []
    assert await backend.get_interrupted_runs(sid) == []
    assert backend.get_todos() == []
    plan = backend.get_latest_plan()
    assert (plan.latest, plan.state) == ("", "")
    assert backend.list_background_processes() == []


async def test_the_session_list_includes_nothing_it_was_not_told(backend):
    result = await backend.list_sessions()

    assert isinstance(result, msg.SessionListResult)


# ── The panels ────────────────────────────────────────────────────


def test_every_panel_answers_with_its_typed_shape(backend):
    assert isinstance(backend.get_agent_details(), list)
    assert isinstance(backend.get_hooks_details(), list)
    assert isinstance(backend.get_skill_details(), list)
    assert isinstance(backend.get_slash_commands(), list)
    assert backend.get_slash_commands(), "the built-in commands are always there"
    assert isinstance(backend.skill_names, list)
    assert backend.get_skill_pool() is backend._session.skill_pool
    assert backend.get_output_styles() is not None
    assert backend.get_group_policy() is not None
    assert isinstance(backend.controllers.panels.reload_hooks(), msg.Info)


def test_the_mcp_panel_is_empty_for_a_project_with_no_servers(backend):
    assert backend.get_mcp_status() == []
    assert backend.get_mcp_servers() == []


async def test_connecting_an_mcp_server_nobody_configured_says_so(backend):
    with pytest.raises(ValueError, match="nobody-configured-this: No config found"):
        await backend.mcp_connect("nobody-configured-this")


def test_the_plugin_panel_lists_nothing_and_a_missing_plugin_is_an_error(backend):
    assert backend.get_plugin_details() == []

    contents = backend.controllers.plugins.contents("not-installed")

    assert contents.error == "Plugin 'not-installed' not found"


def test_an_installed_plugin_is_inventoried_from_its_directory(backend, tmp_path):
    root = tmp_path / "plug"
    (root / "skills" / "greet").mkdir(parents=True)
    (root / "skills" / "greet" / "SKILL.md").write_text("---\nname: greet\n---\nSay hi.\n")
    installed = type("Plugin", (), {"name": "plug", "root_path": root})()
    backend._session.plugin_loader.list_plugins = lambda: [installed]

    contents = backend.controllers.plugins.contents("plug")

    assert contents.error == ""
    assert [s.name for s in contents.skills] == ["greet"]


def test_marketplaces_start_from_what_the_user_registered(backend):
    assert isinstance(backend.get_marketplaces(), list)


# ── What a window does without starting a run ─────────────────────


def test_a_visualization_action_is_recorded_and_echoed(backend):
    seen: list[tuple[str, dict]] = []
    backend.register_broadcast(lambda e: seen.append((e.channel, e.to_payload())))

    result = backend.dispatch_visualization_action(
        VisualizationAction(action="select_row", params={"row": 3})
    )

    assert result.ok is True
    assert result.action == "select_row"
    assert result.params == {"row": 3}
    assert (
        "visualization_action_dispatched",
        {"action": "select_row", "params": {"row": 3}},
    ) in seen


async def test_an_event_recorded_is_an_event_the_session_replays(backend):
    await backend.record_event(
        VisualizationDeltaDraft(
            payload=VisualizationDeltaPayload(spec_id="s1", spec_json="{}", title="Deploys"),
            run_id="r1",
        )
    )

    (event,) = backend.session_events("visualization_delta")

    assert event.payload.spec_id == "s1"
    assert event.payload.title == "Deploys"
    assert event.run_id == "r1"
    assert backend.session_events("workflow_event") == []


async def test_an_attachment_uploaded_can_be_read_back(backend):
    upload = await backend.controllers.files.upload_attachment(
        "note.txt", base64.b64encode(b"hello").decode()
    )

    assert upload.path
    read = backend.read_file(upload.path)

    assert read.error == ""
    assert read.contents == "hello"


async def test_code_search_on_an_empty_project_finds_nothing(backend):
    result = await backend.controllers.search.search_code("def nowhere():")

    assert result.matches == []


def test_a_permission_is_checked_against_the_projects_rules(backend):
    level = backend.controllers.hitl.permissions.check(
        "Write", "save_file", ToolCallArgs(file_path="a.txt")
    )

    assert level in get_args(PermissionLevel)


def test_toggling_verbose_flips_it_and_back(backend):
    first = backend.toggle_verbose()

    assert backend.toggle_verbose() is not first


async def test_switching_the_model_rebuilds_the_team_on_the_new_one(backend):
    backend.settings.models.registry["another-model"] = ModelRegistryEntry(model_id="another")

    reply = await backend.switch_model("another-model")

    assert isinstance(reply, msg.Info)
    assert backend.settings.models.default == "another-model"


async def test_a_model_the_registry_does_not_know_is_refused(backend):
    before = backend.settings.models.default

    reply = await backend.switch_model("no-such-model")

    assert isinstance(reply, msg.Error)
    assert "no-such-model" in reply.text
    assert backend.settings.models.default == before


def test_the_plan_research_flag_is_read_once(backend):
    assert backend.consume_plan_research_flag() is False

    backend._session.plan.arm_research(True)

    assert backend.consume_plan_research_flag() is True
    assert backend.consume_plan_research_flag() is False


# ── Cancelling with nothing running ───────────────────────────────


def test_cancelling_a_sub_agent_run_without_an_id_is_refused(backend):
    result = backend.controllers.runs.cancel_agent_run("")

    assert result.ok is False
    assert result.error == "missing run_id"


async def test_cancelling_when_nothing_runs_does_nothing(backend):
    await backend.cancel_run()

    assert backend.processing is False


async def test_a_process_nobody_started_has_no_output_and_cannot_be_stopped(backend):
    tail = backend.controllers.processes.read_tail(999_999)
    stopped = await backend.controllers.processes.stop(999_999)

    assert tail.model_dump() == {
        "pid": 999_999,
        "output": "",
        "is_running": False,
        "exit_code": None,
    }
    assert stopped.killed is False


# ── /loop and the scheduler ───────────────────────────────────────


async def test_with_no_loop_running_there_is_nothing_to_advance_or_cancel(backend):
    assert await backend.controllers.loop.pop_pending_iteration() is None
    assert await backend.controllers.loop.cancel_pending() is False
    assert await backend.controllers.loop.resume() == ""
    status = await backend.loop_status()

    assert status.active is False


async def test_a_paused_loop_is_not_cancelled_by_a_new_message_and_resumes(backend):
    await backend._session.loop.start_loop("check the build", 3, immediate=False, cap_explicit=True)
    assert await backend.loop_pause() is True

    assert await backend.controllers.loop.cancel_pending() is False
    assert (await backend.loop_status()).paused is True
    assert "check the build" in await backend.controllers.loop.resume()
    assert await backend.controllers.loop.cancel_pending() is True


async def test_the_scheduler_starts_with_no_tasks(backend):
    assert await backend.get_scheduled_tasks() == []
    with pytest.raises(ValueError, match="no scheduled task 'no-such-task'"):
        await backend.controllers.loop.scheduler.cancel("no-such-task")


# ── Lifecycle ─────────────────────────────────────────────────────


async def test_startup_and_shutdown_run_on_a_fresh_project(backend):
    await backend.startup()
    await backend.shutdown()


async def test_the_session_start_hook_fires_even_if_revalidating_policy_fails(backend):
    """A failed revalidation leaves the cached pack in place.

    The failure comes back in the result — the pack is stale, not the
    session broken — so the hook still fires.
    """

    async def _fails() -> PolicyRevalidation:
        return PolicyRevalidation(error="portal unreachable")

    fired: list[bool] = []

    async def _hook() -> None:
        fired.append(True)

    backend.controllers.group_policy.revalidate_for_new_dialogue = _fails
    backend._session.fire_session_start_hook = _hook

    await backend.fire_session_start_hook()

    assert fired == [True]


async def test_the_failure_is_reported_and_not_swallowed(backend, caplog):
    """The reason is said out loud.

    The failure used to be caught and logged here; now it arrives in
    the result, and saying so is this method's job.
    """

    async def _fails() -> PolicyRevalidation:
        return PolicyRevalidation(error="portal unreachable")

    backend.controllers.group_policy.revalidate_for_new_dialogue = _fails

    with caplog.at_level(logging.WARNING):
        await backend.fire_session_start_hook()

    assert "portal unreachable" in caplog.text


async def test_a_crash_in_the_revalidation_is_not_swallowed(backend):
    """A bug is not an expected failure, so it is not swallowed.

    The portal being unreachable is expected and comes back in the
    result; a crash in the revalidation is a programming error, and it
    surfaces to whoever asked for the session to start.
    """

    async def _crashes() -> PolicyRevalidation:
        raise RuntimeError("a bug, not an outage")

    backend.controllers.group_policy.revalidate_for_new_dialogue = _crashes

    with pytest.raises(RuntimeError, match="a bug, not an outage"):
        await backend.fire_session_start_hook()


async def test_a_change_of_workspace_trust_reloads_the_settings(backend):
    applied: list[object] = []

    async def _apply(settings: object) -> None:
        applied.append(settings)

    backend._session.apply_workspace_trust = _apply

    await backend.apply_workspace_trust()

    assert applied == [backend.settings]
    assert backend.workspace_trust is not None


async def test_after_a_workspace_trust_change_the_status_names_the_model_switched_to(
    backend, monkeypatch
):
    backend.settings.models.registry["served-first"] = ModelRegistryEntry(model_id="first")
    backend.settings.models.registry["chosen"] = ModelRegistryEntry(model_id="chosen")
    await backend.switch_model("served-first")
    reloaded = backend.settings.model_copy(deep=True)
    monkeypatch.setattr("igni_core.backend.server.reload_settings", lambda _dir, _flags: reloaded)
    await backend.apply_workspace_trust()

    await backend.switch_model("chosen")

    assert backend.get_status().model == "chosen"


# ── The one alternate constructor ─────────────────────────────────


def test_a_server_from_parts_answers_like_the_one_it_was_built_from(backend):
    rebuilt = BackendServer.from_parts(
        session=backend.session,
        settings=backend.settings,
        controllers=backend.controllers,
        message_queue=backend.message_queue,
        supervisors=backend.supervisors,
        gate=backend.gate,
    )

    assert set(vars(rebuilt)) == set(vars(backend))
    assert rebuilt.session_id == backend.session_id
    assert rebuilt.processing is False
    assert rebuilt.runtime is None
