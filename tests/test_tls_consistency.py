"""统一 TLS/CA 与自检辅助测试。"""

from pathlib import Path

from tianyi_client import build_tls_context, describe_tls_context


def test_describe_tls_context_uses_bundled_ca():
    info = describe_tls_context()
    assert info["ca_count"] >= 50
    assert info["insecure"] is False
    assert info["verify_mode"] != "CERT_NONE"
    assert "cacert.pem" in str(info["bundled_ca"])
    assert str(info["selected_ca_file"]).endswith("cacert.pem")


def test_network_modules_import_shared_tls_context():
    base = Path(__file__).resolve().parents[1] / "py_modules"
    for name in (
        "qr_login.py",
        "baidu_qr.py",
        "gamebanana_client.py",
        "nexus_client.py",
        "steam_workshop_client.py",
        "thunderstore_client.py",
        "web_sync_client.py",
        "mods_flow.py",
        "emulator_manager.py",
        "steam_shortcuts.py",
    ):
        source = (base / name).read_text(encoding="utf-8")
        assert "build_tls_context" in source or "make_aiohttp_connector" in source, name


def test_aria2_prefers_bundled_ca():
    source = (Path(__file__).resolve().parents[1] / "py_modules" / "aria2_manager.py").read_text(encoding="utf-8")
    assert 'os.path.join(os.path.dirname(os.path.realpath(__file__)), "cacert.pem")' in source
