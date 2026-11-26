"""可控单调时间验证有效阅读边界，无须真实等待。"""

from weread_tui.reading.reading_clock import ReadingClock


class ControlledTime:
    """只由测试推进的单调秒数。"""

    def __init__(self) -> None:
        """从零秒开始。"""
        self.seconds = 0.0

    def __call__(self) -> float:
        """提供当前秒数。"""
        return self.seconds


def test_text_idle_focus_and_fractional_seconds() -> None:
    """加载及失焦不计时，文字按可见内容量截止并保留余量。"""
    now = ControlledTime()
    clock = ReadingClock(now)
    now.seconds = 200
    clock.frame(601, False)
    now.seconds = 200.25
    assert clock.advance() == 0.25
    clock.focus(False)
    now.seconds = 210.5
    clock.focus(True)
    now.seconds = 400
    assert clock.advance() == 110.75  # 121秒窗口扣除10.25秒失焦。
    assert clock.reason == "空闲"
    clock.activity()
    now.seconds = 400.5
    assert clock.advance() == 111.25


def test_real_images_placeholder_and_reflow() -> None:
    """纯图片120秒，缺图与重排均暂停，重排本身不刷新活动。"""
    now = ControlledTime()
    clock = ReadingClock(now)
    clock.frame(0, False)
    now.seconds = 20
    assert clock.advance() == 0
    clock.frame(0, True)
    now.seconds = 150
    assert clock.advance() == 120
    clock.activity()
    now.seconds = 151
    clock.pause("重排")
    now.seconds = 160
    assert clock.advance() == 121
    assert clock.reason == "重排"
    clock.frame(0, True)
    now.seconds = 161
    assert clock.advance() == 122


def test_catalogue_activity_retains_previous_content_threshold() -> None:
    """目录活动延续打开前内容量，空闲后阅读操作恢复。"""
    now = ControlledTime()
    clock = ReadingClock(now)
    clock.frame(900, False)
    now.seconds = 170
    clock.activity()
    now.seconds = 340
    assert clock.advance() == 340
    now.seconds = 400
    assert clock.advance() == 350
    clock.activity()
    now.seconds = 401
    assert clock.advance() == 351
