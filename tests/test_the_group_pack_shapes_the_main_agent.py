"""The group pack's main entry is the main agent: its prompt, its default model, its specialists.

The verified pack may carry one entry flagged ``is_main``. Its body
replaces ``main_agent.md`` as the base the extensions' edits land on,
with the placeholders filled exactly as for igni's own text; its model
is the default unless the person chose one; its ``agents`` list is the
only specialists the main agent sees and may spawn. No pack at all
leaves igni's own prompt, byte for byte. Desktop and cloud read it alike.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from igni_core.core.agents import AgentPool
from igni_core.core.config.group_policy.cache import GroupPolicyCache
from igni_core.core.config.group_policy.entry import GroupPolicyEntry
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.config.group_policy.main_agent import MainAgentEntry
from igni_core.core.config.group_policy.pack import GroupPolicyPack
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.schemas import ModelsConfig, StorageConfig
from igni_core.core.config.settings import Settings
from igni_core.core.config.user_config_store import UserConfigStore
from igni_core.core.layer import layers
from igni_core.core.prompts.contribution_models import EditOp, PromptEdit
from igni_core.core.prompts.contributions import PromptContributions
from igni_core.core.prompts.fragments import PromptFragments
from igni_core.core.prompts.loader import PROMPTS_DIR, PromptLoader
from igni_core.core.session.agent_builder.coordinator import MainAgentBuilder
from igni_core.core.session.client_state import ClientStateStore
from igni_core.core.session.cloud_catalog import CloudModelCatalog
from igni_core.core.session.core import Session
from igni_core.core.session.remembered_model import RememberedModel
from igni_core.core.tools.orchestrate import OrchestrateTools
from tests.session_factory import stub_project, stub_settings

GROUP_PROMPT = "<!-- section:identity -->\nYou are the Legal group's igni.\n<!-- /section:identity -->\n\n## Specialists\n\n{{AGENT_CATALOG}}"


@pytest.fixture(params=["desktop", "cloud"])
def layer(request: pytest.FixtureRequest) -> Iterator[str]:
    """Each test runs on the desktop's layer and on the cloud's."""
    if request.param == "cloud":
        cloud = pytest.importorskip("igni_cloud.layer")
        layers.install(cloud.CloudLayer())
    yield request.param
    layers.reset()


def _main(
    *, prompt: str = GROUP_PROMPT, model: str | None = None, agents: list[str] | None = None
) -> GroupPolicyEntry:
    return GroupPolicyEntry(
        kind="agents",
        entry_name="igni",
        content=f"---\nname: igni\ndescription: The main agent\n---\n\n{prompt}\n",
        content_type="markdown",
        model=model,
        is_main=True,
        agents=agents,
    )


def _agent(name: str) -> GroupPolicyEntry:
    return GroupPolicyEntry(
        kind="agents",
        entry_name=name,
        content=f"---\nname: {name}\ndescription: {name} agent\n---\nYou are {name}.",
        content_type="markdown",
    )


def _ship(layout: GroupPolicyLayout, *entries: GroupPolicyEntry) -> None:
    GroupPolicyCache(layout).materialize(
        GroupPolicyPack(
            group_id="g-1",
            group_name="Legal",
            fetched_at=datetime.now(timezone.utc),
            entries=list(entries),
        )
    )


class _Session:
    """What the coordinator's prompt phase reads off a session."""

    def __init__(self, root: Path, contributions: PromptContributions | None = None) -> None:
        self.project_dir = root
        self.settings = Settings()
        self.learning_mgr = SimpleNamespace(machine=None)
        self.pool = AgentPool()
        self.skill_pool = SimpleNamespace(describe=lambda: "")
        self.prompt_contributions = contributions or PromptContributions()
        self.group_policy = GroupPolicyLayout(root=root / "group-policy")


def _prompt(session: _Session) -> str:
    return MainAgentBuilder(
        session,  # type: ignore[arg-type]
        agent_cls=None,
        registry_cls=None,
        permissions_cls=None,
        compression_cls=None,
        model_registry_cls=None,
        reasoning_factory=lambda _s: None,
        guardrails_factory=lambda _s: None,
        prompt_loader=PromptLoader(PromptFragments()),
    ).build_prompt()


# ── The prompt ──────────────────────────────────────────────────────


def test_the_packs_main_prompt_is_the_main_agents_with_its_placeholders_filled(
    tmp_path: Path, layer: str
) -> None:
    session = _Session(tmp_path)
    _ship(session.group_policy, _main())

    prompt = _prompt(session)

    assert prompt.startswith("You are the Legal group's igni.")
    assert "You are igni, an AI coding assistant" not in prompt
    assert "{{AGENT_CATALOG}}" not in prompt
    assert "(no agents loaded)" in prompt
    assert "name: igni" not in prompt


def test_an_extensions_edits_still_land_on_the_packs_prompt(tmp_path: Path, layer: str) -> None:
    contributions = PromptContributions()
    contributions.set_owner(
        "ext-a",
        "Ext A",
        edits=[
            PromptEdit(target="main", op=EditOp.REPLACE, section="identity", text="REPLACED."),
            PromptEdit(target="main", op=EditOp.APPEND, name="extra", text="APPENDED."),
        ],
    )
    session = _Session(tmp_path, contributions)
    _ship(session.group_policy, _main())

    prompt = _prompt(session)

    assert prompt.startswith("REPLACED.")
    assert "## Specialists" in prompt
    assert prompt.rstrip().endswith("APPENDED.")


def test_without_a_pack_the_prompt_is_igni_own_byte_for_byte(tmp_path: Path, layer: str) -> None:
    bare = _prompt(_Session(tmp_path / "bare"))
    session = _Session(tmp_path / "shipped")
    _ship(session.group_policy, _main(prompt=(PROMPTS_DIR / "main_agent.md").read_text()))

    assert "You are igni, an AI coding assistant" in bare
    assert _prompt(session) == bare


def test_the_main_entry_is_not_written_as_a_specialist(tmp_path: Path) -> None:
    layout = GroupPolicyLayout(root=tmp_path)
    _ship(layout, _main(model="m", agents=["reviewer"]), _agent("reviewer"))

    assert not (layout.dir_for("agents") / "igni.md").exists()
    assert MainAgentEntry.read(layout) == MainAgentEntry(
        prompt=GROUP_PROMPT, model="m", agents=["reviewer"]
    )

    _ship(layout, _agent("reviewer"))
    assert MainAgentEntry.read(layout) is None


# ── The model ───────────────────────────────────────────────────────


def _catalog(
    tmp_path: Path, *served: str, default: str = "", choice: str = ""
) -> tuple[CloudModelCatalog, Settings]:
    """A catalog over a registry the server already filled with ``served``, and its settings."""
    settings = Settings(
        models=ModelsConfig(default=default),
        storage=StorageConfig(data_dir=str(tmp_path / "home")),
    )
    for model_id in served:
        settings.models.registry[model_id] = ModelRegistryEntry.from_cloud_discovery(
            model_id=model_id, proxy_url="https://igni.example/v1"
        )
    remembered = RememberedModel(
        settings,
        UserConfigStore(tmp_path / "home" / "config.yaml"),
        ClientStateStore(tmp_path / "igni.db"),
    )
    if choice:
        remembered.remember(choice)
    return CloudModelCatalog(settings, remembered), settings


def test_the_packs_model_is_the_default_when_nobody_chose(tmp_path: Path, layer: str) -> None:
    _ship(GroupPolicyLayout(root=tmp_path / "home" / "group-policy"), _main(model="legal"))
    catalog, settings = _catalog(tmp_path, "first", "legal")

    catalog.choose_default()

    assert settings.models.default == "legal"


def test_a_model_the_server_does_not_serve_is_not_the_default(tmp_path: Path, layer: str) -> None:
    _ship(GroupPolicyLayout(root=tmp_path / "home" / "group-policy"), _main(model="gone"))
    catalog, settings = _catalog(tmp_path, "first")

    catalog.choose_default()

    assert settings.models.default == "first"


def test_the_persons_choice_beats_the_packs_model(tmp_path: Path, layer: str) -> None:
    _ship(GroupPolicyLayout(root=tmp_path / "home" / "group-policy"), _main(model="legal"))
    # The desktop reads the choice from config.yaml into the settings; the
    # cloud keeps it in the database, where RememberedModel recalls it.
    served = ("first", "legal", "mine")
    catalog, settings = (
        _catalog(tmp_path, *served, default="mine")
        if layer == "desktop"
        else _catalog(tmp_path, *served, choice="mine")
    )

    catalog.choose_default()

    assert settings.models.default == "mine"


def test_a_new_pack_model_replaces_one_the_catalog_picked_but_not_a_switch(
    tmp_path: Path, layer: str
) -> None:
    layout = GroupPolicyLayout(root=tmp_path / "home" / "group-policy")
    _ship(layout, _main(model="legal"))
    catalog, settings = _catalog(tmp_path, "first", "legal", "other")
    catalog.choose_default()
    assert settings.models.default == "legal"

    _ship(layout, _main(model="other"))
    catalog.choose_default()
    assert settings.models.default == "other"

    settings.models.default = "first"
    catalog.forget_pick()
    _ship(layout, _main(model="legal"))
    catalog.choose_default()
    assert settings.models.default == "first"


# ── The specialists ─────────────────────────────────────────────────


def _session(root: Path, *entries: GroupPolicyEntry) -> Session:
    project = stub_project(root / "proj")
    settings = stub_settings(project, home=root / "home")
    _ship(GroupPolicyLayout.for_data_dir(settings.storage.data_dir), *entries)
    return Session(settings=settings, project_dir=project)


def test_the_agents_list_limits_the_catalog_and_what_spawn_can_reach(tmp_path: Path) -> None:
    session = _session(tmp_path, _main(agents=["reviewer"]), _agent("reviewer"), _agent("writer"))

    assert {a.name for a in session.pool.list_agents()} == {"reviewer"}
    prompt = MainAgentBuilder(
        session,
        agent_cls=None,
        registry_cls=None,
        permissions_cls=None,
        compression_cls=None,
        model_registry_cls=None,
        reasoning_factory=lambda _s: None,
        guardrails_factory=lambda _s: None,
        prompt_loader=session.prompt_loader,
    ).build_prompt()
    assert "**reviewer**" in prompt
    assert "writer" not in prompt
    spawn = next(t for t in session.main_team.tools if isinstance(t, OrchestrateTools))
    assert spawn.pool.get("reviewer") is not None
    assert spawn.pool.get("writer") is None


def test_without_an_agents_list_every_agent_stays(tmp_path: Path) -> None:
    session = _session(tmp_path, _main(), _agent("reviewer"), _agent("writer"))

    assert {"reviewer", "writer"} <= {a.name for a in session.pool.list_agents()}


def test_a_pack_change_reaches_the_running_session(tmp_path: Path) -> None:
    session = _session(tmp_path, _main(), _agent("reviewer"), _agent("writer"))

    _ship(
        session.group_policy,
        _main(prompt="You are the new igni.", agents=["writer"]),
        _agent("reviewer"),
        _agent("writer"),
    )
    assert session.reload_group_agents()

    assert {a.name for a in session.pool.list_agents()} == {"writer"}
    assert "You are the new igni." in str(session.main_team.instructions)
