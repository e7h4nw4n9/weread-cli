"""交互选择测试书籍，验证本人新建划线和私密/公开想法，再按明确选择清理。"""

import argparse
import asyncio
import json
from typing import Any
from uuid import uuid4

import httpx
from cloud_probe import (
    ROOT,
    choose_book,
    choose_passage,
    gateway,
    my_thoughts,
    outcome,
    renew_for_probe,
    save_report,
)

from weread_cli.account.credentials import CredentialStore
from weread_cli.weread.client import create_web_client
from weread_cli.weread.write_client import WriteClient, matching_account
from weread_cli.weread.write_protocol import WriteContext

JOURNAL = "annotation-probe-session.json"
REPORT = "annotation-probe-report.json"


def find_review(value: Any, review_id: str) -> dict[str, Any] | None:
    """在实际回包 value 中查找带 review_id 及 content 的想法，未找到不猜嵌套层级。"""
    if isinstance(value, dict):
        if str(value.get("reviewId", "")) == review_id and isinstance(value.get("content"), str):
            return value
        for child in value.values():
            found = find_review(child, review_id)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = find_review(child, review_id)
            if found is not None:
                return found
    return None


async def cleanup(
    session: dict[str, Any], report: dict[str, Any], cookies: httpx.Cookies | None = None
) -> None:
    """清理 session 的新建标识，report 保存结果；cookies 可沿用本轮已续期的会话。"""
    credentials = CredentialStore.system().load()
    if credentials.vid != session["account_id"]:
        raise ValueError("当前账号不同于测试账号，未执行清理。")
    context = WriteContext(session["book_id"], session["chapter_uid"], 0, 0, "", "", "")
    async with create_web_client(credentials) as client:
        if cookies is not None:
            client.cookies.update(cookies)
        else:
            await renew_for_probe(client, credentials, "/web/review/delete", {})
        if not await matching_account(client, credentials.api_key):
            raise ValueError("当前读写凭据未证明属于同一账号，不执行清理。")
        writer = WriteClient(client, context)
        for review_id in list(session["review_ids"]):
            result = await writer.delete_thought(review_id)
            report.setdefault("thought_deletions", []).append(outcome(result))
            if result.status != "confirmed":
                raise ValueError("想法删除未确认，已保留清理标识；不盲目重复请求。")
            mine = await my_thoughts(credentials, context.book_id)
            if find_review(mine, review_id) is not None:
                raise ValueError("删除后仍读到测试想法，未标记清理成功。")
            session["review_ids"].remove(review_id)
            save_report(JOURNAL, session)
        if session.get("bookmark_id"):
            result = await writer.remove_highlight(session["bookmark_id"])
            report["highlight_deletion"] = outcome(result)
            if result.status != "confirmed":
                raise ValueError("划线删除未确认，已保留清理标识。")
            marks = await gateway(
                credentials, "/book/bookmarklist", bookId=context.book_id, synckey=0
            )
            if not isinstance(marks.get("updated"), list):
                raise ValueError("划线回包缺少完整列表，不能证明删除成功。")
            if any(
                str(item.get("bookmarkId")) == session["bookmark_id"] for item in marks["updated"]
            ):
                raise ValueError("删除后仍读到测试划线，未标记清理成功。")
            session["bookmark_id"] = None
            save_report(JOURNAL, session)
    session["cleaned"] = not session.get("pending_create")
    report["cleanup_confirmed"] = session["cleaned"]
    save_report(JOURNAL, session)


async def verify(cleanup_only: bool) -> None:
    """cleanup_only 只处理已有清理标识，默认先展示测试内容并要求选择测试书籍。"""
    journal = ROOT / JOURNAL
    report: dict[str, Any] = {}
    session: dict[str, Any] | None = None
    if journal.exists():
        session = json.loads(journal.read_text())
        if not session.get("cleaned") and not cleanup_only:
            raise ValueError("已有未清理测试，请先使用 --cleanup；不要覆盖清理标识。")
    if cleanup_only:
        if session is None:
            raise ValueError("没有本次测试的清理标识。")
        existing = ROOT / REPORT
        report = json.loads(existing.read_text()) if existing.exists() else {}
        try:
            if input("仅删除本次验证已记录的新建划线和想法，输入 DELETE 确认：") == "DELETE":
                await cleanup(session, report)
        finally:
            save_report(REPORT, report)
        return

    book = await choose_book()
    marks = await gateway(
        book.credentials, "/book/bookmarklist", bookId=book.context.book_id, synckey=0
    )
    if not isinstance(marks.get("updated"), list):
        raise ValueError("未取得本人完整划线列表，不猜测可用测试范围。")
    ranges = [
        item["range"]
        for item in marks.get("updated", [])
        if str(item.get("chapterUid")) == book.context.chapter_uid and item.get("range")
    ]
    value, passage, _ = choose_passage(book, ranges)
    marker = "WR-TUI 协议验证 " + uuid4().hex[:12]
    print(f"测试原文：{passage}\n将新建一条划线、一条私密想法、一条公开想法。")
    print(f"想法内容：{marker}（协议测试，随后删除）")
    print("会修改本人微信读书账号。默认不清理既有批注，不上传进度或时长。")
    if input("同意上述新建测试操作，输入 WRITE：") != "WRITE":
        print("已取消，未写入云端。")
        return
    session = {
        "account_id": book.credentials.vid,
        "book_id": book.context.book_id,
        "chapter_uid": book.context.chapter_uid,
        "range": value,
        "marker": marker,
        "bookmark_id": None,
        "review_ids": [],
        "cleaned": False,
    }
    save_report(JOURNAL, session)
    try:
        async with book.web_client() as client:
            writer = WriteClient(client, book.context)
            # 发送前落盘，进程在回执前中断也必须保留待确认的创建意图。
            session["pending_create"] = "highlight"
            save_report(JOURNAL, session)
            result = await writer.add_highlight(value, passage)
            report["highlight_creation"] = outcome(result)
            if result.status != "confirmed":
                if result.status != "unknown":
                    session.pop("pending_create")
                raise ValueError("划线创建未确认，请保留诊断，不重复创建。")
            session["bookmark_id"] = str(result.data["bookmarkId"])
            session.pop("pending_create")
            save_report(JOURNAL, session)
            marks = await gateway(
                book.credentials, "/book/bookmarklist", bookId=book.context.book_id, synckey=0
            )
            match = next(
                (
                    item
                    for item in marks.get("updated", [])
                    if str(item.get("bookmarkId")) == session["bookmark_id"]
                ),
                None,
            )
            report["highlight_readback"] = {
                "found": match is not None,
                "range_matches": bool(match and match.get("range") == value),
                "text_matches": bool(match and match.get("markText") == passage),
            }
            for private in (True, False):
                session["pending_create"] = "private_thought" if private else "public_thought"
                save_report(JOURNAL, session)
                result = await writer.add_thought(
                    value, passage, marker + "（协议测试，随后删除）", private=private
                )
                label = "private" if private else "public"
                report[label + "_creation"] = outcome(result)
                if result.status != "confirmed":
                    if result.status != "unknown":
                        session.pop("pending_create")
                    raise ValueError("想法创建未确认，请保留诊断，不重复创建。")
                review_id = str(result.data["reviewId"])
                session["review_ids"].append(review_id)
                session.pop("pending_create")
                save_report(JOURNAL, session)
                response = await client.get(
                    "/web/review/single",
                    params={"reviewId": review_id},
                    headers={"Referer": writer.referer},
                )
                response.raise_for_status()
                record = find_review(response.json(), review_id)
                report[label + "_readback"] = {
                    "found": record is not None,
                    "range_matches": bool(record and record.get("range") == value),
                    "abstract_matches": bool(record and record.get("abstract") == passage),
                    "content_matches": bool(
                        record and record.get("content") == marker + "（协议测试，随后删除）"
                    ),
                    "visibility": record.get("isPrivate") if record else None,
                    "record_fields": sorted(record) if record else [],
                }
            cookies = httpx.Cookies(client.cookies)
        print("写入与读回已执行，请在官方 App 检查新增划线及两条想法的范围和可见性。")
        if input("删除本次新建的测试记录，输入 DELETE；保留则直接回车：") == "DELETE":
            await cleanup(session, report, cookies)
    finally:
        # 明确拒绝且没有新建标识或待确认请求时，没有需要删除的测试记录。
        session["cleaned"] = (
            not session.get("pending_create")
            and not session.get("bookmark_id")
            and not session["review_ids"]
        )
        save_report(JOURNAL, session)
        save_report(REPORT, report)
        print(f"诊断已保存：{ROOT / REPORT}。清理标识单独保留，不含凭据或私人正文。")


def main() -> None:
    """解析显式清理选项，失败后保留结果并停止，不自动重试写入。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cleanup", action="store_true", help="仅清理本次验证已记录的新建内容")
    args = parser.parse_args()
    try:
        asyncio.run(verify(args.cleanup))
    except (httpx.HTTPError, ValueError, KeyError, EOFError, KeyboardInterrupt) as error:
        reason = (
            str(error)
            if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError)
            else type(error).__name__
        )
        parser.exit(1, f"验证已停止：{reason}。请保留诊断；未自动重试写入。\n")


if __name__ == "__main__":
    main()
