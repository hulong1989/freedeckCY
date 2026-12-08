"""Release/i18n hardening contracts for v0.53.0."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_release_zip_requires_pure_python_cloud_modules() -> None:
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    for rel in (
        "freedeckCY/py_modules/cloud_crypto.py",
        "freedeckCY/py_modules/tianyi_cloud_upload.py",
        "freedeckCY/py_modules/tianyi_share_resolver.py",
    ):
        assert rel in text, rel
    # The node-free release must still reject node in the final zip.
    assert "不应包含 node 运行时" in text


def test_i18n_normalizes_fullwidth_punctuation() -> None:
    text = (ROOT / "src" / "i18n.ts").read_text(encoding="utf-8")
    # These replacements keep interpolated English strings from leaking CJK punctuation.
    for char in ("（", "）", "「", "」", "；", "！", "？", "、"):
        assert f"[ /{char}" not in text  # sanity: not accidentally using a plain string
        assert char in text
    assert "\\s*（/g" in text
    assert "」/g" in text
