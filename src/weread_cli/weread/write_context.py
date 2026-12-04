"""从实际阅读页建立无时长位置写入上下文。"""

import time
from collections.abc import Callable
from typing import Any

import httpx

from weread_cli.weread.chapter_protocol import encode_id
from weread_cli.weread.web_reader import check_response, check_service_error, reader_state
from weread_cli.weread.write_protocol import WriteContext


async def position_context(
    client: httpx.AsyncClient,
    book: str,
    chapter: str,
    *,
    require_timing_token: bool = False,
    diagnostic: Callable[[dict[str, Any]], None] | None = None,
) -> WriteContext:
    """通过 client 获取 book/chapter 的真实状态，沿用官网客户端时钟初始化规则。"""
    response = await client.get(f"/web/reader/{encode_id(book)}k{encode_id(chapter)}")
    check_response(response)
    state = reader_state(response.text, book, chapter)

    def report(**values: Any) -> None:
        """仅向 diagnostic 提交脱敏字段结构。"""
        if diagnostic is not None:
            diagnostic(values)

    def shape(value: object) -> dict[str, object]:
        """返回 value 的类型及空值特征，不暴露实际值。"""
        return {
            "type": type(value).__name__,
            "empty": value is None or value == "",
            "integer_zero": type(value) is int and value == 0,
        }

    token = state.get("token")
    report(
        stage="reader_context",
        psvts=shape(state.get("psvts")),
        pclts=shape(state.get("pclts")),
        page_token=shape(token),
    )
    if require_timing_token and not token:
        response = await client.get(
            "/web/getConfig",
            headers={"Referer": "https://weread.qq.com" + response.request.url.path},
        )
        report(config_http_status=response.status_code)
        check_response(response)
        data = response.json()
        if isinstance(data, dict):
            check_service_error(data, target="/web/getConfig", response=response)
        token = data.get("token") if isinstance(data, dict) else None
        report(
            config_fields=sorted(data) if isinstance(data, dict) else [], config_token=shape(token)
        )
    if require_timing_token and not (isinstance(token, str) and token):
        raise ValueError("官网未返回非空计时 token，未开始写入。")
    report(client_clock_initialized=True)
    version = state["bookInfo"].get("version")
    chapter_index = state["currentChapter"].get("chapterIdx")
    if type(version) is not int or type(chapter_index) is not int:
        raise ValueError("阅读页缺少书籍版本或章节序号，未写入位置。")
    psvts: str = state["psvts"]
    # 沿用官网脚本初始化规则：直接编码页面创建秒级时钟，不再人为 +1 导致首帧 ct < pc 时间倒挂。
    client_sec = int(time.time())
    return WriteContext(
        book,
        chapter,
        chapter_index,
        version,
        psvts,
        encode_id(str(client_sec)),
        token if isinstance(token, str) else "",
        user_agent=client.headers["User-Agent"],
    )
