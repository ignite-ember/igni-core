"""What a connection may do, by its standing.

A connection's :class:`~igni_core.protocol.schemas.envelope.Standing` is
decided at its handshake by the token it offered (``transport/ws_auth.py``).
igni's window holds the launch secret, which never touches the disk. A
program attaches with the lockfile's token — and so can the agent, which
runs as the person and reads what its tools can. So a program may run
sessions but not decide for the person:

* it answers no approval request (``hitl_response``, ``approve_plan``) —
  unless the window minted it an approver token, and then only for this
  once: no saved rule (``always``, ``similar``), no change of mode;
* it speaks for no extension (``caller``), whose grants and service token
  are the page's igni's window hosts;
* it loosens no rule: no permission mode that skips approvals (a scheduled
  task's included), no saved permission rule, no trusted workspace, no
  plugin, marketplace or extension setting, no shell command outside a
  run, no change of whom igni signs in to;
* it mints no approver token;
* it opens no interactive terminal, and types into or reads none;
* it stops nothing: no ``shutdown`` message, no ``shutdown`` call;
* it ends no run waiting on an approval (``cancel_run``, ``cancel``), and
  sends no new message into its session (``user_message``), which ends it
  as well: ending it refuses the approval, which is answering it. A run
  that is working it may stop, and a session that waits on nobody it may
  write to. Whether the session waits is the session's state, so the
  orchestrator asks :func:`pause_ending_refusal` only when it does.

An approver is a program in every other respect. What a program may not do
it is told plainly, so the SDK can say why.
"""

from __future__ import annotations

from typing import Any, Protocol

from igni_core.protocol import messages as msg
from igni_core.protocol.rpc import RpcMethod
from igni_core.protocol.schemas.envelope import Standing

__all__ = [
    "APPROVAL_RPCS",
    "ApproverTokens",
    "WINDOW_ONLY_COMMANDS",
    "WINDOW_ONLY_RPCS",
    "pause_ending_refusal",
    "refusal",
]


class ApproverTokens(Protocol):
    """Mints and forgets approver tokens: the WebSocket transport."""

    def mint_approver_token(self) -> str | None: ...

    async def revoke_approver_tokens(self) -> int: ...


#: Calls only igni's window makes: each loosens a rule the agent is held to,
#: speaks as a page, changes whom igni acts for, is the person's own shell, or
#: hands the organisation's collector spans (``telemetry_export``).
WINDOW_ONLY_RPCS: frozenset[str] = frozenset(
    {
        RpcMethod.SAVE_PERMISSION_RULE,
        RpcMethod.SET_SCHEDULED_TASK_MODE,
        RpcMethod.SET_WORKSPACE_TRUST,
        RpcMethod.SET_MCP_APPROVAL,
        RpcMethod.RUN_SHELL,
        RpcMethod.INSTALL_PLUGIN,
        RpcMethod.UPDATE_PLUGIN,
        RpcMethod.REMOVE_PLUGIN,
        RpcMethod.SET_PLUGIN_ENABLED,
        RpcMethod.ADD_MARKETPLACE,
        RpcMethod.REMOVE_MARKETPLACE,
        RpcMethod.SET_EXTENSION_SETTINGS,
        RpcMethod.PROMOTE_EPHEMERAL_AGENT,
        RpcMethod.LOGIN,
        RpcMethod.SET_SERVER,
        RpcMethod.RELOAD_CLOUD_CREDENTIALS,
        RpcMethod.CLEAR_CLOUD_CREDENTIALS,
        RpcMethod.HOST_MODEL,
        RpcMethod.WINDOW_MODEL,
        RpcMethod.EXTENSION_SERVICE_TOKEN,
        RpcMethod.MINT_APPROVER_TOKEN,
        RpcMethod.REVOKE_APPROVER_TOKENS,
        RpcMethod.TERMINAL_OPEN,
        RpcMethod.TERMINAL_INPUT,
        RpcMethod.TERMINAL_RESIZE,
        RpcMethod.TERMINAL_CLOSE,
        RpcMethod.TERMINAL_LIST,
        RpcMethod.TERMINAL_ATTACH,
        RpcMethod.TELEMETRY_EXPORT,
        RpcMethod.SHUTDOWN,
    }
)

#: Calls that decide for the person on something the agent asked: the
#: window's, and an approver's.
APPROVAL_RPCS: frozenset[str] = frozenset(
    {RpcMethod.APPROVE_PLAN, RpcMethod.RESUME_WORKFLOW_RUN, RpcMethod.ANSWER_WORKFLOW_ASK}
)

#: Slash commands only igni's window runs: each switches approvals off or
#: changes what igni loads or whom it signs in to.
WINDOW_ONLY_COMMANDS: frozenset[str] = frozenset(
    {"/bypass", "/accept", "/plugin", "/eject", "/login", "/logout"}
)


def _command_name(text: str) -> str:
    words = (text or "").strip().split(maxsplit=1)
    name = words[0].lower() if words else ""
    return name if name.startswith("/") else f"/{name}"


def refusal(message: Any) -> str | None:
    """Why ``message`` is refused from the connection it came on, or ``None``."""
    standing = getattr(message, "standing", Standing.WINDOW)
    if standing is Standing.WINDOW:
        return None
    if isinstance(message, msg.RPCRequest):
        if message.caller:
            return f"{message.method}: only igni's window speaks for an extension"
        if message.method in WINDOW_ONLY_RPCS:
            return f"{message.method}: only igni's window may do this"
        if message.method in APPROVAL_RPCS and standing is not Standing.APPROVER:
            return f"{message.method}: {_NOT_AN_APPROVER}"
        return None
    if isinstance(message, msg.HITLResponse | msg.HITLResponseBatch):
        if standing is not Standing.APPROVER:
            return f"{message.type}: {_NOT_AN_APPROVER}"
        return _beyond_this_once(message)
    if isinstance(message, msg.Shutdown):
        return f"{message.type}: only igni's window may stop igni"
    if isinstance(message, msg.Command):
        name = _command_name(message.text)
        if name in WINDOW_ONLY_COMMANDS:
            return f"{name}: only igni's window may do this"
    return None


def pause_ending_refusal(message: Any) -> str | None:
    """Why ``message`` may not end the run its session has waiting on an
    approval, or ``None``: the window and an approver may, as they may
    answer it.

    Asked only while the session waits on the person. A new message ends
    that run too: it drops the run's approvals (``RunController``), so it
    takes the same standing. A message that does not stop a run is not
    this check's business.
    """
    name: str
    if isinstance(message, msg.UserMessage):
        name, why = message.type, _A_MESSAGE_ENDS_A_PAUSE
    elif isinstance(message, msg.RPCRequest) and message.method == RpcMethod.CANCEL_RUN:
        name, why = message.method, _ENDS_A_PAUSE
        if message.caller:
            return f"{name}: {why}; an extension's page answers no approval"
    elif isinstance(message, msg.Cancel):
        name, why = message.type, _ENDS_A_PAUSE
    else:
        return None
    standing = getattr(message, "standing", Standing.WINDOW)
    if standing in (Standing.WINDOW, Standing.APPROVER):
        return None
    return f"{name}: {why}; {_NOT_AN_APPROVER}"


def _beyond_this_once(message: msg.HITLResponse | msg.HITLResponseBatch) -> str | None:
    """Why an approver's answer is refused: it would outlast this one pause.

    An answer can save a permission rule (``always``, ``similar``) or switch
    the session's permission mode before it resumes. Both loosen a rule,
    which only igni's window does; an approver answers this time only.
    """
    rows = message.decisions if isinstance(message, msg.HITLResponseBatch) else [message]
    for row in rows:
        if row.choice not in ("", "once"):
            return f"{message.type}: an approver answers once; only igni's window saves a rule"
        if getattr(row, "set_permission_mode", ""):
            return (
                f"{message.type}: an approver answers once; only igni's window changes "
                "the permission mode"
            )
    return None


_NOT_AN_APPROVER = (
    "a program answers approval requests only with an approver token, "
    "which the person makes in igni's window"
)

_ENDS_A_PAUSE = "the run is waiting on an approval, and ending it refuses that approval"

_A_MESSAGE_ENDS_A_PAUSE = (
    "the run is waiting on an approval, and a new message ends it, which refuses that approval"
)
