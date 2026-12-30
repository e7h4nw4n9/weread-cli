"""无界面依赖的单书排版覆写状态机，封装 ADR-0021 优先级加载、落盘、回滚与还原规则。"""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from weread_cli.core.config import ReaderConfig
from weread_cli.core.diagnostics import failure
from weread_cli.rendering.render_spec import DynamicLayout
from weread_cli.storage.progress import ProgressStore

NoticeSeverity = Literal["information", "warning"]
_PendingSync = Literal["none", "save", "reset"]


class BookLayoutStorageError(RuntimeError):
    """单书排版覆写持久化读写异常，使状态机与底层 SQLite 实现解耦。"""


class BookLayoutStore(Protocol):
    """按单本书作用域暴露的轻量单书排版覆写存储端口。"""

    def load(self) -> DynamicLayout | None:
        """读取本书已保存的单书排版覆写快照，无记录时返回 None。"""

    def save(self, layout: DynamicLayout) -> None:
        """保存本书的单书排版覆写快照 layout。"""

    def delete(self) -> bool:
        """删除本书的单书排版覆写记录，返回是否实际删除了持久化行。"""


@dataclass(frozen=True)
class LayoutNotice:
    """状态机返回给界面宿主的用户提示文案与严重级别。"""

    message: str
    severity: NoticeSeverity = "information"


@dataclass(frozen=True)
class LayoutChangeResult:
    """运行期调节或还原请求的状态转移结果，指示是否需要重排与可选用户提示。"""

    needs_reflow: bool
    layout: DynamicLayout
    notice: LayoutNotice | None = None


@dataclass(frozen=True)
class LayoutCommitResult:
    """确认渲染完成后的落盘结果，返回持久化是否成功、当前覆写态与可选用户提示。"""

    persisted: bool
    has_override: bool
    notice: LayoutNotice | None = None


class BookLayoutController:
    """维护单本书籍的二态排版覆写状态机（跟随本地整体配置或使用单书排版覆写）。"""

    def __init__(
        self,
        reader_config: ReaderConfig | None = None,
        *,
        store: BookLayoutStore | None = None,
        book_id: str = "",
        initial_layout: DynamicLayout | None = None,
        has_override: bool = False,
    ) -> None:
        """按「单书排版覆写 > 本地整体配置 > 内置默认」初始化状态机；store 读异常时优雅降级。"""
        config = reader_config if reader_config is not None else ReaderConfig()
        self._default_layout = DynamicLayout.from_reader_config(config)
        self._store = store
        self._book_id = book_id
        self._load_notice: LayoutNotice | None = None

        if initial_layout is not None:
            resolved = initial_layout
            override = has_override
        else:
            resolved, override = self._load_initial()

        self._current: DynamicLayout = resolved
        self._rendered: DynamicLayout = resolved
        self._has_override: bool = override
        self._pending_sync: _PendingSync = "none"

    def _load_initial(self) -> tuple[DynamicLayout, bool]:
        """从存储端口读取单书覆写，缺失或读异常时回退本地整体配置。"""
        if self._store is None:
            return self._default_layout, False
        try:
            saved = self._store.load()
        except (BookLayoutStorageError, sqlite3.Error) as error:
            failure("progress.book_layout.load", error, book_id=self._book_id)
            self._load_notice = LayoutNotice(
                "本书排版读取失败，已使用默认排版配置。",
                severity="warning",
            )
            return self._default_layout, False
        if saved is not None:
            return saved, True
        return self._default_layout, False

    @property
    def default_layout(self) -> DynamicLayout:
        """返回由本地整体配置确定的本书默认动态排版。"""
        return self._default_layout

    @property
    def current(self) -> DynamicLayout:
        """返回当前生效或待重排确认的动态排版三元组。"""
        return self._current

    @property
    def rendered(self) -> DynamicLayout:
        """返回最近一次确认渲染成功的动态排版三元组。"""
        return self._rendered

    @property
    def has_override(self) -> bool:
        """返回本书当前是否处于单书排版覆写状态。"""
        return self._has_override

    @property
    def load_notice(self) -> LayoutNotice | None:
        """返回初始化读取发生存储降级时的告警提示，正常加载时为 None。"""
        return self._load_notice

    def _adjust(self, mutator: Callable[[DynamicLayout], DynamicLayout]) -> LayoutChangeResult:
        """以 mutator 步进调整当前动态排版，越界时保持状态不变并登记渲染后保存意图。"""
        try:
            target = mutator(self._current)
        except ValueError as error:
            return LayoutChangeResult(
                needs_reflow=False,
                layout=self._current,
                notice=LayoutNotice(str(error)),
            )
        self._current = target
        self._pending_sync = "save"
        return LayoutChangeResult(needs_reflow=True, layout=target)

    def adjust_font_scale(self, offset: float) -> LayoutChangeResult:
        """按步长 offset 调整阅读字号倍率并标记待渲染确认后落盘。"""
        return self._adjust(lambda layout: layout.adjust_font_scale(offset))

    def adjust_line_height(self, offset: float) -> LayoutChangeResult:
        """按步长 offset 调整行距倍数并标记待渲染确认后落盘。"""
        return self._adjust(lambda layout: layout.adjust_line_height(offset))

    def adjust_letter_spacing(self, offset: float) -> LayoutChangeResult:
        """按步长 offset 调整阅读字间距倍率并标记待渲染确认后落盘。"""
        return self._adjust(lambda layout: layout.adjust_letter_spacing(offset))

    def request_reset(self) -> LayoutChangeResult:
        """处理 Shift+R 一键还原：已默认且无覆写不重排；同值残留覆写即时清理；否则请求重排并登记删行。"""
        default_layout = self._default_layout
        if self._current.matches(default_layout) and self._rendered.matches(default_layout):
            if not self._has_override:
                self._pending_sync = "none"
                return LayoutChangeResult(
                    needs_reflow=False,
                    layout=self._current,
                    notice=LayoutNotice("当前已是默认排版配置。"),
                )
            ok, notice = self._delete_override(error_message="还原记录清除失败，请稍后重试。")
            if not ok:
                return LayoutChangeResult(
                    needs_reflow=False,
                    layout=self._current,
                    notice=notice,
                )
            self._pending_sync = "none"
            return LayoutChangeResult(
                needs_reflow=False,
                layout=self._current,
                notice=LayoutNotice("已还原为默认排版配置。"),
            )
        self._current = default_layout
        self._pending_sync = "reset"
        return LayoutChangeResult(needs_reflow=True, layout=default_layout)

    def rollback(self) -> DynamicLayout:
        """渲染失败或重排未启动时将当前排版回滚至上次已渲染态并清空挂起同步意图。"""
        self._pending_sync = "none"
        self._current = self._rendered
        return self._current

    def restore(self, layout: DynamicLayout) -> None:
        """在会话恢复或切章重建时用内存快照 layout 同步当前态与已渲染态，不触发写盘。"""
        self._current = layout
        self._rendered = layout
        self._pending_sync = "none"

    def _save_override(self, layout: DynamicLayout) -> LayoutCommitResult:
        """将单书覆写 layout 持久化至存储端口；遇存储异常仅返回告警降级，不中断阅读。"""
        if self._store is None:
            self._has_override = True
            return LayoutCommitResult(persisted=True, has_override=True)
        try:
            self._store.save(layout)
        except (BookLayoutStorageError, sqlite3.Error) as error:
            failure("progress.book_layout.save", error, book_id=self._book_id)
            return LayoutCommitResult(
                persisted=False,
                has_override=self._has_override,
                notice=LayoutNotice("本书排版保存失败，已仅在本次阅读生效。", severity="warning"),
            )
        self._has_override = True
        return LayoutCommitResult(persisted=True, has_override=True)

    def _delete_override(self, *, error_message: str) -> tuple[bool, LayoutNotice | None]:
        """从存储端口删除单书覆写行；失败时保留 has_override 状态并返回告警提示。"""
        if self._store is None:
            self._has_override = False
            return True, None
        try:
            self._store.delete()
        except (BookLayoutStorageError, sqlite3.Error) as error:
            failure("progress.book_layout.delete", error, book_id=self._book_id)
            return False, LayoutNotice(error_message, severity="warning")
        self._has_override = False
        return True, None

    def confirm_render(self, layout: DynamicLayout) -> LayoutCommitResult:
        """确认 layout 渲染成功；若与当前挂起目标一致，则按需落盘或等值自动删行。"""
        self._rendered = layout
        mode = self._pending_sync
        if mode == "none" or not layout.matches(self._current):
            return LayoutCommitResult(persisted=False, has_override=self._has_override)
        self._pending_sync = "none"
        if mode == "save":
            if layout.matches(self._default_layout):
                ok, notice = self._delete_override(
                    error_message="本书排版状态更新失败，已仅在本次阅读生效。"
                )
                return LayoutCommitResult(
                    persisted=ok, has_override=self._has_override, notice=notice
                )
            return self._save_override(layout)
        ok, notice = self._delete_override(error_message="还原记录清除失败，已仅在本次阅读生效。")
        if ok:
            return LayoutCommitResult(
                persisted=True,
                has_override=False,
                notice=LayoutNotice("已还原为默认排版配置。"),
            )
        return LayoutCommitResult(persisted=False, has_override=self._has_override, notice=notice)


class ProgressBookLayoutStore:
    """将 ProgressStore 适配为按账号与书籍隔离的 BookLayoutStore 存储端口。"""

    def __init__(self, progress: ProgressStore, account_id: str, book_id: str) -> None:
        """绑定底层存储 progress 与账号/书籍作用域键。"""
        self._progress = progress
        self._account_id = account_id
        self._book_id = book_id

    def load(self) -> DynamicLayout | None:
        """读取本书已持久化的单书排版覆写，底层 SQLite 错误统一转译为 BookLayoutStorageError。"""
        try:
            saved = self._progress.book_layout(self._account_id, self._book_id)
        except sqlite3.Error as error:
            raise BookLayoutStorageError(str(error)) from error
        if saved is None:
            return None
        return DynamicLayout(
            font_scale=saved.font_scale,
            line_height=saved.line_height,
            letter_spacing_scale=saved.letter_spacing_scale,
        )

    def save(self, layout: DynamicLayout) -> None:
        """写入本书单书排版覆写快照，底层 SQLite 错误统一转译为 BookLayoutStorageError。"""
        try:
            self._progress.save_book_layout(
                self._account_id,
                self._book_id,
                font_scale=layout.font_scale,
                line_height=layout.line_height,
                letter_spacing_scale=layout.letter_spacing_scale,
            )
        except sqlite3.Error as error:
            raise BookLayoutStorageError(str(error)) from error

    def delete(self) -> bool:
        """删除本书单书排版覆写记录，底层 SQLite 错误统一转译为 BookLayoutStorageError。"""
        try:
            return self._progress.delete_book_layout(self._account_id, self._book_id)
        except sqlite3.Error as error:
            raise BookLayoutStorageError(str(error)) from error


def bind_progress_layout_store(
    progress: ProgressStore | None,
    account_id: str,
    book_id: str,
) -> BookLayoutStore | None:
    """将可选 ProgressStore 与非空账号标识绑定为单书排版存储端口，未启用持久化时返回 None。"""
    if progress is None or not account_id:
        return None
    return ProgressBookLayoutStore(progress, account_id, book_id)
