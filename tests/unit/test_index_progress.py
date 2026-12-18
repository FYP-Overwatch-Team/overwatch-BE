"""A running index's progress, and when it reads as slowed down by an outside service."""

import pytest

from app.core.constants import IndexStage, SlowService
from app.knowledge_graph.progress import SLOW_AFTER_SECONDS, IndexProgress

LIMIT = SLOW_AFTER_SECONDS[SlowService.GRAPH_DATABASE]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _call(progress: IndexProgress, clock: Clock, seconds: float, service=SlowService.GRAPH_DATABASE) -> None:
    with progress.waiting_on(service):
        clock.now += seconds


def test_a_step_starts_from_nothing_done():
    progress = IndexProgress()
    progress.start(IndexStage.SAVING, total=10)
    progress.advance(4)
    progress.start(IndexStage.CLEANING)

    assert progress.snapshot() == {"stage": IndexStage.CLEANING, "done": 0, "total": None, "slow": None}


def test_only_writing_the_graph_counts_as_touching_it():
    progress = IndexProgress()
    for stage in (IndexStage.DOWNLOADING, IndexStage.READING):
        progress.start(stage)
    assert not progress.graph_touched

    progress.start(IndexStage.SAVING)
    assert progress.graph_touched


def test_a_call_still_running_past_its_limit_is_slow(clock):
    """This morning's stuck write: nothing finished, so only the call in flight can say it's slow."""
    progress = IndexProgress(clock)
    progress.start(IndexStage.SAVING)

    with progress.waiting_on(SlowService.GRAPH_DATABASE):
        clock.now += LIMIT - 1
        assert progress.slow() is None
        clock.now += 2
        assert progress.slow() == SlowService.GRAPH_DATABASE


def test_one_slow_call_among_fast_ones_is_not_slow(clock):
    progress = IndexProgress(clock)
    progress.start(IndexStage.SAVING)
    for seconds in (0.5, LIMIT + 5, 0.5):
        _call(progress, clock, seconds)

    assert progress.slow() is None


def test_mostly_slow_calls_are_slow_until_they_speed_up(clock):
    progress = IndexProgress(clock)
    progress.start(IndexStage.SAVING)
    for seconds in (LIMIT + 1, LIMIT + 2):
        _call(progress, clock, seconds)
    assert progress.slow() == SlowService.GRAPH_DATABASE

    for seconds in (0.5, 0.5):
        _call(progress, clock, seconds)
    assert progress.slow() is None


def test_a_new_step_forgets_the_last_steps_slowness(clock):
    progress = IndexProgress(clock)
    progress.start(IndexStage.SAVING)
    _call(progress, clock, LIMIT + 1)

    progress.start(IndexStage.EMBEDDING)

    assert progress.slow() is None


def test_each_service_has_its_own_limit(clock):
    progress = IndexProgress(clock)
    progress.start(IndexStage.DOWNLOADING)
    _call(progress, clock, LIMIT + 1, SlowService.GITHUB)  # a long download is normal

    assert progress.slow() is None


def test_a_failed_call_still_counts(clock):
    progress = IndexProgress(clock)
    progress.start(IndexStage.SAVING)

    with pytest.raises(RuntimeError), progress.waiting_on(SlowService.GRAPH_DATABASE):
        clock.now += LIMIT + 1
        raise RuntimeError("timed out")

    assert progress.slow() == SlowService.GRAPH_DATABASE
