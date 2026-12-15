"""无界面、无渲染依赖的注释选取模式与注释跳转栈状态机。"""

from collections.abc import Sequence
from dataclasses import dataclass

from weread_cli.core.annotations import Annotation, assign_hint_labels
from weread_cli.core.positions import ContentAnchor, PageMap, PositionError
from weread_cli.reading.navigation import JumpOrigin
from weread_cli.rendering.page_layout import LayoutColumns, page_to_row_for_columns


@dataclass(frozen=True)
class EnterHintResult:
    """进入注释选取模式的判定结果。"""

    entered: bool
    targets: tuple[tuple[str, Annotation], ...] = ()
    notice: str | None = None
    already_active: bool = False


@dataclass(frozen=True)
class HintKeyResult:
    """注释选取模式下处理单次按键的状态转移结果。"""

    handled: bool
    exited: bool = False
    buffer_changed: bool = False
    selected: Annotation | None = None


@dataclass(frozen=True)
class JumpResult:
    """章内注释跳转压栈与目标行计算结果。"""

    target_row: int | None
    notice: str | None = None


@dataclass(frozen=True)
class JumpBackResult:
    """从注释跳转栈返回原位置的目标行、基准锚点及错误结果。"""

    target_row: int | None
    return_anchor: ContentAnchor | None = None
    notice: str | None = None
    error: PositionError | None = None


class AnnotationNavigator:
    """封装注释选取模式状态机与后进先出注释跳转栈。"""

    def __init__(self) -> None:
        """初始化空闲的注释选取状态与空注释跳转栈。"""
        self._hint_active = False
        self._hint_targets: dict[str, Annotation] = {}
        self._hint_buffer = ""
        self._jump_stack: list[JumpOrigin] = []

    @property
    def hint_active(self) -> bool:
        """当前是否处于注释选取模式。"""
        return self._hint_active

    @property
    def hint_targets(self) -> dict[str, Annotation]:
        """当前角标编码到可交互注释项的浅拷贝映射。"""
        return dict(self._hint_targets)

    @property
    def hint_buffer(self) -> str:
        """双字符角标模式下已输入的前缀缓冲。"""
        return self._hint_buffer

    @property
    def jump_stack(self) -> tuple[JumpOrigin, ...]:
        """按压栈顺序返回当前注释跳转栈的只读快照。"""
        return tuple(self._jump_stack)

    def enter_hint_mode(
        self, visible: Sequence[Annotation], *, has_cross_chapter: bool = False
    ) -> EnterHintResult:
        """按当前视口可见注释与跨章标记判定是否进入注释选取模式并分配角标。"""
        if self._hint_active:
            return EnterHintResult(entered=False, already_active=True)
        if not visible:
            notice = (
                "当前页注释为跨章链接，暂不支持跨章跳转。"
                if has_cross_chapter
                else "当前页没有可查看或跳转的注释。"
            )
            return EnterHintResult(entered=False, notice=notice)
        labels = assign_hint_labels(len(visible))
        pairs = tuple(zip(labels, visible, strict=True))
        self._hint_targets = dict(pairs)
        self._hint_buffer = ""
        self._hint_active = True
        return EnterHintResult(entered=True, targets=pairs)

    def exit_hint_mode(self) -> bool:
        """退出注释选取模式并清空临时映射与前缀缓冲，返回此前是否处于选取模式。"""
        was_active = self._hint_active
        self._hint_active = False
        self._hint_targets = {}
        self._hint_buffer = ""
        return was_active

    def handle_key(self, key: str, character: str | None = None) -> HintKeyResult:
        """在注释选取模式下处理单次按键，覆盖取消、退格、前缀累积与角标命中。"""
        if not self._hint_active:
            return HintKeyResult(handled=False)
        if key == "escape":
            self.exit_hint_mode()
            return HintKeyResult(handled=True, exited=True)
        if key == "backspace":
            if self._hint_buffer:
                self._hint_buffer = self._hint_buffer[:-1]
                return HintKeyResult(handled=True, buffer_changed=True)
            return HintKeyResult(handled=True)
        if character and character.isprintable() and not character.isspace():
            candidate = self._hint_buffer + character.lower()
            chosen = self._hint_targets.get(candidate)
            if chosen is not None:
                self.exit_hint_mode()
                return HintKeyResult(handled=True, exited=True, selected=chosen)
            if any(label.startswith(candidate) for label in self._hint_targets):
                self._hint_buffer = candidate
                return HintKeyResult(handled=True, buffer_changed=True)
        return HintKeyResult(handled=True)

    def activate_jump(
        self,
        annotation: Annotation,
        *,
        origin_anchor: ContentAnchor | None,
        displayed_row: int,
        generation: int,
        page_rows: int,
        cell_height: int,
        columns: LayoutColumns = 1,
    ) -> JumpResult:
        """校验章内跳转目标、压入跳转前原位置并返回目标视口行号（双页按对开对齐）。"""
        if (
            annotation.kind != "jump"
            or annotation.target_page is None
            or annotation.target_top is None
            or page_rows <= 0
            or cell_height <= 0
        ):
            return JumpResult(target_row=None, notice="该注释目标位置不可用。")
        self._jump_stack.append(JumpOrigin(origin_anchor, displayed_row, generation))
        target_row = page_to_row_for_columns(
            annotation.target_page,
            annotation.target_top,
            columns=columns,
            page_rows=page_rows,
            cell_height=cell_height,
        )
        return JumpResult(target_row=target_row)

    def jump_back(
        self,
        *,
        current_generation: int,
        page_map: PageMap | None,
        page_rows: int,
        cell_height: int,
        columns: LayoutColumns = 1,
    ) -> JumpBackResult:
        """弹出栈顶返回点；同代次直跳原行，重排跨代次按精确阅读锚点重新定位（双页按对开对齐）。"""
        if not self._jump_stack:
            return JumpBackResult(target_row=None, notice="当前没有可返回的跳转位置。")
        origin = self._jump_stack.pop()
        if origin.generation == current_generation:
            return JumpBackResult(target_row=origin.row, return_anchor=origin.anchor)
        if origin.anchor is not None:
            if page_map is None or page_rows <= 0 or cell_height <= 0:
                return JumpBackResult(
                    target_row=None, notice="重排后无法精确定位原阅读位置：当前排版未就绪。"
                )
            try:
                page = page_map.locate(origin.anchor)
                line = page_map.line_for(origin.anchor)
            except PositionError as error:
                return JumpBackResult(
                    target_row=None,
                    notice=f"重排后无法精确定位原阅读位置：{error}",
                    error=error,
                )
            target_row = page_to_row_for_columns(
                page,
                line.top,
                columns=columns,
                page_rows=page_rows,
                cell_height=cell_height,
            )
            return JumpBackResult(target_row=target_row, return_anchor=origin.anchor)
        return JumpBackResult(target_row=origin.row, return_anchor=None)

    def reset(self) -> None:
        """切章或离书时退出注释选取模式并清空注释跳转栈。"""
        self.exit_hint_mode()
        self._jump_stack.clear()

    def status_suffix(self) -> str:
        """返回顶部状态栏附加的轻量注释状态文案。"""
        if self._hint_active:
            if self._hint_buffer:
                return f" · 选取注释 [{self._hint_buffer}]（Esc 取消）"
            return " · 选取注释（输入角标选中，Esc 取消）"
        if self._jump_stack:
            depth = f"({len(self._jump_stack)})" if len(self._jump_stack) > 1 else ""
            return f" · 可按 Ctrl+o 返回{depth}"
        return ""
