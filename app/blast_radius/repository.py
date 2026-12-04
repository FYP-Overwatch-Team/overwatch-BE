"""Co-change counts in Mongo: per repo, shared by every workspace that connected it (like the code graph).

Every write is an atomic `$inc`/`$max` upsert on the natural key, so counts never go
through a read-modify-write. A batch applied twice would double-count, which is what
the `counting` status guards: it's set before a batch and cleared after, and a run
that finds it still set recounts the repo from scratch.
"""

from datetime import datetime

from pymongo import UpdateOne

from app.blast_radius.history import Tally
from app.core.constants import CoChangeStatus
from app.core.time import utcnow
from app.db import mongo

# writes per bulk request; also how far over the pair limit one batch can go
WRITE_CHUNK = 1000


async def state(repo: str) -> dict | None:
    return await mongo.co_change_state().find_one({"_id": repo})


async def start_counting(repo: str, *, target: str) -> None:
    await mongo.co_change_state().update_one(
        {"_id": repo},
        {"$set": {"status": CoChangeStatus.COUNTING, "target": target, "updated_at": utcnow()}},
        upsert=True,
    )


async def finish_counting(repo: str, *, commit: str, commits: int, skipped_large: int) -> None:
    await mongo.co_change_state().update_one(
        {"_id": repo},
        {
            "$set": {"status": CoChangeStatus.READY, "commit": commit, "updated_at": utcnow()},
            "$unset": {"target": ""},
            "$inc": {"commits": commits, "skipped_large": skipped_large},
        },
    )


async def clear(repo: str) -> None:
    """Forget the repo's counts and where they reached, so the next run counts from scratch."""
    await mongo.co_changes().delete_many({"repo": repo})
    await mongo.file_changes().delete_many({"repo": repo})
    await mongo.co_change_state().delete_one({"_id": repo})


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
