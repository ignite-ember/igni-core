"""The seams a deployment layer plugs into, and the one place a layer is chosen.

``docs/CLOUD.md`` §9. igni is one product: the desktop igni is the core,
and the cloud is a **layer** on top of it — a separate package
(``igni-cloud``) that replaces a handful of the core's choices. The core
never asks where it runs; it asks the current :class:`Layer`, whose
methods answer with the desktop's own choice unless a layer says
otherwise:

* where logs go (:meth:`Layer.log_files`, :meth:`Layer.log_handler`);
* where the person's credentials come from (:meth:`Layer.credentials`);
* whether settings are read from files under ``~/.igni`` and the
  workspace (:meth:`Layer.reads_local_settings`);
* whether state must be in a shared database (:meth:`Layer.requires_database`);
* whether what igni server's listing carries is kept in files
  (:meth:`Layer.keeps_listing_in_files`);
* how an MCP server is approved (:meth:`Layer.mcp_approvals`);
* whether the platform's calls need its control connection
  (:meth:`Layer.platform_calls_need_control`), and whether igni fetches
  the person's service events itself (:meth:`Layer.fetches_own_events`);
* whether igni can open a native dialog where it runs
  (:meth:`Layer.opens_native_dialogs`), and whether it runs on the
  person's own computer, which their group's mode governs
  (:meth:`Layer.runs_on_the_persons_computer`);
* which connections speak for an extension
  (:meth:`Layer.connections_speak_for_extensions`,
  :meth:`Layer.extension_calls_need_page_mark`), and whether igni's own
  port serves the extensions' page files (:meth:`Layer.serves_page_files`);
* whether igni starts its own decisions service
  (:meth:`Layer.starts_decisions_service`), or reaches one its own way
  (:meth:`Layer.decisions_endpoint`), and whether a turn waits
  for igni server's model list (:meth:`Layer.waits_for_server_models`);
* what a backend does around its boot and serving (:meth:`Layer.backend`).

**Choosing one.** :data:`layers`, the process's :class:`Layers`, reads
``IGNI_PROFILE`` — here and nowhere else — once, the first time any seam
is asked. Unset (or
``desktop``), the core's own :class:`Layer`; any other name is the entry
point of that name in the ``igni.layers`` group, which a layer's package
declares (``igni-cloud`` declares ``cloud``). An entry point and not an
explicit ``igni-cloud serve`` command so that every way igni starts —
the backend, ``igni migrate``, the CLI — gets the same layer from one
setting the image already has, and a desktop install, which never sets
it, never imports a line of cloud code. A name nothing declares is an
error, said once, loudly: a cloud image without its layer must not run
as a desktop.

Storage that is not one SQLite file per project is a different seam, by
SQL dialect rather than by deployment — :mod:`igni_core.core.db.providers`.
"""

from __future__ import annotations

import logging
import os
import threading
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from collections.abc import Callable

    from igni_core.backend.observed_transport import ObservedTransport
    from igni_core.backend.session_orchestrator import SessionOrchestrator
    from igni_core.core.auth.credentials import CredentialSource
    from igni_core.core.db.content import ColumnSeal
    from igni_core.core.db.scope import Tenant
    from igni_core.core.decisions.endpoints import DecisionsEndpoint
    from igni_core.core.mcp.approval import McpApprovalPolicy
    from igni_core.extensions.host.model import HostModel
    from igni_core.notifications.center import NotificationCenter

logger = logging.getLogger(__name__)


class BackendHooks:
    """What a layer does around a backend's boot and serving. The desktop does nothing.

    Called by :class:`~igni_core.backend.app.BackendApp` (its ``_listen``,
    ``_assemble`` and ``run``), in order:
    :meth:`starting`, :meth:`listening` once the transport listens,
    :meth:`bind` before any settings or database are opened,
    :meth:`serving` once the backend serves, :meth:`stop` at exit.
    """

    @property
    def tenant(self) -> Tenant | None:
        """Whose rows a shared database holds, if the layer decides it."""
        return None

    def starting(self) -> None:
        pass

    async def listening(self, transport: ObservedTransport) -> None:
        """The transport listens; nothing is bound or opened yet."""

    async def bind(self, transport: ObservedTransport) -> bool:
        """Wait for whatever the layer needs before igni may open its state.

        ``True`` when something was bound — the backend then changes into
        its project directory again, which may have been mounted since.
        """
        return False

    def serving(
        self,
        *,
        model: HostModel,
        transport: ObservedTransport,
        orchestrator: SessionOrchestrator,
        notifications: NotificationCenter,
        on_rebind: Callable[[], None],
        api_url: Callable[[], str | None],
        on_signed_in: Callable[[], None],
        on_token_renewed: Callable[[], None],
    ) -> None:
        """The backend serves: its host model, transport, pool-level RPC mount and
        notification centre are up; ``on_rebind`` asks it to shut down,
        ``api_url`` says igni server's URL as configured now, and
        ``on_signed_in`` tells it the process is signed in now by the
        layer's own means, so the work that waits on a sign-in runs (the
        extensions igni server distributes are fetched); ``on_token_renewed``
        tells it the layer's token was written anew, so every session reads it."""

    async def stop(self) -> None:
        pass


class Layer:
    """The desktop's choices. A layer subclasses it and overrides what it changes."""

    name: ClassVar[str] = "desktop"

    def log_files(self) -> bool:
        """Logs are files under ``~/.igni``; ``False`` sends them to :meth:`log_handler`."""
        return True

    def log_handler(self) -> logging.Handler:
        """Where every log goes when :meth:`log_files` is ``False``."""
        raise NotImplementedError("the desktop writes log files")

    def credentials(self) -> CredentialSource | None:
        """Where credentials come from instead of ``credentials.json``; ``None`` is the file."""
        return None

    def reads_local_settings(self) -> bool:
        """Settings files under ``~/.igni`` and the workspace's ``.igni`` count."""
        return True

    def requires_database(self) -> bool:
        """State must be in a shared database (``IGNI_DATABASE_URL``)."""
        return False

    def row_seal(self) -> ColumnSeal | None:
        """What seals the sealable columns in a shared database
        (:mod:`igni_core.core.db.content`); ``None`` keeps them as written.
        Asked before the first scoped database opens; a layer that must
        seal and cannot raises, and no database opens."""
        return None

    def keeps_listing_in_files(self) -> bool:
        """The extension priority and group igni server lists are kept in files for the next start."""
        return True

    def mcp_approvals(self) -> McpApprovalPolicy | None:
        """How MCP servers are approved instead of the desktop's file and prompt; ``None`` is those."""
        return None

    def managed_settings_path(self) -> Path | None:
        """Where the managed policy is, instead of the platform's directory; ``None`` is that."""
        return None

    def platform_calls_need_control(self) -> bool:
        """The platform's calls (``deliver_service_events``, ``vm_sign_in``) are taken
        only from a control connection (``X-Igni-Gateway: control``)."""
        return False

    def connections_speak_for_extensions(self) -> bool:
        """A connection may say it speaks for an extension (``RPCRequest.caller``).

        On the desktop, yes: every connection the handshake admitted holds
        the per-launch token, and igni's own window is the one that hosts
        extension pages and forwards their calls. The boundary is the OS
        user — the token is in an owner-only lockfile, and a process that
        can read it can read the person's credentials too (SECURITY.md §10).

        A layer may narrow it to the connections the platform marked as
        hosting pages (:meth:`extension_calls_need_page_mark`).
        """
        return True

    def extension_calls_need_page_mark(self) -> bool:
        """Only a connection marked ``X-Igni-Gateway: pages`` speaks for an extension.

        Not on the desktop: igni's window is the page host, and the
        per-launch token is what says a connection is that window. In the
        cloud every client comes through the gateway, and the node agent
        marks the streams of a person's desktop, which frames the pages
        (``Message.via_page_host``).
        """
        return False

    def serves_page_files(self) -> bool:
        """igni's own WebSocket port answers ``GET /.igni/pages/<id>/…`` with page files.

        Not on the desktop: each extension's page has its own loopback
        origin there (``extensions/origin.py``), which the window frames
        directly. In the cloud those origins are inside the VM, so the
        gateway fetches the files over igni's port, on a stream marked
        ``pages`` (``extensions/page_files.py``).
        """
        return False

    def fetches_own_events(self) -> bool:
        """igni pulls the person's service events itself, with their session, while online."""
        return True

    def opens_native_dialogs(self) -> bool:
        """igni can open the operating system's own dialogs (``pick_dir_native``).

        On the desktop, yes: igni runs on the person's computer, and the
        dialog appears in front of them. Where nobody sits at igni's
        screen, a call that would open one is refused instead
        (``backend/message_admission.py``), so the client gets an answer
        and not a call that never returns.
        """
        return True

    def runs_on_the_persons_computer(self) -> bool:
        """igni runs on the person's own computer, where their group's mode applies.

        A group's ``mode`` (``GroupPolicyPack.mode``) says where igni runs
        for its people: ``cloud`` means not on their computer, and the run
        gate closes there (``core/config/group_policy/gate.py``). An igni
        that *is* the cloud the mode sends people to reads the same pack
        and must keep running.
        """
        return True

    def starts_decisions_service(self) -> bool:
        """igni starts Laya's service beside itself when ``IGNI_DECISIONS_URL`` names none."""
        return True

    def decisions_endpoint(self) -> DecisionsEndpoint | None:
        """The layer's own way to the decisions service when ``IGNI_DECISIONS_URL`` names none."""
        return None

    def waits_for_server_models(self) -> bool:
        """A turn that finds no model waits for igni server's list, which loads after start."""
        return False

    def backend(self) -> BackendHooks:
        return BackendHooks()


class UnknownLayer(RuntimeError):
    """``IGNI_PROFILE`` names a layer no installed package declares."""


class Layers:
    """The process's layer: chosen once, from ``IGNI_PROFILE``, the first time it is asked."""

    #: The one setting that chooses it.
    ENV: ClassVar[str] = "IGNI_PROFILE"
    #: Where a layer's package declares it.
    GROUP: ClassVar[str] = "igni.layers"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: Layer | None = None

    def current(self) -> Layer:
        layer = self._current
        if layer is not None:
            return layer
        with self._lock:
            if self._current is None:
                self._current = self._load()
            return self._current

    def install(self, layer: Layer) -> None:
        """Use ``layer`` from now on (a layer's own tests do)."""
        with self._lock:
            self._current = layer

    def reset(self) -> None:
        """Choose again on the next ask (tests)."""
        with self._lock:
            self._current = None

    def requested(self) -> str:
        return os.environ.get(self.ENV, "").strip().lower() or Layer.name

    def _load(self) -> Layer:
        name = self.requested()
        if name == Layer.name:
            return Layer()
        found = [ep for ep in entry_points(group=self.GROUP) if ep.name == name]
        if not found:
            raise UnknownLayer(
                f"{self.ENV}={name!r}: no installed package declares that layer "
                f"(entry point group {self.GROUP!r}); install it, or unset {self.ENV}"
            )
        layer = found[0].load()()
        if not isinstance(layer, Layer):
            raise UnknownLayer(f"{self.ENV}={name!r}: {found[0].value} is not a Layer")
        logger.info("running with the %s layer", name)
        return layer


#: The process's one :class:`Layers`; every seam asks it.
layers = Layers()


__all__ = ["BackendHooks", "Layer", "Layers", "UnknownLayer", "layers"]
