# Vendored `qrcode` (python-qrcode 8.2)

This directory vendors the pure-Python **python-qrcode 8.2** package
(https://github.com/lincolnloop/python-qrcode, BSD-3-Clause) so the Decky
plugin can generate QR codes at runtime without adding a pip dependency and
without requiring Pillow.

Local changes against upstream:

- removed `qrcode/tests/`, `console_scripts.py`, `release.py` and the
  Pillow-only image backends (`image/pil.py`, `image/styledpil.py`,
  `image/styles/colormasks.py`, `image/styles/moduledrawers/pil.py`);
- the plugin only uses `qrcode.image.svg.SvgPathImage` to build
  `data:image/svg+xml;base64,...` payloads, so no image dependency is needed.

Upstream license: see `LICENSE` in this directory.
