"""应用级同书串行离书后台队列的行为验证：串行衔接、有界重开等待、退出有界收口与登出取消。"""

import asyncio
from time import monotonic

import pytest

from weread_tui.sync.exit_queue import BookExitSyncQueue


async def test_same_book_serializes_inflight_and_queued_jobs_while_other_books_run_concurrently() -> (
    None
):
    """同书离书任务不强杀在途同步，严格等待其与前序离书任务完成；异书并发执行互不阻塞。"""
    queue = BookExitSyncQueue()
    order: list[str] = []
    inflight_started = asyncio.Event()
    inflight_release = asyncio.Event()
    other_book_done = asyncio.Event()
    cleanup_called = False

    async def inflight_job() -> None:
        """模拟已在途的 60 秒同步。"""
        order.append("inflight:start")
        inflight_started.set()
        await inflight_release.wait()
        order.append("inflight:end")

    async def exit_job_1() -> None:
        """首次离书回传。"""
        order.append("exit1")

    async def exit_job_2() -> None:
        """同书再次离书回传。"""
        order.append("exit2")

    async def other_book_job() -> None:
        """另一本书的离书回传不应被第一本书阻塞。"""
        order.append("other")
        other_book_done.set()

    async def cleanup() -> None:
        """收尾清理回调。"""
        nonlocal cleanup_called
        cleanup_called = True

    inflight = asyncio.create_task(inflight_job())
    await asyncio.wait_for(inflight_started.wait(), 1)

    queue.enqueue("acct", "book-1", exit_job_1, wait_for=inflight, on_cleanup=cleanup)
    queue.enqueue("acct", "book-1", exit_job_2)
    assert queue.is_active("acct", "book-1")
    assert not queue.is_active("acct", "book-2")

    queue.enqueue("acct", "book-2", other_book_job)
    await asyncio.wait_for(other_book_done.wait(), 1)
    assert not inflight.cancelled() and not inflight.done()

    inflight_release.set()
    assert await queue.wait_for_book("acct", "book-1", timeout=2.0)
    assert order == ["inflight:start", "other", "inflight:end", "exit1", "exit2"]
    assert cleanup_called
    assert not queue.is_active("acct", "book-1")


async def test_wait_for_book_shields_background_job_on_caller_cancel_and_timeout() -> None:
    """重开选书被取消或有界等待超时，均不得误杀后台在途离书任务。"""
    queue = BookExitSyncQueue()
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def slow_exit() -> None:
        """模拟慢速离书上传。"""
        started.set()
        await release.wait()
        finished.set()

    queue.enqueue("acct", "book-1", slow_exit)
    await asyncio.wait_for(started.wait(), 1)

    # 1. 调用方取消等待（例如用户改选另一本书）不能取消后台任务。
    waiter = asyncio.create_task(queue.wait_for_book("acct", "book-1", timeout=5.0))
    await asyncio.sleep(0.02)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert queue.is_active("acct", "book-1") and not finished.is_set()

    # 2. 有界超时返回 False，后台任务继续运行直到自然完成。
    assert await queue.wait_for_book("acct", "book-1", timeout=0.05) is False
    assert queue.is_active("acct", "book-1") and not finished.is_set()

    release.set()
    assert await queue.wait_for_book("acct", "book-1", timeout=1.0) is True
    assert finished.is_set()
    assert not queue.is_active("acct", "book-1")


async def test_drain_enforces_total_budget_cancels_inflight_and_runs_cleanup() -> None:
    """退出总预算到期时同时取消在途阅读同步与排队离书任务，并可靠执行清理回调。"""
    queue = BookExitSyncQueue()
    inflight_cancelled = asyncio.Event()
    cleanup_done = asyncio.Event()

    async def stuck_inflight() -> None:
        """模拟卡住的在途 60 秒同步。"""
        try:
            await asyncio.Future[None]()
        except asyncio.CancelledError:
            inflight_cancelled.set()
            raise

    async def pending_exit() -> None:
        """排在卡住任务之后的离书任务不应被执行。"""
        raise AssertionError("卡住任务超时后不应继续执行后续离书回传")

    async def cleanup() -> None:
        """超时取消后仍须执行清理。"""
        cleanup_done.set()

    inflight = asyncio.create_task(stuck_inflight())
    queue.enqueue("acct", "book-1", pending_exit, wait_for=inflight, on_cleanup=cleanup)

    started = monotonic()
    completed = await queue.drain(timeout=0.15)
    elapsed = monotonic() - started

    assert completed is False
    assert 0.1 <= elapsed < 0.8
    assert inflight_cancelled.is_set()
    assert cleanup_done.is_set()
    assert not queue.is_active("acct", "book-1")


async def test_cancel_all_aborts_queued_and_inflight_tasks_immediately() -> None:
    """登出或会话失效调用 cancel_all 时立即取消全部在途联网任务并执行清理。"""
    queue = BookExitSyncQueue()
    inflight_cancelled = asyncio.Event()
    exit_cancelled = asyncio.Event()
    cleanups: list[str] = []

    async def inflight_job() -> None:
        """模拟在途 60 秒同步。"""
        try:
            await asyncio.Future[None]()
        except asyncio.CancelledError:
            inflight_cancelled.set()
            raise

    async def exit_job() -> None:
        """模拟另一本书已在途的离书回传。"""
        try:
            await asyncio.Future[None]()
        except asyncio.CancelledError:
            exit_cancelled.set()
            raise

    async def mark_cleanup(name: str) -> None:
        """记录清理顺序。"""
        cleanups.append(name)

    inflight = asyncio.create_task(inflight_job())
    queue.enqueue(
        "acct",
        "book-1",
        lambda: asyncio.sleep(10),
        wait_for=inflight,
        on_cleanup=lambda: mark_cleanup("book-1"),
    )
    queue.enqueue(
        "acct",
        "book-2",
        exit_job,
        on_cleanup=lambda: mark_cleanup("book-2"),
    )
    await asyncio.sleep(0.02)

    await queue.cancel_all()
    assert inflight_cancelled.is_set()
    assert exit_cancelled.is_set()
    assert set(cleanups) == {"book-1", "book-2"}
    assert not queue.is_active("acct", "book-1")
    assert not queue.is_active("acct", "book-2")


async def test_eager_synchronous_completion_leaves_no_stale_active_entry() -> None:
    """在 eager_task_factory 下同步立刻完成的任务不会残留活跃状态。"""
    loop = asyncio.get_running_loop()
    previous_factory = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        queue = BookExitSyncQueue()
        ran = False

        async def instant() -> None:
            """无挂起直接完成的离书任务。"""
            nonlocal ran
            ran = True

        queue.enqueue("acct", "book-1", instant)
        assert ran is True
        assert not queue.is_active("acct", "book-1")
        assert await queue.drain(timeout=0.5) is True
    finally:
        loop.set_task_factory(previous_factory)
