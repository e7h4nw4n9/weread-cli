"""AnnotationNavigator 纯单元测试：覆盖注释选取模式、双字符前缀与跳转栈全部分支。"""

from weread_cli.core.annotations import Annotation
from weread_cli.core.positions import ContentAnchor, PageMap, PageSpan, PositionError
from weread_cli.reading.annotation_navigator import AnnotationNavigator


def _popup(index: int) -> Annotation:
    """构造测试用弹窗注释项。"""
    return Annotation(
        annotation_id=f"note-{index}",
        kind="popup",
        page=0,
        x=10.0,
        top=20.0,
        width=12.0,
        height=12.0,
        text=f"注释内容-{index}",
    )


def _jump(index: int, target_page: int | None, target_top: float | None) -> Annotation:
    """构造测试用章内跳转注释项。"""
    return Annotation(
        annotation_id=f"jump-{index}",
        kind="jump",
        page=0,
        x=10.0,
        top=20.0,
        width=12.0,
        height=12.0,
        target_page=target_page,
        target_top=target_top,
    )


def test_enter_hint_mode_handles_empty_cross_chapter_and_normal_entries() -> None:
    """无注释、仅跨章注释与正常进入选取模式应给出明确提示或分配角标，且重复进入幂等。"""
    navigator = AnnotationNavigator()

    empty_result = navigator.enter_hint_mode([], has_cross_chapter=False)
    assert empty_result.entered is False
    assert empty_result.notice == "当前页没有可查看或跳转的注释。"
    assert navigator.hint_active is False
    assert navigator.status_suffix() == ""

    cross_result = navigator.enter_hint_mode([], has_cross_chapter=True)
    assert cross_result.entered is False
    assert cross_result.notice == "当前页注释为跨章链接，暂不支持跨章跳转。"
    assert navigator.hint_active is False

    first, second = _popup(1), _popup(2)
    entered = navigator.enter_hint_mode([first, second], has_cross_chapter=False)
    assert entered.entered is True
    assert entered.notice is None
    assert entered.targets == (("1", first), ("2", second))
    assert navigator.hint_active is True
    assert list(navigator.hint_targets) == ["1", "2"]
    assert navigator.status_suffix() == " · 选取注释（输入角标选中，Esc 取消）"

    # 已处于选取模式时再次进入保持幂等，不重复分配或提示。
    again = navigator.enter_hint_mode([first], has_cross_chapter=False)
    assert again.entered is False
    assert again.already_active is True
    assert again.notice is None
    assert list(navigator.hint_targets) == ["1", "2"]

    assert navigator.exit_hint_mode() is True
    assert navigator.hint_active is False
    assert navigator.hint_targets == {}
    assert navigator.exit_hint_mode() is False


def test_single_char_key_matching_ignores_unknown_cancels_on_escape_and_normalizes_case() -> None:
    """单字符模式下按未分配键保持激活、Esc 取消、字母大小写均可命中并退出选取模式。"""
    navigator = AnnotationNavigator()
    assert navigator.handle_key("1", "1").handled is False

    items = [_popup(index) for index in range(1, 12)]  # 1-9, a, b
    navigator.enter_hint_mode(items)

    # 未分配键、空白字符与方向键均被拦截但保持选取态。
    ignored = navigator.handle_key("q", "q")
    assert ignored.handled is True
    assert ignored.exited is False
    assert ignored.selected is None
    assert navigator.hint_active is True

    assert navigator.handle_key("space", " ").handled is True
    assert navigator.handle_key("down", None).handled is True
    assert navigator.hint_active is True

    # Esc 退出选取模式。
    escaped = navigator.handle_key("escape", None)
    assert escaped.handled is True
    assert escaped.exited is True
    assert escaped.selected is None
    assert navigator.hint_active is False

    # 重新进入后，大写 A 命中角标 a（第 10 项）并退出选取模式。
    navigator.enter_hint_mode(items)
    chosen = navigator.handle_key("A", "A")
    assert chosen.handled is True
    assert chosen.exited is True
    assert chosen.selected == items[9]
    assert navigator.hint_active is False


def test_double_char_prefix_backspace_invalid_second_key_and_c_as_hint_key() -> None:
    """超过 35 条注释切换双字符角标，支持前缀缓冲、退格、无效键忽略及 c 作为角标字符命中。"""
    navigator = AnnotationNavigator()
    items = [_popup(index) for index in range(1, 37)]  # aa..az, ba..bj
    entered = navigator.enter_hint_mode(items)
    assert entered.entered is True
    assert len(navigator.hint_targets) == 36
    assert all(len(label) == 2 for label in navigator.hint_targets)

    # 空缓冲按退格不改变状态。
    empty_bs = navigator.handle_key("backspace", None)
    assert empty_bs.handled is True
    assert empty_bs.buffer_changed is False
    assert navigator.hint_buffer == ""

    # 输入首字符 a 更新缓冲与状态栏前缀。
    prefix = navigator.handle_key("a", "a")
    assert prefix.handled is True
    assert prefix.exited is False
    assert prefix.buffer_changed is True
    assert navigator.hint_buffer == "a"
    assert navigator.status_suffix() == " · 选取注释 [a]（Esc 取消）"

    # 输入无效第二字符 9 保持原缓冲不变。
    invalid = navigator.handle_key("9", "9")
    assert invalid.handled is True
    assert invalid.exited is False
    assert invalid.buffer_changed is False
    assert navigator.hint_buffer == "a"

    # 退格清空缓冲并恢复默认状态提示。
    bs = navigator.handle_key("backspace", None)
    assert bs.handled is True
    assert bs.buffer_changed is True
    assert navigator.hint_buffer == ""
    assert navigator.status_suffix() == " · 选取注释（输入角标选中，Esc 取消）"

    # 输入 a + c 命中第 3 条注释（编码 ac）。
    assert navigator.handle_key("a", "a").buffer_changed is True
    chosen = navigator.handle_key("c", "c")
    assert chosen.handled is True
    assert chosen.exited is True
    assert chosen.selected == items[2]
    assert navigator.hint_active is False
    assert navigator.hint_buffer == ""


def test_jump_stack_validates_target_pushes_nested_origins_and_returns_same_generation() -> None:
    """无效跳转目标不压栈；嵌套跳转按 LIFO 同代次直跳原行并维护状态栏栈深度提示。"""
    navigator = AnnotationNavigator()

    # 空栈返回给出明确提示。
    empty_back = navigator.jump_back(
        current_generation=1, page_map=None, page_rows=20, cell_height=16
    )
    assert empty_back.target_row is None
    assert empty_back.notice == "当前没有可返回的跳转位置。"

    # 缺失目标坐标或页高非法时不压栈。
    invalid = navigator.activate_jump(
        _jump(1, None, 10.0),
        origin_anchor=ContentAnchor("r0", 0, "rev-1"),
        displayed_row=4,
        generation=1,
        page_rows=20,
        cell_height=16,
    )
    assert invalid.target_row is None
    assert invalid.notice == "该注释目标位置不可用。"
    assert navigator.jump_stack == ()

    # 第 1 次跳转：page=2, target_top=35, cell_height=16 -> 2*20 + 2 = 42。
    anchor_1 = ContentAnchor("r0", 5, "rev-1")
    first_jump = navigator.activate_jump(
        _jump(1, 2, 35.0),
        origin_anchor=anchor_1,
        displayed_row=3,
        generation=1,
        page_rows=20,
        cell_height=16,
    )
    assert first_jump.target_row == 42
    assert first_jump.notice is None
    assert len(navigator.jump_stack) == 1
    assert navigator.status_suffix() == " · 可按 Ctrl+o 返回"

    # 第 2 次嵌套跳转：page=3, target_top=16 -> 3*20 + 1 = 61。
    anchor_2 = ContentAnchor("r1", 2, "rev-1")
    second_jump = navigator.activate_jump(
        _jump(2, 3, 16.0),
        origin_anchor=anchor_2,
        displayed_row=42,
        generation=1,
        page_rows=20,
        cell_height=16,
    )
    assert second_jump.target_row == 61
    assert len(navigator.jump_stack) == 2
    assert navigator.status_suffix() == " · 可按 Ctrl+o 返回(2)"

    # 选取模式激活时状态栏优先显示选取提示。
    navigator.enter_hint_mode([_popup(1)])
    assert navigator.status_suffix() == " · 选取注释（输入角标选中，Esc 取消）"
    navigator.exit_hint_mode()

    # 同代次逐级返回直跳原行号并携带原锚点。
    back_1 = navigator.jump_back(current_generation=1, page_map=None, page_rows=20, cell_height=16)
    assert back_1.target_row == 42
    assert back_1.return_anchor == anchor_2
    assert navigator.status_suffix() == " · 可按 Ctrl+o 返回"

    back_2 = navigator.jump_back(current_generation=1, page_map=None, page_rows=20, cell_height=16)
    assert back_2.target_row == 3
    assert back_2.return_anchor == anchor_1
    assert navigator.jump_stack == ()
    assert navigator.status_suffix() == ""


def test_jump_back_across_reflow_locates_by_anchor_handles_fallback_errors_and_reset() -> None:
    """重排跨代次后按精确阅读锚点定位返回；无锚点回退原行，定位失败返回错误，reset 清空全部状态。"""
    navigator = AnnotationNavigator()
    origin_anchor = ContentAnchor("r0", 3, "rev-1")
    stale_anchor = ContentAnchor("r0", 3, "rev-stale")

    # 压入 3 层：底层无锚点、中层有效锚点、顶层失效版本锚点。
    navigator.activate_jump(
        _jump(1, 2, 0.0),
        origin_anchor=None,
        displayed_row=7,
        generation=1,
        page_rows=20,
        cell_height=16,
    )
    navigator.activate_jump(
        _jump(2, 3, 0.0),
        origin_anchor=origin_anchor,
        displayed_row=40,
        generation=1,
        page_rows=20,
        cell_height=16,
    )
    navigator.activate_jump(
        _jump(3, 4, 0.0),
        origin_anchor=stale_anchor,
        displayed_row=60,
        generation=1,
        page_rows=20,
        cell_height=16,
    )

    reflowed_map = PageMap(
        revision="rev-1",
        spans=[
            PageSpan(
                run_id="r0",
                start=0,
                end=10,
                page=1,
                line=2,
                top=48.0,
                bottom=64.0,
                nonblank_characters=10,
            )
        ],
    )

    # 顶层版本失配 -> 弹出栈顶并返回 PositionError 与可读提示。
    failed = navigator.jump_back(
        current_generation=2, page_map=reflowed_map, page_rows=25, cell_height=16
    )
    assert failed.target_row is None
    assert isinstance(failed.error, PositionError)
    assert failed.notice is not None and "重排后无法精确定位原阅读位置" in failed.notice

    # 中层有效锚点 -> 跨代次通过 PageMap 定位到 page=1, top=48 -> 1*25 + 48//16 = 28。
    relocated = navigator.jump_back(
        current_generation=2, page_map=reflowed_map, page_rows=25, cell_height=16
    )
    assert relocated.target_row == 28
    assert relocated.return_anchor == origin_anchor
    assert relocated.error is None

    # 底层无锚点 -> 跨代次回退 origin.row=7。
    fallback = navigator.jump_back(
        current_generation=2, page_map=reflowed_map, page_rows=25, cell_height=16
    )
    assert fallback.target_row == 7
    assert fallback.return_anchor is None

    # reset() 清空选取模式与跳转栈（切章/离书语义）。
    navigator.enter_hint_mode([_popup(1)])
    navigator.activate_jump(
        _jump(4, 1, 0.0),
        origin_anchor=origin_anchor,
        displayed_row=0,
        generation=2,
        page_rows=25,
        cell_height=16,
    )
    navigator.reset()
    assert navigator.hint_active is False
    assert navigator.hint_targets == {}
    assert navigator.hint_buffer == ""
    assert navigator.jump_stack == ()
