#!/usr/bin/env python3
"""从 CHANGELOG.md 提取指定 tag 的发布说明，避免 GitHub Release 只剩 Full Changelog 链接。"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Optional


def extract_release_notes(changelog: str, tag: str) -> str:
    version = str(tag or "").strip().lstrip("vV")
    if not version:
        raise ValueError("tag 不能为空")
    heading = re.compile(rf"^##\s+v?{re.escape(version)}(?:\s|$)", re.MULTILINE)
    match = heading.search(changelog)
    if not match:
        return ""
    body_start = match.end()
    next_heading = re.compile(r"^##\s+v?\d+\.\d+\.\d+(?:\s|$)", re.MULTILINE).search(changelog, body_start)
    body = changelog[body_start : next_heading.start() if next_heading else len(changelog)]
    return body.strip()


def previous_version(changelog: str, tag: str) -> str:
    version = str(tag or "").strip().lstrip("vV")
    versions = re.findall(r"^##\s+v?(\d+\.\d+\.\d+)", changelog, re.MULTILINE)
    try:
        index = versions.index(version)
    except ValueError:
        return ""
    return versions[index + 1] if index + 1 < len(versions) else ""


def build_notes(changelog: str, tag: str, repo: str = "") -> str:
    body = extract_release_notes(changelog, tag)
    if not body:
        raise ValueError(f"CHANGELOG.md 中没有找到 {tag} 的发布说明")
    tag_name = tag if str(tag).startswith("v") else f"v{tag}"
    previous = previous_version(changelog, tag)
    if repo and previous:
        compare = f"https://github.com/{repo.strip('/')}/compare/v{previous}...{tag_name}"
        body += f"\n\n**Full Changelog**: {compare}"
    return body + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="从 CHANGELOG.md 生成 GitHub Release 说明")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--changelog", default="CHANGELOG.md")
    parser.add_argument("--output", default="release-notes.md")
    parser.add_argument("--repo", default="")
    args = parser.parse_args(argv)
    changelog = Path(args.changelog).read_text(encoding="utf-8")
    notes = build_notes(changelog, args.tag, repo=args.repo)
    Path(args.output).write_text(notes, encoding="utf-8", newline="\n")
    print(f"release notes written: {args.output} ({len(notes)} chars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
