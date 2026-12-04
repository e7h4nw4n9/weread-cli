"""可控单调时间验证有效阅读边界，无须真实等待。"""

from weread_cli.reading.reading_clock import ReadingClock


class ControlledTime:
    """只由测试推进的单调秒数。"""

    def __init__(self) -> None:
        """从零秒开始。"""
        self.seconds = 0.0

    def __call__(self) -> float:
        """提供当前秒数。"""
        return self.seconds


def test_text_idle_focus_and_fractional_seconds() -> None:
    """默认阈值300秒，加载及失焦不计时，重新获焦不刷新活动，文字按可见内容量截止并保留余量。"""
    now = ControlledTime()
    clock = ReadingClock(now)
    assert clock.threshold == 300
    now.seconds = 200
    # 1500 字以内维持下限 300 秒；1501 字按 ceil(1501 / 5) = 301 秒换算。
    clock.frame(1500, False)
    assert clock.threshold == 300
    clock.frame(1501, False)
    assert clock.threshold == 301
    now.seconds = 200.25
    assert clock.advance() == 0.25
    clock.focus(False)
    now.seconds = 210.5
    clock.focus(True)
    # 200 + 301 = 501 处进入空闲；重新获焦不刷新 active_at。
    now.seconds = 600
    assert clock.advance() == 290.75  # 301秒窗口扣除10.25秒失焦。
    assert clock.reason == "空闲"
    clock.activity()
    now.seconds = 600.5
    assert clock.advance() == 291.25


def test_real_images_placeholder_and_reflow() -> None:
    """纯图片600秒，缺图与加载/重排/离书均暂停，重排本身不刷新活动。"""
    now = ControlledTime()
    clock = ReadingClock(now)
    clock.frame(0, False)
    assert clock.threshold == 600
    now.seconds = 20
    assert clock.advance() == 0
    assert clock.reason == "不可读"
    clock.frame(0, True)
    now.seconds = 650
    assert clock.advance() == 600
    assert clock.reason == "空闲"
    clock.activity()
    now.seconds = 651
    clock.pause("重排")
    now.seconds = 660
    assert clock.advance() == 601
    assert clock.reason == "重排"
    clock.frame(0, True)
    now.seconds = 661
    assert clock.advance() == 602
    clock.pause("离书")
    now.seconds = 670
    assert clock.advance() == 602
    assert clock.reason == "离书"


def test_catalogue_activity_retains_previous_content_threshold() -> None:
    """目录活动延续打开前内容量（超1500字按每秒5字），空闲后阅读操作恢复。"""
    now = ControlledTime()
    clock = ReadingClock(now)
    clock.frame(2000, False)  # ceil(2000 / 5) = 400 秒
    assert clock.threshold == 400
    now.seconds = 390
    clock.activity()
    now.seconds = 780
    assert clock.advance() == 780
    now.seconds = 850
    assert clock.advance() == 790
    assert clock.reason == "空闲"
    clock.activity()
    now.seconds = 851
    assert clock.advance() == 791
