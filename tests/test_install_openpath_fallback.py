"""模拟器资源缺少 openpath 时自动挑选下载文件。"""

from types import SimpleNamespace

from install_flow import _pick_emulator_file_without_openpath


def _file(name, size=100, folder=False):
    return SimpleNamespace(name=name, size=size, is_folder=folder)


def test_prefers_platform_rom_extension():
    files = [_file("readme.txt"), _file("Pokemon.gba"), _file("extra.zip")]
    chosen = _pick_emulator_file_without_openpath(files, "gba", "Pokemon")
    assert chosen.name == "Pokemon.gba"


def test_falls_back_to_archive_when_no_rom_extension():
    files = [_file("cover.jpg"), _file("game.zip"), _file("notes.txt")]
    chosen = _pick_emulator_file_without_openpath(files, "gba", "Game")
    assert chosen.name == "game.zip"


def test_single_unknown_file_is_used():
    files = [_file("download.bin")]
    chosen = _pick_emulator_file_without_openpath(files, "nds", "Game")
    assert chosen.name == "download.bin"


def test_title_tokens_break_ties():
    files = [_file("A.gba", 10), _file("Pokemon FireRed.gba", 10)]
    chosen = _pick_emulator_file_without_openpath(files, "gba", "Pokemon FireRed")
    assert chosen.name == "Pokemon FireRed.gba"


def test_returns_none_when_only_unrelated_files():
    files = [_file("cover.jpg"), _file("notes.txt")]
    assert _pick_emulator_file_without_openpath(files, "gba", "Game") is None
