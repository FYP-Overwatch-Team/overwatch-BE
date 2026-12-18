"""A ranking model per repo, learnt from its own history, used only where it beats the plain rules.

Training replays the repo's counted history (see `replay`): the questions from its older
commits teach a LightGBM ranker (lambdarank), and those from its newest fifth test it, next
to both plain rules. It becomes the repo's ranking only if it beats both by `MIN_GAIN`,
and puts what really changed no lower than they do (`beats_rules`);
otherwise the repo stays on the rules, and the result is kept so the next index doesn't
train again for nothing. The model served is the one tested, never one fitted afterwards.

After `blast_radius_model_retrain_commits` more commits it's trained again. The current
model is tested on the same newest commits, which neither model learned from, and
whichever did better is kept; it's used only if it beats the rules. So a retrain can
never make a repo's ranking worse than what it had, as far as its newest commits show.

Code likeness is replayed as the code map is: from today's code, for every commit. The repo's
vectors are read once and the files alike are worked out for every file the questions ask
about (`shortlist.similar_many`), with the same cutoff as serving. Vectors come in over
several indexes (a run embeds only so many), so the model is trained again once the repo
keeps `VECTOR_GROWTH` times the vectors it was trained with.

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
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

import structlog

from app.blast_radius import evaluation, history, ranking, replay, service, shortlist
from app.blast_radius.facts import FACT_NAMES, FileHistory, facts
from app.blast_radius.shortlist import Candidate
from app.core.config import get_settings
from app.core.constants import CoChangeStatus, RankingModelStatus
from app.core.time import utcnow
from app.db import mongo
from app.embeddings import service as embeddings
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
#: trained again once the repo keeps this many times the code vectors it was trained with, and at least
#: `MIN_NEW_VECTORS` more: what it learnt of code likeness rests on the files that had vectors then
VECTOR_GROWTH = 1.5
MIN_NEW_VECTORS = 50
MAX_CODE_MAP_FILES = 2000
MAX_TRAIN_ROWS = 300_000
#: the training worker's caps: address space, and CPU seconds before the kernel stops it
TRAIN_MEMORY_MB = 1536
TRAIN_CPU_SECONDS = 900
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
#: the facts whose growth can only lift a file: changing together more never makes it less likely to change
#: again. Without it, a small repo's model can learn that a busy file with no shared history beats one that
#: changed with this file nearly every time
RISING_FACTS = ("co_changes", "together_share", "reverse_share", "found_by_history")
PARAMS["monotone_constraints"] = [1 if name in RISING_FACTS else 0 for name in FACT_NAMES]
#: how often a long training stage shows the index lock it's alive: every this many code maps, and seconds
KEEP_ALIVE_EVERY = 50
KEEP_ALIVE_SECONDS = 60

KeepAlive = Callable[[], Awaitable[object]]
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
    #: how high the files that really changed came, in the top 10 (nDCG): recall alone can't see order
    ndcg: dict[str, float] = field(default_factory=dict)


async def train_if_due(repo_full_name: str, *, keep_alive: KeepAlive | None = None) -> dict:
    """Train the repo's model when it's due: enough history, and new facts or enough new commits since the last try."""
    if not available():
        return {"outcome": "lightgbm_unavailable"}
    state = await mongo.co_change_state().find_one({"_id": repo_full_name})
    commits = state.get("commits", 0) if state and state.get("status") == CoChangeStatus.READY else 0
    if commits < get_settings().blast_radius_model_min_commits:
        return {"outcome": "too_little_history", "commits": commits}
    # counted from every commit seen, which a recount never takes back (it resets `commits` to the newest few thousand)
    seen = state.get("seen_commits", commits)
    vectors = await embeddings.count_code(repo_full_name)
    stored = await mongo.ranking_models().find_one({"_id": repo_full_name}, {"model": 0})
    if stored:
        new = seen - stored.get("history_commits", 0)
        settled = stored.get("fact_names") == list(FACT_NAMES) or stored.get("failed_at")
        if settled and new < get_settings().blast_radius_model_retrain_commits \
                and not more_vectors(stored.get("code_vectors", 0), vectors):
            return {"outcome": "up_to_date", "status": stored.get("status"), "new_commits": new}
    try:
        return await train(repo_full_name, history_commits=seen, keep_alive=keep_alive)
    except Exception:
        # noted, so a failed run (Neo4j down, the worker stopped at its caps) isn't repeated on every push
        await mongo.ranking_models().update_one(
            {"_id": repo_full_name},
            {"$set": {"failed_at": utcnow(), "history_commits": seen, "code_vectors": vectors},
             "$setOnInsert": {"status": RankingModelStatus.REJECTED, "fact_names": list(FACT_NAMES)}},
            upsert=True,
        )
        raise


async def train(repo_full_name: str, *, history_commits: int = 0, keep_alive: KeepAlive | None = None) -> dict:
    """Replay the repo's history, train and test a model, and keep the better of it and the current one.

    `history_commits` is how many commits the repo had seen (`seen_commits`), so the next retrain knows when it's due.
    `keep_alive` is called now and then through the long stages, so the index lock isn't taken for abandoned.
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
    asked = _asked_files(ordered, asking, existing)
    code_map = await _code_maps(repo_full_name, asked, keep_alive=keep_alive)
    vectors = await embeddings.count_code(repo_full_name)
    similar = await shortlist.similar_many(repo_full_name, asked)
    current = await _current(repo_full_name)
    fitted = await fit_isolated(
        ordered, code_map, similar=similar, max_files=max_files, current=current, keep_alive=keep_alive,
    )
    if fitted is None:
        # noted, so the next index doesn't replay the history again until more commits (or vectors) come
        checked = {"checked_at": utcnow(), "history_commits": history_commits, "code_vectors": vectors}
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
    status = RankingModelStatus.ACTIVE if beats_rules(fitted, CURRENT if keep_current else MODEL) \
        else RankingModelStatus.REJECTED
    record = {
        "status": status,
        "fact_names": list(FACT_NAMES),
        "checked_at": utcnow(),
        "history_commits": history_commits,
        "code_vectors": vectors,
        "recall": fitted.recall,
        "ndcg": fitted.ndcg,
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


def more_vectors(trained_with: int, now: int) -> bool:
    """Whether the repo keeps enough more code vectors than a model was trained with to train it again."""
    return now - trained_with >= MIN_NEW_VECTORS and now >= trained_with * VECTOR_GROWTH


def beats_rules(fitted: Fitted, name: str) -> bool:
    """Whether `name` finds more of what changed than both rules, by `MIN_GAIN`, and puts it no lower than they do.

    Order counts as well as what's found: the list is read top down, and a model that finds a
    little more but buries the obvious file under weak ones would read worse than the rules.
    """
    if fitted.recall[name] < max(fitted.recall[rule] for rule in evaluation.BASELINES) + MIN_GAIN:
        return False
    if not fitted.ndcg:
        return True
    return fitted.ndcg[name] >= max(fitted.ndcg[rule] for rule in evaluation.BASELINES)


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
    similar: Mapping[str, Mapping[str, float]] | None = None,
    keep_alive: KeepAlive | None = None,
) -> Fitted | None:
    """`fit` in a worker process of its own, at low priority and capped in memory and CPU time.

    "spawn": the worker mustn't inherit the API's event loop or open database sockets. A run
    cancelled (the API shutting down) kills the worker rather than waiting out its work.
    """
    pool = ProcessPoolExecutor(
        max_workers=1, mp_context=get_context("spawn"),
        initializer=_init_trainer, initargs=(TRAIN_MEMORY_MB, TRAIN_CPU_SECONDS),
    )
    work = asyncio.get_running_loop().run_in_executor(
        pool, functools.partial(_fit_from_text, ordered, code_map, similar or {}, max_files=max_files, current=current),
    )
    try:
        while not (await asyncio.wait({work}, timeout=KEEP_ALIVE_SECONDS))[0]:
            if keep_alive is not None:
                await keep_alive()
        return work.result()
    except BaseException:
        work.cancel()
        pool.kill_workers()
        raise
    finally:
        await asyncio.to_thread(pool.shutdown, cancel_futures=True)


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


def _fit_from_text(ordered, code_map, similar, *, max_files: int, current: str | None) -> Fitted | None:
    """In the worker: load the current model, if it loads, and fit."""
    booster = None
    if current:
        try:
            booster = _booster(current)
        except Exception:
            logger.warning("ranking_model_unreadable")
    return fit(ordered, code_map, similar=similar, max_files=max_files, current=booster)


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
    similar: Mapping[str, Mapping[str, float]] | None = None,
) -> Fitted | None:
    """Train on the questions before the newest `test_share` of asking commits and score on those; None if too few.

    With `current` (the repo's model now) it's scored on the same questions, as `CURRENT`.
    `similar[path]` is `{other: likeness}`, as `shortlist.similar_many` gives it.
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
    gains = {name: 0.0 for name in names}  # nDCG summed over the questions with anything to find
    findable = 0
    tested = 0
    for question in replay.questions(ordered, code_map=code_map, similar=similar or {}, max_files=max_files,
                                     warmup=asking[0]):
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
        findable += possible > 0
        for name, order in orders.items():
            top = list(order)[:evaluation.TOP]
            scores[name][0] += sum(question.labels[index] for index in top)
            scores[name][1] += possible
            gains[name] += evaluation.ndcg(question.labels, top, possible)

    if booster is None or tested < MIN_TEST_QUESTIONS:
        return None
    return Fitted(
        model=booster.model_to_string(),
        recall={name: found / possible if possible else 0.0 for name, (found, possible) in scores.items()},
        train_rows=rows,
        test_questions=tested,
        ndcg={name: total / findable if findable else 0.0 for name, total in gains.items()},
    )


def _asked_files(
    ordered: Sequence[tuple[history.Commit, list[str]]], asking: Iterable[int], existing: set[str],
) -> list[str]:
    """The files the questions ask about, most often changed first, up to `MAX_CODE_MAP_FILES`.

    Files gone from the repo have no code map or vector today; the rest past the cap are replayed without them.
    """
    changed = Counter(path for index in asking for path in ordered[index][1] if path in existing)
    return [path for path, _ in changed.most_common(MAX_CODE_MAP_FILES)]


async def _code_maps(
    repo_full_name: str, paths: list[str], *, keep_alive: KeepAlive | None = None,
) -> dict[str, dict[str, tuple[int, int]]]:
    """The code map of each of `paths`."""
    maps: dict[str, dict[str, tuple[int, int]]] = {}
    for count, path in enumerate(paths, start=1):
        maps[path] = await shortlist.code_map(repo_full_name, path)
        if keep_alive is not None and count % KEEP_ALIVE_EVERY == 0:
            await keep_alive()
    return maps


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
    """The `limit` candidates the model scores highest, in that order, each with what's known about it in words."""
    if not candidates:
        return []
    import numpy

    rows = numpy.asarray([
        facts(changed, candidate, changed_history=changed_history,
              candidate_history=histories.get(candidate.path, FileHistory()), now=now)
        for candidate in candidates
    ], dtype=numpy.float32)
    return [
        ranking.Ranked(
            candidates[index],
            ranking.together_share(candidates[index], changed_history.commits),
            ranking.reasons(candidates[index], changed, changed_history.commits),
        )
        for index in _order(booster, rows)[:limit]
    ]


def _order(booster, rows) -> list[int]:
    scores = booster.predict(rows)
    return sorted(range(len(scores)), key=lambda index: -scores[index])
