"""可恢复排版故障有安全诊断，过期与取消任务保持静默。"""

import asyncio
from pathlib import Path

import pytest

from weread_tui.core import diagnostics
from weread_tui.core.models import ChapterDocument
from weread_tui.weread.chapter_protocol import ContentError
from weread_tui.weread.web_reader import WebSessionExpired

from test_reader_lifecycle import reading_app, wait_for_page


@pytest.mark.parametrize("scenario", ["stylesheet", "expired", "stale", "cancelled"])
async def test_recoverable_render_errors_log_only_current_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    """scenario 覆盖 CSS 降级、登录恢复、迟到失败及正常取消，不保存异常正文。"""
    async with reading_app(tmp_path, monkeypatch, cloud={}) as (app, pilot, store):
        page = await wait_for_page(app, pilot)
        assert diagnostics.configure()
        log = tmp_path / ".local/state/weread-tui/weread.log"
        before = log.stat().st_size
        expired: list[bool] = []
        page.session_expired = lambda: expired.append(True)
        page.stylesheet = None

        async def fail_stylesheet(document: ChapterDocument) -> str:
            """document 通过正式样式入口；异常文本故意携带敏感标记以检查脱敏。"""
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    """source 覆盖云端与本地续读定位失败，均记录 render.locate 诊断且不泄露正文。"""
    from typing import Literal, cast

    from weread_tui.core.positions import ContentAnchor
    from weread_tui.reading.reading_resume import ResumePoint

    async with reading_app(tmp_path, monkeypatch, cloud={}) as (app, pilot, store):
        page = await wait_for_page(app, pilot)
        assert diagnostics.configure()
        log = tmp_path / ".local/state/weread-tui/weread.log"
        before = log.stat().st_size

        dismissed: list[object] = []
        monkeypatch.setattr(page, "dismiss", lambda reason=None: dismissed.append(reason))
        page.session.page_count = 0
        resume_source = cast(Literal["local", "cloud"], source)
        page.resume_position = ResumePoint(ContentAnchor("t0", 0, page.prepared.revision), 100.0, resume_source, "")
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
