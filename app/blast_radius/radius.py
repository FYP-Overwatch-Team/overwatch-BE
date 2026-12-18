"""A file's blast radius: the files most likely to need changing with it, and why.

The caller has already authorised the repository (see `require_connected_repo`); every
read below is scoped to it.
"""

from datetime import datetime

import structlog

from app.blast_radius import model, ranking, repository, service
from app.blast_radius.facts import FileHistory
from app.blast_radius.shortlist import Candidate, current_files, shortlist
from app.core.constants import BlastRadiusMethod
from app.core.exceptions import NotFoundError
from app.core.time import utcnow
from app.db import mongo
from app.services.facts_repository import get_facts_store

logger = structlog.get_logger("app.blast_radius")

#: the most files one blast radius lists
MAX_FILES = 50


async def blast_radius(repo: dict, path: str, *, limit: int) -> dict:
    """The `limit` files most likely to change when `path` does in this connected repo."""
    if not service.enabled():
        raise NotFoundError("blast radius isn't available", error_code="blast_radius_unavailable")
    repo_full_name = repo["repo_full_name"]
    existing = await current_files(repo_full_name)
    if path not in existing:
        raise NotFoundError("no such file in this repository", error_code="file_not_found")

    candidates = await shortlist(repo_full_name, path, existing=existing)
    changes = await mongo.file_changes().find_one({"repo": repo_full_name, "path": path}, {"count": 1, "last_at": 1})
    changed_history = FileHistory(changes["count"], changes.get("last_at")) if changes else FileHistory()
    state = await repository.state(repo_full_name) or {}
    # "how long since" is measured from the newest counted commit, as the model learnt it (each
    # question from its own commit's time), so a repo quiet for a while doesn't look stale to it
    now = state.get("last_commit_at") or utcnow()
    method, ranked = await _rank(repo_full_name, path, candidates, changed_history, now=now, limit=limit)
    # a file can change with it without being code the diagram shows (.env.example, a lockfile)
    charted = await get_facts_store().parsed(repo_full_name, [item.candidate.path for item in ranked])
    return {
        "repo_full_name": repo_full_name,
        "path": path,
        "ranked_by": method,
        # how much history the counts rest on; zero until a first count or a recount finishes (a catch-up
        # keeps the total it had)
        "history_commits": state.get("commits", 0),
        "file_commits": changed_history.commits,
        "files": [_serialise(item, on_diagram=item.candidate.path in charted) for item in ranked],
    }


async def _rank(
    repo_full_name: str, path: str, candidates: list[Candidate], changed_history: FileHistory, *,
    now: datetime, limit: int,
) -> tuple[BlastRadiusMethod, list[ranking.Ranked]]:
    """By the repo's model where it has one in use, else (or should the model fail) by the plain rules."""
    try:
        booster = await model.active(repo_full_name)
        if booster is not None:
            histories = await _histories(repo_full_name, [candidate.path for candidate in candidates])
            return BlastRadiusMethod.MODEL, model.rank(
                booster, path, candidates, changed_history=changed_history, histories=histories,
                now=now, limit=limit,
            )
    except Exception:
        logger.exception("blast_radius_model_failed", repo=repo_full_name)
    return BlastRadiusMethod.RULES, ranking.rank(candidates, changed=path, changes=changed_history.commits, limit=limit)


async def _histories(repo_full_name: str, paths: list[str]) -> dict[str, FileHistory]:
    cursor = mongo.file_changes().find({"repo": repo_full_name, "path": {"$in": paths}}, {"path": 1, "count": 1, "last_at": 1})
    return {doc["path"]: FileHistory(doc["count"], doc.get("last_at")) async for doc in cursor}


def _serialise(item: ranking.Ranked, *, on_diagram: bool) -> dict:
    candidate = item.candidate
    return {
        "path": candidate.path,
        "on_diagram": on_diagram,
        "together_share": round(item.together_share, 3),
        "co_changes": candidate.co_changes,
        "co_changed_last": candidate.co_changed_last,
        "code_steps": candidate.code_steps,
        "code_ties": candidate.code_ties,
        "similarity": round(candidate.similarity, 3) if candidate.similarity is not None else None,
        "reasons": list(item.reasons),
    }
