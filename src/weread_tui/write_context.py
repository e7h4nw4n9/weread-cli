"""从实际阅读页建立无时长位置写入上下文。"""

from time import time

import httpx

from weread_tui.chapter_protocol import encode_id
from weread_tui.web_reader import check_response, reader_state
from weread_tui.write_protocol import WriteContext


async def position_context(client: httpx.AsyncClient, book: str, chapter: str) -> WriteContext:
    """通过 client 获取 book/chapter 的真实状态，沿用官网客户端时钟初始化规则。"""
    response = await client.get(f"/web/reader/{encode_id(book)}k{encode_id(chapter)}")
    check_response(response)
    state = reader_state(response.text, book, chapter)
    version = state["bookInfo"].get("version")
    chapter_index = state["currentChapter"].get("chapterIdx")
    if type(version) is not int or type(chapter_index) is not int:
        raise ValueError("阅读页缺少书籍版本或章节序号，未写入位置。")
    return WriteContext(book, chapter, chapter_index, version, state["psvts"],
                        encode_id(str(int(time()))), "")
