"""``terminal_open``, ``terminal_list``, ``terminal_attach``, ``terminal_input``, ``terminal_resize`` and ``terminal_close``.

Only igni's window reaches these (``backend/standing_policy.py``), and a
window reaches only the terminals of the chat it names on the call (the
envelope's ``session_id``). Pool-level: the terminals are the pool's,
each kept for its session, and they outlive the connection that opened
them.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from igni_core.backend.pool_rpcs.base import PoolRefusal, PoolRpc, UnavailableRpc
from igni_core.backend.rpc_binding import Correlation, rpc
from igni_core.backend.schemas_terminal import (
    TerminalAck,
    TerminalAttachArgs,
    TerminalAttached,
    TerminalCloseArgs,
    TerminalInputArgs,
    TerminalList,
    TerminalListArgs,
    TerminalOpenArgs,
    TerminalOpened,
    TerminalResizeArgs,
)
from igni_core.backend.terminal.exceptions import TerminalLimitReached, TerminalUnavailable
from igni_core.backend.terminal.terminal import Terminal
from igni_core.backend.terminal.terminal_registry import TerminalRegistry
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.workspace_access.in_effect import WorkspaceAccessInEffect
from igni_core.protocol import messages as msg
from igni_core.protocol.rpc import RpcDuration, RpcMethod, RpcScope
from igni_core.protocol.schemas.enums import PushChannel
from igni_core.protocol.schemas.rpc import RpcErrorCode

#: The organisation's policy as it stands now (``None``: no policy read).
PolicySource = Callable[[], ModePolicy | None]

#: The folder a session works in, by its id.
SessionFolder = Callable[[str], Path]


class TerminalRpc(PoolRpc):
    """Opens a shell for the chat a window shows, and lists, reattaches, types into, resizes and closes the chat's."""

    NOT_MOUNTED = "terminal: this igni has no terminal"
    NO_CONNECTION = (
        "the terminal needs a window on igni's WebSocket connection, so its output reaches "
        "that window alone"
    )

    def __init__(
        self,
        terminals: TerminalRegistry,
        policy: PolicySource,
        folder: SessionFolder | None = None,
    ) -> None:
        self._terminals = terminals
        self._policy = policy
        self._folder = folder

    @classmethod
    def unmounted(cls) -> list[UnavailableRpc]:
        return [
            UnavailableRpc(RpcMethod.TERMINAL_OPEN, cls.NOT_MOUNTED),
            UnavailableRpc(RpcMethod.TERMINAL_LIST, cls.NOT_MOUNTED),
            UnavailableRpc(RpcMethod.TERMINAL_ATTACH, cls.NOT_MOUNTED),
            UnavailableRpc(RpcMethod.TERMINAL_INPUT, cls.NOT_MOUNTED),
            UnavailableRpc(RpcMethod.TERMINAL_RESIZE, cls.NOT_MOUNTED),
            UnavailableRpc(RpcMethod.TERMINAL_CLOSE, cls.NOT_MOUNTED),
        ]

    @rpc(
        RpcMethod.TERMINAL_OPEN,
        correlate=Correlation(by="payload.terminal_id", source="result.terminal_id"),
        duration=RpcDuration.IO,
        args=TerminalOpenArgs,
        scope=RpcScope.IGNI,
        streams=(PushChannel.TERMINAL_OUTPUT, PushChannel.TERMINAL_EXITED),
    )
    def open(self, args: TerminalOpenArgs, request: msg.RPCRequest) -> TerminalOpened:
        """Open an interactive terminal for the call's chat: the person's login shell, in the chat's folder.

        ``cols`` and ``rows`` are its size (1 to 1000 each). Returns the
        ``terminal_id`` every later call names, the ``shell`` it runs and the
        ``cwd`` it started in. What the shell prints comes as
        ``terminal_output`` pushes, and its end once as ``terminal_exited``,
        to the windows watching it: this one, and each that reattaches with
        ``terminal_attach``. It keeps running while the window shows another
        chat or its connection drops, and ends when it is closed, when its
        chat is deleted, when a cloud VM's profile turns the terminal off, or
        when igni stops. A chat may have eight open at once.

        Refused when the organisation turned the terminal off
        (``permissions.allow_terminal: false``), when a cloud VM's profile
        does not grant it, or when the chat already has eight; unavailable
        when this machine has no terminal support.
        """
        policy = self._policy()
        refusal = policy.terminal_refusal() if policy is not None else None
        # Asked again here: it may have gone off since the message was admitted.
        refusal = refusal or WorkspaceAccessInEffect.terminal_refusal()
        if refusal is not None:
            raise PoolRefusal(f"{request.method}: {refusal}", RpcErrorCode.REFUSED)
        if not request.from_client:
            raise PoolRefusal(f"{request.method}: {self.NO_CONNECTION}", RpcErrorCode.UNAVAILABLE)
        try:
            return self._terminals.open(
                request.session_id,
                request.from_client,
                args.cols,
                args.rows,
                cwd=self._cwd_for(request),
            )
        except TerminalLimitReached as exc:
            raise PoolRefusal(f"{request.method}: {exc}", RpcErrorCode.REFUSED) from exc
        except TerminalUnavailable as exc:
            raise PoolRefusal(f"{request.method}: {exc}", RpcErrorCode.UNAVAILABLE) from exc
        except OSError as exc:
            raise PoolRefusal(
                f"{request.method}: the shell could not start: {exc}", RpcErrorCode.FAILED
            ) from exc

    @rpc(RpcMethod.TERMINAL_LIST, args=TerminalListArgs, scope=RpcScope.IGNI)
    def list_terminals(self, args: TerminalListArgs, request: msg.RPCRequest) -> TerminalList:
        """List the terminals running in the call's chat, in the order they were opened.

        A window coming back to a chat, or a window that just connected,
        lists them and reattaches to each with ``terminal_attach``. A chat
        with none lists none.
        """
        return TerminalList(terminals=self._terminals.of_session(request.session_id))

    @rpc(
        RpcMethod.TERMINAL_ATTACH,
        correlate=Correlation(by="payload.terminal_id", source="args.terminal_id"),
        args=TerminalAttachArgs,
        scope=RpcScope.IGNI,
        streams=(PushChannel.TERMINAL_OUTPUT, PushChannel.TERMINAL_EXITED),
    )
    def attach(self, args: TerminalAttachArgs, request: msg.RPCRequest) -> TerminalAttached:
        """Reattach this window to a terminal of the call's chat.

        Returns what it printed most recently (``scrollback``, bounded),
        to draw before the ``terminal_output`` pushes that follow, which
        now reach this window too, until its connection ends. Attaching
        again replays it again. Not found when the chat has no running
        terminal by that id.
        """
        if not request.from_client:
            raise PoolRefusal(f"{request.method}: {self.NO_CONNECTION}", RpcErrorCode.UNAVAILABLE)
        try:
            return self._terminals.attach(request.session_id, args.terminal_id, request.from_client)
        except LookupError as exc:
            raise PoolRefusal(f"{request.method}: {exc}", RpcErrorCode.NOT_FOUND) from exc

    @rpc(RpcMethod.TERMINAL_INPUT, args=TerminalInputArgs, scope=RpcScope.IGNI)
    def input(self, args: TerminalInputArgs, request: msg.RPCRequest) -> TerminalAck:
        """Type into a terminal of the call's chat.

        ``data`` is sent to the shell as the keyboard sends it. What it
        prints back comes on ``terminal_output``. Not found when the chat
        has no open terminal by that id.
        """
        self._own(args.terminal_id, request).write(args.data)
        return TerminalAck(terminal_id=args.terminal_id)

    @rpc(RpcMethod.TERMINAL_RESIZE, args=TerminalResizeArgs, scope=RpcScope.IGNI)
    def resize(self, args: TerminalResizeArgs, request: msg.RPCRequest) -> TerminalAck:
        """Resize a terminal of the call's chat.

        ``cols`` and ``rows`` are its new size (1 to 1000 each); the shell and
        the program in the foreground are told. Not found when the chat has
        no open terminal by that id.
        """
        self._own(args.terminal_id, request).resize(args.cols, args.rows)
        return TerminalAck(terminal_id=args.terminal_id)

    @rpc(
        RpcMethod.TERMINAL_CLOSE,
        correlate=Correlation(by="payload.terminal_id", source="args.terminal_id"),
        duration=RpcDuration.IO,
        args=TerminalCloseArgs,
        scope=RpcScope.IGNI,
        streams=(PushChannel.TERMINAL_EXITED,),
    )
    async def close(self, args: TerminalCloseArgs, request: msg.RPCRequest) -> TerminalAck:
        """Close a terminal of the call's chat, ending its shell and what it started.

        The shell is hung up, and killed if it is still there a moment later.
        Its ``terminal_exited`` push goes out before the answer. Not found when
        the chat has no open terminal by that id, or it has already ended.
        """
        await self._own(args.terminal_id, request).close()
        return TerminalAck(terminal_id=args.terminal_id)

    def _cwd_for(self, request: msg.RPCRequest) -> Path | None:
        """The folder of the asking window's session; ``None`` (the launch folder) without one."""
        if self._folder is None or not request.session_id:
            return None
        return self._folder(request.session_id)

    def _own(self, terminal_id: str, request: msg.RPCRequest) -> Terminal:
        """The call's chat's terminal; another chat's is not found, never touched."""
        try:
            return self._terminals.get(request.session_id, terminal_id)
        except LookupError as exc:
            raise PoolRefusal(f"{request.method}: {exc}", RpcErrorCode.NOT_FOUND) from exc


__all__ = ["SessionFolder", "TerminalRpc"]
