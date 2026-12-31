"""单书排版覆写状态机控制器（Seam 3）纯内存单测，覆盖 ADR-0021 全部分支与存储异常降级。"""

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from weread_cli.core.config import (
    DEFAULT_FONT_SCALE,
    DEFAULT_LETTER_SPACING_SCALE,
    DEFAULT_LINE_HEIGHT,
    ReaderConfig,
)
from weread_cli.reading.book_layout import (
    BookLayoutController,
    BookLayoutStorageError,
    bind_progress_layout_store,
)
from weread_cli.rendering.render_spec import DynamicLayout
from weread_cli.storage.progress import ProgressStore


@dataclass
class MemoryLayoutStore:
    """用于纯内存状态机单测的可控单书排版存储桩。"""

    saved: DynamicLayout | None = None
    fail_load: bool = False
    fail_save: bool = False
    fail_delete: bool = False
    save_calls: list[DynamicLayout] = field(default_factory=list)
    delete_calls: int = 0

    def load(self) -> DynamicLayout | None:
        """读取内存中的单书覆写，按 fail_load 模拟存储异常。"""
        if self.fail_load:
            raise BookLayoutStorageError("database is locked")
        return self.saved

    def save(self, layout: DynamicLayout) -> None:
        """写入内存中的单书覆写，按 fail_save 模拟存储异常。"""
        if self.fail_save:
            raise BookLayoutStorageError("database is locked")
        self.save_calls.append(layout)
        self.saved = layout

    def delete(self) -> bool:
        """删除内存中的单书覆写，按 fail_delete 模拟存储异常。"""
        self.delete_calls += 1
        if self.fail_delete:
            raise BookLayoutStorageError("database is locked")
        existed = self.saved is not None
        self.saved = None
        return existed


def test_initial_load_follows_override_over_global_over_builtin_defaults() -> None:
    """初始排版严格按「单书排版覆写 > 本地整体配置 > 内置默认」解析，且无多余写盘。"""
    builtin = BookLayoutController()
    assert builtin.current == DynamicLayout(
        DEFAULT_FONT_SCALE, DEFAULT_LINE_HEIGHT, DEFAULT_LETTER_SPACING_SCALE
    )
    assert builtin.rendered == builtin.current
    assert builtin.has_override is False
    assert builtin.load_notice is None

    global_config = ReaderConfig(font_scale=1.2, line_height=1.8, letter_spacing_scale=0.6)
    empty_store = MemoryLayoutStore()
    from_global = BookLayoutController(global_config, store=empty_store, book_id="book-a")
    assert from_global.current == DynamicLayout(1.2, 1.8, 0.6)
    assert from_global.rendered == DynamicLayout(1.2, 1.8, 0.6)
    assert from_global.has_override is False
    assert from_global.load_notice is None

    override_store = MemoryLayoutStore(saved=DynamicLayout(1.5, 2.0, 0.4))
    from_override = BookLayoutController(global_config, store=override_store, book_id="book-b")
    assert from_override.current == DynamicLayout(1.5, 2.0, 0.4)
    assert from_override.rendered == DynamicLayout(1.5, 2.0, 0.4)
    assert from_override.has_override is True
    assert from_override.load_notice is None
    assert override_store.save_calls == []
    assert override_store.delete_calls == 0


def test_load_storage_error_degrades_to_global_config_with_warning_notice() -> None:
    """读取单书覆写遭遇存储异常时优雅降级到本地整体配置并返回告警提示，不中断阅读。"""
    global_config = ReaderConfig(font_scale=1.3, line_height=1.9, letter_spacing_scale=0.8)
    broken_store = MemoryLayoutStore(fail_load=True)

    controller = BookLayoutController(global_config, store=broken_store, book_id="book-locked")

    assert controller.current == DynamicLayout(1.3, 1.9, 0.8)
    assert controller.rendered == DynamicLayout(1.3, 1.9, 0.8)
    assert controller.has_override is False
    assert controller.load_notice is not None
    assert controller.load_notice.severity == "warning"
    assert "读取失败" in controller.load_notice.message

    consumed = controller.consume_load_notice()
    assert consumed is not None
    assert consumed.severity == "warning"
    assert "读取失败" in consumed.message
    assert controller.load_notice is None
    assert controller.consume_load_notice() is None


def test_adjust_persists_only_after_confirm_render_and_auto_deletes_at_global() -> None:
    """运行期调节在渲染确认前不写盘；确认成功后落盘；手动调回整体配置时自动删行。"""
    config = ReaderConfig(font_scale=1.2, line_height=1.8, letter_spacing_scale=0.6)
    store = MemoryLayoutStore()
    controller = BookLayoutController(config, store=store, book_id="book-1")

    # 连续调节三元组（模拟防抖窗口内连按），未确认渲染前绝不写盘。
    first = controller.adjust_font_scale(0.1)
    assert first.needs_reflow is True
    assert first.layout == DynamicLayout(1.3, 1.8, 0.6)
    assert first.notice is None
    assert controller.current == DynamicLayout(1.3, 1.8, 0.6)
    assert controller.rendered == DynamicLayout(1.2, 1.8, 0.6)
    assert store.save_calls == []

    second = controller.adjust_line_height(0.2)
    third = controller.adjust_letter_spacing(-0.2)
    assert second.needs_reflow is True
    assert third.needs_reflow is True
    assert controller.current == DynamicLayout(1.3, 2.0, 0.4)
    assert controller.rendered == DynamicLayout(1.2, 1.8, 0.6)
    assert store.save_calls == []

    # 过期旧渲染结果到达不应提前落盘或清除挂起同步意图。
    stale = controller.confirm_render(DynamicLayout(1.2, 1.8, 0.6))
    assert stale.persisted is False
    assert store.save_calls == []

    # 最新目标渲染确认后才真正持久化整组快照。
    committed = controller.confirm_render(DynamicLayout(1.3, 2.0, 0.4))
    assert committed.persisted is True
    assert committed.has_override is True
    assert committed.notice is None
    assert controller.rendered == DynamicLayout(1.3, 2.0, 0.4)
    assert controller.has_override is True
    assert store.saved == DynamicLayout(1.3, 2.0, 0.4)
    assert store.save_calls == [DynamicLayout(1.3, 2.0, 0.4)]

    # 手动逐项调回本地整体配置并确认渲染后，自动删除单书覆写行回到跟随整体配置状态。
    controller.adjust_font_scale(-0.1)
    controller.adjust_line_height(-0.2)
    controller.adjust_letter_spacing(0.2)
    cleared = controller.confirm_render(DynamicLayout(1.2, 1.8, 0.6))
    assert cleared.persisted is True
    assert cleared.has_override is False
    assert cleared.notice is None
    assert controller.has_override is False
    assert store.saved is None
    assert store.delete_calls == 1


def test_out_of_range_adjustment_is_rejected_without_mutating_state() -> None:
    """越界字号、行距或负字间距调节直接拒绝并返回提示，不改变当前态或触发重排。"""
    config = ReaderConfig(font_scale=0.1, line_height=0.1, letter_spacing_scale=0.0)
    store = MemoryLayoutStore()
    controller = BookLayoutController(config, store=store, book_id="book-bounds")

    font_rejected = controller.adjust_font_scale(-0.1)
    assert font_rejected.needs_reflow is False
    assert font_rejected.notice is not None
    assert "字号倍率" in font_rejected.notice.message

    line_rejected = controller.adjust_line_height(-0.1)
    assert line_rejected.needs_reflow is False
    assert line_rejected.notice is not None
    assert "行距" in line_rejected.notice.message

    spacing_rejected = controller.adjust_letter_spacing(-0.1)
    assert spacing_rejected.needs_reflow is False
    assert spacing_rejected.notice is not None
    assert "字间距倍率" in spacing_rejected.notice.message

    assert controller.current == DynamicLayout(0.1, 0.1, 0.0)
    assert store.save_calls == []
    assert store.delete_calls == 0


def test_rollback_restores_rendered_layout_without_touching_storage() -> None:
    """重排失败回滚到上次已渲染排版且不污染存储；首帧失败保留本书初始配置而非硬编码默认。"""
    config = ReaderConfig(font_scale=1.3, line_height=1.9, letter_spacing_scale=0.6)
    store = MemoryLayoutStore()
    controller = BookLayoutController(config, store=store, book_id="book-rollback")

    # 首帧失败回滚仍保留本书初始配置（而非硬编码 1.0/1.6/1.0）。
    assert controller.rollback() == DynamicLayout(1.3, 1.9, 0.6)
    assert controller.current == DynamicLayout(1.3, 1.9, 0.6)
    assert controller.rendered == DynamicLayout(1.3, 1.9, 0.6)
    assert store.save_calls == []

    # 调整后重排失败，回滚到已渲染态且后续普通渲染确认不再误写盘。
    controller.adjust_font_scale(0.2)
    assert controller.current == DynamicLayout(1.5, 1.9, 0.6)
    assert controller.rollback() == DynamicLayout(1.3, 1.9, 0.6)
    assert controller.current == DynamicLayout(1.3, 1.9, 0.6)
    assert store.save_calls == []
    commit_after_rollback = controller.confirm_render(DynamicLayout(1.3, 1.9, 0.6))
    assert commit_after_rollback.persisted is False
    assert store.save_calls == []
    assert store.delete_calls == 0


def test_shift_r_reset_covers_reflow_rollback_noop_and_stale_override_clear() -> None:
    """Shift+R 覆盖重排确认还原、还原失败回滚、已默认无重排与同值残留覆写即时清理。"""
    config = ReaderConfig(font_scale=1.2, line_height=1.8, letter_spacing_scale=0.6)
    store = MemoryLayoutStore(saved=DynamicLayout(1.5, 2.0, 0.4))
    controller = BookLayoutController(config, store=store, book_id="book-reset")

    # 有差异时发起还原请求并失败回滚，原覆写完好保留。
    reset_req = controller.request_reset()
    assert reset_req.needs_reflow is True
    assert reset_req.layout == DynamicLayout(1.2, 1.8, 0.6)
    assert reset_req.notice is None
    assert controller.rollback() == DynamicLayout(1.5, 2.0, 0.4)
    assert controller.has_override is True
    assert store.saved == DynamicLayout(1.5, 2.0, 0.4)
    assert store.delete_calls == 0

    # 再次发起还原并确认渲染成功：删行、清空覆写态并提示已还原。
    assert controller.request_reset().needs_reflow is True
    committed = controller.confirm_render(DynamicLayout(1.2, 1.8, 0.6))
    assert committed.persisted is True
    assert committed.has_override is False
    assert committed.notice is not None
    assert committed.notice.severity == "information"
    assert "已还原为默认排版配置" in committed.notice.message
    assert store.saved is None
    assert store.delete_calls == 1

    # 已处于默认且无覆写时再次按 Shift+R：不重排、不删库并提示已是默认。
    noop = controller.request_reset()
    assert noop.needs_reflow is False
    assert noop.notice is not None
    assert "当前已是默认排版配置" in noop.notice.message
    assert store.delete_calls == 1

    # 磁盘存在与当前本地整体配置数值相同的旧单书覆写：按 Shift+R 无需重排直接清行。
    stale_store = MemoryLayoutStore(saved=DynamicLayout(1.2, 1.8, 0.6))
    stale_controller = BookLayoutController(config, store=stale_store, book_id="book-stale")
    assert stale_controller.has_override is True
    immediate = stale_controller.request_reset()
    assert immediate.needs_reflow is False
    assert immediate.notice is not None
    assert "已还原为默认排版配置" in immediate.notice.message
    assert stale_controller.has_override is False
    assert stale_store.saved is None
    assert stale_store.delete_calls == 1


def test_storage_write_and_delete_errors_degrade_gracefully_and_allow_retry() -> None:
    """落盘与删行遭遇存储异常时均仅返回告警降级，保留正确内存态且支持后续重试清理。"""
    config = ReaderConfig(font_scale=1.2, line_height=1.8, letter_spacing_scale=0.6)
    store = MemoryLayoutStore(fail_save=True)
    controller = BookLayoutController(config, store=store, book_id="book-save-err")

    controller.adjust_font_scale(0.1)
    failed_save = controller.confirm_render(DynamicLayout(1.3, 1.8, 0.6))
    assert failed_save.persisted is False
    assert failed_save.has_override is False
    assert failed_save.notice is not None
    assert failed_save.notice.severity == "warning"
    assert "保存失败" in failed_save.notice.message
    assert controller.rendered == DynamicLayout(1.3, 1.8, 0.6)

    # 恢复写入并落盘覆写，随后模拟删行失败：手动调回默认与 Shift+R 均降级保留 has_override。
    store.fail_save = False
    controller.adjust_font_scale(0.1)
    assert controller.confirm_render(DynamicLayout(1.4, 1.8, 0.6)).persisted is True
    assert controller.has_override is True

    store.fail_delete = True
    controller.adjust_font_scale(-0.2)
    failed_auto_clear = controller.confirm_render(DynamicLayout(1.2, 1.8, 0.6))
    assert failed_auto_clear.persisted is False
    assert failed_auto_clear.has_override is True
    assert failed_auto_clear.notice is not None
    assert failed_auto_clear.notice.severity == "warning"
    assert "状态更新失败" in failed_auto_clear.notice.message

    # 此时数值已等于默认但 has_override 仍为 True：按 Shift+R 直接重试删行不触发多余重排。
    retry_failed = controller.request_reset()
    assert retry_failed.needs_reflow is False
    assert retry_failed.notice is not None
    assert retry_failed.notice.severity == "warning"
    assert "稍后重试" in retry_failed.notice.message
    assert controller.has_override is True

    store.fail_delete = False
    retry_ok = controller.request_reset()
    assert retry_ok.needs_reflow is False
    assert retry_ok.notice is not None
    assert retry_ok.notice.severity == "information"
    assert "已还原为默认排版配置" in retry_ok.notice.message
    assert controller.has_override is False
    assert store.saved is None

    # 重排式 Shift+R 确认阶段删行失败也优雅降级并保留 has_override 供重试。
    controller.adjust_font_scale(0.1)
    assert controller.confirm_render(DynamicLayout(1.3, 1.8, 0.6)).persisted is True
    store.fail_delete = True
    assert controller.request_reset().needs_reflow is True
    reset_delete_failed = controller.confirm_render(DynamicLayout(1.2, 1.8, 0.6))
    assert reset_delete_failed.persisted is False
    assert reset_delete_failed.has_override is True
    assert reset_delete_failed.notice is not None
    assert reset_delete_failed.notice.severity == "warning"
    assert "仅在本次阅读生效" in reset_delete_failed.notice.message


def test_memory_only_mode_and_restore_snapshot() -> None:
    """无持久化存储时仍完整维护内存二态，且支持会话恢复直接还原内存排版快照。"""
    config = ReaderConfig(font_scale=1.1, line_height=1.7, letter_spacing_scale=0.8)
    controller = BookLayoutController(config, store=None)

    controller.adjust_font_scale(0.2)
    committed = controller.confirm_render(DynamicLayout(1.3, 1.7, 0.8))
    assert committed.persisted is True
    assert committed.has_override is True

    assert controller.request_reset().needs_reflow is True
    reset_done = controller.confirm_render(DynamicLayout(1.1, 1.7, 0.8))
    assert reset_done.persisted is True
    assert reset_done.has_override is False

    # 会话恢复注入内存快照：同步更新 current 与 rendered 并清空挂起同步意图。
    controller.adjust_line_height(0.3)
    restored = DynamicLayout(1.4, 2.0, 0.5)
    controller.restore(restored)
    assert controller.current == restored
    assert controller.rendered == restored
    assert controller.confirm_render(restored).persisted is False


def test_bind_progress_layout_store_bridges_sqlite_and_translates_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ProgressStore 适配端口支持读写删、空账号返回 None 并将 sqlite3 异常统一转译。"""
    store = ProgressStore(tmp_path / "progress.sqlite3")
    assert bind_progress_layout_store(None, "reader", "book-1") is None
    assert bind_progress_layout_store(store, "", "book-1") is None

    bound = bind_progress_layout_store(store, "reader", "book-1")
    assert bound is not None
    assert bound.load() is None

    target = DynamicLayout(1.4, 1.9, 0.7)
    bound.save(target)
    assert bound.load() == target
    assert bound.delete() is True
    assert bound.load() is None

    def fail_sqlite(*_args: object, **_kwargs: object) -> object:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "book_layout", fail_sqlite)
    monkeypatch.setattr(store, "save_book_layout", fail_sqlite)
    monkeypatch.setattr(store, "delete_book_layout", fail_sqlite)
    with pytest.raises(BookLayoutStorageError):
        bound.load()
    with pytest.raises(BookLayoutStorageError):
        bound.save(target)
    with pytest.raises(BookLayoutStorageError):
        bound.delete()

    # 控制器通过适配端口捕获转译后的 BookLayoutStorageError 降级，但自身不再直接吞掉未转译的 sqlite3.Error。
    degraded = BookLayoutController(ReaderConfig(font_scale=1.2), store=bound, book_id="book-1")
    assert degraded.current == DynamicLayout(1.2, DEFAULT_LINE_HEIGHT, DEFAULT_LETTER_SPACING_SCALE)
    assert degraded.consume_load_notice() is not None

    class _RawSqliteStore:
        def load(self) -> DynamicLayout | None:
            raise sqlite3.OperationalError("raw sqlite error")

        def save(self, layout: DynamicLayout) -> None:
            del layout
            raise sqlite3.OperationalError("raw sqlite error")

        def delete(self) -> bool:
            raise sqlite3.OperationalError("raw sqlite error")

    with pytest.raises(sqlite3.OperationalError):
        BookLayoutController(ReaderConfig(), store=_RawSqliteStore(), book_id="book-raw")
