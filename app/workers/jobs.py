"""Background jobs: repository indexing, connector syncs, and pushing docs edits back to their source.

Indexing runs under a per-repo lock held in Mongo (`index_locks`), shared by every
workspace that connected the repo:
- one index per repo at a time, so two runs never write conflicting graphs
- a running index writes a heartbeat, with its progress, every `index_heartbeat_seconds`; a lock
  whose heartbeat stopped for `index_stale_seconds` belongs to a dead process (a deploy, a crash)
  and is reclaimable, and the recovery pass restarts that index once
- a member can cancel: the run stops within a heartbeat, and the graph it had stays
- a push that arrives mid-index is recorded and run before the lock is released
- a cancel drops the work queued before it; what's asked for after it (a repo connected again) still runs

The indexing itself lives in `app/knowledge_graph/pipeline.py`; this module
owns when it runs and what happens if it fails or stops.
"""

import asyncio
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any
from uuid import uuid4

import structlog
from neo4j.exceptions import Neo4jError, ServiceUnavailable, SessionExpired
from pymongo.errors import DuplicateKeyError

from app.blast_radius import model as ranking_model, service as blast_radius
from app.connectors import doc_sync, registry, repository as connectors, sync
from app.core.config import get_settings
from app.core.constants import ConnectorCategory, IndexStage, JobStatus, SlowService
from app.core.exceptions import ExternalServiceError
from app.core.time import utcnow
from app.db import mongo
from app.documents import service as documents
from app.embeddings import code as code_embeddings
from app.github import checkout, repository, service as github_service
from app.integrations import git_cli
from app.integrations.github_app import InstallationGone, get_github_app
from app.knowledge_graph import project_config
from app.knowledge_graph.build import GRAPH_BUILD_VERSION
from app.knowledge_graph.pipeline import IndexingPipeline
from app.knowledge_graph.progress import IndexProgress
from app.services.facts_repository import get_facts_store
from app.db.knowledge_graph_store import get_knowledge_graph_store

logger = structlog.get_logger("app.jobs")

# follow-up syncs one lock holder drains before releasing, so a push storm can't pin a worker
MAX_FOLLOW_UP_SYNCS = 3
# times the recovery pass restarts an index whose process died, before calling it failed
MAX_RECOVERIES = 1

#: stored in place of the driver's text, which names the database host and tells a member nothing (the log keeps it)
GRAPH_UNREACHABLE = "Couldn't reach the graph database. Try again in a few minutes."
GRAPH_TOO_SLOW = "The graph database took too long to respond. Try again in a few minutes."
INDEX_CANCELLED = "Indexing was cancelled."
#: parts of the codes Neo4j gives a write it ended for running past NEO4J_WRITE_TIMEOUT_SECONDS
GRAPH_WRITE_ENDED = ("TimedOut", "Terminated", "LockClientStopped")
INDEX_INTERRUPTED = "Indexing stopped unexpectedly. Try again."

# why a run's work was stopped from outside it: a member cancelled, or another run took the lock over
_CANCELLED = "cancelled"
_TAKEN_OVER = "taken_over"

# indexes the recovery pass restarted: the event loop keeps only weak references to tasks
_restarted: set[asyncio.Task] = set()


async def run_index(repo_full_name: str, *, full: bool = False) -> None:
    """Index a repo: `full` rebuilds from scratch, otherwise only changed files are re-read.

    The graph is shared by every workspace that connected the repo, so this runs once per repo.
    If another index holds the lock, the request is recorded and run by that holder.
    """
    run_id = uuid4().hex
    if not await _claim(repo_full_name, run_id):
        await _record_pending(repo_full_name, full)
        # the holder may have finished in between, leaving nobody to run what was just recorded
        if not await _claim(repo_full_name, run_id):
            logger.info("index_deferred_lock_held", repo=repo_full_name)
            return
        full = await _take_pending(repo_full_name) or full

    progress = IndexProgress()
    stopped: dict[str, str] = {}
    work = asyncio.create_task(_run_claimed(repo_full_name, full, progress))
    watcher = asyncio.create_task(_watch(repo_full_name, run_id, progress, work, stopped))
    was_cancelled = drained = False
    try:
        drained = await work
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            # the process is stopping: the heartbeat stops with it, and the recovery pass restarts the index
            raise
        if stopped.get("reason") == _CANCELLED:
            logger.info("index_cancelled", repo=repo_full_name, stage=progress.stage)
            was_cancelled = await _release_cancelled(repo_full_name, run_id, graph_touched=progress.graph_touched)
        else:
            logger.warning("index_taken_over", repo=repo_full_name)  # the run that took the lock carries on
    except Exception as exc:
        logger.exception("index_failed", repo=repo_full_name)
        was_cancelled = await _release(
            repo_full_name, run_id, JobStatus.FAILED, error=_failure_message(exc),
            graph_incomplete=progress.graph_touched,
        )
    else:
        was_cancelled = await _release(repo_full_name, run_id, JobStatus.DONE)
    finally:
        watcher.cancel()
    if was_cancelled or drained:
        pending_full = await _take_pending(repo_full_name)
        if pending_full is not None:
            logger.info("index_restarted_for_queued_work", repo=repo_full_name, full=pending_full)
            await run_index(repo_full_name, full=pending_full)


async def _run_claimed(repo_full_name: str, full: bool, progress: IndexProgress) -> bool:
    """Index, then the work queued meanwhile; False if more of it kept coming than one run takes on."""
    await _index(repo_full_name, full=full, progress=progress)
    for _ in range(MAX_FOLLOW_UP_SYNCS):
        pending_full = await _take_pending(repo_full_name)
        if pending_full is None:
            return True
        logger.info("index_draining_pending", repo=repo_full_name, full=pending_full)
        await _index(repo_full_name, full=pending_full, progress=progress)
    logger.warning("index_followups_exhausted", repo=repo_full_name)
    return False


async def _watch(
    repo_full_name: str, run_id: str, progress: IndexProgress, work: asyncio.Task, stopped: dict[str, str],
) -> None:
    """Beat for the run until it ends: record that it's alive and how far it got, and stop it when cancelled."""
    while True:
        await asyncio.sleep(get_settings().index_heartbeat_seconds)
        try:
            lock = await mongo.index_locks().find_one_and_update(
                {"_id": repo_full_name, "run_id": run_id},
                {"$set": {"heartbeat_at": utcnow(), "progress": progress.snapshot()}},
                projection={"cancel_requested_at": 1},
            )
        except Exception:
            # a Mongo blip: the next beat tries again, well inside `index_stale_seconds`
            logger.exception("index_heartbeat_failed", repo=repo_full_name)
            continue
        if lock is None or lock.get("cancel_requested_at"):
            stopped["reason"] = _TAKEN_OVER if lock is None else _CANCELLED
            work.cancel()
            return


def _failure_message(exc: Exception) -> str:
    """What a failed index shows members: a plain line when the graph database is down or too slow, else the error itself."""
    if isinstance(exc, (ServiceUnavailable, SessionExpired)):
        return GRAPH_UNREACHABLE
    if isinstance(exc, Neo4jError) and any(word in (exc.code or "") for word in GRAPH_WRITE_ENDED):
        return GRAPH_TOO_SLOW
    return str(exc)


async def _index(repo_full_name: str, *, full: bool, progress: IndexProgress) -> None:
    repo = await repository.find_any(repo_full_name)
    if repo is None:
        return  # disconnected everywhere while queued
    try:
        await _index_connected(repo, full=full, progress=progress)
    finally:
        # disconnected everywhere while it ran: the purge has been, so what this run wrote goes too
        if await repository.find_any(repo_full_name) is None:
            await github_service.purge(repo_full_name)


async def _index_connected(repo: dict, *, full: bool, progress: IndexProgress) -> None:
    repo_full_name = repo["repo_full_name"]
    # a graph written by an older builder has a different shape that an incremental diff would keep
    if repo.get("graph_build_version") != GRAPH_BUILD_VERSION and not full:
        logger.info("graph_rebuild_forced", repo=repo_full_name, stored=repo.get("graph_build_version"))
        full = True
    # a run that stopped part way through writing left a graph its stored facts don't describe
    if repo.get("graph_incomplete") and not full:
        logger.info("graph_rebuild_forced_incomplete", repo=repo_full_name)
        full = True

    progress.start(IndexStage.DOWNLOADING)
    try:
        token = await get_github_app().installation_token(repo["installation_id"])
    except InstallationGone:
        await repository.update_all(repo_full_name, {"access_status": "revoked"}, installation_id=repo["installation_id"])
        raise
    with progress.waiting_on(SlowService.GITHUB):
        workdir = await checkout.update(repo_full_name, token)
    version = await git_cli.current_commit(workdir)
    # a diff compares two graphs linked with today's settings, so files that only link differently would keep
    # their old edges; a graph indexed before this was recorded is left until its settings next change
    config = await asyncio.to_thread(project_config.fingerprint, workdir)
    if repo.get("graph_config", config) != config and not full:
        logger.info("graph_rebuild_forced", repo=repo_full_name, reason="project_config_changed")
        full = True

    if full:
        # stopped part way through writing, the graph is part new, part old, and the stored facts still
        # describe the old one, so the next index must rebuild rather than diff against them
        await repository.update_all(repo_full_name, {"graph_build_version": None})
    pipeline = IndexingPipeline(get_facts_store(), get_knowledge_graph_store())
    result = await pipeline.index(repo_full_name, workdir, version, full=full, progress=progress)

    await repository.update_all(repo_full_name, {
        "graph_version": result.version,
        "graph_build_version": result.build_version,
        "graph_config": config,
        "graph_stats": result.as_stats_document(),
        "graph_incomplete": False,
        "indexed_at": utcnow(),
    })
    progress.graph_touched = False  # the graph and its facts agree again, whatever happens next
    if code_embeddings.enabled():
        await _embed_code(
            repo, result.version, include_symbols=result.stats.get("symbol_layer") == "included", progress=progress,
        )
    if blast_radius.enabled():
        await _count_co_changes(repo_full_name, token, progress)


async def _embed_code(repo: dict, version: str, *, include_symbols: bool, progress: IndexProgress) -> None:
    """Keep the repo's code findable by meaning; the graph is already written, so failing here never fails the index."""
    repo_full_name = repo["repo_full_name"]
    facts = await get_facts_store().load_all(repo_full_name)
    try:
        counts = await code_embeddings.sync(
            repo_full_name, version, facts, include_symbols=include_symbols, workspace_id=repo["workspace_id"],
            progress=progress,
        )
    except ExternalServiceError:
        logger.warning("code_embeddings_unavailable", repo=repo_full_name)
        return
    except Exception:
        # a full Atlas tier or a lost connection: the next index tries again
        logger.exception("code_embeddings_failed", repo=repo_full_name)
        return
    # disconnected everywhere while it ran: the purge has been, so what this run wrote goes too
    if await repository.find_any(repo_full_name) is None:
        await code_embeddings.delete_repo(repo_full_name)
        return
    await repository.update_all(repo_full_name, {"graph_stats.embeddings": counts})


async def _count_co_changes(repo_full_name: str, token: str, progress: IndexProgress) -> None:
    """Count which files changed together; the graph is already written, so failing here never fails the index."""
    progress.start(IndexStage.HISTORY)
    try:
        outcome = await blast_radius.update(repo_full_name, token)
    except Exception:
        # git or Mongo trouble: the counts stay where they were, and the next index tries again
        logger.exception("co_changes_failed", repo=repo_full_name)
        return
    # disconnected everywhere while it ran: the purge has been, so what this run wrote goes too
    if await repository.find_any(repo_full_name) is None:
        await blast_radius.delete_repo(repo_full_name)
        return
    logger.info("co_changes_counted", repo=repo_full_name, **outcome)
    await _train_ranking_model(repo_full_name, progress)


async def _train_ranking_model(repo_full_name: str, progress: IndexProgress) -> None:
    """Train the repo's blast-radius ranking model when it's due; failing leaves the repo on the plain rules.

    The run's heartbeat keeps the lock alive through it: training runs in a worker process, so the event loop stays free.
    """
    progress.start(IndexStage.TRAINING)
    try:
        outcome = await ranking_model.train_if_due(repo_full_name)
    except Exception:
        logger.exception("ranking_model_failed", repo=repo_full_name)
        return
    if await repository.find_any(repo_full_name) is None:
        await blast_radius.delete_repo(repo_full_name)
        return
    logger.info("ranking_model", repo=repo_full_name, **outcome)


async def _claim(repo_full_name: str, run_id: str) -> bool:
    """Take the repo's indexing lock, reclaiming one whose run stopped beating (a crashed or restarted process)."""
    now = utcnow()
    try:
        # a held lock doesn't match, so the upsert collides with it on _id
        await mongo.index_locks().update_one(
            {"_id": repo_full_name, **repository.reclaimable_index_lock()},
            {"$set": {
                "started_at": now, "heartbeat_at": now, "run_id": run_id,
                "progress": None, "cancel_requested_at": None,
            }},
            upsert=True,
        )
    except DuplicateKeyError:
        return False
    await repository.update_all(repo_full_name, {
        "parse_status": JobStatus.IN_PROGRESS, "parse_started_at": now, "index_cancelled": False,
    })
    return True


async def _release(
    repo_full_name: str, run_id: str | None, status: str, error: str | None = None,
    *, cancelled: bool = False, graph_incomplete: bool = False,
) -> bool:
    """Free the lock and record how the run ended, unless the lock was taken over (that run reports instead).
    Returns whether a cancel was asked for, which a run can end without noticing.

    `run_id` None frees whatever holds it: the recovery pass giving up on a dead run.
    """
    # disconnected everywhere while it ran: the purge has been, so what this run wrote goes too, before a
    # repo connected again can be indexed
    if await repository.find_any(repo_full_name) is None:
        try:
            await github_service.purge(repo_full_name)
        except Exception:
            logger.exception("index_purge_failed", repo=repo_full_name)
    owner = {} if run_id is None else {"run_id": run_id}
    freed = await mongo.index_locks().find_one_and_update(
        {"_id": repo_full_name, **owner},
        {"$set": {
            "started_at": None, "heartbeat_at": None, "run_id": None, "progress": None,
            "cancel_requested_at": None, "recoveries": 0,
        }},
    )
    if freed is None and run_id is not None:
        return False
    fields: dict[str, Any] = {
        "parse_status": status, "parse_error": error, "parse_started_at": None, "index_cancelled": cancelled,
    }
    if graph_incomplete:
        fields["graph_incomplete"] = True
    await repository.update_all(repo_full_name, fields)
    return freed is not None and freed.get("cancel_requested_at") is not None


async def _release_cancelled(repo_full_name: str, run_id: str, *, graph_touched: bool) -> bool:
    """A cancelled re-index leaves the repo indexed, on the graph it had; a cancelled first index failed."""
    repo = await repository.find_any(repo_full_name)
    indexed = repo is not None and repo.get("indexed_at") is not None
    return await _release(
        repo_full_name, run_id, JobStatus.DONE if indexed else JobStatus.FAILED,
        error=None if indexed else INDEX_CANCELLED, cancelled=True, graph_incomplete=graph_touched,
    )


async def recover_interrupted_indexes() -> None:
    """Restart, once, an index whose process died part way (a deploy, a crash); after that, mark it failed.

    A repo still queued or running whose lock has stopped beating has nobody working on it. Prod runs
    one API process; were there several, two passes could restart the same index, and the lock would
    queue the second as a follow-up rather than run both.
    """
    stale_before = utcnow() - timedelta(seconds=get_settings().index_stale_seconds)
    stuck = await mongo.repos().distinct("repo_full_name", {
        "parse_status": {"$in": [JobStatus.PENDING, JobStatus.IN_PROGRESS]}, "updated_at": {"$lt": stale_before},
    })
    for repo_full_name in stuck:
        if await mongo.index_locks().count_documents({"_id": repo_full_name, **repository.live_index_lock()}):
            continue  # a live run: a long one, or one that this repo's queued request is waiting behind
        lock = await mongo.index_locks().find_one({"_id": repo_full_name}, {"recoveries": 1}) or {}
        if lock.get("recoveries", 0) >= MAX_RECOVERIES:
            logger.warning("index_interrupted_gave_up", repo=repo_full_name)
            await _release(repo_full_name, None, JobStatus.FAILED, error=INDEX_INTERRUPTED, graph_incomplete=True)
            continue
        await mongo.index_locks().update_one({"_id": repo_full_name}, {"$inc": {"recoveries": 1}}, upsert=True)
        logger.warning("index_restarted_after_interruption", repo=repo_full_name)
        # full: nothing says how far the dead run got with the graph
        _start(run_index(repo_full_name, full=True))


def _start(coroutine: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(coroutine)
    _restarted.add(task)
    task.add_done_callback(_restarted.discard)


async def _record_pending(repo_full_name: str, full: bool) -> None:
    fields = {"sync_requested_at": utcnow()}
    if full:
        fields["pending_full"] = True  # never downgraded by a later incremental request
    await mongo.index_locks().update_one({"_id": repo_full_name}, {"$set": fields})


async def _take_pending(repo_full_name: str) -> bool | None:
    """Atomically claim and clear queued work. Returns whether it's a full index, or None.

    None too for a run told to stop: what's queued by then was asked for since, and runs once that run has ended.
    """
    doc = await mongo.index_locks().find_one_and_update(
        {"_id": repo_full_name, "sync_requested_at": {"$ne": None}, "cancel_requested_at": None},
        {"$set": {"sync_requested_at": None, "pending_full": False}},
    )
    return None if doc is None else bool(doc.get("pending_full"))


async def run_connector_sync(workspace_id: str, provider: str, target_key: str) -> None:
    """Sync one target: a tracker project into work_items, or a docs space into documents.

    A chat channel has nothing to sync: its messages are pushed to us as they're posted.
    """
    category = registry.get(provider).category
    if category == ConnectorCategory.CHAT:
        return
    if category == ConnectorCategory.DOCUMENTS:
        await doc_sync.run_document_sync(workspace_id, provider, target_key)
    else:
        await sync.run_work_item_sync(workspace_id, provider, target_key)


# targets synced at once by the polling loop, so one slow space or project doesn't hold up the rest
RESYNC_CONCURRENCY = 4


async def resync_all_targets() -> None:
    """One polling pass over every connected target (polling, not webhooks: see app/connectors/sync.py)."""
    limit = asyncio.Semaphore(RESYNC_CONCURRENCY)

    async def one(target: dict) -> None:
        async with limit:
            await run_connector_sync(target["workspace_id"], target["provider"], target["key"])

    await asyncio.gather(*[one(target) for target in await connectors.all_targets()], return_exceptions=True)


async def resync_tracker_targets() -> None:
    """One polling pass over work-item targets only (Jira etc.); runs on the tracker interval."""
    limit = asyncio.Semaphore(RESYNC_CONCURRENCY)

    async def one(target: dict) -> None:
        if registry.has_work_items(target["provider"]):
            async with limit:
                await sync.run_work_item_sync(target["workspace_id"], target["provider"], target["key"])

    await asyncio.gather(*[one(target) for target in await connectors.all_targets()], return_exceptions=True)


async def resync_doc_targets() -> None:
    """One polling pass over document targets only (Confluence etc.); runs on the doc-sync interval."""
    limit = asyncio.Semaphore(RESYNC_CONCURRENCY)

    async def one(target: dict) -> None:
        if registry.get(target["provider"]).category == ConnectorCategory.DOCUMENTS:
            async with limit:
                await doc_sync.run_document_sync(target["workspace_id"], target["provider"], target["key"])

    await asyncio.gather(*[one(target) for target in await connectors.all_targets()], return_exceptions=True)


async def push_documents() -> None:
    """Send settled edits of mirrored pages back to their source."""
    await doc_sync.push_due()


async def purge_archived_documents() -> None:
    """Delete archived docs for good once they've been in the Archive past the retention period."""
    await documents.purge_expired(timedelta(days=get_settings().doc_archive_retention_days))
