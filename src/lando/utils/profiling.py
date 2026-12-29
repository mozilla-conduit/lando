import functools
import inspect
import multiprocessing
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import ParamSpec, TypeVar

from mozsystemmonitor.basemonitor import BaseResourceMonitor

P = ParamSpec("P")
R = TypeVar("R")

_recording = ContextVar("lando_profile_recording", default=False)
_profile_lock = threading.Lock()


@contextmanager
def profile() -> Iterator[BaseResourceMonitor]:
    """Record a profile of the block, with the markers recorded in its context only.

    Other requests served at the same time do not add their markers to it. The
    monitor is global to the process, so profiles are recorded one at a time.
    """
    with _profile_lock:
        multiprocessing.set_executable(os.path.join(sys.exec_prefix, "bin", "python3"))
        monitor = BaseResourceMonitor(poll_interval=0.1, metadata={"product": "lando"})
        monitor.start()
        token = _recording.set(True)
        try:
            yield monitor
        finally:
            _recording.reset(token)
            monitor.stop()


class marker:
    """Record the time a block or each call of a decorated function takes as a marker.

    Markers are only recorded inside `profile`, which `cProfileMiddleware` uses
    for a request with `profile=firefox`. When decorating a function, `text` is
    formatted with the arguments of each call by name. In a `with` block, `text`
    can be a function returning the text, which is only called when recording.
    """

    def __init__(self, name: str, text: str | Callable[[], str] = "") -> None:
        self.name = name
        self.text = text

    def __enter__(self) -> None:
        self.start = time.monotonic() if _recording.get() else None

    def __exit__(self, *exc_info) -> None:
        if self.start is not None:
            text = self.text() if callable(self.text) else self.text
            BaseResourceMonitor.record_marker(
                self.name, self.start, time.monotonic(), {"type": "Text", "text": text}
            )

    def __call__(self, func: Callable[P, R]) -> Callable[P, R]:
        signature = inspect.signature(func)

        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            if not _recording.get():
                return func(*args, **kwargs)

            arguments = signature.bind(*args, **kwargs)
            arguments.apply_defaults()
            with marker(self.name, self.text.format(**arguments.arguments)):
                return func(*args, **kwargs)

        return wrapper
