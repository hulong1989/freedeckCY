"""Cloud smoke CLI tests: parsing, impl switch, redaction, no network."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("cloud_smoke", ROOT / "scripts" / "cloud_smoke.py")
assert SPEC and SPEC.loader
cloud_smoke = importlib.util.module_from_spec(SPEC)
sys.modules["cloud_smoke"] = cloud_smoke
SPEC.loader.exec_module(cloud_smoke)


def test_folder_parts_normalizes_slash_and_list():
    assert cloud_smoke._folder_parts("/a/b/c/") == ["a", "b", "c"]
    assert cloud_smoke._folder_parts(["a", " ", "b"]) == ["a", "b"]
    assert cloud_smoke._folder_parts("") == []


def test_redact_removes_cookie_and_home(monkeypatch, tmp_path):
    home = str(tmp_path)
    monkeypatch.setenv("HOME", home)
    value = {"cookie": "UID=secret; token=abc", "path": f"{home}/x", "nested": ["token=zzz"]}
    safe = cloud_smoke._redact(value)
    text = repr(safe)
    assert "secret" not in text
    assert "abc" not in text
    assert "zzz" not in text


def test_impl_override_sets_env(monkeypatch):
    seen = {}

    async def fake_check(cookie):
        seen["cookie"] = cookie
        return "token"

    async def fake_session(cookie, token):
        seen["session"] = (cookie, token)
        return "session"

    async def fake_account(cookie):
        return "user"

    monkeypatch.setattr(cloud_smoke.tianyi_client, "fetch_access_token", fake_check)
    monkeypatch.setattr(cloud_smoke.tianyi_client, "fetch_session_key", fake_session)
    monkeypatch.setattr(cloud_smoke.tianyi_client, "get_user_account", fake_account)
    monkeypatch.delenv("FREEDECKCY_CLOUD_IMPL", raising=False)
    args = argparse.Namespace(
        action="check", cookie="c", cookie_file="", file="", file_id="", output="",
        folder="", impl="python", json=True,
    )
    assert asyncio.run(cloud_smoke._run(args)) == 0
    assert seen["cookie"] == "c"
    assert __import__("os").environ["FREEDECKCY_CLOUD_IMPL"] == "python"


def test_list_uses_public_wrapper(monkeypatch, capsys):
    async def fake_list(**kwargs):
        return {"files": [{"file_id": "1", "name": "a.7z"}]}

    monkeypatch.setattr(cloud_smoke.tianyi_client, "list_cloud_archives", fake_list)
    args = argparse.Namespace(
        action="list", cookie="c", cookie_file="", file="", file_id="", output="",
        folder="a/b", impl="", json=True,
    )
    assert asyncio.run(cloud_smoke._run(args)) == 0
    out = capsys.readouterr().out
    assert "a.7z" in out and '"a"' in out and '"b"' in out


def test_upload_requires_file(monkeypatch, capsys):
    args = argparse.Namespace(
        action="upload", cookie="c", cookie_file="", file="", file_id="", output="",
        folder="", impl="", json=False,
    )
    assert asyncio.run(cloud_smoke._run(args)) == 2
    assert "需要 --file" in capsys.readouterr().err


def test_missing_cookie_returns_2(monkeypatch, capsys):
    monkeypatch.delenv("FREEDECKCY_COOKIE", raising=False)
    args = argparse.Namespace(
        action="check", cookie="", cookie_file="", file="", file_id="", output="",
        folder="", impl="", json=False,
    )
    assert asyncio.run(cloud_smoke._run(args)) == 2
    assert "缺少 cookie" in capsys.readouterr().err


def test_main_redacts_unexpected_error(monkeypatch, capsys):
    async def boom(args):
        raise RuntimeError("cookie=UID=secret token=abc /home/deck/x")

    monkeypatch.setattr(cloud_smoke, "_run", boom)
    code = cloud_smoke.main(["check"])
    assert code == 1
    err = capsys.readouterr().err
    assert "UID=secret" not in err
    assert "token=abc" not in err
