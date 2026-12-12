"""Release notes extraction tests (GitHub Release body)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("release_notes", ROOT / "scripts" / "release_notes.py")
assert SPEC and SPEC.loader
release_notes = importlib.util.module_from_spec(SPEC)
sys.modules["release_notes"] = release_notes
SPEC.loader.exec_module(release_notes)

CHANGELOG = """# Changelog

## v1.2.0

### Added
- Feature two.

## v1.1.0

### Fixed
- Bug one.

## v1.0.0

- Initial.
"""


def test_extract_section_keeps_only_tag_body():
    body = release_notes.extract_release_notes(CHANGELOG, "v1.2.0")
    assert "Feature two" in body
    assert "Bug one" not in body
    assert not body.startswith("## v")


def test_previous_version_and_compare_link():
    notes = release_notes.build_notes(CHANGELOG, "v1.2.0", repo="owner/repo")
    assert "Feature two" in notes
    assert "Full Changelog" not in notes
    assert "compare/" not in notes
    assert notes.endswith("\n")


def test_missing_section_raises():
    try:
        release_notes.build_notes(CHANGELOG, "v9.9.9")
    except ValueError as exc:
        assert "没有找到" in str(exc)
    else:
        raise AssertionError("missing section must raise")


def test_repo_root_changelog_has_current_release_notes():
    root = ROOT
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    # Current repo version must have a non-empty release section.
    import json

    version = json.loads((root / "package.json").read_text(encoding="utf-8"))["version"]
    body = release_notes.extract_release_notes(changelog, f"v{version}")
    assert body, version
    assert not body.startswith("## v")
