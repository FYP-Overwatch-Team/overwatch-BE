"""A file's blast radius: the files most likely to need changing with it, and why.

The caller has already authorised the repository (see `require_connected_repo`); every
read below is scoped to it.
"""

from app.blast_radius import ranking, repository, service
from app.blast_radius.shortlist import current_files, shortlist
from app.core.constants import BlastRadiusMethod, CoChangeStatus
from app.core.exceptions import NotFoundError
from app.db import mongo


async def blast_radius(repo: dict, path: str, *, limit: int) -> dict:
    """The `limit` files most likely to change when `path` does in this connected repo."""
    if not service.enabled():
        raise NotFoundError("blast radius isn't available", error_code="blast_radius_unavailable")
    repo_full_name = repo["repo_full_name"]
    existing = await current_files(repo_full_name)
    if path not in existing:
        raise NotFoundError("no such file in this repository", error_code="file_not_found")

    candidates = await shortlist(repo_full_name, path, existing=existing)
    changes = await mongo.file_changes().find_one({"repo": repo_full_name, "path": path}, {"count": 1})
    ranked = ranking.rank(candidates, changes=changes["count"] if changes else 0, limit=limit)
    state = await repository.state(repo_full_name) or {}
    return {
        "repo_full_name": repo_full_name,
        "path": path,
        "ranked_by": BlastRadiusMethod.RULES,
        # how much history the counts rest on; zero while the first count hasn't finished
        "history_commits": state.get("commits", 0) if state.get("status") == CoChangeStatus.READY else 0,
        "file_commits": changes["count"] if changes else 0,
        "files": [_serialise(item) for item in ranked],
    }


def _serialise(item: ranking.Ranked) -> dict:
    candidate = item.candidate
    return {
        "path": candidate.path,
        "together_share": round(item.together_share, 3),
        "co_changes": candidate.co_changes,
        "co_changed_last": candidate.co_changed_last,
        "code_steps": candidate.code_steps,
        "code_ties": candidate.code_ties,
        "similarity": round(candidate.similarity, 3) if candidate.similarity is not None else None,
        "reasons": list(item.reasons),
    }
