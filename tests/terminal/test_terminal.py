"""锁定 textual-image 尺寸缓存的兼容契约。"""

from typing import Any

import pytest
from textual.geometry import Size
from textual_image import _terminal

from weread_cli.terminal import terminal


def test_ioctl_refresh_updates_image_cache_without_reading_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """monkeypatch 只替换系统尺寸及输入边界，运行中的刷新不能读取标准输入。"""
    monkeypatch.setattr(
        _terminal.get_cell_size, "_result", _terminal.CellSize(8, 16), raising=False
    )
    monkeypatch.setattr(terminal, "get_tiocgwinsz", lambda: (30, 80, 960, 720))

    def forbidden_input(*args: Any, **kwargs: Any) -> Any:
        """args/kwargs 代表终端查询参数，此路径不允许被运行中的刷新调用。"""
        raise AssertionError("刷新尺寸时不得读取终端输入")

    monkeypatch.setattr(_terminal, "read", forbidden_input)
    monkeypatch.setattr(_terminal, "capture_terminal_response", forbidden_input)
    result = terminal.refresh_terminal_capabilities()
    assert result is not None
    assert (result.cell_width, result.cell_height) == (12, 24)
    assert _terminal.get_cell_size() == _terminal.CellSize(12, 24)


def test_unknown_pixel_size_keeps_existing_image_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """monkeypatch 固定既有有效缓存；未知像素不能破坏已知单元格尺寸。"""
    monkeypatch.setattr(
        _terminal.get_cell_size, "_result", _terminal.CellSize(8, 16), raising=False
    )
    monkeypatch.setattr(terminal, "get_tiocgwinsz", lambda: (30, 80, 0, 0))
    assert terminal.refresh_terminal_capabilities(Size(80, 30), Size(0, 0)) is None
    assert _terminal.get_cell_size() == _terminal.CellSize(8, 16)


def test_tgp_cleanup_sends_spec_compliant_delete_and_frees_image_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kitty 图像清理必须发送 a=d,d=I,i=<id>,q=2 以真正释放终端图像存储，避免泄漏淘汰书页。"""
    from PIL import Image as PillowImage
    from textual_image.renderable import tgp

    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(tgp, "_send_tgp_message", lambda **kwargs: sent.append(kwargs))

    renderable = tgp.Image(PillowImage.new("RGBA", (8, 8), (0, 0, 0, 0)))
    renderable.terminal_image_id = 123456
    renderable.cleanup()

    assert renderable.terminal_image_id is None
    assert sent == [{"a": "d", "d": "I", "i": 123456, "q": 2}]


def test_set_and_override_terminal_cell_size_restores_previous_state() -> None:
    """公开单元格尺寸接缝应更新能力缓存、拒绝非法值并在退出覆写作用域后还原原状态。"""
    with terminal.override_terminal_cell_size(8, 16):
        caps = terminal.terminal_capabilities()
        assert (caps.cell_width, caps.cell_height) == (8, 16)

        with terminal.override_terminal_cell_size(10, 20):
            inner = terminal.terminal_capabilities()
            assert (inner.cell_width, inner.cell_height) == (10, 20)
            terminal.set_terminal_cell_size(12, 24)
            updated = terminal.terminal_capabilities()
            assert (updated.cell_width, updated.cell_height) == (12, 24)

        restored = terminal.terminal_capabilities()
        assert (restored.cell_width, restored.cell_height) == (8, 16)

    with pytest.raises(ValueError):
        terminal.set_terminal_cell_size(0, 16)
    with pytest.raises(ValueError):
        terminal.set_terminal_cell_size(8, -1)
