"""官网报文与手算坐标向量，不使用被测函数生成预期值。"""

import pytest

from weread_tui.weread.chapter_protocol import signature
from weread_tui.weread.write_protocol import WriteContext
from weread_tui.weread.write_protocol import annotation_range
from weread_tui.weread.write_protocol import enter_payload
from weread_tui.weread.write_protocol import reading_payload
from weread_tui.weread.write_protocol import web_app_id


def test_app_id_matches_hand_calculated_ascii_hash() -> None:
    """A、空格、B 的 131 进制散列为 1119723，两个词长度均为 1。"""
    assert web_app_id("A B") == "wb11h1119723"


def test_range_uses_raw_utf16_start_and_rendered_last_object_length() -> None:
    """实体末端使用渲染文字长度，不把完整实体源码长度加到终点。"""
    source = "\ufeff<p>甲😀&amp;锚</p>"
    assert annotation_range(source, 4, 5, "😀") == "4-7"
    assert annotation_range(source, 6, 6, "&") == "7-8"
    assert annotation_range(source, 4, 11, "锚") == "4-13"


def test_enter_and_timed_report_keep_distinct_wire_fields() -> None:
    """位置报告无计时字段；计时签名的固定 SHA-256 向量由标准摘要工具独立确认。"""
    context = WriteContext("1", "2", 1, 7, "page-ps", "page-pc", "synthetic-token")
    entered = enter_payload(context, 12, 3, 1700000000)
    assert not {"rt", "ts", "rn", "sg"} & entered.keys()
    timed = reading_payload(context, 12, 3, 60, 1700000000123, 123)
    assert (timed["ct"], timed["ts"], timed["rt"], timed["rn"]) == (1700000000, 1700000000123, 60, 123)
    assert timed["sg"] == "9ddb4ad59b61d2e58f565490c095591fcca91142a9cb1cc757ec76c71b712d78"
    assert entered["ps"] == timed["ps"] == "page-ps"
    assert entered["pc"] == timed["pc"] == "page-pc"
    assert "page-ps" not in repr(context) and "synthetic-token" not in repr(context)


def test_missing_live_token_does_not_use_reference_client_default() -> None:
    """未从实际官网会话取得 token 时，不猜测参考客户端的硬编码值。"""
    context = WriteContext("1", "2", 1, 7, "page-ps", "page-pc", "")
    with pytest.raises(ValueError, match="token"):
        reading_payload(context, 12, 3, 60, 1700000000123, 123)


def test_web_signature_uses_encode_uri_component_punctuation() -> None:
    """官网 ! 不转义；sm=! 的两轮移位异或由字符码手算确认。"""
    assert signature({"sm": "!"}, safe="-_.!~*'()") == "2a0a2a3a"


def test_native_zero_pc_is_preserved_in_position_and_time_reports() -> None:
    """pc 数值零是官网状态的一种实际类型，不转成字符串或替换成当前时间编码。"""
    context = WriteContext("1", "2", 1, 7, "page-ps", 0, "page-token")
    for payload in (enter_payload(context, 12, 3, 1700000000),
                    reading_payload(context, 12, 3, 60, 1700000000123, 123)):
        assert payload["pc"] == 0 and type(payload["pc"]) is int
