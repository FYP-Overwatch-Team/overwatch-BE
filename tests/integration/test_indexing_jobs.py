"""The repository index lock: mutual exclusion, crash recovery, no lost pushes."""

import asyncio
import contextlib
import shutil
import time
from datetime import timedelta
from pathlib import Path

import pytest
from neo4j.exceptions import Neo4jError, ServiceUnavailable

from app.blast_radius import service as blast_radius
from app.core.config import get_settings
from app.core.constants import IndexStage
from app.core.time import utcnow
from app.db import mongo
from app.github import checkout, repository, service as github_service
from app.integrations import git_cli
from app.integrations.github_app import InstallationGone
from app.knowledge_graph.build import GRAPH_BUILD_VERSION
from app.knowledge_graph.pipeline import IndexingPipeline, IndexResult
from app.knowledge_graph.progress import IndexProgress
from app.workers import jobs

USER = "user-1"
REPO = "octocat/hello-world"


async def _insert_repo(**overrides) -> None:
    await mongo.repos().insert_one({
        "workspace_id": USER,
        "repo_full_name": REPO,
        "installation_id": 9,
        "default_branch": "main",
        "parse_status": "pending",
        "parse_error": None,
        "parse_started_at": None,
        "connected_at": utcnow(),
        "updated_at": utcnow(),
        **overrides,
    })


async def _repo_doc() -> dict:
    return await mongo.repos().find_one({"workspace_id": USER, "repo_full_name": REPO})


async def _hold_lock(started_at, heartbeat_at=None) -> None:
    """A lock held by another run, beating at `heartbeat_at` (when it started, unless given)."""
    await mongo.index_locks().insert_one({
        "_id": REPO, "started_at": started_at, "heartbeat_at": heartbeat_at or started_at, "run_id": "another-run",
    })


async def _lock() -> dict:
    return await mongo.index_locks().find_one({"_id": REPO})


class _FakeApp:
    def __init__(self, error: Exception | None = None):
        self.error = error

    async def installation_token(self, installation_id):
        if self.error:
            raise self.error
        return "ghs_installation"


def _stub_checkout(monkeypatch, path: Path, app: _FakeApp | None = None) -> None:
    """No GitHub, no git: the checkout is whatever is at `path`."""
    async def update(repo_full_name, token):
        return path

    async def commit(_path):
        return "sha-abc"

    monkeypatch.setattr(jobs, "get_github_app", lambda: app or _FakeApp())
    monkeypatch.setattr(checkout, "update", update)
    monkeypatch.setattr(git_cli, "current_commit", commit)


@pytest.fixture
def record_index_calls(monkeypatch):
    """Replace the real indexing work with a recorder of the `full` flag."""
    calls: list[bool] = []

    async def fake_index(repo_full_name, *, full, progress):
        calls.append(full)

    monkeypatch.setattr(jobs, "_index", fake_index)
    return calls


async def test_index_runs_and_releases_the_lock(record_index_calls):
    await _insert_repo()

    await jobs.run_index(REPO, full=True)

    doc = await _repo_doc()
    assert record_index_calls == [True]
    assert doc["parse_status"] == "done"
    assert doc["parse_started_at"] is None


async def test_a_held_lock_defers_the_work_instead_of_running_it(record_index_calls):
    await _insert_repo(parse_status="in_progress", parse_started_at=utcnow())
    await _hold_lock(utcnow())

    await jobs.run_index(REPO)

    lock = await _lock()
    assert record_index_calls == []  # did not run concurrently
    assert lock["sync_requested_at"] is not None
    assert not lock.get("pending_full")


async def test_a_deferred_full_index_is_not_downgraded(record_index_calls):
    await _insert_repo(parse_status="in_progress", parse_started_at=utcnow())
    await _hold_lock(utcnow())

    await jobs.run_index(REPO, full=True)
    await jobs.run_index(REPO)

    assert (await _lock())["pending_full"] is True


async def test_a_stale_lock_from_a_crashed_run_is_reclaimed(record_index_calls):
    await _insert_repo(parse_status="in_progress", parse_started_at=utcnow() - timedelta(hours=2))
    await _hold_lock(utcnow() - timedelta(hours=2))

    await jobs.run_index(REPO, full=True)

    assert record_index_calls == [True]
    assert (await _repo_doc())["parse_status"] == "done"


async def test_the_lock_is_shared_by_every_workspace_with_the_repo(record_index_calls):
    """Two workspaces connecting one repo must not index its shared checkout and graph at once."""
    await _insert_repo()
    await mongo.repos().insert_one({"workspace_id": "team", "repo_full_name": REPO, "parse_status": "pending"})
    await _hold_lock(utcnow())

    await jobs.run_index(REPO, full=True)

    assert record_index_calls == []
    assert (await _lock())["pending_full"] is True


async def test_every_workspace_with_the_repo_sees_the_index_result(record_index_calls):
    await _insert_repo()
    await mongo.repos().insert_one({"workspace_id": "team", "repo_full_name": REPO, "parse_status": "pending"})

    await jobs.run_index(REPO, full=True)

    assert [doc["parse_status"] async for doc in mongo.repos().find({"repo_full_name": REPO})] == ["done", "done"]


async def test_a_push_arriving_as_the_index_finishes_is_still_run(record_index_calls, monkeypatch):
    """Recorded after the holder last looked for work, but before it gives up the lock."""
    await _insert_repo()
    take_pending, late, index, statuses = jobs._take_pending, iter([True]), jobs._index, []

    async def noting_status(repo_full_name, *, full, progress):
        statuses.append((await _repo_doc())["parse_status"])
        await index(repo_full_name, full=full, progress=progress)

    async def take_then_push(repo_full_name):
        taken = await take_pending(repo_full_name)
        if taken is None and next(late, False):
            await jobs._record_pending(repo_full_name, False)
        return taken

    monkeypatch.setattr(jobs, "_take_pending", take_then_push)
    monkeypatch.setattr(jobs, "_index", noting_status)
    await jobs.run_index(REPO, full=True)

    lock = await _lock()
    assert record_index_calls == [True, False]
    assert statuses == ["in_progress", "in_progress"]  # still running until the push has been indexed
    assert (lock["started_at"], lock["sync_requested_at"]) == (None, None)
    assert (await _repo_doc())["parse_status"] == "done"


async def test_work_recorded_after_the_holder_left_is_run_by_whoever_recorded_it(record_index_calls, monkeypatch):
    await _insert_repo(parse_status="in_progress", parse_started_at=utcnow())
    await _hold_lock(utcnow())
    record_pending = jobs._record_pending

    async def holder_leaves_first(repo_full_name, full):
        await jobs._release(repo_full_name, None, "done")
        await record_pending(repo_full_name, full)

    monkeypatch.setattr(jobs, "_record_pending", holder_leaves_first)
    await jobs.run_index(REPO, full=True)

    lock = await _lock()
    assert record_index_calls == [True]
    assert (lock["started_at"], lock["sync_requested_at"]) == (None, None)


async def test_a_push_arriving_mid_index_is_drained_before_release(monkeypatch):
    await _insert_repo()
    calls: list[bool] = []

    async def fake_index(repo_full_name, *, full, progress):
        calls.append(full)
        if len(calls) == 1:
            await jobs.run_index(repo_full_name)  # a webhook lands mid-index

    monkeypatch.setattr(jobs, "_index", fake_index)

    await jobs.run_index(REPO, full=True)

    assert calls == [True, False]
    assert (await _repo_doc())["parse_status"] == "done"
    assert (await _lock())["sync_requested_at"] is None


async def test_failure_releases_the_lock_and_records_the_error(monkeypatch):
    await _insert_repo()

    async def failing(repo_full_name, *, full, progress):
        raise RuntimeError("clone exploded")

    monkeypatch.setattr(jobs, "_index", failing)

    await jobs.run_index(REPO, full=True)

    doc = await _repo_doc()
    assert doc["parse_status"] == "failed"
    assert "clone exploded" in doc["parse_error"]
    assert doc["parse_started_at"] is None


async def test_an_uninstalled_app_marks_the_repo_revoked(monkeypatch, tmp_path):
    await _insert_repo()
    _stub_checkout(monkeypatch, tmp_path, _FakeApp(error=InstallationGone("gone")))

    await jobs.run_index(REPO, full=True)

    doc = await _repo_doc()
    assert doc["parse_status"] == "failed"
    assert doc["access_status"] == "revoked"


async def test_a_repo_disconnected_while_queued_is_skipped(monkeypatch, tmp_path):
    _stub_checkout(monkeypatch, tmp_path)
    await jobs._index(REPO, full=True, progress=IndexProgress())  # no repo doc: nothing to do, no error


async def test_indexing_a_real_checkout_writes_a_graph(monkeypatch, tmp_path, graph_store):
    """The job runs the pipeline over a real checkout and records what it did."""
    fixtures = Path(__file__).parent.parent / "regression" / "fixtures" / "sample_repo_py"
    shutil.copytree(fixtures, tmp_path / "repo")
    _stub_checkout(monkeypatch, tmp_path / "repo")
    await _insert_repo()

    await jobs.run_index(REPO, full=True)

    doc = await _repo_doc()
    assert doc["parse_status"] == "done"
    assert doc["graph_version"] == "sha-abc"
    assert doc["graph_stats"]["files"] == 4
    assert f"{REPO}:api/handlers.py" in await graph_store.node_ids(REPO)


async def test_indexing_does_not_block_the_event_loop(monkeypatch, tmp_path):
    """Indexing is CPU-bound, so it must run in a worker thread."""
    from app.knowledge_graph import pipeline as pipeline_module

    await _insert_repo()
    (tmp_path / "app.py").write_text("x = 1\n")

    def slow_hash(files):
        time.sleep(0.4)  # stands in for the CPU-bound stages
        return {}

    monkeypatch.setattr(pipeline_module, "_hash_files", slow_hash)
    _stub_checkout(monkeypatch, tmp_path)

    stalls: list[float] = []

    async def heartbeat():
        last = time.perf_counter()
        while True:
            await asyncio.sleep(0.02)
            now = time.perf_counter()
            stalls.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    await jobs.run_index(REPO, full=True)
    beat.cancel()

    # inline parsing would stall the loop for the full 0.4s
    assert stalls and max(stalls) < 0.25
    assert (await _repo_doc())["parse_status"] == "done"


@pytest.fixture
def record_pipeline_full_flag(monkeypatch, tmp_path):
    calls: list[bool] = []

    async def fake_pipeline_index(self, repo_full_name, checkout, version, *, full, progress):
        calls.append(full)
        return IndexResult(repo_full_name=repo_full_name, version=version, files_indexed=0)

    monkeypatch.setattr(IndexingPipeline, "index", fake_pipeline_index)
    _stub_checkout(monkeypatch, tmp_path)
    return calls


async def test_a_full_index_that_failed_part_way_is_rebuilt_by_the_next_one(monkeypatch, tmp_path, graph_store):
    fixtures = Path(__file__).parent.parent / "regression" / "fixtures" / "sample_repo_py"
    shutil.copytree(fixtures, tmp_path / "repo")
    _stub_checkout(monkeypatch, tmp_path / "repo")
    await _insert_repo()
    await jobs.run_index(REPO, full=True)
    whole = await graph_store.node_ids(REPO)

    async def fail(delta):
        raise ConnectionError("graph database went away")

    with monkeypatch.context() as broken:
        broken.setattr(graph_store, "apply", fail)
        await jobs.run_index(REPO, full=True)
    assert (await _repo_doc())["parse_status"] == "failed"
    await jobs.run_index(REPO)  # the next push

    assert (await _repo_doc())["parse_status"] == "done"
    assert await graph_store.node_ids(REPO) == whole


async def test_a_graph_from_an_older_builder_is_rebuilt_not_patched(record_pipeline_full_flag):
    """A builder change leaves nodes the new snapshot has no opinion about, so an
    incremental diff would keep the old shape forever. Only a rebuild is correct."""
    await _insert_repo(graph_build_version=GRAPH_BUILD_VERSION - 1)

    await jobs._index(REPO, full=False, progress=IndexProgress())
    assert record_pipeline_full_flag == [True], "an out-of-date shape must force a full rebuild"

    # now current, so an incremental sync stays incremental
    record_pipeline_full_flag.clear()
    await jobs._index(REPO, full=False, progress=IndexProgress())
    assert record_pipeline_full_flag == [False]
    assert (await _repo_doc())["graph_build_version"] == GRAPH_BUILD_VERSION


async def test_a_graph_with_no_recorded_shape_is_rebuilt(record_pipeline_full_flag):
    await _insert_repo()
    await jobs._index(REPO, full=False, progress=IndexProgress())
    assert record_pipeline_full_flag == [True]


async def test_a_changed_alias_table_relinks_files_that_didnt_change(monkeypatch, tmp_path, graph_store):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "util.ts").write_text("export function helper() { return 1; }\n")
    (tmp_path / "app.ts").write_text('import { helper } from "@/util";\nhelper();\n')
    _stub_checkout(monkeypatch, tmp_path)
    await _insert_repo()
    await jobs.run_index(REPO, full=True)
    imported = (f"{REPO}:app.ts", f"{REPO}:src/util.ts", "IMPORTS")
    assert imported not in _edges(graph_store)

    (tmp_path / "tsconfig.json").write_text('{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}')
    await jobs.run_index(REPO)

    assert imported in _edges(graph_store)


def _edges(graph_store) -> set[tuple[str, str, str]]:
    return {(edge["source"], edge["target"], edge["type"]) for edge in graph_store.edges.values()}


@pytest.fixture
def record_co_change_runs(monkeypatch, record_pipeline_full_flag):
    """Indexing with the real job but no pipeline work, recording what the co-change step is asked to do."""
    calls: list[tuple[str, str]] = []

    async def fake_update(repo_full_name, token):
        calls.append((repo_full_name, token))
        return {"outcome": "up_to_date"}

    monkeypatch.setattr(blast_radius, "update", fake_update)
    return calls


async def test_co_changes_are_not_counted_while_blast_radius_is_off(record_co_change_runs):
    await _insert_repo()

    await jobs.run_index(REPO, full=True)

    assert record_co_change_runs == []
    assert (await _repo_doc())["parse_status"] == "done"


async def test_co_changes_are_counted_after_an_index_when_on(monkeypatch, record_co_change_runs):
    monkeypatch.setenv("BLAST_RADIUS_ENABLED", "true")
    get_settings.cache_clear()
    await _insert_repo()

    await jobs.run_index(REPO, full=True)

    assert record_co_change_runs == [(REPO, "ghs_installation")]


async def test_a_co_change_failure_never_fails_the_index(monkeypatch, record_pipeline_full_flag):
    monkeypatch.setenv("BLAST_RADIUS_ENABLED", "true")
    get_settings.cache_clear()

    async def exploding(repo_full_name, token):
        raise RuntimeError("history fetch exploded")

    monkeypatch.setattr(blast_radius, "update", exploding)
    await _insert_repo()

    await jobs.run_index(REPO, full=True)

    doc = await _repo_doc()
    assert doc["parse_status"] == "done"
    assert doc["parse_error"] is None


async def test_stopping_while_counting_history_keeps_the_new_graph_whole(monkeypatch, tmp_path, fast_heartbeat):
    """The blast-radius steps run after the graph is saved: stopping there leaves a complete graph."""
    monkeypatch.setenv("BLAST_RADIUS_ENABLED", "true")
    get_settings.cache_clear()
    counting = asyncio.Event()

    async def saving_index(self, repo_full_name, checkout, version, *, full, progress):
        progress.start(IndexStage.SAVING, total=1)  # writes the graph, as a real index does
        return IndexResult(repo_full_name=repo_full_name, version=version, files_indexed=0)

    monkeypatch.setattr(IndexingPipeline, "index", saving_index)
    _stub_checkout(monkeypatch, tmp_path)

    async def slow_update(repo_full_name, token):
        counting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(blast_radius, "update", slow_update)
    await _insert_repo(indexed_at=utcnow(), graph_version="sha-old")
    run = asyncio.create_task(jobs.run_index(REPO, full=True))
    await asyncio.wait_for(counting.wait(), 5)
    await _until(lambda: _stage_is(IndexStage.HISTORY))

    assert await repository.request_index_cancel(REPO)
    await asyncio.wait_for(run, 5)

    doc = await _repo_doc()
    assert doc["parse_status"] == "done" and doc["index_cancelled"] is True
    assert doc["graph_incomplete"] is False  # saved before it stopped, so the next index needn't rebuild
    assert doc["graph_version"] != "sha-old"


async def _stage_is(stage: IndexStage) -> bool:
    lock = await _lock()
    return (lock.get("progress") or {}).get("stage") == stage


# --- cancelling, progress, and runs that die -------------------------------------------------


@pytest.fixture
def fast_heartbeat(monkeypatch):
    monkeypatch.setenv("INDEX_HEARTBEAT_SECONDS", "0.01")
    get_settings.cache_clear()


async def _until(check, seconds: float = 5) -> None:
    async def wait():
        while not await check():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), seconds)


async def _start_blocked_run(monkeypatch, stage: IndexStage = IndexStage.DOWNLOADING) -> asyncio.Task:
    """An index that reaches `stage`, 4 of 10 done, then waits there until it's stopped."""
    reached = asyncio.Event()

    async def blocked(repo_full_name, *, full, progress):
        progress.start(stage, total=10)
        progress.advance(4)
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(jobs, "_index", blocked)
    run = asyncio.create_task(jobs.run_index(REPO, full=True))
    await asyncio.wait_for(reached.wait(), 5)
    return run


async def _heartbeat_written() -> bool:
    return bool((await _lock() or {}).get("progress"))


async def test_a_running_index_shows_its_progress_to_the_workspace(fast_heartbeat, monkeypatch):
    await _insert_repo()
    run = await _start_blocked_run(monkeypatch)
    await _until(_heartbeat_written)

    [repo] = await repository.list_for_workspace(USER)

    assert repo["progress"] == {
        "stage": "downloading", "done": 4, "total": 10, "slow": None, "elapsed_seconds": 0, "cancel_requested": False,
    }
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run


async def test_a_dead_runs_progress_is_not_shown(monkeypatch):
    long_ago = utcnow() - timedelta(minutes=10)
    await _insert_repo(parse_status="in_progress")
    await _hold_lock(long_ago)
    await mongo.index_locks().update_one({"_id": REPO}, {"$set": {"progress": {"stage": "saving"}}})

    [repo] = await repository.list_for_workspace(USER)

    assert "progress" not in repo


async def test_cancelling_a_re_index_keeps_the_graph_it_had(fast_heartbeat, monkeypatch):
    await _insert_repo(indexed_at=utcnow(), graph_version="sha-old")
    run = await _start_blocked_run(monkeypatch)

    assert await repository.request_index_cancel(REPO)
    await asyncio.wait_for(run, 5)

    doc = await _repo_doc()
    assert doc["parse_status"] == "done" and doc["parse_error"] is None
    assert doc["index_cancelled"] is True
    assert doc["graph_version"] == "sha-old"
    assert "graph_incomplete" not in doc  # stopped before writing anything
    lock = await _lock()
    assert lock["started_at"] is None and lock["run_id"] is None and lock["cancel_requested_at"] is None


async def test_cancelling_a_first_index_fails_it_plainly(fast_heartbeat, monkeypatch):
    await _insert_repo()
    run = await _start_blocked_run(monkeypatch)

    await repository.request_index_cancel(REPO)
    await asyncio.wait_for(run, 5)

    doc = await _repo_doc()
    assert doc["parse_status"] == "failed"
    assert doc["parse_error"] == jobs.INDEX_CANCELLED
    assert doc["index_cancelled"] is True


async def _reconnect() -> None:
    await github_service.disconnect(USER, REPO)
    await _insert_repo()
    await jobs.run_index(REPO, full=True)  # what connecting queues, behind the run still stopping


async def test_a_repo_reconnected_while_its_old_index_stops_is_indexed_again(fast_heartbeat, monkeypatch):
    calls: list[bool] = []
    started = asyncio.Event()

    async def index(repo_full_name, *, full, progress):
        calls.append(full)
        if len(calls) == 1:
            started.set()
            await asyncio.sleep(30)

    monkeypatch.setattr(jobs, "_index", index)
    await _insert_repo()
    run = asyncio.create_task(jobs.run_index(REPO))
    await started.wait()

    await _reconnect()
    await asyncio.wait_for(run, 5)

    doc = await _repo_doc()
    assert calls == [False, True]
    assert (doc["parse_status"], doc["parse_error"], doc["index_cancelled"]) == ("done", None, False)
    assert (await _lock())["started_at"] is None


async def test_a_reconnected_repo_is_indexed_when_its_old_index_fails_on_the_purged_files(monkeypatch):
    calls: list[bool] = []

    async def index(repo_full_name, *, full, progress):
        calls.append(full)
        if len(calls) == 1:
            await _reconnect()
            raise FileNotFoundError("the checkout is gone")

    monkeypatch.setattr(jobs, "_index", index)
    await _insert_repo()

    await jobs.run_index(REPO)

    assert calls == [False, True]
    assert (await _repo_doc())["parse_status"] == "done"


async def test_an_old_cancel_doesnt_stop_the_index_a_reconnect_queued(monkeypatch):
    monkeypatch.setenv("INDEX_HEARTBEAT_SECONDS", "0.2")
    get_settings.cache_clear()
    finished: list[bool] = []

    async def index(repo_full_name, *, full, progress):
        if not finished:
            await _reconnect()  # the old run ends before it notices the cancel
        else:
            await asyncio.sleep(0.5)  # long enough for a heartbeat
        finished.append(full)

    monkeypatch.setattr(jobs, "_index", index)
    await _insert_repo()

    await asyncio.wait_for(jobs.run_index(REPO), 5)

    assert finished == [False, True]
    assert (await _repo_doc())["parse_status"] == "done"


async def test_a_run_told_to_stop_leaves_what_is_queued_for_after_it():
    """Taken by a run about to be stopped, it would be lost with it."""
    await _insert_repo()
    await _hold_lock(utcnow())
    await repository.request_index_cancel(REPO)
    await jobs.run_index(REPO, full=True)

    while_stopping = await jobs._take_pending(REPO)
    was_cancelled = await jobs._release(REPO, "another-run", "done")

    assert (while_stopping, was_cancelled, await jobs._take_pending(REPO)) == (None, True, True)


async def test_a_reconnected_repo_isnt_indexed_until_the_old_index_has_cleaned_up(monkeypatch):
    events: list[str] = []
    queued: list[asyncio.Task] = []

    async def index(repo_full_name, *, full, progress):
        events.append("index")
        if len(events) == 1:
            await github_service.disconnect(USER, REPO)

    async def purge(repo_full_name):
        events.append("purge")
        if events.count("purge") == 2:  # the old index's own, after the disconnect's
            await _insert_repo()
            queued.append(asyncio.create_task(jobs.run_index(REPO, full=True)))
            await asyncio.sleep(0.05)
        events.append("purged")

    monkeypatch.setattr(jobs, "_index", index)
    monkeypatch.setattr(github_service, "purge", purge)
    await _insert_repo()

    await jobs.run_index(REPO)
    await asyncio.gather(*queued)

    assert events == ["index", "purge", "purged", "purge", "purged", "index"]
    assert (await _repo_doc())["parse_status"] == "done"


async def test_a_failed_clean_up_still_frees_the_lock(monkeypatch):
    async def index(repo_full_name, *, full, progress):
        await mongo.repos().delete_many({"repo_full_name": repo_full_name})

    async def purge(repo_full_name):
        raise ServiceUnavailable("down")

    monkeypatch.setattr(jobs, "_index", index)
    monkeypatch.setattr(github_service, "purge", purge)
    await _insert_repo()

    await jobs.run_index(REPO)

    assert (await _lock())["started_at"] is None


async def test_cancelling_drops_what_was_queued_before_it(fast_heartbeat, monkeypatch):
    await _insert_repo()
    run = await _start_blocked_run(monkeypatch)
    await jobs.run_index(REPO, full=True)

    await github_service.cancel_index(USER, REPO)
    await asyncio.wait_for(run, 5)

    lock = await _lock()
    assert (lock["sync_requested_at"], lock["pending_full"]) == (None, False)
    assert (await _repo_doc())["parse_error"] == jobs.INDEX_CANCELLED


async def test_the_next_index_clears_the_cancelled_note(record_index_calls):
    await _insert_repo(index_cancelled=True)

    await jobs.run_index(REPO, full=True)

    assert (await _repo_doc())["index_cancelled"] is False


async def test_a_run_cancelled_while_writing_the_graph_marks_it_incomplete(fast_heartbeat, monkeypatch):
    await _insert_repo(indexed_at=utcnow())
    run = await _start_blocked_run(monkeypatch, IndexStage.SAVING)

    await repository.request_index_cancel(REPO)
    await asyncio.wait_for(run, 5)

    assert (await _repo_doc())["graph_incomplete"] is True


async def test_a_failure_while_writing_the_graph_marks_it_incomplete(monkeypatch):
    await _insert_repo()

    async def fails_while_saving(repo_full_name, *, full, progress):
        progress.start(IndexStage.SAVING)
        raise RuntimeError("connection dropped")

    monkeypatch.setattr(jobs, "_index", fails_while_saving)

    await jobs.run_index(REPO, full=True)

    doc = await _repo_doc()
    assert doc["parse_status"] == "failed" and doc["graph_incomplete"] is True


async def test_an_incomplete_graph_is_rebuilt_not_patched(record_pipeline_full_flag):
    """Its stored facts no longer describe it, so a diff against them would leave the half-written part as is."""
    await _insert_repo(graph_build_version=GRAPH_BUILD_VERSION, graph_incomplete=True)

    await jobs._index(REPO, full=False, progress=IndexProgress())
    assert record_pipeline_full_flag == [True]
    assert (await _repo_doc())["graph_incomplete"] is False

    record_pipeline_full_flag.clear()
    await jobs._index(REPO, full=False, progress=IndexProgress())
    assert record_pipeline_full_flag == [False]


async def test_cancel_finds_nothing_to_stop_without_a_live_run():
    assert not await repository.request_index_cancel(REPO)

    await _hold_lock(utcnow() - timedelta(minutes=10))  # its process died
    assert not await repository.request_index_cancel(REPO)


async def test_a_run_whose_lock_was_taken_over_stops_without_reporting(fast_heartbeat, monkeypatch):
    """Taken for dead (its heartbeat stalled) and reclaimed: the run that took the lock reports, not this one."""
    await _insert_repo()
    run = await _start_blocked_run(monkeypatch)

    await mongo.index_locks().update_one({"_id": REPO}, {"$set": {"run_id": "another-run"}})
    await asyncio.wait_for(run, 5)

    assert (await _repo_doc())["parse_status"] == "in_progress"
    assert (await _lock())["run_id"] == "another-run"


async def test_a_stopping_process_leaves_the_lock_for_recovery(monkeypatch):
    await _insert_repo()
    run = await _start_blocked_run(monkeypatch)

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    lock = await _lock()
    assert lock["started_at"] is not None  # still held, so its stopped heartbeat marks it dead
    assert (await _repo_doc())["parse_status"] == "in_progress"


async def test_a_repo_disconnected_while_indexing_has_what_the_run_wrote_purged(monkeypatch):
    await _insert_repo()
    purged: list[str] = []

    async def disconnected_meanwhile(repo_full_name, *, full, progress):
        await mongo.repos().delete_many({"repo_full_name": repo_full_name})

    async def purge(repo_full_name):
        purged.append(repo_full_name)

    monkeypatch.setattr(jobs, "_index", disconnected_meanwhile)
    monkeypatch.setattr(github_service, "purge", purge)

    await jobs.run_index(REPO, full=True)

    assert purged == [REPO]


async def test_a_graph_write_ended_by_its_time_limit_records_a_plain_error(monkeypatch):
    await _insert_repo()

    async def failing(repo_full_name, *, full, progress):
        raise Neo4jError._hydrate_neo4j(code="Neo.ClientError.Transaction.LockClientStopped", message="stopped")

    monkeypatch.setattr(jobs, "_index", failing)

    await jobs.run_index(REPO, full=True)

    assert (await _repo_doc())["parse_error"] == jobs.GRAPH_TOO_SLOW


@pytest.fixture
def record_restarts(monkeypatch):
    calls: list[tuple[str, bool]] = []

    async def run_index(repo_full_name, *, full=False):
        calls.append((repo_full_name, full))

    monkeypatch.setattr(jobs, "run_index", run_index)
    return calls


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def test_recovery_restarts_an_index_whose_process_died(record_restarts):
    long_ago = utcnow() - timedelta(minutes=10)
    await _insert_repo(parse_status="in_progress", updated_at=long_ago)
    await _hold_lock(long_ago)

    await jobs.recover_interrupted_indexes()
    await _settle()

    assert record_restarts == [(REPO, True)]
    assert (await _lock())["recoveries"] == 1


async def test_recovery_restarts_a_request_lost_before_it_ran(record_restarts):
    await _insert_repo(parse_status="pending", updated_at=utcnow() - timedelta(minutes=10))  # never claimed

    await jobs.recover_interrupted_indexes()
    await _settle()

    assert record_restarts == [(REPO, True)]


async def test_recovery_gives_up_after_one_restart(record_restarts):
    long_ago = utcnow() - timedelta(minutes=10)
    await _insert_repo(parse_status="in_progress", updated_at=long_ago)
    await _hold_lock(long_ago)
    await mongo.index_locks().update_one({"_id": REPO}, {"$set": {"recoveries": 1}})

    await jobs.recover_interrupted_indexes()
    await _settle()

    assert record_restarts == []
    doc = await _repo_doc()
    assert doc["parse_status"] == "failed" and doc["parse_error"] == jobs.INDEX_INTERRUPTED
    assert doc["graph_incomplete"] is True
    lock = await _lock()
    assert lock["started_at"] is None and lock["recoveries"] == 0


async def test_recovery_leaves_live_finished_and_fresh_indexes_alone(record_restarts):
    long_ago = utcnow() - timedelta(minutes=10)
    await _insert_repo(parse_status="in_progress", updated_at=long_ago)
    await _hold_lock(long_ago, heartbeat_at=utcnow())  # a long run, still beating
    await mongo.repos().insert_one({"workspace_id": USER, "repo_full_name": "a/done", "parse_status": "done", "updated_at": long_ago})
    await mongo.repos().insert_one({"workspace_id": USER, "repo_full_name": "a/queued", "parse_status": "pending", "updated_at": utcnow()})

    await jobs.recover_interrupted_indexes()
    await _settle()

    assert record_restarts == []
