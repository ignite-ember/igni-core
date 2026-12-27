"""What ``igni ext doctor`` checks in a manifest against the bundle it sits in.

Two kinds of finding, because they are not the same question. A *problem*
stops this working; a *note* is something to know. The distinction matters
more than it looks: the first version reported an unsigned development
bundle as a problem, so ``ext doctor`` failed on the output of ``ext init``
— teaching, as the very first thing an author sees, that the tooling
contradicts itself. Development packaging *requires* unsigned.
"""

from __future__ import annotations

import re
from pathlib import Path

from igni_core.cli.ext_doctor import Findings
from igni_core.extensions.contract import CONTRACT_VERSION, ContractRange
from igni_core.extensions.manifest import ExtensionManifest, Workspace
from igni_core.extensions.profile import DEV_FLAG


class ManifestCheck:
    """The manifest's packaging, grants and contributions, against its bundle."""

    def __init__(self, manifest: ExtensionManifest, bundle: Path) -> None:
        self._manifest = manifest
        self._bundle = bundle

    def check(self, findings: Findings) -> None:
        self._contract(findings)
        self._packaging(findings)
        self._pages(findings)
        self._endpoint(findings)
        self._placement(findings)
        self._dev_command(findings)
        self._wildcard_rpc(findings)
        self._tool_audience(findings)
        self._indicators(findings)

    def _contract(self, findings: Findings) -> None:
        """The contract range against the contract this igni implements."""
        try:
            needed = ContractRange.parse(self._manifest.contract)
        except ValueError as exc:
            findings.problems.append(
                f"contract {self._manifest.contract!r} is not a range ({exc}); write one "
                f"like '>=1.0 <2'. This igni implements contract {CONTRACT_VERSION}."
            )
            return
        if not needed.admits(CONTRACT_VERSION):
            findings.problems.append(f"contract out of range: {needed.why_not(CONTRACT_VERSION)}")

    def _indicators(self, findings: Findings) -> None:
        """An indicator's ``source`` is called as the page RPC ``ext.<id>.<source>``.

        Written the way ``permissions.tools`` names a tool (``acme.kit.status``)
        it became ``ext.acme.kit.acme.kit.status``, and a bare name with no
        ``permissions.rpc`` grant was refused: either way the chip never
        appeared, and the only trace was a refused-RPC line in the backend
        log every interval (campaign R292).
        """
        manifest = self._manifest
        for indicator in manifest.contributes.indicators:
            source = indicator.source
            if source.startswith(f"{manifest.id}.") or "." in source:
                findings.problems.append(
                    f"indicator {indicator.id}: source {source!r} is a tool's bare name "
                    f"(the host calls ext.{manifest.id}.<source>), not its namespaced "
                    f"name; write {source.rsplit('.', 1)[-1]!r}"
                )
                continue
            if not manifest.grants_rpc(f"ext.{manifest.id}.{source}"):
                findings.problems.append(
                    f"indicator {indicator.id}: the host calls ext.{manifest.id}.{source} "
                    f"for it, and permissions.rpc does not grant that, so the chip never "
                    f'appears; add "ext.{manifest.id}.{source}" (or "ext.{manifest.id}.*")'
                )

    def _tool_audience(self, findings: Findings) -> None:
        """``own-agents`` with no plugin: the install refuses it, so doctor says so."""
        manifest = self._manifest
        if manifest.permissions.toolAudience == "own-agents" and not manifest.contributes.plugin:
            findings.problems.append(
                "offers its tools to its own agents only (toolAudience: own-agents) and "
                "carries no plugin, so it has no agents of its own; ship them with "
                "contributes.plugin, or use toolAudience: all-agents"
            )

    def _packaging(self, findings: Findings) -> None:
        manifest = self._manifest
        if manifest.dev is not None:
            findings.notes.append(
                "development packaging: it runs only as a development install, "
                f"with {DEV_FLAG}=1. To reach anybody else, ship it from your "
                "service with 'python' packaging."
            )
        if manifest.python is not None:
            self._wheelhouse(manifest.python.wheels, findings)
        if manifest.sidecar is not None:
            findings.problems.append(
                f"packaged as a sidecar image ({manifest.sidecar.image}); igni "
                "cannot start container images yet. Use 'python', 'endpoint' or 'dev'."
            )

    def _wheelhouse(self, declared: str, findings: Findings) -> None:
        wheels = self._bundle / declared
        has_wheels = wheels.is_dir() and any(wheels.glob("*.whl"))
        buildable = (self._bundle / "pyproject.toml").is_file() or (
            self._bundle / "setup.py"
        ).is_file()
        if not has_wheels and not buildable:
            findings.problems.append(
                f"python packaging with no wheelhouse at {declared!r} "
                "and nothing to build one from (no pyproject.toml or setup.py)"
            )
        elif not has_wheels:
            findings.notes.append(
                f"no wheelhouse at {declared!r}: a development install "
                "builds one from this directory, network allowed. The bundle your "
                "service uploads must carry it, because a machine installs from it "
                "with no index."
            )

    def _pages(self, findings: Findings) -> None:
        if self._manifest.contributes.pages and not (self._bundle / "ui").is_dir():
            findings.problems.append(
                "contributes pages and the bundle has no 'ui' directory, "
                "so there is nothing to serve"
            )
            return
        iconed = [page for page in self._manifest.contributes.pages if page.icon]
        if iconed and _admits_one_without_icons(self._manifest.contract):
            findings.problems.append(
                f"page {iconed[0].kind} names an icon, which igni takes from contract "
                f"{ICONS_SINCE}, and its contract {self._manifest.contract!r} admits an older "
                f"one, whose igni refuses the manifest whole: make it '>={ICONS_SINCE} <2'"
            )
        for page in iconed:
            if not (self._bundle / "ui" / str(page.icon)).is_file():
                findings.problems.append(
                    f"page {page.kind} names the icon {page.icon!r} and ui/{page.icon} "
                    "is not in the bundle, so igni would show its initials instead"
                )

    def _endpoint(self, findings: Findings) -> None:
        if self._manifest.endpoint is None:
            return
        auth = self._manifest.endpoint.auth
        if auth is not None and auth.kind != "none":
            findings.problems.append(
                f"authenticates to its endpoint with {auth.kind}, and igni does not "
                "send endpoint credentials yet, so every call would be refused"
            )
        permissions = self._manifest.permissions
        if not permissions.egress:
            findings.problems.append(
                "has an endpoint and declares no egress, so igni will refuse to dial it"
            )
        # igni sets an environment for a process it starts, and an endpoint is
        # somebody else's process. A grant that cannot be delivered is the
        # failure this system keeps removing.
        if permissions.workspace is not Workspace.NONE:
            findings.problems.append(
                f"declares workspace: {permissions.workspace.value} and "
                "is an endpoint, so the grant could never be delivered"
            )
        if permissions.secrets:
            findings.problems.append(
                f"declares secrets {list(permissions.secrets)} and is an "
                "endpoint, so they could never be delivered"
            )

    def _placement(self, findings: Findings) -> None:
        if self._manifest.runs_here:
            findings.notes.append(
                "runs as a process on the machine igni is on, so it installs only on "
                "a single-user backend. One process cannot serve a group: there is "
                "one workspace and one resolution of each secret, and no answer to "
                "whose."
            )
        if self._manifest.contributes.pages:
            findings.notes.append(
                "contributes pages, which only a single-user backend shows — a frame "
                "is hosted by the igni app beside the user."
            )

    def _dev_command(self, findings: Findings) -> None:
        if self._manifest.dev is None:
            return
        # The text as written: ``Path("./server")`` normalises to ``server``,
        # which would make the most usual way to name a bundled command look
        # like a PATH command and skip the check.
        command = self._manifest.dev.command[0]
        looks_local = re.split(r"[\\/]", command)[0] in {".", ".."}
        if looks_local and not (self._bundle / command).exists():
            findings.problems.append(f"its dev command {command} is not in the bundle")

    def _wildcard_rpc(self, findings: Findings) -> None:
        # Reported rather than refused. A declared permission nobody enforces
        # used to be this system's defining bug, so a grant that is wider than
        # it looks is worth a line even when it is legal.
        if any(grant == "*" for grant in self._manifest.permissions.rpc):
            findings.problems.append("permissions.rpc contains '*', which grants every method")


#: The first contract whose manifest takes a page ``icon``.
ICONS_SINCE = "1.1"


def _admits_one_without_icons(contract: str) -> bool:
    """Whether the range lets in a 1.x contract before page icons: an igni
    there refuses a manifest with a field it does not know."""
    try:
        wanted = ContractRange.parse(contract)
    except ValueError:
        return False  # said elsewhere
    return wanted.admits("1.0")


__all__ = ["ManifestCheck"]
