"""Whether the people using a cloud VM get its terminal and its files, as its VM profile says.

* :mod:`.schemas` — the two values igni server signs into the policy a VM reads.
* :mod:`.in_effect` — the ones in effect in this process now, and who is told when they move.

A person's own computer has no VM profile: nothing here applies to it.
"""

from igni_core.core.workspace_access.in_effect import AccessListener, WorkspaceAccessInEffect
from igni_core.core.workspace_access.schemas import WorkspaceAccess

__all__ = ["AccessListener", "WorkspaceAccess", "WorkspaceAccessInEffect"]
