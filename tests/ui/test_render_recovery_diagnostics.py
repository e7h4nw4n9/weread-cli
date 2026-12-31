"""可恢复排版故障有安全诊断，过期与取消任务保持静默。"""

import asyncio
from pathlib import Path

import pytest
from support.ui_harness import reading_app, wait_for_page

from weread_cli.core import diagnostics
from weread_cli.core.models import ChapterDocument
from weread_cli.weread.chapter_protocol import ContentError
from weread_cli.weread.web_reader import WebSessionExpired


@pytest.mark.parametrize("scenario", ["stylesheet", "expired", "stale", "cancelled"])
async def test_recoverable_render_errors_log_only_current_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """scenario 覆盖 CSS 降级、登录恢复、迟到失败及正常取消，不保存异常正文。"""
    async with reading_app(tmp_path, monkeypatch, cloud={}) as (app, pilot, _store):
        page = await wait_for_page(app, pilot)
        assert diagnostics.configure()
        log = tmp_path / ".local/state/weread-cli/weread.log"
        before = log.stat().st_size
        expired: list[bool] = []
        page.session_expired = lambda: expired.append(True)
        page.stylesheet = None

        async def fail_stylesheet(document: ChapterDocument, *, prefer_cache: bool = False) -> str:
            """document 通过正式样式入口，prefer_cache 与正式签名保持一致；异常文本故意携带敏感标记以检查脱敏。"""
            if scenario == "cancelled":
                raise asyncio.CancelledError()
            if scenario == "stale":
                page.render_version += 1
            if scenario == "expired":
                raise WebSessionExpired("private-body-cookie-marker")
            raise ContentError("private-body-cookie-marker")

        monkeypatch.setattr(page.provider, "get_stylesheet", fail_stylesheet)
        if scenario == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await page.render_chapter(page.reading_anchor, page.render_version)
        else:
            await page.render_chapter(page.reading_anchor, page.render_version)
        content = log.read_bytes()[before:].decode()
        assert "private-body-cookie-marker" not in content
        if scenario == "stylesheet":
            assert '"stage": "render.stylesheet"' in content
            assert '"exception": "ContentError"' in content
            assert '"function": "fail_stylesheet"' in content
            assert page.stylesheet_failed and page.stylesheet == ""
            assert page.picture.image is not None and not expired
        elif scenario == "expired":
            assert '"stage": "render.session"' in content
            assert '"exception": "WebSessionExpired"' in content
            assert '"function": "fail_stylesheet"' in content
            assert expired == [True]
        else:
            assert not content and not expired


@pytest.mark.parametrize("source", ["cloud", "local"])
async def test_resume_locate_failure_logs_render_locate_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    """source 覆盖云端与本地续读定位失败，均记录 render.locate 诊断且不泄露正文。"""
    from typing import Literal, cast

    from weread_cli.core.positions import ContentAnchor
    from weread_cli.reading.reading_resume import ResumePoint

    async with reading_app(tmp_path, monkeypatch, cloud={}) as (app, pilot, _store):
        page = await wait_for_page(app, pilot)
        assert diagnostics.configure()
        log = tmp_path / ".local/state/weread-cli/weread.log"
        before = log.stat().st_size

        dismissed: list[object] = []
        monkeypatch.setattr(page, "dismiss", lambda reason=None: dismissed.append(reason))
        page.session.page_count = 0
        resume_source = cast(Literal["local", "cloud"], source)
        page.resume_position = ResumePoint(
            ContentAnchor("t0", 0, page.prepared.revision), 100.0, resume_source, ""
        )
        missing = ContentAnchor("t999", 0, page.prepared.revision)
        await page.render_chapter(missing, page.render_version)

        content = log.read_bytes()[before:].decode()
        assert '"stage": "render.locate"' in content
        assert '"exception": "PositionError"' in content
        assert "当前排版无法定位原字符" not in content
        if source == "cloud":
            assert dismissed and "云端字符无法在书页准确定位" in str(dismissed[0])
        else:
            assert not dismissed and "无法准确恢复本地位置" in page.position_notice


async def test_render_completion_missing_images_and_page_failure_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证缺图告警、排版完成、重排、翻页帧与单页失败回滚均按级别记录且脱敏。"""
    import json

    from weread_cli.rendering.graphics_render import RenderError
    from weread_cli.weread.resources import ImageResources

    async with reading_app(tmp_path, monkeypatch, cloud={}) as (app, pilot, _store):
        page = await wait_for_page(app, pilot)
        assert diagnostics.configure(level="debug")
        log = tmp_path / ".local/state/weread-cli/weread.log"
        before = log.stat().st_size

        page.resources = None

        async def partial_images(document: ChapterDocument) -> ImageResources:
            """返回 1 张可用与 1 张缺失图片，验证 render.images 汇总告警。"""
            return ImageResources(
                paths={"ok.png": tmp_path / "ok.png"},
                missing=["../Images/secret-missing.png"],
                warning="1 张图片不可用",
            )

        monkeypatch.setattr(page.provider, "get_images", partial_images)
        saved_anchor = page.reading_anchor
        page.reading_anchor = None
        page.reflow()
        assert "reader.reflow" not in log.read_bytes()[before:].decode()
        page.reading_anchor = saved_anchor
        page.action_font(0.1)
        await pilot.pause()
        await asyncio.wait_for(app.workers.wait_for_complete(), 15)

        async def fail_page(index: int) -> Path:
            """模拟翻页栅格化失败，异常文本带敏感标记以检验脱敏。"""
            raise RenderError("secret-render-page-error")

        monkeypatch.setattr(page.session, "page", fail_page)
        page.pages.view_version += 1
        await page.pages.show_row(page.pages.page_rows, page.pages.view_version)
        await pilot.pause()

        content = log.read_bytes()[before:].decode()
        assert "secret-missing" not in content and "secret-render-page-error" not in content
        entries = [
            (line.split(" ", 3)[2], json.loads(line.split(" ", 3)[3]))
            for line in content.splitlines()
            if line.strip()
        ]
        level_stages = {(level, record["stage"]) for level, record in entries}
        assert {
            ("INFO", "reader.reflow"),
            ("WARNING", "render.images"),
            ("INFO", "render.completed"),
            ("DEBUG", "reader.frame"),
            ("ERROR", "render.page"),
            ("WARNING", "render.page.rollback"),
        } <= level_stages
        missing_record = next(record for _, record in entries if record["stage"] == "render.images")
        assert missing_record["missing_count"] == 1 and missing_record["total_count"] == 2
        completed_record = next(
            record for _, record in entries if record["stage"] == "render.completed"
        )
        assert "page_count" in completed_record and "elapsed_ms" in completed_record
        assert completed_record["page_height"] > 0
        assert completed_record["cell_width"] == page.capabilities.cell_width
        assert completed_record["cell_height"] == page.capabilities.cell_height
        assert completed_record["font_family"] == page.reader_config.font_family
        assert completed_record["fg"] == page.capabilities.foreground
        assert completed_record["bg"] == page.capabilities.background
        assert completed_record["protocol"] in {"kitty", "sixel", "none"}
