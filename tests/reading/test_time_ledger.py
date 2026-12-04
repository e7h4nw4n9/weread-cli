"""书籍级连续时长账本：整数秒冻结、小数余量滚存、失败滚回与离线桶隔离。"""

import pytest

from weread_cli.reading.time_ledger import BookTimeLedger


def test_online_integer_freeze_rolls_fractional_remainder_across_chapters() -> None:
    """每次在线上报仅冻结整数秒，不足 1 秒的小数余量留在活跃在线桶滚入下轮。"""
    ledger = BookTimeLedger("reader", "book-1")
    first_id = ledger.online_interval_id

    # 跨两章累计 60.75 秒：冻结 60 秒整数上报，余量 0.75 秒留在新活跃区间
    ledger.absorb(25.4, offline=False, chapter_uid="c1", anchor="a1")
    ledger.absorb(60.75, offline=False, chapter_uid="c2", anchor="a2")
    frozen1 = ledger.freeze_online(chapter_uid="c2", anchor="a2")
    assert frozen1 is not None
    assert (
        frozen1.interval_id,
        frozen1.chapter_uid,
        frozen1.anchor,
        frozen1.seconds,
        frozen1.status,
    ) == (
        first_id,
        "c2",
        "a2",
        60.0,
        "current",
    )
    assert ledger.online_interval_id != first_id
    assert ledger.online_seconds == pytest.approx(0.75)
    # 尚不足 1 秒时不产生新的冻结区间，也不轮换活跃标识
    second_id = ledger.online_interval_id
    assert ledger.freeze_online(chapter_uid="c2", anchor="a2") is None
    assert ledger.online_interval_id == second_id

    # 再读 59.25 秒，与 0.75 秒余量恰好凑满 60.0 秒整数
    ledger.absorb(120.0, offline=False, chapter_uid="c3", anchor="a3")
    frozen2 = ledger.freeze_online(chapter_uid="c3", anchor="a3")
    assert frozen2 is not None
    assert frozen2.interval_id == second_id
    assert frozen2.seconds == 60.0
    assert frozen2.chapter_uid == "c3"
    assert ledger.online_seconds == pytest.approx(0.0)


def test_offline_bucket_isolated_from_online_and_rollback_preserves_separation() -> None:
    """离线降级阅读独立记入 local 桶绝不混入在线桶，发送前失败滚回只回到在线桶。"""
    ledger = BookTimeLedger("reader", "book-1")

    # 1. 在线读 35.4 秒 -> 切入离线章读 80.2 秒 -> 再回在线章读 25.0 秒
    ledger.absorb(35.4, offline=False, chapter_uid="c1", anchor="a1")
    ledger.absorb(115.6, offline=True, chapter_uid="c2", anchor="a2")
    assert ledger.online_seconds == pytest.approx(35.4)
    assert ledger.offline_seconds == pytest.approx(80.2)
    ledger.absorb(140.6, offline=False, chapter_uid="c3", anchor="a3")
    assert ledger.online_seconds == pytest.approx(60.4)
    assert ledger.offline_seconds == pytest.approx(80.2)

    # 2. 检查点分别输出独立的 current 与 local 区间，各自保留本桶章节与锚点
    checkpoints = ledger.pending_checkpoints()
    assert [(item.chapter_uid, item.anchor, item.status) for item in checkpoints] == [
        ("c3", "a3", "current"),
        ("c2", "a2", "local"),
    ]
    assert [item.seconds for item in checkpoints] == [pytest.approx(60.4), pytest.approx(80.2)]

    # 3. 在线冻结仅冻结纯在线的 60 秒，绝不混入 80.2 秒离线时长
    frozen = ledger.freeze_online(chapter_uid="c3", anchor="a3")
    assert frozen is not None and frozen.seconds == 60.0
    assert ledger.online_seconds == pytest.approx(0.4)
    assert ledger.offline_seconds == pytest.approx(80.2)

    # 4. 在途期间继续读离线 5 秒与在线 3.1 秒，随后前次 60 秒发送前失败滚回
    ledger.absorb(145.6, offline=True, chapter_uid="c2", anchor="a2-later")
    ledger.absorb(148.7, offline=False, chapter_uid="c3", anchor="a3-later")
    ledger.rollback_online(60.0)
    assert ledger.online_seconds == pytest.approx(63.5)
    assert ledger.offline_seconds == pytest.approx(85.2)

    # 5. freeze_local 将剩余所有小数秒与离线秒全部冻结为 local 并归零，各自保留本桶章节与锚点
    local_frozen = ledger.freeze_local(chapter_uid="c9", anchor="fallback-ignored")
    assert [(item.chapter_uid, item.anchor, item.status) for item in local_frozen] == [
        ("c3", "a3-later", "local"),
        ("c2", "a2-later", "local"),
    ]
    assert sum(item.seconds for item in local_frozen) == pytest.approx(148.7)
    assert ledger.online_seconds == 0.0
    assert ledger.offline_seconds == 0.0
