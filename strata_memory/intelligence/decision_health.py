"""Process-local admission for trusted offline providers. No payloads or result cache."""

import asyncio
from dataclasses import dataclass
from threading import Lock


@dataclass
class _State:
    active: int = 0
    failures: int = 0
    epoch: int = 0
    until: float | None = None
    probing: bool = False


class DecisionHealth:
    def __init__(self, limit):
        if type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError("INVALID_INFLIGHT_LIMIT")
        self._limit = limit
        self._states = {}
        self._draining = set()
        self._lock = Lock()

    def enter(self, key, now, *, ceiling=32):
        if type(key) is not str:
            raise ValueError("INVALID_PROVIDER")
        with self._lock:
            state = self._states.setdefault(key, _State())
            if state.until is not None and (now < state.until or state.probing):
                return None, "CIRCUIT_OPEN"
            if state.active >= min(self._limit, ceiling):
                return None, "PROVIDER_BUSY"
            state.active += 1
            state.probing = state.until is not None
            return (key, state, state.epoch), None

    def leave(self, ticket, healthy, now):
        with self._lock:
            key, state, epoch = ticket
            state.active -= 1
            # An older in-flight reply cannot close or reopen a later circuit.
            if epoch != state.epoch:
                return
            state.probing = False
            if healthy is True or (healthy is None and not state.failures):
                if not state.active:
                    del self._states[key]
                    return
            if healthy is None:
                return
            if healthy:
                state.failures = 0
                state.until = None
                return
            state.failures += 1
            if state.failures >= 3:
                state.epoch += 1
                state.until = now + 30

    def _retire(self, task, ticket, healthy, clock):
        # Keep a strong reference until the late coroutine actually exits.
        with self._lock:
            self._draining.add(task)

        def finished(done):
            with self._lock:
                self._draining.remove(done)
            if not done.cancelled():
                done.exception()
            self.leave(ticket, healthy, clock())

        task.add_done_callback(finished)


class ProviderCall:
    """Deadline for async providers on a live event loop, not a process kill."""

    def __init__(self, gate, ticket):
        self.gate = gate
        self.ticket = ticket
        self.task = None

    async def run(self, invoke, timeout):
        if self.task is not None or self.ticket is None:
            raise RuntimeError("CALL_ALREADY_USED")
        if timeout <= 0:
            raise TimeoutError
        self.task = asyncio.create_task(invoke())
        try:
            done, _ = await asyncio.wait((self.task,), timeout=timeout)
            if not done:
                raise TimeoutError
            return self.task.result()
        finally:
            if not self.task.done():
                # wait_for waits indefinitely if cancellation is suppressed.
                # Give cooperative providers one turn for normal cleanup.
                self.task.cancel()
                await asyncio.sleep(0)

    def release(self, healthy, clock):
        ticket, self.ticket = self.ticket, None
        if ticket is None:
            return
        if self.task is not None:
            if not self.task.done():
                self.gate._retire(self.task, ticket, healthy, clock)
                return
            if not self.task.cancelled():
                self.task.exception()
        self.gate.leave(ticket, healthy, clock())
