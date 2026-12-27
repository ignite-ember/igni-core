"""A page's icon reaches the app as the SVG itself, and only an SVG from the bundle's ``ui/``.

The extension's origin serves its files same-origin only, so the app
cannot load an icon from there; the backend reads it and sends it as a
``data:`` URL (:mod:`igni_core.extensions.page_icons`).
"""

from __future__ import annotations

import base64

from igni_core.extensions.page_icons import MAX_ICON_BYTES, icon_data_url

SVG = b"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'><circle cx='12' cy='12' r='8'/></svg>"


def _bundle(tmp_path, files: dict[str, bytes]):
    for name, data in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return tmp_path


def test_the_svg_in_ui_is_sent_whole(tmp_path):
    url = icon_data_url(_bundle(tmp_path, {"ui/img/board.svg": SVG}), "img/board.svg")
    assert url.startswith("data:image/svg+xml;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == SVG


def test_none_named_or_none_there_is_nothing(tmp_path):
    bundle = _bundle(tmp_path, {"ui/index.html": b"<html></html>"})
    assert (
        icon_data_url(bundle, None),
        icon_data_url(bundle, "board.svg"),
        icon_data_url(None, "board.svg"),
    ) == (
        "",
        "",
        "",
    )


def test_a_file_outside_ui_is_not_read(tmp_path):
    bundle = _bundle(tmp_path, {"secret.svg": SVG, "ui/index.html": b""})
    assert icon_data_url(bundle, "../secret.svg") == ""


def test_a_file_too_large_or_not_an_svg_is_not_sent(tmp_path):
    big = SVG + b"<!--" + b"x" * MAX_ICON_BYTES + b"-->"
    bundle = _bundle(tmp_path, {"ui/big.svg": big, "ui/fake.svg": b"\x89PNG not an svg"})
    assert (icon_data_url(bundle, "big.svg"), icon_data_url(bundle, "fake.svg")) == ("", "")
