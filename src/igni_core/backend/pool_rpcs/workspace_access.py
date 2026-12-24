"""``get_workspace_access``: whether a client offers the terminal and the files.

Pool-level: the answer is the machine's and the connection's, not a chat's.
"""

from __future__ import annotations

from igni_core.backend import standing_policy
from igni_core.backend.pool_rpcs.base import PoolRpc, UnavailableRpc
from igni_core.backend.rpc_binding import NoArgs, rpc
from igni_core.backend.schemas_workspace_access import WorkspaceAccessAnswer
from igni_core.backend.workspace_access_watch import WorkspaceAccessWatch
from igni_core.core.workspace_access.in_effect import WorkspaceAccessInEffect
from igni_core.protocol import messages as msg
from igni_core.protocol.rpc import RpcDuration, RpcMethod, RpcScope


class WorkspaceAccessRpc(PoolRpc):
    """Answers what a connection may open, and keeps the watch that tells of a change alive."""

    NOT_FOLLOWED = "workspace access: nothing follows it in this igni"

    def __init__(self, watch: WorkspaceAccessWatch) -> None:
        self._watch = watch

    @classmethod
    def unmounted(cls) -> list[UnavailableRpc]:
        return [UnavailableRpc(RpcMethod.GET_WORKSPACE_ACCESS, cls.NOT_FOLLOWED)]

    @rpc(
        RpcMethod.GET_WORKSPACE_ACCESS,
        duration=RpcDuration.IO,
        args=NoArgs,
        scope=RpcScope.IGNI,
    )
    def get_access(self, args: NoArgs, request: msg.RPCRequest) -> WorkspaceAccessAnswer:
        """Tell whether this connection may open a terminal and read the project's files.

        Takes no arguments. Returns ``terminal`` and ``files``, which igni
        enforces on every call whether or not a client asks here first, and
        ``vm``. ``workspace_access_changed`` is pushed when they move: ask
        again then.
        """
        access = WorkspaceAccessInEffect.current()
        may_open = request.model_copy(update={"method": RpcMethod.TERMINAL_OPEN})
        return WorkspaceAccessAnswer(
            terminal=access.terminal and standing_policy.refusal(may_open) is None,
            files=access.files,
            vm=WorkspaceAccessInEffect.governed(),
        )


__all__ = ["WorkspaceAccessRpc"]
