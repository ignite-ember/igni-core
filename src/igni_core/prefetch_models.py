"""One-shot model prefetcher used by the clients' managed-runtime bootstrap.

Calling ``python -m igni_core.prefetch_models`` fetches Laya, igni's
decision model (:mod:`igni_core.decisions_server`), so the first Bypass
check or ``host.decide`` does not stall on a ~1.6 GB download. The
desktop app's bootstrap (Tauri's ``runtime.rs``) calls this after
installing igni, so the
download is a visible install step rather than a hung first call.

It is the only model igni has. An extension that needs one ships and
fetches it itself. It runs in its own process at install time, with the
``decisions`` extra installed; the backend never imports Laya.

Output:
  * Progress lines go to stdout so the bootstrap can surface them.
    A failure goes to stderr and is not fatal: Laya loads on first use
    instead, and the Bypass guard asks rather than allows if it cannot.

Environment:
  * ``HF_HOME`` — honoured by transformers. The plugins set it inside
    the managed cache so a clean reinstall really wipes everything.
  * ``IGNI_DECISIONS_APPROVALS_ONLY`` — fetch the Bypass guard's
    checkpoint alone, for an approvals-only decisions service.
"""

from __future__ import annotations

import os
import sys

from igni_core.decisions_server.model import APPROVALS_ONLY_ENV, LayaModel

_TRUE = {"1", "on", "yes", "true"}


def main() -> int:
    print("prefetch: loading igni's decision model (~1.6 GB on first run)", flush=True)
    try:
        approvals_only = os.environ.get(APPROVALS_ONLY_ENV, "").strip().lower() in _TRUE
        LayaModel(approvals_only=approvals_only).prefetch()
    except Exception as exc:  # pragma: no cover — surfaced to caller
        print(f"prefetch: decision model not fetched: {exc!r}", file=sys.stderr, flush=True)
        return 0
    print("prefetch: decision model ready", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
