"""Connected repositories (the `repos` collection).

A repo doc belongs to one workspace. Several workspaces can connect the same repo;
the checkout, facts and graph are keyed by repo name and shared between them.
"""

from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument

from app.core.config import get_settings
from app.core.constants import AccessStatus, JobStatus
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.repo_identity import validate_repo_full_name
from app.core.time import utcnow
from app.db import mongo


async def find(workspace_id: str, repo_full_name: str) -> dict | None:
    return await mongo.repos().find_one({"workspace_id": workspace_id, "repo_full_name": repo_full_name})


async def get_connected(workspace_id: str, repo_full_name: str) -> dict:
    validate_repo_full_name(repo_full_name)
    repo = await find(workspace_id, repo_full_name)
    if repo is None:
        raise NotFoundError("repository is not connected", error_code="repo_not_connected")
    return repo


async def get_readable(workspace_id: str, repo_full_name: str) -> dict:
    """A connected repo whose GitHub access still stands; its graph is not served after a revoke."""
    repo = await get_connected(workspace_id, repo_full_name)
    if repo.get("access_status", AccessStatus.ACTIVE) != AccessStatus.ACTIVE:
        raise ForbiddenError("GitHub access to this repository was revoked", error_code="repo_access_revoked")
    return repo


async def list_for_workspace(workspace_id: str) -> list[dict]:
    """The workspace's repos, each one being indexed with how far its index has got (`progress`)."""
    repos = [doc async for doc in mongo.repos().find({"workspace_id": workspace_id}).sort("connected_at", 1)]
    running = [repo["repo_full_name"] for repo in repos if repo["parse_status"] in (JobStatus.PENDING, JobStatus.IN_PROGRESS)]
    if not running:
        return repos
    now = utcnow()
    locks = {
        lock["_id"]: lock
        async for lock in mongo.index_locks().find(
            {"_id": {"$in": running}, **live_index_lock()},
            {"started_at": 1, "progress": 1, "cancel_requested_at": 1},
        )
    }
    for repo in repos:
        if lock := locks.get(repo["repo_full_name"]):
            repo["progress"] = {
                **(lock.get("progress") or {}),
                # elapsed by the server's clock, so a browser's wrong clock can't skew it
                "elapsed_seconds": max(0, int((now - _aware(lock["started_at"])).total_seconds())),
                "cancel_requested": lock.get("cancel_requested_at") is not None,
            }
    return repos


def live_index_lock() -> dict:
    """Matches an indexing lock whose run is alive: held, and beating within `index_stale_seconds`."""
    return {"started_at": {"$ne": None}, "heartbeat_at": {"$gte": _stale_before()}}


def reclaimable_index_lock() -> dict:
    """Matches an indexing lock nobody holds, or whose run stopped beating (a crash, a restart)."""
    return {"$or": [{"started_at": None}, {"heartbeat_at": {"$not": {"$gte": _stale_before()}}}]}


def _stale_before() -> datetime:
    return utcnow() - timedelta(seconds=get_settings().index_stale_seconds)


def _aware(moment: datetime) -> datetime:
    # the app's client reads datetimes back UTC-aware; the tests' mongomock hands them back naive
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


async def request_index_cancel(repo_full_name: str) -> bool:
    """Ask the repo's running index to stop, and drop what's queued behind it; False if none is running."""
    result = await mongo.index_locks().update_one(
        {"_id": repo_full_name, **live_index_lock()},
        {"$set": {"cancel_requested_at": utcnow(), "sync_requested_at": None, "pending_full": False}},
    )
    return result.matched_count > 0


async def insert(doc: dict) -> None:
    await mongo.repos().insert_one(doc)


async def update(workspace_id: str, repo_full_name: str, fields: dict) -> None:
    await mongo.repos().update_one(
        {"workspace_id": workspace_id, "repo_full_name": repo_full_name},
        {"$set": {**fields, "updated_at": utcnow()}},
    )


async def mark_pending(workspace_id: str, repo_full_name: str, stale_before: datetime) -> dict | None:
    """Queue a re-index unless one is already queued or running; returns None if it is.

    A queue or run older than `stale_before` was lost to a restart, so it can be retried; that's the
    same rule the indexing lock uses to reclaim it.
    """
    return await mongo.repos().find_one_and_update(
        {
            "workspace_id": workspace_id,
            "repo_full_name": repo_full_name,
            "$or": [
                {"parse_status": {"$nin": [JobStatus.PENDING, JobStatus.IN_PROGRESS]}},
                {"parse_status": JobStatus.PENDING, "updated_at": {"$lt": stale_before}},
                {"parse_status": JobStatus.IN_PROGRESS, "parse_started_at": {"$not": {"$gte": stale_before}}},
            ],
        },
        {"$set": {"parse_status": JobStatus.PENDING, "parse_error": None, "updated_at": utcnow()}},
        return_document=ReturnDocument.AFTER,
    )


async def delete(workspace_id: str, repo_full_name: str) -> None:
    await mongo.repos().delete_one({"workspace_id": workspace_id, "repo_full_name": repo_full_name})


async def connected_elsewhere(repo_full_name: str, workspace_id: str) -> bool:
    return await mongo.repos().count_documents(
        {"repo_full_name": repo_full_name, "workspace_id": {"$ne": workspace_id}}, limit=1,
    ) > 0


async def find_any(repo_full_name: str) -> dict | None:
    """One connection of the repo, preferring one GitHub still lets us read."""
    return await mongo.repos().find_one({"repo_full_name": repo_full_name}, sort=[("access_status", 1)])


async def update_all(repo_full_name: str, fields: dict, *, installation_id: int | None = None) -> None:
    """Every workspace's connection of the repo shares one index, so they're updated together."""
    query: dict = {"repo_full_name": repo_full_name}
    if installation_id is not None:
        query["installation_id"] = installation_id
    await mongo.repos().update_many(query, {"$set": {**fields, "updated_at": utcnow()}})


async def find_by_github_repo(github_repo_id: int, installation_id: int) -> list[dict]:
    """Every workspace's connection of one repo through one installation."""
    return [doc async for doc in mongo.repos().find({"github_repo_id": github_repo_id, "installation_id": installation_id})]


async def reattach(installation_id: int, github_repo_ids: list[int]) -> int:
    """Point repos at a (new) installation that can read them again, e.g. after the App is reinstalled."""
    result = await mongo.repos().update_many(
        {"github_repo_id": {"$in": github_repo_ids}},
        {"$set": {"installation_id": installation_id, "access_status": AccessStatus.ACTIVE, "updated_at": utcnow()}},
    )
    return result.modified_count


async def set_access_status(installation_id: int, status: str, *, github_repo_ids: list[int] | None = None) -> int:
    """Mark repos reachable (or not) after an installation changes; returns how many changed."""
    query: dict = {"installation_id": installation_id}
    if github_repo_ids is not None:
        query["github_repo_id"] = {"$in": github_repo_ids}
    result = await mongo.repos().update_many(query, {"$set": {"access_status": status, "updated_at": utcnow()}})
    return result.modified_count


async def all_repo_names() -> list[str]:
    return await mongo.repos().distinct("repo_full_name")
