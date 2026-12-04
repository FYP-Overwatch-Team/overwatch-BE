"""A ranking model per repo, learnt from its own history, used only where it beats the plain rules.

Training replays the repo's counted history (see `replay`): the questions from its older
commits teach a LightGBM ranker (lambdarank), and those from its newest fifth test it, next
to both plain rules. It becomes the repo's ranking only if it beats both by `MIN_GAIN`;
otherwise the repo stays on the rules, and the result is kept so the next index doesn't
train again for nothing. The model served is the one tested, never one fitted afterwards.

After `blast_radius_model_retrain_commits` more commits it's trained again. The current
model is tested on the same newest commits, which neither model learned from, and
whichever did better is kept; it's used only if it beats the rules. So a retrain can
never make a repo's ranking worse than what it had, as far as its newest commits show.

Code likeness isn't replayed (it would mean a vector search per file), so the model learns
nothing from it; at serving it ranks on the same other facts, and likeness still shows in
the reasons.

Bounded on large repos: the newest `MAX_REPLAY_COMMITS` commits are replayed; questions come
from the newest of those, up to `MAX_QUESTION_COMMITS` commits and `MAX_QUESTIONS` questions
(the rest still count); code-map lookups stop at `MAX_CODE_MAP_FILES` files; the newest
`MAX_TRAIN_ROWS` training rows are kept; and test questions are scored as they stream. The
replay and training run in a worker process of their own (`fit_isolated`), at low priority
and capped in memory and CPU time, so the API stays responsive and a run that overruns is
the worker killed, never the API. A run that fails waits for more commits before trying again.

LightGBM runs on the OpenMP runtime (libgomp1 in the image). Where it can't load,
`available()` is False and every repo is ranked by the rules.
"""

import asyncio
import functools
import os
from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

import structlog

from app.blast_radius import evaluation, history, ranking, replay, service, shortlist
from app.blast_radius.facts import FACT_LABELS, FACT_NAMES, FileHistory, facts
from app.blast_radius.shortlist import Candidate
from app.core.config import get_settings
from app.core.constants import CoChangeStatus, RankingModelStatus
from app.core.time import utcnow
from app.db import mongo
from app.integrations import git_cli

try:
    import resource
except ImportError:  # not on every platform; the worker then runs without its caps
    resource = None

logger = structlog.get_logger("app.blast_radius")

#: the names a model's recall is kept under: the one just trained, and the one the repo had
MODEL = "model"
CURRENT = "current"
#: how much better than the better rule (recall@10, as a share) a model must do to be used
MIN_GAIN = 0.01
#: below this many test questions a comparison says too little to act on
MIN_TEST_QUESTIONS = 30
TEST_SHARE = 0.2
MAX_REPLAY_COMMITS = 1500
MAX_QUESTION_COMMITS = 600
#: one question per file a commit changed; this many bound the facts worked out, so the time a run takes
MAX_QUESTIONS = 4000
MAX_CODE_MAP_FILES = 2000
MAX_TRAIN_ROWS = 300_000
#: the training worker's caps: address space, and CPU seconds before the kernel stops it
TRAIN_MEMORY_MB = 1536
TRAIN_CPU_SECONDS = 900
#: how many facts a reason names, of those that lifted a file most
REASON_FACTS = 2
#: loaded models kept in memory, one per repo
MAX_LOADED = 64

PARAMS = {
    "objective": "lambdarank",
    "metric": "ndcg",
    "learning_rate": 0.05,
    "num_leaves": 15,
    "min_data_in_leaf": 10,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "feature_fraction": 0.8,
    "seed": 7,
    "deterministic": True,
    "num_threads": 1,  # a background job beside the API: one core
    "verbosity": -1,
}
ROUNDS = 200

_loaded: dict[str, tuple[datetime, object]] = {}


@functools.cache
def _lightgbm():
    try:
        import lightgbm
    except (ImportError, OSError):  # OSError: the OpenMP runtime it links against is missing
        return None
    return lightgbm


def available() -> bool:
    return _lightgbm() is not None


# --- training ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Fitted:
    """A model trained on the older questions, with how it and the rules did on the newer ones."""

    model: str
    recall: dict[str, float]
    train_rows: int
    test_questions: int


async def train_if_due(repo_full_name: str) -> dict:
    """Train the repo's model when it's due: enough history, and new facts or enough new commits since the last try."""
    if not available():
        return {"outcome": "lightgbm_unavailable"}
    state = await mongo.co_change_state().find_one({"_id": repo_full_name})
    commits = state.get("commits", 0) if state and state.get("status") == CoChangeStatus.READY else 0
    if commits < get_settings().blast_radius_model_min_commits:
        return {"outcome": "too_little_history", "commits": commits}
    stored = await mongo.ranking_models().find_one({"_id": repo_full_name}, {"model": 0})
    if stored:
        # a recount restarts `commits` near the same total, so the difference still counts new commits
        new = commits - stored.get("history_commits", 0)
        settled = stored.get("fact_names") == list(FACT_NAMES) or stored.get("failed_at")
        if settled and new < get_settings().blast_radius_model_retrain_commits:
            return {"outcome": "up_to_date", "status": stored.get("status"), "new_commits": new}
    try:
        return await train(repo_full_name, history_commits=commits)
    except Exception:
        # noted, so a failed run (Neo4j down, the worker stopped at its caps) isn't repeated on every push
        await mongo.ranking_models().update_one(
            {"_id": repo_full_name},
            {"$set": {"failed_at": utcnow(), "history_commits": commits},
             "$setOnInsert": {"status": RankingModelStatus.REJECTED, "fact_names": list(FACT_NAMES)}},
            upsert=True,
        )
        raise


async def train(repo_full_name: str, *, history_commits: int = 0) -> dict:
    """Replay the repo's history, train and test a model, and keep the better of it and the current one.

    `history_commits` is how many counted commits it rests on, so the next retrain knows when it's due.
    """
    settings = get_settings()
    dest = service.history_dir(repo_full_name)
    tip = await git_cli.current_commit(dest)
    raw = await git_cli.history_log(
        dest, tip, max_commits=min(settings.co_change_history_max_commits, MAX_REPLAY_COMMITS),
    )
    ordered = await asyncio.to_thread(lambda: replay.oldest_first(history.parse_log(raw)))
    max_files = settings.co_change_max_files_per_commit

    asking = asking_commits(ordered, max_files=max_files)
    existing = await shortlist.current_files(repo_full_name)
    code_map = await _code_maps(repo_full_name, ordered, asking, existing)
    current = await _current(repo_full_name)
    fitted = await fit_isolated(ordered, code_map, max_files=max_files, current=current)
    if fitted is None:
        # noted, so the next index doesn't replay the history again until more commits come
        checked = {"checked_at": utcnow(), "history_commits": history_commits}
        if current is None:  # nothing usable on these facts: the rules
            checked |= {"status": RankingModelStatus.REJECTED, "fact_names": list(FACT_NAMES)}
        await mongo.ranking_models().update_one(
            {"_id": repo_full_name},
            {"$set": checked, "$unset": {"failed_at": "", **({} if current else {"model": ""})}},
            upsert=True,
        )
        return {"outcome": "too_few_questions"}

    # the current model is scored only if it loaded; one that didn't is replaced
    keep_current = CURRENT in fitted.recall and fitted.recall[CURRENT] > fitted.recall[MODEL]
    best = fitted.recall[CURRENT if keep_current else MODEL]
    rules_best = max(fitted.recall[name] for name in evaluation.BASELINES)
    status = RankingModelStatus.ACTIVE if best >= rules_best + MIN_GAIN else RankingModelStatus.REJECTED
    record = {
        "status": status,
        "fact_names": list(FACT_NAMES),
        "checked_at": utcnow(),
        "history_commits": history_commits,
        "recall": fitted.recall,
        "test_questions": fitted.test_questions,
    }
    if not keep_current:
        # kept when rejected too: the next retrain competes against it, and it's small
        record |= {"model": fitted.model, "commit": tip, "trained_at": utcnow(), "train_rows": fitted.train_rows}
    await mongo.ranking_models().update_one(
        {"_id": repo_full_name}, {"$set": record, "$unset": {"failed_at": ""}}, upsert=True,
    )
    if not keep_current:
        _loaded.pop(repo_full_name, None)
    return {"outcome": "kept_current" if keep_current else "trained", "status": status,
            "test_questions": fitted.test_questions,
            **{f"recall_{name.replace(' ', '_')}": round(value, 3) for name, value in fitted.recall.items()}}


async def _current(repo_full_name: str) -> str | None:
    """The repo's stored model (as text) if it's on the current facts, to compete with a new one."""
    record = await mongo.ranking_models().find_one({"_id": repo_full_name}, {"model": 1, "fact_names": 1})
    if not record or not record.get("model") or record.get("fact_names") != list(FACT_NAMES):
        return None
    return record["model"]


async def fit_isolated(
    ordered: list[tuple[history.Commit, list[str]]],
    code_map: Mapping[str, Mapping[str, tuple[int, int]]],
    *,
    max_files: int,
    current: str | None,
) -> Fitted | None:
    """`fit` in a worker process of its own, at low priority and capped in memory and CPU time.

    "spawn": the worker mustn't inherit the API's event loop or open database sockets.
    """
    pool = ProcessPoolExecutor(
        max_workers=1, mp_context=get_context("spawn"),
        initializer=_init_trainer, initargs=(TRAIN_MEMORY_MB, TRAIN_CPU_SECONDS),
    )
    try:
        return await asyncio.get_running_loop().run_in_executor(
            pool, functools.partial(_fit_from_text, ordered, code_map, max_files=max_files, current=current),
        )
    finally:
        await asyncio.to_thread(pool.shutdown)


def _init_trainer(memory_mb: int, cpu_seconds: int) -> None:
    os.environ["OMP_NUM_THREADS"] = "1"  # before LightGBM loads: one core, few thread stacks
    try:
        os.nice(10)
    except OSError:
        pass
    if resource is None:
        return
    for limit, value in ((resource.RLIMIT_AS, memory_mb * 1024 * 1024), (resource.RLIMIT_CPU, cpu_seconds)):
        try:
            _soft, hard = resource.getrlimit(limit)
            resource.setrlimit(limit, (value if hard == resource.RLIM_INFINITY else min(value, hard), hard))
        except (ValueError, OSError):  # not supported on this platform
            logger.info("trainer_limit_unavailable", limit=limit)


def _fit_from_text(ordered, code_map, *, max_files: int, current: str | None) -> Fitted | None:
    """In the worker: load the current model, if it loads, and fit."""
    booster = None
    if current:
        try:
            booster = _booster(current)
        except Exception:
            logger.warning("ranking_model_unreadable")
    return fit(ordered, code_map, max_files=max_files, current=booster)


def _booster(text: str):
    return _lightgbm().Booster(model_str=text)


def asking_commits(ordered: Sequence[tuple[history.Commit, list[str]]], *, max_files: int) -> list[int]:
    """The indexes (oldest first) of the commits that ask questions.

    The newest that can, up to `MAX_QUESTION_COMMITS` commits and `MAX_QUESTIONS` questions.
    """
    picked: list[int] = []
    questions = 0
    for index in range(len(ordered) - 1, -1, -1):
        paths = ordered[index][1]
        if not 2 <= len(paths) <= max_files:
            continue
        if len(picked) == MAX_QUESTION_COMMITS or questions + len(paths) > MAX_QUESTIONS:
            break
        picked.append(index)
        questions += len(paths)
    return picked[::-1]


def fit(
    ordered: list[tuple[history.Commit, list[str]]],
    code_map: Mapping[str, Mapping[str, tuple[int, int]]],
    *,
    max_files: int,
    test_share: float = TEST_SHARE,
    params: Mapping | None = None,
    current=None,
) -> Fitted | None:
    """Train on the questions before the newest `test_share` of asking commits and score on those; None if too few.

    With `current` (the repo's model now) it's scored on the same questions, as `CURRENT`.
    """
    lightgbm = _lightgbm()
    import numpy

    asking = asking_commits(ordered, max_files=max_files)
    if len(asking) < 2:
        return None
    cut = asking[len(asking) - max(1, round(len(asking) * test_share))]

    chunks: deque[tuple] = deque()
    rows = 0
    booster = None
    names = (MODEL, *evaluation.BASELINES, *((CURRENT,) if current is not None else ()))
    scores = {name: [0, 0] for name in names}  # found, possible
    tested = 0
    for question in replay.questions(ordered, code_map=code_map, similar={}, max_files=max_files, warmup=asking[0]):
        if question.commit_index < cut:
            if question.candidates:
                chunks.append((numpy.asarray(question.facts, dtype=numpy.float32),
                               numpy.asarray(question.labels, dtype=numpy.int8)))
                rows += len(question.candidates)
                while rows > MAX_TRAIN_ROWS and len(chunks) > 1:
                    rows -= len(chunks.popleft()[1])
            continue
        if booster is None:
            if not any(labels.any() for _, labels in chunks):
                return None  # nothing ever changed together where it could be learnt
            booster = lightgbm.train(
                dict(params or PARAMS),
                lightgbm.Dataset(numpy.concatenate([x for x, _ in chunks]),
                                 label=numpy.concatenate([y for _, y in chunks]),
                                 group=[len(y) for _, y in chunks]),
                num_boost_round=ROUNDS,
            )
            chunks.clear()
        tested += 1
        possible = min(evaluation.TOP, len(question.actual))
        orders = {name: order(question) for name, order in evaluation.BASELINES.items()}
        asked = numpy.asarray(question.facts, dtype=numpy.float32)
        for name, scorer in ((MODEL, booster), (CURRENT, current)):
            if scorer is not None:
                orders[name] = _order(scorer, asked) if question.candidates else []
        for name, order in orders.items():
            scores[name][0] += sum(question.labels[index] for index in list(order)[:evaluation.TOP])
            scores[name][1] += possible

    if booster is None or tested < MIN_TEST_QUESTIONS:
        return None
    return Fitted(
        model=booster.model_to_string(),
        recall={name: found / possible if possible else 0.0 for name, (found, possible) in scores.items()},
        train_rows=rows,
        test_questions=tested,
    )


async def _code_maps(
    repo_full_name: str, ordered: Sequence[tuple[history.Commit, list[str]]], asking: Iterable[int], existing: set[str],
) -> dict[str, dict[str, tuple[int, int]]]:
    """The code map of the files the questions ask about, most often changed first, up to `MAX_CODE_MAP_FILES`.

    Files gone from the repo have no code map today; the rest past the cap are replayed without one.
    """
    changed = Counter(path for index in asking for path in ordered[index][1] if path in existing)
    return {path: await shortlist.code_map(repo_full_name, path)
            for path, _ in changed.most_common(MAX_CODE_MAP_FILES)}


# --- serving ----------------------------------------------------------------------------


async def active(repo_full_name: str):
    """The repo's model if it has one in use, loaded once per training; None to rank by the rules."""
    if not available():
        return None
    record = await mongo.ranking_models().find_one(
        {"_id": repo_full_name, "status": RankingModelStatus.ACTIVE}, {"trained_at": 1, "fact_names": 1},
    )
    if not record or record.get("fact_names") != list(FACT_NAMES):
        return None  # trained on other facts than these: the rules until it's retrained
    cached = _loaded.get(repo_full_name)
    if cached and cached[0] == record["trained_at"]:
        return cached[1]
    text = (await mongo.ranking_models().find_one({"_id": repo_full_name}, {"model": 1}) or {}).get("model")
    if not text:
        return None
    booster = await asyncio.to_thread(_booster, text)
    if len(_loaded) >= MAX_LOADED:
        _loaded.clear()
    _loaded[repo_full_name] = (record["trained_at"], booster)
    return booster


def rank(
    booster,
    changed: str,
    candidates: Sequence[Candidate],
    *,
    changed_history: FileHistory,
    histories: Mapping[str, FileHistory],
    now: datetime,
    limit: int,
) -> list[ranking.Ranked]:
    """The `limit` candidates the model scores highest, each with the facts that lifted it most among its reasons."""
    if not candidates:
        return []
    import numpy

    rows = numpy.asarray([
        facts(changed, candidate, changed_history=changed_history,
              candidate_history=histories.get(candidate.path, FileHistory()), now=now)
        for candidate in candidates
    ], dtype=numpy.float32)
    order = _order(booster, rows)[:limit]
    lifts = booster.predict(rows[order], pred_contrib=True)  # per fact, then the baseline
    return [
        ranking.Ranked(
            candidates[index],
            ranking.together_share(candidates[index], changed_history.commits),
            (*ranking.reasons(candidates[index], changed_history.commits), *_weighed(lift)),
        )
        for index, lift in zip(order, lifts, strict=True)
    ]


def _order(booster, rows) -> list[int]:
    scores = booster.predict(rows)
    return sorted(range(len(scores)), key=lambda index: -scores[index])


def _weighed(lift: Sequence[float]) -> tuple[str, ...]:
    top = sorted((index for index in range(len(FACT_NAMES)) if lift[index] > 0), key=lambda index: -lift[index])
    named = [FACT_LABELS[FACT_NAMES[index]] for index in top[:REASON_FACTS]]
    return (f"Weighed most: {' and '.join(named)}",) if named else ()
