"""以真实阅读时间验证位置、时长与历史报告重放，不伪造秒数或自动重试。"""

import argparse
import asyncio
import json
from secrets import randbelow
from time import monotonic, time
from typing import Any
from uuid import uuid4

import httpx
from cloud_probe import (
    ROOT,
    ProbeBook,
    choose_book,
    choose_passage,
    gateway,
    load_write_context,
    outcome,
    save_report,
)

from weread_tui.reading.source_positions import prepare_document
from weread_tui.weread.write_client import WriteClient
from weread_tui.weread.write_protocol import enter_payload, reading_payload

JOURNAL = "reading-probe-session.json"
REPORT = "reading-probe-report.json"


async def cloud_position(book: ProbeBook) -> dict[str, Any]:
    """只读获取 book 的实际云端位置，私人摘要仅留内存。"""
    data = await gateway(book.credentials, "/book/getprogress", bookId=book.context.book_id)
    if str(data.get("bookId", "")) != book.context.book_id:
        raise ValueError("云端返回了其他书籍的位置。")
    position: dict[str, Any] = data["book"]
    return position


async def total_read_time(book: ProbeBook) -> int:
    """读取 book 所属账号总时长，官方单位为秒；不是单本书的即时计费保证。"""
    data = await gateway(book.credentials, "/readdata/detail", mode="overall", baseTime=0)
    value = data.get("totalReadTime")
    if type(value) is not int:
        raise ValueError("统计接口未返回数值总时长，不猜测其他字段。")
    return value


async def observe(
    book: ProbeBook,
    offset: int,
    session: dict[str, Any],
    chapter_uid: str | None = None,
    allowed_offsets: tuple[int, ...] = (),
) -> dict[str, Any]:
    """核对 book 的 offset/chapter_uid（默认测试章）；session 仅信任本次已发送位置，allowed_offsets 附加已发目标。"""
    position = await cloud_position(book)
    fingerprint = {
        key: position.get(key) for key in ("chapterUid", "chapterOffset", "progress", "updateTime")
    }
    matches_chapter = str(position.get("chapterUid")) == (chapter_uid or book.context.chapter_uid)
    session["last_observed_position"] = fingerprint
    session["restore_allowed"] = matches_chapter and position.get("chapterOffset") in (
        offset,
        *allowed_offsets,
    )
    if session["restore_allowed"]:
        session["last_position"] = fingerprint
    save_report(JOURNAL, session)
    return {
        "chapter_matches": matches_chapter,
        "restore_allowed": session["restore_allowed"],
        "offset_matches": position.get("chapterOffset") == offset,
        "update_time": position.get("updateTime"),
        "total_read_seconds": await total_read_time(book),
    }


async def actual_reading(book: ProbeBook, seconds: int) -> int:
    """显示 book 的阅读内容，实际等待 seconds 秒，并由用户确认确实在阅读。"""
    prepared = prepare_document(book.document.source, book.document.format)
    text = "\n".join(run.text for key, run in prepared.runs.items() if not key.startswith("i"))
    print("请实际阅读以下内容；不阅读时按 Ctrl+C 停止，不上传这段时长。")
    print(text[:1800])
    started = monotonic()
    for remaining in range(seconds, 0, -10):
        print(f"本段还需实际阅读 {remaining} 秒…", flush=True)
        await asyncio.sleep(min(10, remaining))
    measured = min(seconds, int(monotonic() - started))
    if input("已实际阅读本段内容，输入 READ 确认；其他输入取消上传：") != "READ":
        raise ValueError("用户未确认实际阅读，不上传本段时长。")
    return measured


async def restore(
    book: ProbeBook, writer: WriteClient, session: dict[str, Any], report: dict[str, Any]
) -> None:
    """按用户明确选择恢复 session 的原位置值；服务端原时间戳和摘要无法恢复。"""
    if session["account_id"] != book.credentials.vid or session["book_id"] != book.context.book_id:
        raise ValueError("所选账号或书籍与测试记录不同，未恢复位置。")
    if not session.get("restore_allowed"):
        raise ValueError(
            "上次写入的读回未确认属于本次目标，不能自动恢复；可选择 KEEP 保留当前云端位置。"
        )
    current = await cloud_position(book)
    if type(current.get("updateTime")) is not int:
        raise ValueError("云端更新时间缺失，不能证明仍属于本次测试状态，不覆盖位置。")
    fingerprint = {
        key: current.get(key) for key in ("chapterUid", "chapterOffset", "progress", "updateTime")
    }
    if not session.get("last_position") or fingerprint != session["last_position"]:
        raise ValueError(
            "云端位置已在最后一次测试核对后发生变化，未覆盖新的阅读位置，请在官方 App 处理。"
        )
    original = session["original"]
    original_uid = str(original["chapterUid"])
    if original_uid != writer.context.chapter_uid:
        context = await load_write_context(
            writer.client, book.context.book_id, original_uid, False, {}
        )
        writer = WriteClient(writer.client, context)
        latest = await cloud_position(book)
        if {key: latest.get(key) for key in fingerprint} != fingerprint:
            raise ValueError("准备原章节期间云端位置发生变化，未覆盖新的阅读位置。")
    begin_position_write(session)
    result = await writer.write_position(
        enter_payload(writer.context, original["chapterOffset"], original["progress"], int(time()))
    )
    report["restore_write"] = outcome(result)
    report["restore_readback"] = await observe(
        book, original["chapterOffset"], session, original_uid
    )
    session["restored"] = bool(
        report["restore_readback"]["chapter_matches"]
        and report["restore_readback"]["offset_matches"]
    )
    save_report(JOURNAL, session)


def begin_position_write(session: dict[str, Any]) -> None:
    """发送前将 session 标记未确认，避免中断后凭上一次读回覆盖未知位置。"""
    session["restore_allowed"] = False
    save_report(JOURNAL, session)


def keep_current_position(session: dict[str, Any], report: dict[str, Any]) -> None:
    """按用户选择保留当前云端位置，将 session/report 原样归档，不发送任何网络请求。"""
    archive = f"reading-probe-archive-{uuid4().hex[:12]}.json"
    save_report(
        archive, {"session": session, "report": report, "closure": "user_kept_current_position"}
    )
    session["closed_without_restore"] = True
    session["archive_file"] = archive
    save_report(JOURNAL, session)
    print(f"旧实验已归档：{ROOT / archive}；未恢复或修改云端位置。")


async def verify(restore_only: bool) -> None:
    """restore_only 恢复既有测试位置，默认交互验证并保存无正文诊断。"""
    journal = ROOT / JOURNAL
    session: dict[str, Any] | None = json.loads(journal.read_text()) if journal.exists() else None
    if (
        session
        and not session.get("restored")
        and not session.get("closed_without_restore")
        and not restore_only
    ):
        print("上次实验尚未恢复。可以保留当前云端进度并归档旧实验；不会回退到上次位置。")
        if (
            input("输入 KEEP 保留当前进度并继续新实验；其他输入取消（恢复仍可使用 --restore）：")
            != "KEEP"
        ):
            return
        existing = ROOT / REPORT
        keep_current_position(
            session, json.loads(existing.read_text()) if existing.exists() else {}
        )
    book = await choose_book(
        require_timing_token=not restore_only,
        target_path="/web/book/read",
        select_chapter=not restore_only,
    )
    report: dict[str, Any] = {}
    if restore_only:
        if session is None:
            raise ValueError("没有可恢复的测试记录。")
        existing = ROOT / REPORT
        report = json.loads(existing.read_text()) if existing.exists() else {}
        try:
            async with book.web_client() as client:
                if input("恢复测试前的位置值（不恢复原时间戳或摘要），输入 RESTORE：") == "RESTORE":
                    await restore(book, WriteClient(client, book.context), session, report)
        finally:
            save_report(REPORT, report)
        return

    value, _, _ = choose_passage(book, [])
    earlier, later = map(int, value.split("-"))
    original = book.original
    if type(original.get("progress")) is not int:
        raise ValueError("云端未提供整数阅读百分比，未写入猜测进度。")
    percentage = original["progress"]
    print("将暂时改变本书云端章节和章内位置，验证零时长位置报告、真实阅读 60 秒后的历史时长报告。")
    print("可再实际阅读 60 秒后重复同一报文以检查重复处理；不凭空生成额外阅读秒数。")
    print(
        "请关闭其他阅读客户端。本测试使用原百分比，只验证章内坐标；结束可恢复位置值，无法恢复原时间戳和摘要。"
    )
    if input("同意这些具体测试，输入 WRITE：") != "WRITE":
        print("已取消，未写入云端。")
        return
    session = {
        "account_id": book.credentials.vid,
        "book_id": book.context.book_id,
        "original": {key: original[key] for key in ("chapterUid", "chapterOffset", "progress")},
        "restored": False,
    }
    save_report(JOURNAL, session)
    try:
        report["baseline_seconds"] = await total_read_time(book)
        async with book.web_client() as client:
            writer = WriteClient(client, book.context)
            begin_position_write(session)
            result = await writer.write_position(
                enter_payload(book.context, earlier, percentage, int(time()))
            )
            report["position_only_write"] = {**outcome(result), "sent_offset": earlier}
            report["position_only_readback"] = await observe(book, earlier, session)
            if not (
                report["position_only_readback"]["chapter_matches"]
                and report["position_only_readback"]["offset_matches"]
            ):
                raise ValueError("位置读回未匹配，不继续时长写入。")
            seconds = await actual_reading(book, 60)
            captured_ms = int(time() * 1000)
            payload = reading_payload(
                book.context, earlier, percentage, seconds, captured_ms, randbelow(1000)
            )
            # 先完成真实阅读，再建立较新位置 B，最后发送位置 A 的历史报告。
            await asyncio.sleep(1.1)
            begin_position_write(session)
            result = await writer.write_position(
                enter_payload(book.context, later, percentage, int(time()))
            )
            report["newer_position_write"] = {**outcome(result), "sent_offset": later}
            report["newer_position_readback"] = await observe(book, later, session)
            if not (
                report["newer_position_readback"]["chapter_matches"]
                and report["newer_position_readback"]["offset_matches"]
            ):
                raise ValueError("较新位置读回未匹配，不继续历史报告。")
            begin_position_write(session)
            result = await writer.write_position(payload)
            report["historical_time_write"] = outcome(result)
            report["actual_seconds_sent"] = seconds
            report["historical_time_readback"] = await observe(
                book, later, session, allowed_offsets=(earlier,)
            )
            if not report["historical_time_readback"]["offset_matches"]:
                print("历史时长报告后位置未保持在较新目标；不能使用旧报文做无位置副作用的补传。")
            if result.status == "unknown":
                print("时长写入结果待确认，不重发；请用官方 App 检查统计。")
            elif (
                result.status == "confirmed"
                and input("再真实阅读一段后重放同一报文，输入 REPEAT；跳过则回车：") == "REPEAT"
            ):
                await actual_reading(book, seconds)
                begin_position_write(session)
                result = await writer.write_position(payload)
                report["duplicate_write"] = outcome(result)
                report["duplicate_readback"] = await observe(
                    book, later, session, allowed_offsets=(earlier,)
                )
                report["additional_actual_seconds_before_replay"] = seconds
                print("重复报文结果已记录；成功回执不能证明去重，累计统计也可能延迟更新。")
            choice = input(
                "恢复测试前的位置值（不恢复原时间戳或摘要），输入 RESTORE；保留当前位置则回车："
            )
            if choice == "RESTORE":
                await restore(book, writer, session, report)
            elif choice == "":
                keep_current_position(session, report)
            else:
                raise ValueError("未识别结束操作，记录仍保留，可稍后恢复或选择 KEEP。")
    finally:
        save_report(JOURNAL, session)
        save_report(REPORT, report)
        print(f"已保存诊断：{ROOT / REPORT}。未保存正文、摘要或凭据。")


def main() -> None:
    """提供帮助及显式恢复命令；中断保留诊断，不自动重试任何写入。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restore", action="store_true", help="仅恢复本次测试记录的原位置值")
    args = parser.parse_args()
    try:
        asyncio.run(verify(args.restore))
    except (httpx.HTTPError, ValueError, KeyError, EOFError, KeyboardInterrupt) as error:
        reason = (
            str(error)
            if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError)
            else type(error).__name__
        )
        parser.exit(1, f"验证已停止：{reason}。请保留诊断，未自动重试。\n")


if __name__ == "__main__":
    main()
