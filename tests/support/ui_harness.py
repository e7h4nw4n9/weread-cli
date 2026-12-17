"""共享界面测试支持模块：统一提供内存渲染工厂、合成 HTTP 传输桩与页面就绪等待辅助。"""

import asyncio
import base64
import io
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from hashlib import md5
from pathlib import Path
from time import time
from typing import Any

import httpx
import pytest
from PIL import Image
from textual.pilot import Pilot
from textual.widgets import Input, ListView, Static
from textual_image.renderable.tgp import Image as TGPRenderable

from support.fake_render_worker import FakeRenderWorker, RequestHook, track_fake_workers
from weread_cli.account.account import AccountService
from weread_cli.account.credentials import Credentials, CredentialStore
from weread_cli.reading.reading_clock import ReadingClock
from weread_cli.rendering.graphics_render import RenderWorkerFactory
from weread_cli.storage.progress import ProgressStore
from weread_cli.terminal import terminal
from weread_cli.ui.app import WereadApp
from weread_cli.ui.graphics_screen import GraphicsScreen
from weread_cli.ui.library import LibraryScreen
from weread_cli.ui.login import ApiKeyScreen
from weread_cli.ui.reader import ReaderScreen
from weread_cli.ui.task_messages import MessageHost
from weread_cli.weread.chapter_protocol import encode_id

__all__ = [
    "CloudServer",
    "FakeRenderWorker",
    "MultiChapterSyncServer",
    "RecoveryServer",
    "attach_clock",
    "encode_chapter_parts",
    "is_api_key_input_ready",
    "is_library_loaded",
    "make_render_worker_factory",
    "open_page",
    "reader_for",
    "reading_app",
    "sync_app",
    "track_fake_workers",
    "visible_messages",
    "wait_for_library",
    "wait_for_page",
    "wait_for_render_settled",
    "wait_for_workers",
    "wait_until",
]

_FIXTURES_DIR = Path(__file__).parents[1] / "fixtures"


def make_render_worker_factory(*, on_request: RequestHook | None = None) -> RenderWorkerFactory:
    """构造带可选请求拦截钩子的内存分页适配器工厂。"""

    def factory() -> FakeRenderWorker:
        """返回确定性内存渲染执行器实例。"""
        return FakeRenderWorker(on_request=on_request)

    return factory


def encode_chapter_parts(source: str) -> list[str]:
    """将明文 HTML 正文 source 编码为微信读书 3 分片测试载荷。"""
    characters = list(base64.b64encode(source.encode()).decode().rstrip("="))
    length = len(characters)
    tail_size = min(4, (length + 9) // 10)
    digits = "".join(
        str(int(f"{ord(character):b}", 4)) for character in reversed(characters[-tail_size:])
    )
    modulus = length - tail_size - 2
    width = len(str(modulus))
    positions: list[int] = []
    for start in range(0, len(digits) - width, width):
        positions.extend(
            [
                int(digits[start : start + width]) % modulus,
                int(digits[start + 1 : start + width + 1]) % modulus,
            ]
        )
        if len(positions) == 10:
            break
    for index in range(0, len(positions), 2):
        left, right = positions[index : index + 2]
        for offset in (0, 1):
            characters[left + offset], characters[right + offset] = (
                characters[right + offset],
                characters[left + offset],
            )
    payload = "!" + "".join(characters)
    fragments = [
        payload[: len(payload) // 3],
        payload[len(payload) // 3 : 2 * len(payload) // 3],
        payload[2 * len(payload) // 3 :],
    ]
    return [md5(part.encode()).hexdigest() + part for part in fragments]


class CloudServer:
    """单章全协议 HTTP 传输桩：仅替换外部请求，保留账号、阅读与本地存储真实流程。"""

    def __init__(self, image_source: str = "") -> None:
        """image_source 为可选插图片段；初始化多页正文、云端基准位置及故障开关。"""
        self.fixture = json.loads((_FIXTURES_DIR / "chapter.json").read_text())
        source = self.fixture["source"].replace(
            "</body>", "<p>" + "阅读同步样本。" * 800 + "</p>" + image_source + "</body>"
        )
        self.fixture["source"] = source
        self.fixture["parts"] = encode_chapter_parts(source)
        self.cloud: dict[str, int | float] = {
            "chapterUid": 2,
            "chapterOffset": source.index("你好"),
            "updateTime": time() - 100,
            "progress": 17,
        }
        self.writes: list[dict[str, str | int]] = []
        self.offline = False
        self.empty_shelf = False
        self.hang = False
        self.refuse = False
        self.started = asyncio.Event()

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """按 request 返回微信读书真实端点形态，/web/book/read 支持挂起、拒绝与正常写回。"""
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        path = request.url.path
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            return httpx.Response(200, json={"succ": 1})
        if path.startswith("/web/reader/"):
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "1", "version": 1},
                            "currentChapter": {"chapterUid": 2, "chapterIdx": 1},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            return (
                httpx.Response(200, json={})
                if name == "e_2"
                else httpx.Response(
                    200, text=self.fixture["parts"][("e_0", "e_1", "e_3").index(name)]
                )
            )
        if path == "/web/book/read":
            body = json.loads(request.content)
            self.writes.append(body)
            self.started.set()
            if self.hang:
                await asyncio.Future[None]()
            if self.refuse:
                return httpx.Response(200, json={"errCode": -1000})
            assert "rt" not in body
            self.cloud.update(chapterUid=2, chapterOffset=body["co"], updateTime=time())
            return httpx.Response(200, json={"succ": 1})
        assert path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(
                200, json={"books": [] if self.empty_shelf else [{"bookId": "1", "title": "书"}]}
            )
        if api == "/book/chapterinfo":
            return httpx.Response(200, json={"chapters": [{"chapterUid": 2, "title": "章"}]})
        if api == "/book/getprogress":
            return httpx.Response(200, json={"bookId": "1", "book": self.cloud})
        assert api == "/_list"
        return httpx.Response(200, json={})


class RecoveryServer(CloudServer):
    """在 CloudServer 基础上增加会话失效与扫码重登端点，供登出与会话恢复界面测试复用。"""

    def __init__(
        self,
        account: str = "reader",
        cancel: bool = False,
        repeat: bool = False,
        fault: str = "images",
    ) -> None:
        """account/cancel/repeat/fault 分别控制换账号、取消扫码、持续失效与故障端点。"""
        super().__init__('<img src="https://res.weread.qq.com/test.png">')
        self.fault = fault
        self.expired = False
        self.account, self.cancel, self.repeat = account, cancel, repeat
        self.scans = 0

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """处理扫码登录、插图资源及会话失效注入，其余端点委托 CloudServer。"""
        path = request.url.path
        if path == "/web/book/chapterInfos":
            return httpx.Response(
                200,
                json={"errCode": -2012}
                if self.expired and self.fault == "images"
                else {"data": [{"bookId": "1", "updated": []}]},
            )
        if request.url.host == "res.weread.qq.com":
            picture = io.BytesIO()
            Image.new("RGB", (8, 8), "red").save(picture, format="PNG")
            return httpx.Response(200, content=picture.getvalue())
        if path == "/r/weread-skills":
            return httpx.Response(200, text="")
        if path.endswith("getLoginUid"):
            self.scans += 1
            return httpx.Response(200, json={"uid": "attempt"})
        if path.endswith("getLoginInfo"):
            if self.cancel:
                return httpx.Response(200, json={})
            self.expired = self.repeat
            return httpx.Response(
                200, json={"webLoginVid": self.account, "accessToken": "fresh-session"}
            )
        if path.endswith("renew"):
            return (
                httpx.Response(200, json={"errCode": -2012})
                if self.expired
                else httpx.Response(200, json={})
            )
        if path.endswith("apikeyGet"):
            if self.expired:
                return httpx.Response(200, json={"errCode": -2012})
            return httpx.Response(
                200,
                json={
                    "validKey": True,
                    "apikey": "key" if self.account == "reader" else "other-key",
                },
            )
        if self.expired and (
            (path.endswith("/e_2") and self.fault == "stylesheet")
            or (path.endswith("/e_0") and self.fault == "body")
        ):
            return httpx.Response(200, json={"errCode": -2012})
        return await super().respond(request)


class MultiChapterSyncServer:
    """多章节 HTTP 传输桩：支持进度+时长写回、故障注入与同步门控。"""

    def __init__(self) -> None:
        """初始化 3 章多页测试正文、云端进度及请求记录。"""
        base = json.loads((_FIXTURES_DIR / "chapter.json").read_text())
        self.chapter_uids = ("2", "3", "4")
        self.encoded_uids = {encode_id(uid): uid for uid in self.chapter_uids}
        self.sources: dict[str, str] = {}
        self.parts: dict[str, list[str]] = {}
        for uid in self.chapter_uids:
            source = base["source"].replace(
                "</body>",
                f"<p>第{uid}章测试正文。" + f"章节{uid}连续阅读样本。" * 700 + "</p></body>",
            )
            self.sources[uid] = source
            self.parts[uid] = encode_chapter_parts(source)
        self.cloud: dict[str, int | float] = {
            "chapterUid": 2,
            "chapterOffset": self.sources["2"].index("你好"),
            "updateTime": time() - 100,
            "progress": 17,
        }
        self.requests: list[tuple[str, str]] = []
        self.writes: list[dict[str, object]] = []
        self.offline = False
        self.fail_sync_presend = False
        self.read_gate: tuple[asyncio.Event, asyncio.Event] | None = None
        self.progress_gate: tuple[asyncio.Event, asyncio.Event] | None = None

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """按 request 路由到书架、目录、正文、阅读页上下文、进度读回与写回端点。"""
        path = request.url.path
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        if path == "/api/userInfo":
            self.requests.append((request.method, path))
            return httpx.Response(200, json={})
        if path == "/api/skills/apikeyGet":
            self.requests.append((request.method, path))
            return httpx.Response(200, json={"apikey": "key"})
        if path == "/web/login/renewal":
            self.requests.append((request.method, path))
            return httpx.Response(200, json={"succ": 1})
        if path == "/web/getConfig":
            self.requests.append((request.method, path))
            return httpx.Response(200, json={"token": "timing-token"})
        if path.startswith("/web/reader/"):
            uid = self.encoded_uids[path.rsplit("k", 1)[1]]
            self.requests.append((request.method, f"reader:{uid}"))
            state = {
                "reader": {
                    "psvts": f"state-{uid}",
                    "bookInfo": {"bookId": "1", "version": 3},
                    "currentChapter": {"chapterUid": int(uid), "chapterIdx": int(uid) - 1},
                    "token": f"token-{uid}",
                }
            }
            return httpx.Response(
                200, text=f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            uid = self.encoded_uids[json.loads(request.content)["c"]]
            self.requests.append((request.method, f"chapter:{uid}:{name}"))
            if name == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=self.parts[uid][("e_0", "e_1", "e_3").index(name)])
        if path == "/web/book/read":
            body = json.loads(request.content)
            self.requests.append((request.method, path))
            self.writes.append(body)
            if self.read_gate is not None:
                self.read_gate[0].set()
                await self.read_gate[1].wait()
            uid = self.encoded_uids.get(str(body["c"]), str(body["c"]))
            self.cloud.update(chapterUid=int(uid), chapterOffset=int(body["co"]), updateTime=time())
            return httpx.Response(200, json={"succ": 1})
        assert path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        self.requests.append((request.method, api))
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "多章同步书"}]})
        if api == "/book/chapterinfo":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 2, "title": "第一章", "level": 1},
                        {"chapterUid": 3, "title": "第二章", "level": 1},
                        {"chapterUid": 4, "title": "第三章", "level": 1},
                    ]
                },
            )
        if api == "/book/getprogress":
            if self.fail_sync_presend:
                raise httpx.ConnectError("sync-offline", request=request)
            if self.progress_gate is not None:
                self.progress_gate[0].set()
                await self.progress_gate[1].wait()
            return httpx.Response(200, json={"bookId": "1", "book": self.cloud})
        assert api == "/_list"
        return httpx.Response(200, json={})


async def wait_for_workers(app: WereadApp, timeout: float = 10.0) -> None:
    """带超时等待 app 全部后台任务完成，替代无超时保护的裸 wait_for_complete。"""
    await asyncio.wait_for(app.workers.wait_for_complete(), timeout=timeout)


async def wait_until(
    pilot: Pilot[Any],
    predicate: Callable[[], object],
    *,
    timeout: float = 5.0,
    interval: float = 0.01,
    description: str = "",
) -> None:
    """在 timeout 内按 interval 轮询 predicate，超时时抛出包含诊断说明的 AssertionError。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        remaining = deadline - loop.time()
        if remaining <= 0:
            detail = description or getattr(predicate, "__name__", "<predicate>")
            raise AssertionError(f"等待条件超时（{timeout:.2f}s）：{detail}")
        try:
            async with asyncio.timeout(remaining):
                await pilot.pause(min(interval, remaining))
        except TimeoutError:
            if predicate():
                return
            detail = description or getattr(predicate, "__name__", "<predicate>")
            raise AssertionError(f"等待条件超时（{timeout:.2f}s）：{detail}") from None


async def wait_for_render_settled(
    screen: GraphicsScreen,
    pilot: Pilot[Any],
    *,
    timeout: float = 5.0,
    require_frame: bool = False,
) -> None:
    """等待图形书页完成防抖重排与渲染收口；require_frame 为真时同时校验首帧与位图已就绪。"""

    def _is_settled() -> bool:
        """判断图形书页是否退出渲染与管线忙碌状态并生成有效页表。"""
        if screen.rendering or screen._pipeline_busy or screen.session.page_map is None:
            return False
        return not (
            require_frame and (screen.displayed_frame is None or screen.picture.image is None)
        )

    await wait_until(
        pilot,
        _is_settled,
        timeout=timeout,
        description="图形书页重排与渲染收口",
    )


def is_library_loaded(app: WereadApp, *, allow_empty: bool = True) -> bool:
    """判断应用已进入书架且初始书单加载已收口；allow_empty 为假时要求书籍列表可见。"""
    if not isinstance(app.screen, LibraryScreen) or app.screen.loading_books:
        return False
    shelf = app.screen.query_one("#books", ListView)
    if allow_empty:
        return shelf.display or app.screen.query_one("#library-state", Static).display
    return shelf.display


def is_api_key_input_ready(app: WereadApp) -> bool:
    """判断补 Key 弹窗已挂载且 #api-key 输入框已完成布局可点击。"""
    if not isinstance(app.screen, ApiKeyScreen):
        return False
    inputs = list(app.screen.query("#api-key").results(Input))
    return bool(inputs) and inputs[0].region.width > 0 and inputs[0].region.height > 0


async def wait_for_page(
    app: WereadApp,
    pilot: Pilot[None],
    *,
    chapter_uid: str | None = None,
    exclude: GraphicsScreen | None = None,
    require_pdf: bool = False,
    timeout: float = 15.0,
) -> GraphicsScreen:
    """等待 app/pilot 显示排版完成且非渲染中的图形页，可按 chapter_uid、exclude 与 PDF 就绪过滤。"""

    def _is_ready(screen: object) -> bool:
        """判断当前屏幕是否满足目标图形书页的就绪条件。"""
        if not isinstance(screen, GraphicsScreen):
            return False
        if exclude is not None and screen is exclude:
            return False
        if chapter_uid is not None and screen.document.chapter.uid != chapter_uid:
            return False
        if screen.rendering or screen.picture.image is None:
            return False
        return not require_pdf or screen.session.has_pdf

    async with asyncio.timeout(timeout):
        while not _is_ready(app.screen):
            await pilot.pause(0.02)
    assert isinstance(app.screen, GraphicsScreen)
    return app.screen


async def open_page(app: WereadApp, pilot: Pilot[None], *, timeout: float = 15.0) -> GraphicsScreen:
    """在书架按 Enter 选书，并等待真实图形页显示完成。"""
    await pilot.press("enter")
    return await wait_for_page(app, pilot, timeout=timeout)


async def wait_for_library(
    app: WereadApp,
    pilot: Pilot[None],
    *,
    wait_workers: bool = True,
    timeout: float = 5.0,
) -> LibraryScreen:
    """等待 app/pilot 返回书架屏幕；wait_workers 为真时等待初始书单就绪并同步等待后台任务完成。"""
    await wait_until(
        pilot,
        (lambda: is_library_loaded(app))
        if wait_workers
        else (lambda: isinstance(app.screen, LibraryScreen)),
        timeout=timeout,
        interval=0.02,
        description="书架初始加载完成" if wait_workers else "返回书架屏幕",
    )
    library = app.screen
    assert isinstance(library, LibraryScreen)
    if wait_workers:
        await wait_for_workers(app, timeout)
    return library


def reader_for(app: WereadApp) -> ReaderScreen:
    """从 app 当前屏幕栈取得活跃的阅读控制器。"""
    return next(screen for screen in app.screen_stack if isinstance(screen, ReaderScreen))


def attach_clock(reader: ReaderScreen, page: GraphicsScreen, start: float = 0.0) -> list[float]:
    """为 reader 与 page 注入统一可控单调时钟，返回可推进的单元素时间列表。"""
    now = [start]
    clock = ReadingClock(lambda: now[0])
    clock.focus(True)
    clock.frame(300, False, activity=True)
    reader.reading_clock = clock
    page.reading_clock = clock
    return now


def visible_messages(app: WereadApp) -> list[str]:
    """收集当前活跃屏幕 MessageHost 中全部可见通知文案。"""
    texts: list[str] = []
    for host in app.screen.query(MessageHost):
        for widget in host.query(Static):
            texts.append(str(widget.content))
    return texts


@asynccontextmanager
async def sync_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: CloudServer,
    *,
    quit_sync_timeout: float = WereadApp.QUIT_SYNC_TIMEOUT_SECONDS,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore]]:
    """隔离本地路径与终端能力，使用 server 启动 WereadApp 并进入书架。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="key"))
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(
        AccountService(credentials, httpx.MockTransport(server.respond)),
        store,
        quit_sync_timeout=quit_sync_timeout,
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(
            pilot,
            lambda: is_library_loaded(app),
            timeout=10.0,
            description="书架完成初始加载",
        )
        yield app, pilot, store


@asynccontextmanager
async def reading_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cloud: dict[str, int] | None = None,
    gate: tuple[asyncio.Event, asyncio.Event] | None = None,
    blocked: tuple[int, asyncio.Event, asyncio.Event] | None = None,
    ignore_cancellation: bool = False,
    quit_sync_timeout: float = WereadApp.QUIT_SYNC_TIMEOUT_SECONDS,
    on_request: Callable[[httpx.Request], httpx.Response | None] | None = None,
) -> AsyncIterator[tuple[WereadApp, Pilot[None], ProgressStore]]:
    """启动只读三章阅读场景并自动打开第一本书；支持 cloud/gate 迟到云端与 blocked 章节阻塞注入。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(terminal, "Image", TGPRenderable)
    fixture = json.loads((_FIXTURES_DIR / "chapter.json").read_text())
    uids = {encode_id(str(uid)): uid for uid in (2, 3, 4)}
    cloud_state: dict[str, int] = {} if cloud is None else cloud

    async def respond(request: httpx.Request) -> httpx.Response:
        """响应阅读只读端点及未读新书首次位置写回所需的最小认证与落盘端点。"""
        if on_request is not None:
            custom = on_request(request)
            if custom is not None:
                return custom
        path = request.url.path
        if path == "/r/weread-skills":
            return httpx.Response(503)
        if path == "/api/userInfo":
            return httpx.Response(200, json={})
        if path == "/api/skills/apikeyGet":
            return httpx.Response(200, json={"apikey": "wrk-test"})
        if path == "/web/book/read":
            body = json.loads(request.content)
            cloud_state.update(
                chapterUid=next(
                    (uid for encoded, uid in uids.items() if encoded == body.get("c")),
                    2,
                ),
                chapterOffset=int(body.get("co", 0)),
                progress=int(body.get("pr", 0)),
                updateTime=int(body.get("ct", 0)),
            )
            return httpx.Response(200, json={"succ": 1, "synckey": int(body.get("ct", 0))})
        if path.startswith("/web/reader/"):
            uid = uids[path.rsplit("k", 1)[1]]
            if blocked is not None and uid == blocked[0]:
                blocked[1].set()
                try:
                    await asyncio.Future[None]()
                except asyncio.CancelledError:
                    if not ignore_cancellation:
                        raise
                finally:
                    blocked[2].set()
            return httpx.Response(
                200,
                text="window.__INITIAL_STATE__="
                + json.dumps(
                    {
                        "reader": {
                            "psvts": "state",
                            "bookInfo": {"bookId": "1", "version": 1},
                            "currentChapter": {"chapterUid": uid, "chapterIdx": uid - 1},
                        }
                    }
                ),
            )
        if path.startswith("/web/book/chapter/"):
            name = path.rsplit("/", 1)[1]
            if name == "e_2":
                return httpx.Response(200, json={})
            return httpx.Response(200, text=fixture["parts"][("e_0", "e_1", "e_3").index(name)])
        assert path == "/api/agent/gateway"
        api = json.loads(request.content)["api_name"]
        if api == "/shelf/sync":
            return httpx.Response(200, json={"books": [{"bookId": "1", "title": "图形阅读测试书"}]})
        if api == "/book/chapterinfo":
            return httpx.Response(
                200,
                json={
                    "chapters": [
                        {"chapterUid": 2, "title": "第一部分", "level": 1},
                        {"chapterUid": 3, "title": "第一章", "level": 2},
                        {"chapterUid": 4, "title": "尾声", "level": 1},
                    ]
                },
            )
        if api == "/book/getprogress":
            if cloud_state and gate is not None:
                gate[0].set()
                await gate[1].wait()
            return httpx.Response(200, json={"bookId": "1", "book": cloud_state})
        assert api == "/_list"
        return httpx.Response(200, json={})

    credentials = CredentialStore()
    credentials.save(Credentials(vid="reader", skey="session", api_key="wrk-test"))
    store = ProgressStore(tmp_path / "progress.sqlite3")
    app = WereadApp(
        AccountService(credentials, httpx.MockTransport(respond)),
        store,
        quit_sync_timeout=quit_sync_timeout,
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await wait_until(
            pilot,
            lambda: is_library_loaded(app),
            timeout=10.0,
            description="书架完成初始加载",
        )
        await pilot.press("enter")
        yield app, pilot, store
