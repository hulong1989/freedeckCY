# tests/test_log_path.py - v0.37.0 日志路径可配置（FREEDECKCY_LOG_FILE）回归测试
#
# 覆盖：默认路径、绝对路径覆盖、~ 展开、相对路径/NUL/父目录缺失或非目录拒绝、
# 空值与空白回退、环境变量读取，以及 setup_logger 真的使用 config.LOG_FILE。
# 所有用例只写 tmp_path；resolver 自身绝不创建目录/文件。

from __future__ import annotations

import logging
import os
import tempfile

import pytest

import config


def _expected_real_default() -> str:
    """按平台规则推导真实默认路径：Windows 上 /tmp 缺失时退回系统临时目录。"""
    if os.name == "nt" and not os.path.isdir("/tmp"):
        return os.path.join(tempfile.gettempdir(), "freedeckcy.log")
    return config.DEFAULT_LOG_FILE


def _norm(path: str) -> str:
    """跨平台路径比较（Windows 下 expanduser 会得到混合分隔符）。"""
    return os.path.normcase(os.path.normpath(path))


@pytest.fixture()
def pinned_default(tmp_path, monkeypatch):
    """把默认日志路径固定到 tmp_path，确定性地断言“非法值回退默认”。"""
    default = tmp_path / "default.log"
    monkeypatch.setattr(config, "DEFAULT_LOG_FILE", str(default))
    return default


# ---------------------------------------------------------------------------
# 1. 默认路径
# ---------------------------------------------------------------------------


def test_default_log_file_constant():
    """DEFAULT_LOG_FILE 是文档约定的绝对默认路径。"""
    assert config.DEFAULT_LOG_FILE == "/tmp/freedeckcy.log"


def test_default_used_without_override(monkeypatch):
    """未设置 FREEDECKCY_LOG_FILE 时（含 env=None）使用平台默认路径。"""
    monkeypatch.delenv("FREEDECKCY_LOG_FILE", raising=False)
    assert _norm(config.resolve_log_file({})) == _norm(_expected_real_default())
    assert _norm(config.resolve_log_file()) == _norm(_expected_real_default())


def test_module_log_file_is_absolute_with_existing_parent():
    """导入时解析出的 LOG_FILE 是绝对路径且父目录存在（不创建新目录）。"""
    assert os.path.isabs(config.LOG_FILE)
    assert os.path.basename(config.LOG_FILE) == "freedeckcy.log"
    assert os.path.isdir(os.path.dirname(config.LOG_FILE))


# ---------------------------------------------------------------------------
# 2. 合法覆盖：绝对路径 / 已存在父目录 / ~ 展开 / 前后空白
# ---------------------------------------------------------------------------


def test_absolute_override_accepted(tmp_path):
    """绝对路径覆盖生效，且 resolver 只解析不创建文件。"""
    target_dir = tmp_path / "custom"
    target_dir.mkdir()
    log = target_dir / "freedeckcy.log"
    result = config.resolve_log_file({"FREEDECKCY_LOG_FILE": str(log)})
    assert result == str(log)
    assert not log.exists()


def test_override_with_existing_nested_parent_accepted(tmp_path):
    """父目录（多层）已存在时应接受该绝对路径。"""
    parent = tmp_path / "logs" / "nested"
    parent.mkdir(parents=True)
    log = parent / "freedeckcy.log"
    assert config.resolve_log_file({"FREEDECKCY_LOG_FILE": str(log)}) == str(log)


def test_override_expanduser(tmp_path, monkeypatch):
    """~ 会被展开成用户目录（父目录必须存在）。"""
    home = tmp_path / "home"
    (home / "logs").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    result = config.resolve_log_file({"FREEDECKCY_LOG_FILE": "~/logs/freedeckcy.log"})
    expected = os.path.join(str(home), "logs", "freedeckcy.log")
    assert _norm(result) == _norm(expected)
    assert "~" not in result


def test_override_is_stripped(tmp_path):
    """覆盖值首尾空白会被 strip。"""
    parent = tmp_path / "logs"
    parent.mkdir()
    log = parent / "stripped.log"
    result = config.resolve_log_file({"FREEDECKCY_LOG_FILE": f"  {log}\t"})
    assert result == str(log)


# ---------------------------------------------------------------------------
# 3. 非法覆盖：回退默认（相对路径 / NUL / 父目录缺失或非目录）
# ---------------------------------------------------------------------------


def test_relative_override_rejected(pinned_default):
    """相对路径非法，回退默认候选。"""
    result = config.resolve_log_file({"FREEDECKCY_LOG_FILE": "relative/freedeckcy.log"})
    assert result == str(pinned_default)


def test_nul_override_rejected(pinned_default):
    """含 NUL 的路径非法，回退默认候选。"""
    result = config.resolve_log_file(
        {"FREEDECKCY_LOG_FILE": "/tmp/bad\x00/freedeckcy.log"}
    )
    assert "\x00" not in result
    assert result == str(pinned_default)


def test_missing_parent_rejected(tmp_path, pinned_default):
    """父目录不存在时拒绝该路径，且不替用户创建目录。"""
    missing = tmp_path / "no-such-dir" / "deeper" / "freedeckcy.log"
    result = config.resolve_log_file({"FREEDECKCY_LOG_FILE": str(missing)})
    assert result == str(pinned_default)
    assert not missing.parent.exists()
    assert not (tmp_path / "no-such-dir").exists()


def test_parent_is_file_rejected(tmp_path, pinned_default):
    """父路径是普通文件而不是目录时拒绝。"""
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    result = config.resolve_log_file(
        {"FREEDECKCY_LOG_FILE": str(blocker / "freedeckcy.log")}
    )
    assert result == str(pinned_default)


@pytest.mark.parametrize("value", ["", " ", "   ", "\t", "\n", "  \t  "])
def test_empty_or_whitespace_override_falls_back(pinned_default, value):
    """空字符串/纯空白覆盖等价于未设置，回退默认候选。"""
    assert config.resolve_log_file({"FREEDECKCY_LOG_FILE": value}) == str(pinned_default)


def test_env_mapping_without_key_falls_back(pinned_default):
    """env 映射里没有该键时回退默认候选。"""
    assert config.resolve_log_file({"OTHER": "x"}) == str(pinned_default)


def test_existing_directory_target_rejected(tmp_path, pinned_default):
    """覆盖值是已存在目录时拒绝（否则日志会被追加到目录/诊断报错路径）。"""
    target_dir = tmp_path / "logs"
    target_dir.mkdir()
    assert config.resolve_log_file({"FREEDECKCY_LOG_FILE": str(target_dir)}) == str(pinned_default)


def test_dotdot_path_is_normalized(tmp_path):
    """含 .. 的路径会先规范化；父目录存在即可接受，且不创建任何目录。"""
    parent = tmp_path / "logs"
    parent.mkdir()
    raw = os.path.join(str(parent), "missing-subdir", "..", "freedeckcy.log")
    result = config.resolve_log_file({"FREEDECKCY_LOG_FILE": raw})
    assert _norm(result) == _norm(os.path.join(str(parent), "freedeckcy.log"))
    assert not (parent / "missing-subdir").exists()


def test_trailing_separator_is_normalized(tmp_path):
    """文件路径末尾的分隔符会被 normpath 去掉。"""
    parent = tmp_path / "logs"
    parent.mkdir()
    log = parent / "trailing.log"
    result = config.resolve_log_file({"FREEDECKCY_LOG_FILE": str(log) + os.sep})
    assert _norm(result) == _norm(str(log))


def test_existing_symlink_target_rejected(tmp_path, pinned_default):
    """已存在的符号链接一律拒绝，避免 chmod/追加跟随到链接目标。"""
    real = tmp_path / "real.log"
    real.write_text("x", encoding="utf-8")
    link = tmp_path / "link.log"
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不允许创建符号链接")
    assert config.resolve_log_file({"FREEDECKCY_LOG_FILE": str(link)}) == str(pinned_default)


# ---------------------------------------------------------------------------
# 4. 进程环境变量与 setup_logger 接线
# ---------------------------------------------------------------------------


def test_process_env_override_used(tmp_path, monkeypatch):
    """env=None 时读取进程环境变量 FREEDECKCY_LOG_FILE。"""
    parent = tmp_path / "logs"
    parent.mkdir()
    log = parent / "from-env.log"
    monkeypatch.setenv("FREEDECKCY_LOG_FILE", str(log))
    assert config.resolve_log_file() == str(log)


def test_setup_logger_uses_log_file_override(tmp_path, monkeypatch):
    """setup_logger 使用 config.LOG_FILE 建文件处理器；用例结束后恢复原 handler。"""
    target_dir = tmp_path / "logger"
    target_dir.mkdir()
    target = target_dir / "freedeckcy.log"

    logger = config.setup_logger()
    original_handlers = list(logger.handlers)
    logger.handlers.clear()
    monkeypatch.setattr(config, "LOG_FILE", str(target))
    try:
        result = config.setup_logger()
        assert result is logger
        file_handlers = [h for h in logger.handlers if isinstance(h, logging.FileHandler)]
        assert len(file_handlers) == 1
        handler = file_handlers[0]
        assert _norm(handler.baseFilename) == _norm(str(target))

        logger.info("log path override smoke test")
        handler.flush()
        assert target.is_file()
        assert "log path override smoke test" in target.read_text(encoding="utf-8")
        if os.name != "nt":
            assert (target.stat().st_mode & 0o777) == 0o600
    finally:
        for handler in list(logger.handlers):
            handler.close()
        logger.handlers[:] = original_handlers
