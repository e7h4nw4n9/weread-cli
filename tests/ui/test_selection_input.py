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
