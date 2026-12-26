"""Co-change counts in Mongo: per repo, shared by every workspace that connected it (like the code graph).

Every write is an atomic `$inc`/`$max` upsert on the natural key, so counts never go
through a read-modify-write. A batch applied twice would double-count, which is what
the `counting` status guards: a run claims the repo (`claim`, atomic) before its first
batch and clears it after, and a run that finds it still set recounts the repo from
scratch, unless the run holding it showed signs of life lately (`heartbeat`): then it's
left to finish.
"""

from datetime import datetime

from pymongo import UpdateOne
from pymongo.errors import DuplicateKeyError

from app.blast_radius.history import Tally
from app.core.constants import CoChangeStatus
from app.core.time import utcnow
from app.db import mongo

# writes per bulk request; also how far over the pair limit one batch can go
WRITE_CHUNK = 1000
# how full (of the pair limit) a repo is before its weak, old pairs are pruned
PRUNE_WHEN_FULL = 0.9


async def state(repo: str) -> dict | None:
    return await mongo.co_change_state().find_one({"_id": repo})


async def claim(repo: str, *, run: str, target: str, read: dict | None, fresh: bool, seen_commits: int) -> bool:
    """Mark the repo as being counted by `run`, only if its state is still the one `read`; False if another run got there.

    Every write to the state moves `updated_at`, so it serves as the state's version: two runs
    that read the same state can't both claim it. `fresh` starts the totals over for a recount.
    `run` then keeps `updated_at` fresh with `heartbeat`.
    """
    now = utcnow()
    update = {"$set": {"status": CoChangeStatus.COUNTING, "target": target, "run": run, "updated_at": now,
                       "seen_commits": seen_commits}}
    if fresh:
        update["$unset"] = {"commit": "", "commits": "", "skipped_large": "", "last_commit_at": ""}
    try:
        if read is None:
            await mongo.co_change_state().insert_one({"_id": repo, **update["$set"]})
            return True
        result = await mongo.co_change_state().update_one({"_id": repo, "updated_at": read.get("updated_at")}, update)
    except DuplicateKeyError:
        return False
    return result.matched_count == 1


async def heartbeat(repo: str, run: str) -> bool:
    """Show `run` is still counting; False when another run took the repo over (or cleared it), so this one stops."""
    result = await mongo.co_change_state().update_one({"_id": repo, "run": run}, {"$set": {"updated_at": utcnow()}})
    return result.matched_count == 1


async def finish_counting(
    repo: str, *, run: str, commit: str, commits: int, skipped_large: int, last_commit_at: datetime | None,
) -> bool:
    """Mark `run`'s count done; False (and nothing changed) if another run took over meanwhile."""
    fields = {"status": CoChangeStatus.READY, "commit": commit, "updated_at": utcnow()}
    result = await mongo.co_change_state().update_one(
        {"_id": repo, "run": run},
        {
            "$set": fields,
            "$unset": {"target": "", "run": ""},
            "$inc": {"commits": commits, "skipped_large": skipped_large},
            **({"$max": {"last_commit_at": last_commit_at}} if last_commit_at else {}),
        },
    )
    return result.matched_count == 1


async def clear(repo: str) -> None:
    """Forget the repo's counts and where they reached, so the next run counts from scratch."""
    await clear_counts(repo)
    await mongo.co_change_state().delete_one({"_id": repo})


async def clear_counts(repo: str) -> None:
    """Forget the counts, keeping the state (a recount that has claimed it)."""
    await mongo.co_changes().delete_many({"repo": repo})
    await mongo.file_changes().delete_many({"repo": repo})


async def add(repo: str, counts: Tally, *, pair_limit: int) -> int:
    """Add `counts` to the stored totals; returns how many new pairs weren't stored because the repo is full.

    Once the repo holds `pair_limit` pairs, the ones already stored keep counting but no new
    ones are added. Pairs go strongest first, so what's kept is what matters most.
    """
    await _write(mongo.file_changes(), [
        UpdateOne(
            {"repo": repo, "path": path},
            {"$inc": {"count": count}, "$max": {"last_at": counts.file_last[path]}},
            upsert=True,
        )
        for path, count in counts.files.items()
    ])

    room = pair_limit - await mongo.co_changes().count_documents({"repo": repo})
    dropped = 0
    ordered = counts.pairs.most_common()
    for start in range(0, len(ordered), WRITE_CHUNK):
        chunk = ordered[start:start + WRITE_CHUNK]
        upsert = room > 0
        result = await _write(mongo.co_changes(), [_pair_update(repo, pair, count, counts.pair_last[pair], upsert)
                                                   for pair, count in chunk])
        if upsert:
            room -= result.upserted_count if result else 0
        else:
            dropped += len(chunk) - (result.matched_count if result else 0)
    return dropped


async def prune(repo: str, *, pair_limit: int, before: datetime) -> int:
    """Make room in a nearly full repo: forget the pairs that changed together once, last before `before`.

    Returns how many went. A pair that comes back starts counting again; one that changed
    together twice or more, or lately, is never pruned.
    """
    if await mongo.co_changes().count_documents({"repo": repo}) < pair_limit * PRUNE_WHEN_FULL:
        return 0
    result = await mongo.co_changes().delete_many({"repo": repo, "count": {"$lte": 1}, "last_at": {"$lt": before}})
    return result.deleted_count


def _pair_update(repo: str, pair: tuple[str, str], count: int, last_at: datetime, upsert: bool) -> UpdateOne:
    return UpdateOne(
        {"repo": repo, "a": pair[0], "b": pair[1]},
        {"$inc": {"count": count}, "$max": {"last_at": last_at}},
        upsert=upsert,
    )


async def _write(collection, operations: list[UpdateOne]):
    if not operations:
        return None
    result = None
    for start in range(0, len(operations), WRITE_CHUNK):
        result = await collection.bulk_write(operations[start:start + WRITE_CHUNK], ordered=False)
    return result
