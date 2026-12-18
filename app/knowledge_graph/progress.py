"""How far a running index has got, and whether an outside service is slowing it down.

Bookkeeping in memory only, with no I/O: the job that owns the run saves `snapshot()` with its
heartbeat, so a page reload, or another member, sees the same thing.
"""

import statistics
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from app.core.constants import IndexStage, SlowService

#: How long one call may take before the index reads as slow. A graph write is a chunk of up to 1,000
#: rows (well under a second normally), an embeddings call is one batch, GitHub is the whole download.
SLOW_AFTER_SECONDS = {
    SlowService.GRAPH_DATABASE: 10.0,
    SlowService.EMBEDDINGS: 20.0,
    SlowService.GITHUB: 120.0,
}
#: Calls remembered per service: it's slow while the middle one of these is over the limit, so one hiccup
#: doesn't make the warning flicker.
RECENT_CALLS = 3


class IndexProgress:
    """The step, how much of it is done, and the outside service being slow, if any."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.stage: IndexStage | None = None
        self.done = 0
        self.total: int | None = None
        #: whether this run got as far as writing the graph: if it then stops, the graph is part new, part old
        self.graph_touched = False
        self._recent: dict[SlowService, deque[float]] = {}
        self._waiting: dict[SlowService, float] = {}

    def start(self, stage: IndexStage, total: int | None = None) -> None:
        self.stage, self.done, self.total = stage, 0, total
        if stage in (IndexStage.SAVING, IndexStage.CLEANING):
            self.graph_touched = True
        # a slow service in the last step says nothing about this one
        self._recent.clear()

    def advance(self, count: int = 1) -> None:
        self.done += count

    @contextmanager
    def waiting_on(self, service: SlowService) -> Iterator[None]:
        """Time one call to `service`: one still running past its limit reads as slow too."""
        began = self._clock()
        self._waiting[service] = began
        try:
            yield
        finally:
            self._waiting.pop(service, None)
            self._recent.setdefault(service, deque(maxlen=RECENT_CALLS)).append(self._clock() - began)

    def slow(self) -> SlowService | None:
        now = self._clock()
        for service, began in self._waiting.items():
            if now - began > SLOW_AFTER_SECONDS[service]:
                return service
        for service, seconds in self._recent.items():
            if seconds and statistics.median(seconds) > SLOW_AFTER_SECONDS[service]:
                return service
        return None

    def snapshot(self) -> dict:
        return {"stage": self.stage, "done": self.done, "total": self.total, "slow": self.slow()}
