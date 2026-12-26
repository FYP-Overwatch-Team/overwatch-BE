"""Keep each connected repo's co-change counts up to date with its commit history.

Runs after a repo is indexed, under the same per-repo lock, so two runs never count
the same repo at once. The history lives in its own contents-free copy under
`<repos_dir>/_history`, apart from the checkout indexing reads, which is never touched.

Counts catch up from the last commit counted. They are recounted from scratch when
that can't be trusted: a run that died partway (status left at `counting`), a force
push that removed the commit counts reached, or a rename among the new commits (the
renamed file's past counts sit under its old name).
"""

import asyncio
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import structlog

from app.blast_radius import history, repository
from app.core.config import get_settings
from app.core.constants import CoChangeStatus
from app.core.repo_identity import checkout_dir
from app.core.time import utcnow
from app.db import mongo
from app.github import checkout
from app.integrations import git_cli

logger = structlog.get_logger("app.blast_radius")

HISTORY_DIR = "_history"
# a count that hasn't shown signs of life for this long died with its process; a batch usually takes
# seconds, but one of 200 wide commits on a slow link can write a few hundred thousand pairs
COUNTING_STALE = timedelta(minutes=15)
# commits counted per batch: bounds the pairs held in memory before they go to Mongo
BATCH_COMMITS = 200


def enabled() -> bool:
    return get_settings().blast_radius_enabled


def history_dir(repo_full_name: str) -> Path:
    """Where a repo's history copy lives; repo names never start with `_`, so this can't collide with a checkout."""
    return checkout_dir(checkout.repos_root() / HISTORY_DIR, repo_full_name)


async def update(repo_full_name: str, token: str) -> dict:
    """Count the repo's commits not yet counted; returns what this run did, for the logs."""
    settings = get_settings()
    stored = await repository.state(repo_full_name)
    if _live(stored):
        return {"outcome": "busy"}  # another run is counting it now; commits past its tip come with the next index
    dest = await _sync_history(repo_full_name, token, max_commits=settings.co_change_history_max_commits)
    tip = await git_cli.current_commit(dest)

    since = await _counted_until(dest, stored, tip)
    if since == tip:
        return {"outcome": "up_to_date"}

    revisions = f"{since}..{tip}" if since else tip
    raw = await git_cli.history_log(dest, revisions, max_commits=settings.co_change_history_max_commits)
    commits = await asyncio.to_thread(history.parse_log, raw)
    # every commit ever counted, which a recount (capped at the newest commits) never takes back: the
    # ranking model's retraining counts from it
    seen = (stored or {}).get("seen_commits", (stored or {}).get("commits", 0))
    seen = seen + len(commits) if since else max(seen, len(commits))
    if since and any(commit.renames for commit in commits):
        since = None  # a rename moves past counts to a new name: recount the whole history under current names
        raw = await git_cli.history_log(dest, tip, max_commits=settings.co_change_history_max_commits)
        commits = await asyncio.to_thread(history.parse_log, raw)

    run = uuid4().hex
    if not await repository.claim(
        repo_full_name, run=run, target=tip, read=stored, fresh=since is None, seen_commits=seen,
    ):
        return {"outcome": "busy"}  # another run claimed it since this one looked
    pruned = 0
    if since is None:
        await repository.clear_counts(repo_full_name)
    else:
        pruned = await repository.prune(
            repo_full_name, pair_limit=settings.co_change_pair_limit,
            before=utcnow() - timedelta(days=settings.co_change_prune_after_days),
        )
    counted, skipped, dropped = await _count(repo_full_name, commits, run=run)
    finished = counted is not None and await repository.finish_counting(
        repo_full_name, run=run, commit=tip, commits=counted, skipped_large=skipped,
        last_commit_at=max((commit.at for commit in commits), default=None),
    )
    if not finished:
        return {"outcome": "taken_over"}
    return {"outcome": "recounted" if since is None else "caught_up", "commits": counted,
            "skipped_large": skipped, "pairs_pruned": pruned, "pairs_not_kept": dropped}


def _live(stored: dict | None) -> bool:
    """Whether another run is counting the repo now: it says so, and showed signs of life lately."""
    return bool(stored and stored.get("status") == CoChangeStatus.COUNTING
                and stored.get("updated_at") and stored["updated_at"] > utcnow() - COUNTING_STALE)


async def current_files(repo_full_name: str) -> set[str] | None:
    """Every file on the default branch as of the last count, code or not; None before there's a history copy."""
    dest = history_dir(repo_full_name)
    if not (dest / "HEAD").exists():
        return None
    try:
        return set(await git_cli.tracked_files(dest))
    except git_cli.GitCommandError:
        return None


async def delete_repo(repo_full_name: str) -> None:
    """Forget a disconnected repo's counts, ranking model and history copy."""
    await repository.clear(repo_full_name)
    await mongo.ranking_models().delete_one({"_id": repo_full_name})
    await checkout.remove_dir(history_dir(repo_full_name))


async def _sync_history(repo_full_name: str, token: str, *, max_commits: int) -> Path:
    dest = history_dir(repo_full_name)
    if (dest / "HEAD").exists():
        try:
            await git_cli.fetch_history(dest, repo_full_name, token)
            return dest
        except git_cli.GitCommandError as exc:
            logger.warning("history_fetch_failed_recloning", repo=repo_full_name, error=str(exc))
            await checkout.remove_dir(dest)
    checkout.ensure_private_repos_root()
    dest.parent.mkdir(exist_ok=True, mode=checkout.CHECKOUT_DIR_MODE)
    await git_cli.clone_history(repo_full_name, token, dest, max_commits=max_commits)
    return dest


async def _counted_until(dest: Path, stored: dict | None, tip: str) -> str | None:
    """The commit counts can safely continue from, or None when they must start over."""
    if not stored or stored.get("status") != CoChangeStatus.READY or not stored.get("commit"):
        return None
    if stored["commit"] == tip or await git_cli.is_ancestor(dest, stored["commit"], tip):
        return stored["commit"]
    return None


async def _count(repo_full_name: str, commits: list[history.Commit], *, run: str) -> tuple[int | None, int, int]:
    """Tally `commits` (newest first) in batches and add each to the stored counts; None counted if taken over."""
    settings = get_settings()
    names: dict[str, str] = {}
    counted = skipped = dropped = 0
    for start in range(0, len(commits), BATCH_COMMITS):
        if not await repository.heartbeat(repo_full_name, run):
            return None, skipped, dropped  # another run cleared or took the repo over: stop adding to its counts
        batch = commits[start:start + BATCH_COMMITS]
        tally = await asyncio.to_thread(
            history.tally, batch, max_files=settings.co_change_max_files_per_commit, names=names,
        )
        names = tally.names
        dropped += await repository.add(repo_full_name, tally, pair_limit=settings.co_change_pair_limit)
        counted += tally.commits
        skipped += tally.skipped_large
    return counted, skipped, dropped
