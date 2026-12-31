"""验证选区输入控制器的计数/gg/y/yi/ya 前缀状态机、超时复位、三层 Esc 与全部 Vim 按键分发。"""

from support.fake_layout import layout_html
from support.fake_timer import ManualTimerController

from weread_cli.reading.source_positions import prepare_document
from weread_cli.reading.text_selection import TextSelectionSession, build_selection_snapshot
from weread_cli.rendering.graphics_render import build_page_map
from weread_cli.ui.selection_input import SelectionInputController


def _make_session(
    source: str,
    *,
    width: int = 400,
    height: int = 400,
    pages: tuple[int, ...] = (0,),
) -> TextSelectionSession:
    """为测试正文 source 构造已进入光标定位态的 TextSelectionSession，支持指定单/双页切片。"""
    prepared = prepare_document(source, "epub")
    layout = layout_html(
        prepared.html,
        stylesheet="",
        images={},
        runs={run_id: run.text for run_id, run in prepared.runs.items()},
        width=width,
        height=height,
        font_size=20.0,
    )
    page_map = build_page_map(
        prepared.revision,
        {
            "spans": layout.spans,
            "annotations": layout.annotations,
            "cross_chapter_pages": layout.cross_chapter_pages,
        },
    )
    slices = [(page, 0.0, float(height)) for page in pages]
    snapshot = build_selection_snapshot(prepared, page_map, slices)
    session = TextSelectionSession()
    assert session.enter_cursor(snapshot)
    return session


def test_prefix_echo_leading_zero_operator_timeouts_and_three_layer_esc() -> None:
    """验证数字/g/y/yi/ya 前缀回显、首位 0 放行行首、超时自动复位与三层 Esc 优先级。"""
    session = _make_session("<p>第一行甲乙</p><p>第二行丙丁</p><p>第三行戊己</p>")
    timers = ManualTimerController()
    history: list[str] = []
    controller = SelectionInputController(timers.schedule, on_prefix_change=history.append)

    # 先右移两字，验证首位 0 严格放行给行首跳转而不开启计数前缀。
    assert controller.handle_key(session, "2").changed is False
    assert controller.prefix_text == "2"
    assert controller.handle_key(session, "l").changed is True
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "行"
    assert controller.prefix_text == ""

    assert controller.handle_key(session, "0", "0").changed is True
    assert session.cursor_glyph.text == "第"
    assert controller.prefix_text == ""

    # 挂起数字前缀超时自动复位。
    controller.handle_key(session, "3", "3")
    assert controller.prefix_text == "3"
    for timer in timers.pending:
        timer.fired = True
        assert timer.callback is not None
        timer.callback()
    assert controller.prefix_text == ""

    # 挂起 y -> yi -> 超时复位。
    controller.handle_key(session, "y", "y")
    assert controller.prefix_text == "y"
    controller.handle_key(session, "i", "i")
    assert controller.prefix_text == "yi"
    for timer in timers.pending:
        timer.fired = True
        assert timer.callback is not None
        timer.callback()
    assert controller.prefix_text == ""

    # 三层 Esc：在可视选区态中存在挂起前缀 -> 1) 清前缀 -> 2) 退回光标态 -> 3) 退回普通态。
    assert controller.handle_key(session, "ctrl+v").changed is True
    assert str(session.mode) == "visual"
    controller.handle_key(session, "5", "5")
    assert controller.prefix_text == "5"

    first_esc = controller.handle_key(session, "escape")
    assert not first_esc.exited and not first_esc.changed
    assert controller.prefix_text == ""
    assert str(session.mode) == "visual"

    second_esc = controller.handle_key(session, "escape")
    assert not second_esc.exited and second_esc.changed
    assert str(session.mode) == "cursor"

    # 光标定位态下挂起 ya 时按 Esc 仅清前缀，再按 Esc 才退出。
    controller.handle_key(session, "y", "y")
    controller.handle_key(session, "a", "a")
    assert controller.prefix_text == "ya"
    clear_ya = controller.handle_key(session, "escape")
    assert not clear_ya.exited
    assert controller.prefix_text == ""
    assert str(session.mode) == "cursor"

    third_esc = controller.handle_key(session, "escape")
    assert third_esc.exited is True


def test_motions_count_yank_lines_and_paragraph_yank() -> None:
    """验证 Textual 符号键名（dollar/curly_bracket）、gg/G、yy/{count}yy 与 yip/yap 复制输出。"""
    session = _make_session("<p>第一段甲乙</p><p>第二段丙丁</p><p>第三段戊己</p>")
    timers = ManualTimerController()
    controller = SelectionInputController(timers.schedule)

    # $ 行尾、G 末行、gg 首行、2G 第二行。
    assert controller.handle_key(session, "dollar", "$").changed is True
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "乙"
    assert controller.handle_key(session, "G", "G").changed is True
    assert session.cursor_glyph.line_index == 2
    controller.handle_key(session, "g", "g")
    assert controller.prefix_text == "g"
    assert controller.handle_key(session, "g", "g").changed is True
    assert session.cursor_glyph.line_index == 0
    controller.handle_key(session, "2", "2")
    assert controller.handle_key(session, "G", "G").changed is True
    assert session.cursor_glyph.line_index == 1

    # yy 复制当前行；2yy 复制自当前行起 2 行。
    assert controller.handle_key(session, "y", "y").copy_text is None
    yy_outcome = controller.handle_key(session, "y", "y")
    assert yy_outcome.copy_text == "第二段丙丁"
    assert controller.prefix_text == ""

    controller.handle_key(session, "2", "2")
    controller.handle_key(session, "y", "y")
    assert controller.prefix_text == "2y"
    two_yy = controller.handle_key(session, "y", "y")
    assert two_yy.copy_text == "第二段丙丁\n第三段戊己"

    # yip 与 yap 均复制当前逻辑段落。
    controller.handle_key(session, "y", "y")
    controller.handle_key(session, "i", "i")
    yip = controller.handle_key(session, "p", "p")
    assert yip.copy_text == "第二段丙丁"

    controller.handle_key(session, "right_curly_bracket", "}")
    assert session.cursor_glyph.line_index == 2
    controller.handle_key(session, "y", "y")
    controller.handle_key(session, "a", "a")
    yap = controller.handle_key(session, "p", "p")
    assert yap.copy_text == "第三段戊己"


def test_tab_switches_spread_page_and_resets_prefix() -> None:
    """双页对开下按 Tab 在左右页间一键切换光标并清空挂起前缀，单页模式下安全无操作。"""
    html = "<p>" + "一二三四五六七八" * 10 + "</p>"
    session = _make_session(html, width=180, height=120, pages=(0, 1))
    assert session.snapshot is not None and session.snapshot.pages == (0, 1)
    timers = ManualTimerController()
    controller = SelectionInputController(timers.schedule)

    controller.handle_key(session, "3", "3")
    assert controller.prefix_text == "3"
    outcome = controller.handle_key(session, "tab", "\t")
    assert outcome.changed is True
    assert controller.prefix_text == ""
    assert session.cursor_glyph is not None and session.cursor_glyph.page == 1

    # 可视选区态下按 Tab 同样支持跨左右页扩展选区。
    assert controller.handle_key(session, "ctrl+v").changed is True
    assert controller.handle_key(session, "tab", "\t").changed is True
    assert session.cursor_glyph.page == 0
    assert any(glyph.page == 0 for glyph in session.selected_glyphs())
    assert any(glyph.page == 1 for glyph in session.selected_glyphs())

    # 单页快照下 Tab 安全无操作。
    single_session = _make_session("<p>单页文本</p>")
    assert controller.handle_key(single_session, "tab", "\t").changed is False


def test_yank_operator_motions_counts_word_objects_and_prefix_echo() -> None:
    """验证 yw/2yw/y2w/2y2w/y10w、yiw/yaw、y0/y$/ygg/yG、方向键等价项、前缀回显与空复制抑制。"""
    session = _make_session(
        "<p>你好，世界！hello world.</p><p>第二行丙丁</p><p>第三行戊己</p>",
        width=600,
    )
    timers = ManualTimerController()
    controller = SelectionInputController(timers.schedule)

    def _feed(keys: list[tuple[str, str | None]]) -> str | None:
        outcome_text: str | None = None
        for key, char in keys:
            outcome = controller.handle_key(session, key, char)
            outcome_text = outcome.copy_text
        return outcome_text

    # yw、2yw、y2w、2y2w（倍增为 4w）、y10w（0 拼入后置计数而非触发 y0）。
    assert _feed([("y", "y"), ("w", "w")]) == "你好"
    assert controller.prefix_text == ""
    assert _feed([("2", "2"), ("y", "y"), ("w", "w")]) == "你好，"
    assert _feed([("y", "y"), ("2", "2"), ("w", "w")]) == "你好，"

    controller.handle_key(session, "2", "2")
    controller.handle_key(session, "y", "y")
    assert controller.prefix_text == "2y"
    controller.handle_key(session, "2", "2")
    assert controller.prefix_text == "2y2"
    assert controller.handle_key(session, "w", "w").copy_text == "你好，世界！"
    assert controller.prefix_text == ""

    # y10w：已有后置数字 '1' 时，'0' 拼入为 '10' 而不触发 y0。
    controller.handle_key(session, "y", "y")
    controller.handle_key(session, "1", "1")
    controller.handle_key(session, "0", "0")
    assert controller.prefix_text == "y10"
    assert controller.handle_key(session, "w", "w").copy_text == (
        "你好，世界！hello world.\n第二行丙丁\n第三行戊己"
    )

    # 屏首按 y0 / yb / yh 产生空操作：不返回 copy_text，且复位挂起态。
    assert _feed([("y", "y"), ("0", "0")]) is None
    assert controller.prefix_text == ""
    assert _feed([("y", "y"), ("b", "b")]) is None
    assert _feed([("y", "y"), ("h", "h")]) is None

    # 移至 "hello" 的 'h'：验证 yiw / yaw、y$ / y0 与方向键等价项。
    assert controller.handle_key(session, "4", "4").changed is False
    assert controller.handle_key(session, "w", "w").changed is True
    assert session.cursor_glyph is not None and session.cursor_glyph.text == "h"
    assert _feed([("y", "y"), ("i", "i"), ("w", "w")]) == "hello"
    assert _feed([("y", "y"), ("a", "a"), ("w", "w")]) == "hello "
    assert _feed([("y", "y"), ("dollar", "$")]) == "hello world."
    assert _feed([("y", "y"), ("0", "0")]) == "你好，世界！"
    assert _feed([("y", "y"), ("right", None)]) == "h"
    assert _feed([("y", "y"), ("left", None)]) == "！"
    assert _feed([("y", "y"), ("down", None)]) == "你好，世界！hello world.\n第二行丙丁"

    # 移至第 2 行：验证 yg / y2g 前缀回显、ygg、3ygg、y2gg、yG、yg+非法键复位与 Esc/超时复位。
    assert controller.handle_key(session, "2", "2").changed is False
    assert controller.handle_key(session, "G", "G").changed is True
    controller.handle_key(session, "y", "y")
    controller.handle_key(session, "g", "g")
    assert controller.prefix_text == "yg"
    assert controller.handle_key(session, "g", "g").copy_text == (
        "你好，世界！hello world.\n第二行丙丁"
    )

    controller.handle_key(session, "y", "y")
    controller.handle_key(session, "2", "2")
    controller.handle_key(session, "g", "g")
    assert controller.prefix_text == "y2g"
    assert controller.handle_key(session, "g", "g").copy_text == "第二行丙丁"

    assert _feed([("3", "3"), ("y", "y"), ("g", "g"), ("g", "g")]) == "第二行丙丁\n第三行戊己"
    assert _feed([("y", "y"), ("G", "G")]) == "第二行丙丁\n第三行戊己"

    # yg 后按非法键复位；y2 挂起时按 Esc 或超时均正确复位。
    controller.handle_key(session, "y", "y")
    controller.handle_key(session, "g", "g")
    assert controller.handle_key(session, "x", "x").copy_text is None
    assert controller.prefix_text == ""

    controller.handle_key(session, "y", "y")
    controller.handle_key(session, "2", "2")
    assert controller.prefix_text == "y2"
    esc = controller.handle_key(session, "escape")
    assert not esc.exited and controller.prefix_text == ""

    for pending_keys, expected_prefix in (
        ([("y", "y"), ("2", "2")], "y2"),
        ([("y", "y"), ("g", "g")], "yg"),
    ):
        for key, char in pending_keys:
            controller.handle_key(session, key, char)
        assert controller.prefix_text == expected_prefix
        for timer in timers.pending:
            timer.fired = True
            assert timer.callback is not None
            timer.callback()
        assert controller.prefix_text == ""


def test_yank_outcomes_include_copied_glyphs_for_cursor_and_visual_modes() -> None:
    """光标态快捷复制与可视选区 y 均应在 SelectionKeyOutcome 中携带精确 copy_glyphs。"""
    session = _make_session("<p>第一行甲乙</p><p>hello world.</p>")
    timers = ManualTimerController()
    controller = SelectionInputController(timers.schedule)

    # 光标态 yy
    controller.handle_key(session, "y", "y")
    yy_outcome = controller.handle_key(session, "y", "y")
    assert yy_outcome.copy_text == "第一行甲乙"
    assert "".join(g.text for g in yy_outcome.copy_glyphs) == "第一行甲乙"

    # 光标态 y + motion (2yl)
    controller.handle_key(session, "2", "2")
    controller.handle_key(session, "y", "y")
    yl_outcome = controller.handle_key(session, "l", "l")
    assert yl_outcome.copy_text == "第一"
    assert "".join(g.text for g in yl_outcome.copy_glyphs) == "第一"

    # 可视选区态 y
    assert controller.handle_key(session, "ctrl+v").changed is True
    assert controller.handle_key(session, "l", "l").changed is True
    visual_outcome = controller.handle_key(session, "y", "y")
    assert visual_outcome.copy_text == "第一"
    assert "".join(g.text for g in visual_outcome.copy_glyphs) == "第一"
