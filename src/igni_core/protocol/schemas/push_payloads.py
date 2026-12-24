"""The payload models the push channels igni produces carry.

Every push is a *channel* — which kind of event — and a *payload* —
the event's own fields. This module holds one model per payload, so a
producer builds a typed payload and the wire shape is validated at the
seam rather than spelled out as a dict literal at the call site.

The models live with the wire contract (:mod:`igni_core.protocol`)
rather than in the backend, because they *are* the wire contract: the
backend produces them and the frontend reads them, and the protocol
package is the leaf layer both sides depend on.

Naming mirrors the ``PushNotification.channel`` value one-for-one so
the wire contract stays greppable.

A payload model here is the *producer's* model — strict about the
fields it names. The extension host reads a push through the model
that produced it (:mod:`igni_core.extensions.host.broadcasts.push_reads`),
so a producer and its reader cannot drift apart.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from igni_core.protocol.schemas.enums import SentimentKind
from igni_core.protocol.schemas.sentiment.sentiment_aspects import SentimentAspects


class LoginStatusPayload(BaseModel):
    """Channel ``login_status``. Progress of a sign-in that is under way,
    as text for a person."""

    text: str = Field(description="The current status, for a person.")
    flow_id: str = Field(
        default="", description="The sign-in it is about: the `flow_id` that `login` returned."
    )


class LoginResultPayload(BaseModel):
    """Channel ``login_result``. How a sign-in ended. Sent once, after
    the ``login`` call has returned and the sign-in has finished."""

    success: bool = Field(description="Whether the user is now signed in.")
    result: str = Field(
        description="On success, the signed-in email address; on failure, why it failed. "
        "May be empty."
    )
    flow_id: str = Field(
        default="", description="The sign-in it ends: the `flow_id` that `login` returned."
    )


class SchedulerStartedPayload(BaseModel):
    """Channel ``scheduler_started``. A scheduled task has started running."""

    task_id: str = Field(description="The scheduled task's id.")
    description: str = Field(description="What the task does, as it was scheduled.")
    session_id: str = Field(
        default="",
        description="The session the run runs in; open it to watch the run. Empty when the "
        "run has no session of its own.",
    )
    run_id: str = Field(
        default="", description="The run's id, as `get_scheduled_task_runs` lists it."
    )
    fired_at: str = Field(default="", description="When the run fired, as an ISO-8601 UTC instant.")


class SchedulerCompletedPayload(BaseModel):
    """Channel ``scheduler_completed``. A scheduled task has finished."""

    task_id: str = Field(description="The scheduled task's id.")
    description: str = Field(description="What the task does, as it was scheduled.")
    result: str = Field(description="The task's outcome, as text.")
    session_id: str = Field(
        default="",
        description="The session the run ran in; open it to see the run. Empty when the run "
        "had no session of its own.",
    )
    run_id: str = Field(
        default="", description="The run's id, as `get_scheduled_task_runs` lists it."
    )
    outcome: str = Field(
        default="",
        description="How the run ended: `succeeded`, `failed` or `gave_up`. Empty from an "
        "older igni.",
    )


class BackgroundProcessDonePayload(BaseModel):
    """Channel ``background_process_done``. A shell command running in
    the background has finished. Sent alongside ``process_exited``, for
    a client that only wants to show a notice. The agent is told about
    the output separately."""

    pid: int | None = Field(description="The process's id; `null` when unknown.")
    cmd: str = Field(description="The command that ran.")
    exit_code: int | None = Field(description="Its exit code; `null` when unknown.")
    duration_seconds: float = Field(description="How long it ran, in seconds.")


class FileEditedPayload(BaseModel):
    """Channel ``file_edited``. The agent has written a file. A client
    showing that file in an editor can reload it."""

    path: str = Field(description="The file that was written.")


class ProcessStartedPayload(BaseModel):
    """Channel ``process_started``. A background process has started."""

    pid: int | None = Field(
        description="The process's id, which its later `process_*` pushes carry; "
        "`null` when unknown."
    )
    cmd: str | None = Field(description="The command it runs; `null` when unknown.")
    started_at: float | None = Field(
        description="When it started, in seconds since the Unix epoch; `null` when unknown."
    )


class ProcessLinePayload(BaseModel):
    """Channel ``process_line``. One line of output from a running
    background process, sent as it is printed."""

    pid: int | None = Field(description="The process's id; `null` when unknown.")
    line: str | None = Field(
        description="The line, from stdout or stderr, without its line ending; "
        "`null` when there is none."
    )


class ProcessExitedPayload(BaseModel):
    """Channel ``process_exited``. A background process has finished."""

    pid: int | None = Field(description="The process's id; `null` when unknown.")
    cmd: str | None = Field(description="The command it ran; `null` when unknown.")
    exit_code: int | None = Field(description="Its exit code; `null` when unknown.")
    duration_seconds: float | None = Field(
        description="How long it ran, in seconds; `null` when unknown."
    )


class SessionNamedPayload(BaseModel):
    """Channel ``session_named``. igni has given a new session a
    generated display name."""

    session_id: str = Field(description="The session that was named.")
    name: str = Field(description="Its new display name.")


class UserSentimentPayload(BaseModel):
    """Channel ``user_sentiment``. The person's message was pleased or displeased with igni."""

    session_id: str = Field(description="The session the message was sent in.")
    sentiment: SentimentKind = Field(description="`positive` or `negative`; neutral is never sent.")
    confidence: float = Field(description="How sure Laya is, from 0 to 1.")
    message_run_id: str | None = Field(
        description="The run the judged message started; `null` when none started."
    )
    reply_run_id: str | None = Field(
        description="The run whose reply the message reacts to; `null` when the session had none."
    )
    aspects: SentimentAspects = Field(
        description="Every question Laya answered about the message, with every probability."
    )


class TerminalOutputPayload(BaseModel):
    """Channel ``terminal_output``. What a terminal's shell printed, sent only to the
    windows watching it: the one that opened it and each that reattached."""

    terminal_id: str = Field(description="The terminal that printed it.")
    data: str = Field(
        description="The output as the shell wrote it, escape sequences included, decoded "
        "as UTF-8; a character split across reads arrives whole in a later push."
    )


class TerminalExitedPayload(BaseModel):
    """Channel ``terminal_exited``. A terminal's shell ended; sent once, only to the
    windows watching it."""

    terminal_id: str = Field(description="The terminal whose shell ended.")
    exit_code: int | None = Field(
        description="The shell's exit code; negative when a signal ended it, `null` when unknown."
    )


class FilesChangedPayload(BaseModel):
    """Channel ``files_changed``. The chat's project gained, lost or renamed a file
    or folder, by any hand: the agent, a terminal, an upload, another program. A
    window showing the project's files fetches the list again (``complete_files``)."""


class WorkspaceAccessChangedPayload(BaseModel):
    """Channel ``workspace_access_changed``. Whether the terminal or the project's
    files may be opened moved while igni ran. Each window asks again
    (``get_workspace_access``), whose answer depends on its connection."""


__all__ = [
    "BackgroundProcessDonePayload",
    "FileEditedPayload",
    "FilesChangedPayload",
    "LoginResultPayload",
    "LoginStatusPayload",
    "ProcessExitedPayload",
    "ProcessLinePayload",
    "ProcessStartedPayload",
    "SchedulerCompletedPayload",
    "SchedulerStartedPayload",
    "SessionNamedPayload",
    "TerminalExitedPayload",
    "TerminalOutputPayload",
    "UserSentimentPayload",
    "WorkspaceAccessChangedPayload",
]
