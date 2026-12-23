"""The calls a VM profile's terminal and files switch off, whoever makes them.

Asked by the gate every client's message passes, and by the channel an
extension's page calls through. The agent's own tools, an extension's own
process and a workflow pass neither, so they work as before.
"""

from __future__ import annotations

from igni_core.core.utils.attachment_store import AttachmentReferences
from igni_core.core.workspace_access.in_effect import WorkspaceAccessInEffect
from igni_core.protocol import messages as msg
from igni_core.protocol.messages import Message
from igni_core.protocol.rpc import RpcMethod

#: The person's own shell. ``terminal_list`` and ``terminal_close`` stay:
#: they open nothing.
TERMINAL_RPCS: frozenset[str] = frozenset(
    {
        RpcMethod.TERMINAL_OPEN,
        RpcMethod.TERMINAL_ATTACH,
        RpcMethod.TERMINAL_INPUT,
        RpcMethod.TERMINAL_RESIZE,
        RpcMethod.RUN_SHELL,
    }
)

#: Reading a file named by its path. An uploaded attachment is read by its
#: reference, and stays readable.
READ_RPCS: frozenset[str] = frozenset({RpcMethod.READ_FILE, RpcMethod.READ_FILE_BYTES})

#: Every call that hands out what the project's files hold.
FILES_RPCS: frozenset[str] = READ_RPCS | {RpcMethod.SEARCH_CODE}

#: The host model's members that reach the same, as an extension's page calls them.
PAGE_MEMBERS: dict[str, RpcMethod] = {
    "processes.run": RpcMethod.RUN_SHELL,
    "workspace.read": RpcMethod.READ_FILE,
    "workspace.read_bytes": RpcMethod.READ_FILE_BYTES,
    "workspace.search": RpcMethod.SEARCH_CODE,
}


def refusal(message: Message) -> str | None:
    """Why ``message`` is refused by the VM's profile, or ``None``."""
    if not isinstance(message, msg.RPCRequest):
        return None
    reason = _reason(message.method, message.args.get("path"))
    return f"{message.method}: {reason}" if reason else None


def page_refusal(member: str, path: object) -> str | None:
    """Why an extension's page may not use the host model's ``member``, or ``None``."""
    method = PAGE_MEMBERS.get(member)
    reason = _reason(method, path) if method is not None else None
    return f"{member}: {reason}" if reason else None


def _reason(method: str, path: object) -> str | None:
    if method in TERMINAL_RPCS:
        return WorkspaceAccessInEffect.terminal_refusal()
    if method not in FILES_RPCS or (method in READ_RPCS and _is_attachment(path)):
        return None
    return WorkspaceAccessInEffect.files_refusal()


def _is_attachment(path: object) -> bool:
    return isinstance(path, str) and AttachmentReferences.PATTERN.fullmatch(path) is not None


__all__ = ["FILES_RPCS", "PAGE_MEMBERS", "READ_RPCS", "TERMINAL_RPCS", "page_refusal", "refusal"]
