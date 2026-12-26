"""The files worth weighing when one file changes: a few hundred, from three cheap lookups, never a full scan.

- **Code map**: files tied to it by imports, calls or routes, and, for a file with few, the files tied to those.
- **History**: the files that most often changed in the same commit as it.
- **Meaning**: the files whose code reads most like it, from the vectors already kept for code search.

Each lookup ranks its own files strongest first. The shortlist takes from the three in
turn, so no single lookup can crowd the others out, and keeps what each said about a
file: those are the facts the ranking reads next. Files that no longer exist are left out.
"""

import asyncio
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from app.blast_radius import service
from app.core.config import get_settings
from app.db import mongo
from app.db.knowledge_graph_store import get_knowledge_graph_store
from app.embeddings import code as code_embeddings, service as embeddings
from app.knowledge_graph.build.ids import file_id
from app.services.facts_repository import get_facts_store

#: how many files a shortlist holds, and how many each lookup may offer
SHORTLIST_SIZE = 300
PER_SOURCE = 200
#: the strongest direct ties whose own ties make the second step of the code map
SECOND_STEP_FROM = 20
#: a file with at least this many direct ties has candidates enough: the second step, two files away, would only
#: add weak ones, and on a widely used file (settings, models) it's the slow part (seconds on Neo4j)
SECOND_STEP_BELOW = 30


@dataclass
class Candidate:
    """A file worth weighing, with what each lookup knew about it (None: that lookup didn't find it)."""

    path: str
    code_steps: int | None = None  # 1: tied to the changed file directly, 2: through one other file
    code_ties: int = 0
    co_changes: int = 0
    co_changed_last: datetime | None = None
    similarity: float | None = None


async def shortlist(
    repo_full_name: str, path: str, *, size: int = SHORTLIST_SIZE, existing: set[str] | None = None,
) -> list[Candidate]:
    """The files worth weighing when `path` changes, best spread over the three lookups first.

    `existing` is the repo's current files when the caller already has them (`current_files`).
    """
    candidates: dict[str, Candidate] = {}

    def found(other: str) -> Candidate:
        return candidates.setdefault(other, Candidate(other))

    code, history, alike, existing = await asyncio.gather(
        code_map(repo_full_name, path), _co_changed(repo_full_name, path), similar(repo_full_name, path),
        _given(existing) if existing is not None else current_files(repo_full_name),
    )
    for other, (steps, ties) in code.items():
        found(other).code_steps, found(other).code_ties = steps, ties
    for other, (count, last) in history.items():
        found(other).co_changes, found(other).co_changed_last = count, last
    for other, score in alike.items():
        found(other).similarity = score

    picked = take_in_turn([list(code), list(history), list(alike)], keep=existing - {path}, size=size)
    return [candidates[other] for other in picked]


async def _given(files: set[str]) -> set[str]:
    return files


async def current_files(repo_full_name: str) -> set[str]:
    """The repo's files now: from the history copy, which has every file, else the code files the graph parsed."""
    files = await service.current_files(repo_full_name)
    if files is None:
        files = set(await get_facts_store().fingerprints(repo_full_name))
    return files


async def code_map(repo_full_name: str, path: str) -> dict[str, tuple[int, int]]:
    """Files tied to `path` by code: `(steps, ties)`, direct ties first, each step strongest first."""
    store = get_knowledge_graph_store()
    direct = await store.linked_files(repo_full_name, [path], limit=PER_SOURCE)
    found = {other: (1, ties) for other, ties in direct.items()}
    if direct and len(direct) < SECOND_STEP_BELOW:
        # direct ties come back too (they're tied to `path`); only the rest are new, up to the room left
        second = await store.linked_files(repo_full_name, [path, *list(direct)[:SECOND_STEP_FROM]], limit=PER_SOURCE)
        for other, ties in second.items():
            if len(found) >= PER_SOURCE:
                break
            found.setdefault(other, (2, ties))
    return found


async def _co_changed(repo_full_name: str, path: str) -> dict[str, tuple[int, datetime | None]]:
    """The files most often changed together with `path`: `(times, last time)`, most first."""
    found: dict[str, tuple[int, datetime | None]] = {}
    for side, other_side in (("a", "b"), ("b", "a")):
        cursor = mongo.co_changes().find(
            {"repo": repo_full_name, side: path}, {other_side: 1, "count": 1, "last_at": 1},
        ).sort("count", -1).limit(PER_SOURCE)
        async for doc in cursor:
            found[doc[other_side]] = (doc["count"], doc.get("last_at"))
    return dict(sorted(found.items(), key=lambda item: -item[1][0])[:PER_SOURCE])


async def similar(repo_full_name: str, path: str) -> dict[str, float]:
    """Files whose code reads most like `path`'s, by the vectors kept for code search; empty when there are none."""
    if not code_embeddings.enabled():
        return {}
    vector = await embeddings.stored_code_vector(repo_full_name, file_id(repo_full_name, path))
    if vector is None:
        return {}
    threshold = get_settings().code_similarity_threshold
    found: dict[str, float] = {}
    for ref_id, score in await embeddings.nearest_code(repo_full_name, vector, PER_SOURCE):
        other = _path_of(repo_full_name, ref_id)
        if other and other != path and score >= threshold:
            found[other] = max(score, found.get(other, score))  # a file's best match among it and its functions
    return dict(sorted(found.items(), key=lambda item: -item[1]))


async def similar_many(repo_full_name: str, paths: Iterable[str]) -> dict[str, dict[str, float]]:
    """`similar` for many files at once, from one read of the repo's vectors; files with nothing alike are left out.

    For training, where a search per file would be thousands of them. The same files, cutoff and
    best match per file as `similar`, but exact where the served search (Atlas) is approximate.
    """
    if not code_embeddings.enabled():
        return {}
    stored = await embeddings.code_vectors(repo_full_name)
    if not stored:
        return {}
    threshold = get_settings().code_similarity_threshold
    return await asyncio.to_thread(_nearest_files, repo_full_name, stored, list(dict.fromkeys(paths)), threshold)


#: files compared with the whole repo at a time in `similar_many`: a block of scores, not one per pair of files
_SIMILAR_BLOCK = 256


def _nearest_files(
    repo_full_name: str, stored: Sequence[tuple[str, object]], paths: list[str], threshold: float,
) -> dict[str, dict[str, float]]:
    import numpy

    arrays = [_as_array(vector) for _, vector in stored]
    width = Counter(len(array) for array in arrays).most_common(1)[0][0]  # a stray vector of another size is skipped
    rows = [index for index, array in enumerate(arrays) if len(array) == width]
    matrix = numpy.stack([arrays[index] for index in rows]).astype(numpy.float32)
    norms = numpy.linalg.norm(matrix, axis=1)
    matrix /= numpy.where(norms == 0, 1.0, norms)[:, None]  # a zero vector reads like nothing, as `cosine` says
    ref_ids = [stored[index][0] for index in rows]
    owners = [_path_of(repo_full_name, ref_id) for ref_id in ref_ids]
    row_of = {ref_id: row for row, ref_id in enumerate(ref_ids)}
    asked = [(path, row_of[file_id(repo_full_name, path)]) for path in paths if file_id(repo_full_name, path) in row_of]
    nearest = min(PER_SOURCE, len(ref_ids))

    found: dict[str, dict[str, float]] = {}
    for start in range(0, len(asked), _SIMILAR_BLOCK):
        block = asked[start:start + _SIMILAR_BLOCK]
        scores = matrix[[row for _, row in block]] @ matrix.T
        for (path, _), row_scores in zip(block, scores, strict=True):
            top = numpy.argpartition(-row_scores, nearest - 1)[:nearest]
            likeness: dict[str, float] = {}
            for index in top[numpy.argsort(-row_scores[top])]:
                other, score = owners[index], float(row_scores[index])
                if other and other != path and score >= threshold:
                    likeness[other] = max(score, likeness.get(other, score))
            if likeness:
                found[path] = dict(sorted(likeness.items(), key=lambda item: -item[1]))
    return found


def _as_array(stored):
    """A stored vector as a float32 array: packed (after its two-byte header) or, written before packing, a list."""
    import numpy

    if isinstance(stored, list):
        return numpy.asarray(stored, dtype=numpy.float32)
    return numpy.frombuffer(bytes(stored), dtype="<f4", offset=2)


def _path_of(repo_full_name: str, ref_id: str) -> str | None:
    """The file a code id belongs to: `owner/name:path` for a file, `owner/name:path#Name` for its code."""
    prefix = f"{repo_full_name}:"
    if not ref_id.startswith(prefix):
        return None
    return ref_id[len(prefix):].partition("#")[0] or None


def take_in_turn(ranked: list[list[str]], *, keep: set[str], size: int) -> list[str]:
    """One from each list in turn, best first, skipping repeats and anything not in `keep`, until `size`."""
    picked: dict[str, None] = {}
    iterators = [iter(paths) for paths in ranked]
    while iterators and len(picked) < size:
        for iterator in list(iterators):
            other = _next_new(iterator, picked, keep)
            if other is None:
                iterators.remove(iterator)
            else:
                picked[other] = None
                if len(picked) == size:
                    break
    return list(picked)


def _next_new(paths: Iterable[str], picked: dict[str, None], keep: set[str]) -> str | None:
    for other in paths:
        if other in keep and other not in picked:
            return other
    return None
