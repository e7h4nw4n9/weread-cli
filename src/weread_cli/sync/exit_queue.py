"""应用级同书串行离书后台队列：解耦离书界面返回与云端回传，支持重开衔接与退出有界收口。"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine

from weread_cli.core.diagnostics import failure, warning

BookKey = tuple[str, str]
TaskSpawner = Callable[[Coroutine[object, object, None]], asyncio.Task[None]]


class BookExitSyncQueue:
    """按 (account_id, book_id) 串行执行离书后台回传，不打断同书已在途的阅读同步。"""

    DEFAULT_REOPEN_TIMEOUT = 5.0
    DEFAULT_QUIT_TIMEOUT = 5.0

    def __init__(
        self,
        *,
        spawn: TaskSpawner | None = None,
        reopen_timeout: float = DEFAULT_REOPEN_TIMEOUT,
        quit_timeout: float = DEFAULT_QUIT_TIMEOUT,
    ) -> None:
        """spawn 自定义任务调度（默认 asyncio.create_task）；reopen_timeout/quit_timeout 控制重开与退出有界等待。"""
        self._spawn: TaskSpawner = spawn if spawn is not None else asyncio.create_task
        self.reopen_timeout = reopen_timeout
        self.quit_timeout = quit_timeout
        self._book_tails: dict[BookKey, asyncio.Task[None]] = {}
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._inflight_by_task: dict[asyncio.Task[None], asyncio.Task[object]] = {}

    def is_active(self, account_id: str, book_id: str) -> bool:
        """判断账号 account_id 的书籍 book_id 是否存在尚未完成的在途离书回传任务。"""
        task = self._book_tails.get((account_id, book_id))
        return task is not None and not task.done()

    def enqueue(
        self,
        account_id: str,
        book_id: str,
        runner: Callable[[], Awaitable[None]],
        *,
        wait_for: asyncio.Task[object] | None = None,
        on_cleanup: Callable[[], Awaitable[None]] | None = None,
    ) -> asyncio.Task[None]:
        """将 (account_id, book_id) 的 runner 挂入同书串行队列。

        wait_for 指定离书前已在途的阅读同步任务（先等待其自然收口，仅在队列被取消时联动取消）；
        on_cleanup 无论正常结束还是被取消均会执行，用于释放自有连接池与本地状态兜底。
        """
        key: BookKey = (account_id, book_id)
        previous = self._book_tails.get(key)

        async def _run() -> None:
            """按序等待同书在途同步与前序离书任务，执行本次离书回传并保证收尾清理。"""
            try:
                if wait_for is not None and not wait_for.done():
                    try:
                        await asyncio.shield(wait_for)
                    except Exception as error:
                        failure("sync.exit.inflight", error, book_id=book_id)
                if previous is not None and not previous.done():
                    try:
                        await asyncio.shield(previous)
                    except Exception as error:
                        failure("sync.exit.previous", error, book_id=book_id)
                await runner()
            except asyncio.CancelledError:
                if wait_for is not None and not wait_for.done():
                    wait_for.cancel()
                    await asyncio.gather(wait_for, return_exceptions=True)
                raise
            finally:
                try:
                    if on_cleanup is not None:
                        await on_cleanup()
                finally:
                    current = asyncio.current_task()
                    if current is not None:
                        self._active_tasks.discard(current)
                        self._inflight_by_task.pop(current, None)
                        if self._book_tails.get(key) is current:
                            del self._book_tails[key]

        task = self._spawn(_run())
        # 在 eager_task_factory 下任务可能已同步完成，仅登记仍未结束的活跃任务。
        if not task.done():
            self._book_tails[key] = task
            self._active_tasks.add(task)
            if wait_for is not None and not wait_for.done():
                self._inflight_by_task[task] = wait_for
        return task

    async def wait_for_book(
        self, account_id: str, book_id: str, *, timeout: float | None = None
    ) -> bool:
        """在 timeout（默认 reopen_timeout）内等待 (account_id, book_id) 的在途离书任务完成；屏蔽调用方取消且超时不终止后台任务。"""
        task = self._book_tails.get((account_id, book_id))
        if task is None or task.done():
            return True
        budget = self.reopen_timeout if timeout is None else timeout
        try:
            async with asyncio.timeout(budget):
                await asyncio.shield(task)
            return True
        except TimeoutError:
            warning("sync.exit.reopen_timeout", book_id=book_id)
            return False
        except Exception:
            return True

    async def drain(self, *, timeout: float | None = None) -> bool:
        """在总预算 timeout 内等待全部在途离书任务平稳收口；超时后取消剩余任务并等待清理完成。"""
        budget = self.quit_timeout if timeout is None else timeout
        if not any(not task.done() for task in self._active_tasks):
            return True
        try:
            async with asyncio.timeout(budget):
                while True:
                    pending = [task for task in self._active_tasks if not task.done()]
                    if not pending:
                        return True
                    await asyncio.gather(
                        *(asyncio.shield(task) for task in pending),
                        return_exceptions=True,
                    )
        except TimeoutError:
            remaining = [task for task in self._active_tasks if not task.done()]
            warning("sync.exit.drain_timeout", pending=len(remaining))
            await self.cancel_all()
            return False

    async def cancel_all(self) -> None:
        """立即取消全部在途离书任务及其衔接的阅读同步任务，并等待全部清理收口。"""
        tasks = list(self._active_tasks)
        inflight = [task for task in self._inflight_by_task.values() if not task.done()]
        for task in tasks:
            if not task.done():
                task.cancel()
        for inflight_task in inflight:
            inflight_task.cancel()
        if tasks or inflight:
            await asyncio.gather(*tasks, *inflight, return_exceptions=True)
