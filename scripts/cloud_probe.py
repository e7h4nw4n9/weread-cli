"""真实验证共用的只读准备与无正文诊断，只有用户选书后才建立测试上下文。"""

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any
from time import time

import httpx

from weread_tui.account import GATEWAY, SKILL_VERSION, create_web_client
from weread_tui.chapter_protocol import encode_id
from weread_tui.credentials import Credentials, CredentialStore
from weread_tui.models import ChapterDocument
from weread_tui.provider import WereadProvider
from weread_tui.source_positions import prepare_document
from weread_tui.web_reader import check_response, reader_state
from weread_tui.write_protocol import WriteContext, annotation_range
from weread_tui.write_client import WriteResult, matching_account, renew_session

ROOT = Path(__file__).resolve().parents[1] / ".scratch/weread-tui-interaction"


def outcome(result: WriteResult) -> dict[str, Any]:
    """只保存 result 的类别、状态码、错误码及字段名，不保存正文或私密响应。"""
    return {"status": result.status, "http_status": result.http_status,
            "error_code": result.data.get("errCode", result.data.get("errcode")),
            "response_fields": sorted(result.data)}


async def gateway(credentials: Credentials, api: str, **parameters: Any) -> dict[str, Any]:
    """使用 credentials 只读调用 api；parameters 保持官方规定的顶层字段。"""
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(GATEWAY, headers={"Authorization": f"Bearer {credentials.api_key}"},
            json={"api_name": api, "skill_version": SKILL_VERSION, **parameters})
        response.raise_for_status()
        data: dict[str, Any] = response.json()
    if data.get("errcode", data.get("errCode", 0)):
        raise ValueError(f"只读接口 {api} 返回错误码 {data.get('errcode', data.get('errCode'))}")
    return data


def save_report(name: str, data: dict[str, Any]) -> None:
    """将不含凭据或私人正文的 data 保存为 name，诊断与清理标识分开存放。"""
    ROOT.mkdir(parents=True, exist_ok=True)
    temporary = ROOT / (name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(ROOT / name)


@dataclass
class ProbeBook:
    """credentials/context/source 只在内存中，禁止直接序列化本对象。"""

    credentials: Credentials
    context: WriteContext
    document: ChapterDocument
    original: dict[str, Any]
    session_cookies: httpx.Cookies = field(repr=False)

    def web_client(self) -> httpx.AsyncClient:
        """复用准备阶段更新后的 Cookie，不从旧凭据丢弃正常续期结果。"""
        client = create_web_client(self.credentials)
        client.cookies.update(self.session_cookies)
        return client


async def renew_for_probe(client: httpx.AsyncClient, credentials: Credentials, target_path: str,
                          diagnostic: dict[str, Any]) -> None:
    """为 target_path 单次续期并核对 credentials 所属账号，diagnostic 仅保存回执结构。"""
    diagnostic["stage"] = "session_renewal"
    save_report("context-preflight-report.json", diagnostic)
    before = {(cookie.name, cookie.domain, cookie.path): cookie.value for cookie in client.cookies.jar}
    data = await renew_session(client, target_path)
    changed = sorted({cookie.name for cookie in client.cookies.jar
                      if before.get((cookie.name, cookie.domain, cookie.path)) != cookie.value})
    code = data.get("errCode", data.get("errcode"))
    diagnostic["renewal"] = {"response_fields": sorted(data), "success": data.get("succ") == 1,
        "error_code": code if isinstance(code, int) else None, "changed_cookie_names": changed}
    save_report("context-preflight-report.json", diagnostic)
    if data.get("succ") != 1 or code:
        raise ValueError("官网会话续期未确认，请在官方网页正常扫码登录/完成验证；已保留诊断，不进行业务写入。")
    if not await matching_account(client, credentials.api_key):
        raise ValueError("续期后未证明读写账号一致，请重新扫码；不进行业务写入。")


def field_shape(value: object) -> dict[str, str | bool]:
    """仅记录 value 的类型、空值与数值零特征，不记录实际令牌。"""
    return {"type": type(value).__name__, "empty": value is None or value == "",
            "integer_zero": type(value) is int and value == 0}


async def load_write_context(client: httpx.AsyncClient, book_id: str, chapter_uid: str,
                             require_timing_token: bool, diagnostic: dict[str, Any]) -> WriteContext:
    """用 client 读取 book_id/chapter_uid 的实际上下文；require_timing_token 控制计时检查，diagnostic 仅存结构。"""
    path = f"/web/reader/{encode_id(book_id)}k{encode_id(chapter_uid)}"
    response = await client.get(path)
    check_response(response)
    state = reader_state(response.text, book_id, chapter_uid)
    ps, pc = state.get("psvts"), state.get("pclts")
    token = state.get("token")
    diagnostic.update(stage="reader_context", psvts=field_shape(ps), pclts=field_shape(pc), page_token=field_shape(token))
    save_report("context-preflight-report.json", diagnostic)
    if require_timing_token and not token:
        config = await client.get("/web/getConfig", headers={"Referer": "https://weread.qq.com" + path})
        diagnostic["config_http_status"] = config.status_code
        save_report("context-preflight-report.json", diagnostic)
        check_response(config)
        data = config.json()
        diagnostic["config_fields"] = sorted(data) if isinstance(data, dict) else []
        token = data.get("token") if isinstance(data, dict) else None
        diagnostic["config_token"] = field_shape(token)
        save_report("context-preflight-report.json", diagnostic)
    version, chapter_idx = state["bookInfo"].get("version"), state["currentChapter"].get("chapterIdx")
    if not isinstance(version, int) or not isinstance(chapter_idx, int):
        raise ValueError("阅读页未提供数值书籍版本或章节序号，不猜测其值。")
    if require_timing_token and not (isinstance(token, str) and token):
        raise ValueError("官网未返回非空计时 token；字段结构已保存到 context-preflight-report.json，未开始写入。")
    # 官网客户端 created 会覆盖 SSR 的 pclts 初值，以本次打开阅读页的 Unix 秒数编码。
    client_timestamp = encode_id(str(int(time())))
    diagnostic["client_clock_initialized"] = True
    save_report("context-preflight-report.json", diagnostic)
    return WriteContext(book_id, chapter_uid, chapter_idx, version, state["psvts"],
                        client_timestamp, token if isinstance(token, str) else "")


async def choose_book(*, require_timing_token: bool = False,
                      target_path: str = "/web/book/addBookmark", select_chapter: bool = False) -> ProbeBook:
    """选取本人书籍；select_chapter 允许另选正文，target_path 指定续期目标，require_timing_token 控制计时检查。"""
    credentials = CredentialStore.system().load()
    if not (credentials.vid and credentials.skey and credentials.api_key):
        raise ValueError("请先运行 weread 完成扫码和 API Key 配置。")
    async with create_web_client(credentials) as client:
        if not await matching_account(client, credentials.api_key):
            raise ValueError("网页会话与 API Key 未证明属于同一账号，请重新扫码后验证，不写入云端。")
    provider = WereadProvider(credentials)
    books = [book for book in await provider.get_bookshelf() if book.kind == "book"]
    for index, book in enumerate(books, 1):
        print(f"{index}. {book.title}")
    selected = int(input("请选择本人授权用于协议验证的书籍序号："))
    if not 1 <= selected <= len(books):
        raise ValueError("书籍序号无效。")
    book = books[selected - 1]
    progress = await gateway(credentials, "/book/getprogress", bookId=book.book_id)
    if str(progress.get("bookId", "")) != book.book_id:
        raise ValueError("云端位置不属于所选书籍。")
    original = progress.get("book")
    if not isinstance(original, dict) or not isinstance(original.get("chapterOffset"), int):
        raise ValueError("请选择已有云端阅读位置的书籍，以便核对和恢复测试前位置。")
    chapters = await provider.get_chapters(book)
    chapter = next((item for item in chapters if item.uid == str(original.get("chapterUid"))), None)
    if select_chapter:
        for index, item in enumerate(chapters, 1):
            suffix = "（云端当前章节）" if item.uid == str(original.get("chapterUid")) else ""
            print(f"{index}. {item.title}{suffix}")
        choice = int(input("请选择用于真实阅读验证的正文章节序号（不要选择版权页）："))
        if not 1 <= choice <= len(chapters):
            raise ValueError("章节序号无效。")
        chapter = chapters[choice - 1]
    if chapter is None:
        raise ValueError("云端当前章节不在目录中。")
    document = await provider.get_chapter(book, chapter)
    async with create_web_client(credentials) as client:
        diagnostic: dict[str, Any] = {"timing_required": require_timing_token}
        await renew_for_probe(client, credentials, target_path, diagnostic)
        context = await load_write_context(client, book.book_id, chapter.uid, require_timing_token, diagnostic)
        session_cookies = httpx.Cookies(client.cookies)
    print(f"已选择《{book.title}》 · {chapter.title}。此处书名与正文只在本机终端显示，不写诊断。")
    return ProbeBook(credentials, context, document, original, session_cookies)


async def my_thoughts(credentials: Credentials, book_id: str) -> list[dict[str, Any]]:
    """遍历 credentials 所属 book_id 的全部个人想法，不能凭单页缺失认定删除成功。"""
    cursor: Any = 0
    seen: list[Any] = []
    records: list[dict[str, Any]] = []
    while True:
        data = await gateway(credentials, "/review/list/mine", bookid=book_id, count=20, synckey=cursor)
        page = data.get("reviews")
        more = data.get("hasMore")
        if not isinstance(page, list) or more not in (0, 1):
            raise ValueError("个人想法回包缺少列表或完整分页标记，不能证明删除成功。")
        records.extend(page)
        if not more:
            return records
        cursor = data.get("synckey")
        if cursor is None or cursor in seen or cursor == 0:
            raise ValueError("个人想法分页游标未推进，停止核验而非声明删除成功。")
        seen.append(cursor)


def choose_passage(book: ProbeBook, existing_ranges: list[str]) -> tuple[str, str, int]:
    """从 book 的连续原文中选择与 existing_ranges 不重叠的短片段，返回范围、文字和源偏移。"""
    occupied = [tuple(map(int, value.split("-"))) for value in existing_ranges]
    prepared = prepare_document(book.document.source, book.document.format)
    for run_id, run in prepared.runs.items():
        if run_id.startswith("i"):
            continue
        for index in range(0, len(run.text) - 23, 24):
            text = run.text[index:index + 20]
            spans = run.source_spans[index:index + 20]
            if not all(end - start == 1 for start, end in spans):
                continue
            if not all(spans[i][1] == spans[i + 1][0] for i in range(len(spans) - 1)):
                continue
            value = annotation_range(book.document.source, spans[0][0], spans[-1][0], text[-1])
            start, end = map(int, value.split("-"))
            if any(start <= right + 2 and end >= left - 2 for left, right in occupied):
                continue
            return value, text, spans[0][0]
    raise ValueError("当前章节没有足够长且不重叠的连续文字，未写入任何测试批注。")
