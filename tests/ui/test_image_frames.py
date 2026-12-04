"""图片计时资格只来自实际显示的可见书页。"""

from types import SimpleNamespace
from typing import Any

from textual.app import App

from weread_cli.core.positions import PageMap, PageSpan
from weread_cli.ui.continuous_pages import ContinuousPages


async def test_frame_reports_only_loaded_visible_real_images(monkeypatch: Any) -> None:
    """monkeypatch 截获帧消息；邻页真实图、当前占位及未加载画面均不获得图片资格。"""
    pages = ContinuousPages()
    app = App[None]()
    async with app.run_test(size=(80, 20)) as pilot:
        await app.mount(pages)
        await pilot.pause()
        pages.page_rows, pages.cell_height = 20, 16
        visible = PageSpan("i0", 0, 1, 0, top=30, bottom=100, image_kind="image")
        placeholder = PageSpan("i1", 0, 1, 0, top=120, bottom=150, image_kind="placeholder")
        neighbor = PageSpan("i2", 0, 1, 1, top=30, bottom=100, image_kind="image")
        pages.session = SimpleNamespace(
            page_count=2, page_map=PageMap("revision", [visible, placeholder, neighbor])
        )  # type: ignore[assignment]
        pages.images = {
            0: SimpleNamespace(image="page-0.png"),  # type: ignore[dict-item]
            1: SimpleNamespace(image="page-1.png"),  # type: ignore[dict-item]
        }
        messages: list[ContinuousPages.FrameChanged] = []
        # 只在断言期间截获帧，退出前恢复框架消息入口，保证卸载能完成。
        with monkeypatch.context() as capture:
            capture.setattr(pages, "post_message", messages.append)
            try:
                pages.frame(0, False)
                assert messages[-1].readable_images == [visible]
                pages.images[0].image = None
                pages.frame(0, False)
                assert not messages[-1].readable_images
                assert not messages[-1].lines
            finally:
                pages.images.clear()
