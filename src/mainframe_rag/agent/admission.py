"""Request admission: bounded active slots and a bounded FIFO wait queue.

One controller per process (single uvicorn worker). The caller holds the slot for
the whole response and releases it via `AdmissionTicket` (idempotent, so every
exit path may call it). `max_active == 0` means no limit. Tests: tests/test_request_bounds.py.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque

REASON_QUEUE_FULL = "queue_full"
REASON_QUEUE_TIMEOUT = "queue_timeout"
REASON_BODY_BUDGET = "body_budget"


class AdmissionRejected(Exception):
    """The request was not admitted. `reason` is a fixed label, never text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AdmissionTicket:
    """One held slot (or a no-op ticket when no limit is selected)."""

    __slots__ = ("_controller", "_held", "waited_s")

    def __init__(self, controller: AdmissionController, held: bool, waited_s: float) -> None:
        self._controller = controller
        self._held = held
        self.waited_s = waited_s

    @property
    def held(self) -> bool:
        return self._held

    def release(self) -> None:
        if self._held:
            self._held = False
            self._controller._release()


class AdmissionController:
    def __init__(self, max_active: int = 0, max_queue: int = 0, queue_wait_s: float = 0.0) -> None:
        self.max_active = max(0, max_active)
        self.max_queue = max(0, max_queue)
        self.queue_wait_s = max(0.0, queue_wait_s)
        self._active = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def active(self) -> int:
        return self._active

    @property
    def queued(self) -> int:
        return len(self._waiters)

    async def acquire(self, wait_s: float | None = None) -> AdmissionTicket:
        """Take a slot or raise `AdmissionRejected`. `wait_s` caps the queue
        wait below `queue_wait_s` (the request deadline's remaining budget)."""
        if self.max_active == 0:
            return AdmissionTicket(self, False, 0.0)
        if self._active < self.max_active and not self._waiters:
            self._active += 1
            return AdmissionTicket(self, True, 0.0)
        if len(self._waiters) >= self.max_queue:
            raise AdmissionRejected(REASON_QUEUE_FULL)
        budget = self.queue_wait_s if wait_s is None else min(self.queue_wait_s, wait_s)
        if budget <= 0:
            raise AdmissionRejected(REASON_QUEUE_TIMEOUT)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._waiters.append(fut)
        started = loop.time()
        try:
            async with asyncio.timeout(budget):
                await fut
        except BaseException as exc:
            granted = fut.done() and not fut.cancelled()
            if granted:
                # The slot was handed over just as this waiter left: return it.
                self._release()
            else:
                fut.cancel()
                with contextlib.suppress(ValueError):
                    self._waiters.remove(fut)
            if isinstance(exc, TimeoutError):
                raise AdmissionRejected(REASON_QUEUE_TIMEOUT) from exc
            raise
        return AdmissionTicket(self, True, loop.time() - started)

    def _release(self) -> None:
        # Hand the slot to the longest live waiter (active count unchanged), else free it.
        while self._waiters:
            fut = self._waiters.popleft()
            if not fut.done():
                fut.set_result(None)
                return
        self._active -= 1


class BodyLease:
    """Bytes of the body budget held by one request."""

    __slots__ = ("_budget", "_held", "nbytes", "waited_s")

    def __init__(self, budget: BodyBudget, nbytes: int, waited_s: float) -> None:
        self._budget = budget
        self._held = nbytes > 0
        self.nbytes = nbytes
        self.waited_s = waited_s

    def release(self) -> None:
        if self._held:
            self._held = False
            self._budget._release(self.nbytes)


class BodyBudget:
    """Per-replica in-flight request-body bytes, reserved before the first body read until the response ends.

    A request that does not fit waits strict FIFO (so a large body cannot starve) for at most
    `wait_s`, then `AdmissionRejected` (`body_budget`). `capacity == 0` is unlimited.
    """

    def __init__(self, capacity: int = 0) -> None:
        self.capacity = max(0, capacity)
        self._in_use = 0
        self._waiters: deque[tuple[int, asyncio.Future[None]]] = deque()

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def waiting(self) -> int:
        return len(self._waiters)

    async def acquire(self, nbytes: int, wait_s: float) -> BodyLease:
        if self.capacity == 0:
            return BodyLease(self, 0, 0.0)
        nbytes = min(max(0, nbytes), self.capacity)
        if not self._waiters and self._in_use + nbytes <= self.capacity:
            self._in_use += nbytes
            return BodyLease(self, nbytes, 0.0)
        if wait_s <= 0:
            raise AdmissionRejected(REASON_BODY_BUDGET)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        entry = (nbytes, fut)
        self._waiters.append(entry)
        started = loop.time()
        try:
            async with asyncio.timeout(wait_s):
                await fut
        except BaseException as exc:
            if fut.done() and not fut.cancelled():
                # Granted just as this waiter left: give the bytes back.
                self._release(nbytes)
            else:
                fut.cancel()
                with contextlib.suppress(ValueError):
                    self._waiters.remove(entry)
                # A departing head waiter must let the fitting waiters behind it in.
                self._grant()
            if isinstance(exc, TimeoutError):
                raise AdmissionRejected(REASON_BODY_BUDGET) from exc
            raise
        return BodyLease(self, nbytes, loop.time() - started)

    def _release(self, nbytes: int) -> None:
        self._in_use -= nbytes
        self._grant()

    def _grant(self) -> None:
        # Strict FIFO: hand bytes to the head waiters while they fit.
        while self._waiters:
            nbytes, fut = self._waiters[0]
            if fut.done():
                self._waiters.popleft()
                continue
            if self._in_use + nbytes > self.capacity:
                return
            self._waiters.popleft()
            self._in_use += nbytes
            fut.set_result(None)
