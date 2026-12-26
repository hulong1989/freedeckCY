"""node_fallback/tianyi_share_resolver.js 文件夹分享回归（有 Node 时运行）。

JS 兜底链路与纯 Python fallback 同构：folder 根目录必须用 root_file_id、解析
fileListAO.folderList、递归展开目标目录并输出 path/folder_path。测试用预加载
(`--import`) 把 globalThis.fetch 替换为内存路由，不访问网络。

没有可运行的 Node 时自动 skip（例如 macOS 审计机只带 Linux 版 bundled node）；
CI/Linux 上会直接使用 node 或插件自带 runtime。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import tianyi_client as tc

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "py_modules" / "node_fallback" / "tianyi_share_resolver.js"


def _runnable(candidate: str) -> bool:
    if not candidate:
        return False
    try:
        done = subprocess.run(
            [candidate, "-e", "console.log('ok')"],
            capture_output=True,
            timeout=15,
            env=dict(os.environ),
        )
        return done.returncode == 0 and b"ok" in done.stdout
    except Exception:
        return False


def _find_node() -> str:
    candidates = [
        os.environ.get("FREEDECKCY_TEST_NODE", ""),
        shutil.which("node") or "",
        os.environ.get("DSH_NODE_EXECUTABLE", ""),
        tc._resolve_node_binary(),
    ]
    for candidate in candidates:
        if _runnable(candidate):
            return candidate
    return ""


_NODE = _find_node()
pytestmark = pytest.mark.skipif(not _NODE, reason="no runnable Node.js for JS fallback test")


_PRELOAD = """
import fs from "node:fs";
const routes = JSON.parse(fs.readFileSync(process.env.TY_ROUTES_FILE, "utf-8"));
globalThis.fetch = async (url, options = {}) => {
  const u = String(url);
  const hit = routes.find((r) => u.includes(r.match));
  if (!hit) throw new Error("no route for " + u);
  return {
    status: hit.status || 200,
    url: u,
    async text() { return typeof hit.body === "string" ? hit.body : JSON.stringify(hit.body); },
  };
};
"""


def _run_js(tmp_path: Path, routes: list[dict], payload: dict) -> dict:
    preload = tmp_path / "preload.mjs"
    preload.write_text(_PRELOAD, encoding="utf-8")
    routes_file = tmp_path / "routes.json"
    routes_file.write_text(json.dumps(routes, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ)
    env["TY_ROUTES_FILE"] = str(routes_file)
    done = subprocess.run(
        [_NODE, "--import", preload.as_uri(), str(SCRIPT)],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        env=env,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr.decode("utf-8", "ignore")[:500]
    assert done.stdout.strip(), done.stderr.decode("utf-8", "ignore")[:500]
    return json.loads(done.stdout.decode("utf-8"))


def test_js_resolver_folder_uses_root_id_finds_target_and_keeps_paths(tmp_path):
    page1 = [{"id": f"CH{i:03d}", "name": f"CH{i:03d}"} for i in range(1, 61)]
    page2 = [{"id": f"CH{i:03d}", "name": f"CH{i:03d}"} for i in range(61, 121)]
    routes = [
        {"match": "checkAccessCode", "body": {"res_code": 0, "shareId": "SID1"}},
        {
            "match": "getShareInfoByCodeV2",
            "body": {"res_code": 0, "fileId": "ROOT1", "isFolder": True, "name": "ps3"},
        },
        {
            "match": "fileId=CH097&shareDirFileId=CH097",
            "body": {
                "res_code": 0,
                "fileListAO": {
                    "fileList": [{"id": "P1", "name": "PS3CH097.part1.rar", "size": "100"}],
                    "folderList": [],
                },
            },
        },
        {
            "match": "pageNum=2&pageSize=60&fileId=ROOT1",
            "body": {"res_code": 0, "fileListAO": {"fileList": [], "folderList": page2}},
        },
        {
            "match": "pageNum=3&pageSize=60&fileId=ROOT1",
            "body": {"res_code": 0, "fileListAO": {"fileList": [], "folderList": []}},
        },
        {
            "match": "pageNum=1&pageSize=60&fileId=ROOT1",
            "body": {"res_code": 0, "fileListAO": {"fileList": [], "folderList": page1}},
        },
    ]
    result = _run_js(
        tmp_path,
        routes,
        {
            "share_url": "https://cloud.189.cn/t/Share123?pwd=abcd",
            "cookie": "SESSION=1",
            "target_name": "CH097",
        },
    )
    assert result["ok"] is True
    files = result["data"]["files"]
    assert len(files) == 121  # 120 个根目录 + CH097 下的 1 个叶子
    assert result["diagnostics"]["folders_listed"] == 1
    leaves = [item for item in files if not item["is_folder"]]
    assert len(leaves) == 1
    leaf = leaves[0]
    assert leaf["file_id"] == "P1"
    assert leaf["path"] == "CH097/PS3CH097.part1.rar"
    assert leaf["folder_path"] == "CH097"
    assert leaf["size"] == 100
    folder = next(item for item in files if item["file_id"] == "CH097")
    assert folder["is_folder"] is True
    assert folder["size"] == 0


def test_js_resolver_folder_without_target_expands_children(tmp_path):
    routes = [
        {"match": "checkAccessCode", "body": {"res_code": 0, "shareId": "SID1"}},
        {
            "match": "getShareInfoByCodeV2",
            "body": {"res_code": 0, "fileId": "ROOT1", "isFolder": True, "name": "root"},
        },
        {
            "match": "fileId=ROOT1&shareDirFileId=ROOT1",
            "body": {
                "res_code": 0,
                "fileListAO": {
                    "fileList": [],
                    "folderList": [{"id": "A", "name": "A"}],
                },
            },
        },
        {
            "match": "fileId=A&shareDirFileId=A",
            "body": {
                "res_code": 0,
                "fileListAO": {
                    "fileList": [{"id": "FA", "name": "a.bin", "size": "1"}],
                    "folderList": [],
                },
            },
        },
    ]
    result = _run_js(
        tmp_path,
        routes,
        {"share_url": "https://cloud.189.cn/t/Share123?pwd=abcd", "cookie": "SESSION=1"},
    )
    assert result["ok"] is True
    by_name = {item["name"]: item for item in result["data"]["files"]}
    assert by_name["A"]["is_folder"] is True
    assert by_name["a.bin"]["path"] == "A/a.bin"
    assert result["diagnostics"]["folders_listed"] == 1
