"""Model registry / permission / update-check RPC handlers."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError

from pydantic import BaseModel, ConfigDict, Field

from igni_core.backend.mode_refused import ModeRefusedError
from igni_core.backend.rpc_binding import NoArgs, rpc
from igni_core.backend.rpc_handlers.base import RpcHandler
from igni_core.backend.schemas_hitl import ToolCallArgs
from igni_core.backend.schemas_permission_mode import PermissionModeState, SetPermissionModeArgs
from igni_core.backend.schemas_rpc import ModelRegistryResult, UpdateAvailable
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.config.schemas.display import DisplayConfig
from igni_core.core.config.tool_permissions import PermissionLevel
from igni_core.core.utils.update_checker import PackageMetadata, UpdateChecker
from igni_core.protocol import messages as msg
from igni_core.protocol.rpc import RpcDuration, RpcMethod, RpcScope


class SwitchModelArgs(BaseModel):
    """Arguments for switching the session's model."""

    model_config = ConfigDict(extra="ignore")

    model_name: str = Field(
        description="A model name from the model registry (see `get_model_registry`)."
    )


class ModelSwitched(BaseModel):
    """What a successful ``switch_model`` answers."""

    text: str = Field(
        description="Says the model switched, with a note for any part of the choice that could not be saved."
    )


class CheckPermissionArgs(BaseModel):
    """Arguments for looking up the permission level of one tool call."""

    model_config = ConfigDict(extra="ignore")

    tool_name: str = Field(description="Name of the tool.")
    func_name: str = Field(description="Name of the tool's function being called.")
    tool_args: ToolCallArgs = Field(
        description="The call's arguments, which argument-specific rules are matched against."
    )


class SavePermissionRuleArgs(BaseModel):
    """Arguments for saving a permission rule for the project."""

    model_config = ConfigDict(extra="ignore")

    rule: str = Field(
        description="The permission rule: a tool name, or a tool with an argument pattern such as `Bash(git status)`."
    )
    level: PermissionLevel = Field(description="What the rule does: `allow`, `ask` or `deny`.")


class ModelsRpcHandler(RpcHandler):
    """Model switching, verbose toggle, permission rule check + save,
    display-config + model-registry readers, and the update-check
    probe that surfaces "new version available" to the FE."""

    @rpc(
        RpcMethod.SWITCH_MODEL,
        duration=RpcDuration.IO,
        args=SwitchModelArgs,
        scope=RpcScope.SESSION,
    )
    async def switch_model(self, args: SwitchModelArgs) -> ModelSwitched:
        """Make another model the one this session's agent runs on.

        ``model_name`` is a name from the model registry
        (``get_model_registry``). The choice is also saved as the default
        for new sessions. Returns ``text``, saying the model switched, with a
        note for any part of the choice that could not be saved. Fails when
        the model is not in the registry. In the cloud, a call that arrives
        before igni server's model list has loaded waits for it, bounded;
        when the list still has not come it fails with ``not_ready``,
        nothing switched, and the same call made again shortly works.
        """
        reply = await self._ctx.backend.switch_model(args.model_name)
        if isinstance(reply, msg.Error):
            # A refused switch fails the call, so write listeners
            # never announce a model that never became current.
            raise ValueError(reply.text)
        return ModelSwitched(text=reply.text)

    @rpc(RpcMethod.TOGGLE_VERBOSE, args=NoArgs, scope=RpcScope.SESSION)
    def toggle_verbose(self, args: NoArgs) -> bool:
        """Turn showing the agent's routing decisions on or off for this session.

        Takes no arguments. Returns the new setting: ``true`` when routing is
        now shown. Not saved; the session's next settings reload resets it.
        """
        return self._ctx.backend.toggle_verbose()

    @rpc(
        RpcMethod.CHECK_PERMISSION,
        duration=RpcDuration.IO,
        args=CheckPermissionArgs,
        scope=RpcScope.SESSION,
    )
    def check_permission(self, args: CheckPermissionArgs) -> PermissionLevel:
        """Look up the saved permission level for one tool call.

        ``tool_name`` and ``func_name`` name the tool and its function;
        ``tool_args`` are the call's arguments, which argument rules match
        against. The rules are read from this session's project and the
        person's settings files. Returns ``allow``, ``ask`` or ``deny``:
        the last matching argument rule, else the tool's own level, else
        ``ask``. The session's permission mode is not applied.
        """
        return self._controllers.hitl.permissions.check(
            args.tool_name, args.func_name, args.tool_args
        )

    @rpc(
        RpcMethod.GET_PERMISSION_MODE,
        duration=RpcDuration.INSTANT,
        args=NoArgs,
        scope=RpcScope.SESSION,
    )
    def get_permission_mode(self, args: NoArgs) -> PermissionModeState:
        """This session's permission mode, the mode it started in, and the modes it may take.

        ``allowed`` lists the modes the organisation's managed settings, its
        group policy and the VM's approvals policy let it switch to now;
        ``locked_by`` says who limits them (``organisation``, ``group`` or
        null). ``label`` is the name igni's window shows. Takes no arguments.
        """
        return self._mode_state()

    @rpc(
        RpcMethod.SET_PERMISSION_MODE,
        duration=RpcDuration.INSTANT,
        args=SetPermissionModeArgs,
        scope=RpcScope.SESSION,
    )
    def set_permission_mode(self, args: SetPermissionModeArgs) -> PermissionModeState:
        """Switch this session's permission mode, as the window's mode chip does.

        ``mode`` is a wire value (``default``, ``plan``, ``acceptEdits``,
        ``bypassPermissions``, ``dontAsk``, ``unchecked``). The policy is
        never loosened: a mode it does not allow fails with
        ``mode_refused`` and the reason. On a change every window gets the
        ``permission_mode_changed`` push. Returns the session's mode state.
        """
        switch = self._ctx.backend.session.mode.set_permission_mode(args.mode)
        if switch.refused:
            raise ModeRefusedError(switch.text.removeprefix("Error: "))
        return self._mode_state()

    def _mode_state(self) -> PermissionModeState:
        session = self._ctx.backend.session
        modes = session.mode
        current = PermissionMode(session.permission_mode_value)
        return PermissionModeState(
            mode=current.value,
            label=PermissionModeState.LABELS[current],
            started_in=modes.starting_mode.value,
            allowed=[mode.value for mode in modes.allowed()],
            locked_by=modes.locked_by(),
        )

    @rpc(
        RpcMethod.SAVE_PERMISSION_RULE,
        duration=RpcDuration.IO,
        args=SavePermissionRuleArgs,
        scope=RpcScope.SESSION,
    )
    def save_permission_rule(self, args: SavePermissionRuleArgs) -> None:
        """Save a permission rule for this session's project.

        ``rule`` is a permission rule (``Bash(git status)``, a tool name);
        ``level`` is ``allow``, ``ask`` or ``deny``. The rule is written to
        the project's ``.igni/settings.local.json`` (the person's own when
        there is no project), and the session follows it from its next tool
        call. Returns nothing. Fails when the settings file cannot be
        written.
        """
        self._controllers.hitl.permissions.save_rule(args.rule, args.level)

    @rpc(RpcMethod.GET_DISPLAY_CONFIG, args=NoArgs, scope=RpcScope.SESSION)
    def get_display_config(self, args: NoArgs) -> DisplayConfig:
        """Read this session's display settings.

        Takes no arguments. Returns how output is shown: markdown rendering,
        tool calls, routing, reasoning, the colour theme, and how many lines
        of a tool result and a message are shown before truncating.
        """
        return self._ctx.backend.settings.display

    @rpc(RpcMethod.GET_MODEL_REGISTRY, args=NoArgs, scope=RpcScope.SESSION)
    def get_model_registry(self, args: NoArgs) -> ModelRegistryResult:
        """List the models this session can run on.

        Takes no arguments. Returns the ``default`` model's name, the
        largest context window configured, and ``registry``: every model by
        name, with its provider and settings.
        """
        return ModelRegistryResult.from_settings(self._ctx.backend.settings.models)

    @rpc(RpcMethod.CHECK_FOR_UPDATE, duration=RpcDuration.NETWORK, args=NoArgs, scope=RpcScope.IGNI)
    async def check_for_update(self, args: NoArgs) -> UpdateAvailable | None:
        """Ask whether a newer igni release is available.

        Takes no arguments. Returns the newer release — its version, the
        version installed, where to get it — or ``null`` when there is none
        (or update checks are switched off). Fails when the check could not
        reach an answer (network, HTTP status, an unreadable reply), so a
        caller can tell that from "no update".
        """
        info = await UpdateChecker().check()
        if info.error is not None:
            raise ValueError(f"update check failed ({info.error.value}): {info.error_detail}")
        if not info.available:
            return None
        try:
            package = PackageMetadata.load()
        except PackageNotFoundError as exc:
            raise ValueError(f"update check failed: no package metadata for {exc}") from None
        return UpdateAvailable.from_update_info(info, pkg_name=package.name)
