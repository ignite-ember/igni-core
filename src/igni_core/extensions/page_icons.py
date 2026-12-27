"""A page's icon, for the app to draw.

An extension's files are served on its own origin with
``Cross-Origin-Resource-Policy: same-origin`` (:mod:`igni_core.extensions.origin`),
so the app cannot load one from there, not even as an image, and that
rule is worth more than an icon. The backend reads the SVG from the
bundle instead and hands it over as a ``data:`` URL, which the app draws
as an image only (a CSS mask in the colour around it): an SVG drawn as an
image runs no script and loads nothing.
"""

from __future__ import annotations

import base64
from pathlib import Path

#: Larger than any icon needs; past it the page shows its initials.
MAX_ICON_BYTES = 32 * 1024


def icon_data_url(bundle: Path | None, icon: str | None) -> str:
    """``ui/<icon>`` of ``bundle`` as a ``data:image/svg+xml`` URL, or empty.

    Empty when the manifest names none, the file is missing, outside
    ``ui/``, larger than :data:`MAX_ICON_BYTES`, or not an SVG.
    """
    if bundle is None or not icon:
        return ""
    root = (bundle / "ui").resolve()
    path = (root / icon).resolve()
    if root not in path.parents:
        return ""
    try:
        if not path.is_file() or path.stat().st_size > MAX_ICON_BYTES:
            return ""
        data = path.read_bytes()
    except OSError:
        return ""
    if b"<svg" not in data:
        return ""
    return "data:image/svg+xml;base64," + base64.b64encode(data).decode("ascii")


__all__ = ["MAX_ICON_BYTES", "icon_data_url"]
