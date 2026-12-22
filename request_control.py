"""Request identity travels with work, including asyncio.to_thread and planner workers."""
from concurrent.futures import Future
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from threading import Event, Thread
from uuid import uuid4
import time


class Cancelled(InterruptedError):
    pass


@dataclass
class Request:
    should_abort: object = None
    request_id: str = field(default_factory=lambda: uuid4().hex)
    cancel_event: Event = field(default_factory=Event)

    def cancelled(self):
        if not self.cancel_event.is_set() and self.should_abort and self.should_abort():
            self.cancel_event.set()
        return self.cancel_event.is_set()

    def check(self):
        if self.cancelled():
            raise Cancelled('Request cancelled')


current = ContextVar('unhandy_request', default=None)


def check():
    req = current.get()
    if req:
        req.check()


def interruptible(fn, *args, **kwargs):
    """For blocking inference ONLY. Discard late answers; never detach a mutation."""
    req = current.get()
    if not req:
        return fn(*args, **kwargs)
    req.check()
    result = Future()
    ctx = copy_context()

    def run():
        try:
            result.set_result(ctx.run(fn, *args, **kwargs))
        except BaseException as exc:
            result.set_exception(exc)

    Thread(target=run, daemon=True, name='inference-' + req.request_id[:8]).start()
    deadline = time.monotonic() + 40
    while not result.done():
        req.check()
        if time.monotonic() >= deadline:
            req.cancel_event.set()
            raise TimeoutError('Inference deadline exceeded')
        try:
            result.result(.025)
        except TimeoutError:
            pass
    req.check()
    return result.result()
