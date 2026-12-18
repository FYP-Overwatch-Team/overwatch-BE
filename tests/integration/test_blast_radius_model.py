"""A repo's own ranking model: trained when it has the history, used only where it beats the rules, never a single point of failure.

Most of these run anywhere with a stand-in model. The ones marked `needs_lightgbm` train a
real one, and skip where LightGBM can't load (macOS without libomp); CI runs them.
"""

from datetime import UTC, datetime, timedelta

import numpy
import pytest

from app.blast_radius import model, replay, service as blast_radius
from app.blast_radius.facts import FACT_NAMES, FileHistory
from app.blast_radius.history import Commit
from app.blast_radius.shortlist import Candidate
from app.core.config import get_settings
from app.core.constants import RankingModelStatus
from app.db import mongo
from tests.integration.test_blast_radius_api import REPO, WHEN, blast_radius_on, get, ready  # noqa: F401  (fixtures)
from tests.integration.test_co_changes import change, source  # noqa: F401  (fixture)

needs_lightgbm = pytest.mark.skipif(not model.available(), reason="LightGBM can't load here (needs the OpenMP runtime)")
T0 = datetime(2026, 1, 1, tzinfo=UTC)


class StandIn:
    """Scores the opposite of the rules (least shared history first)."""

    def predict(self, rows):
        return -numpy.asarray(rows)[:, FACT_NAMES.index("together_share")]


def fits(result, competing: list | None = None):
    """A stand-in for `model.fit_isolated` returning `result`, noting the current model it was sent."""
    async def fit_isolated(_ordered, _code_map, *, max_files, current, similar=None, keep_alive=None):
        if competing is not None:
            competing.append(current)
        return result

    return fit_isolated


@pytest.fixture
def lightgbm_present(monkeypatch):
    monkeypatch.setattr(model, "available", lambda: True)


@pytest.fixture(autouse=True)
def nothing_loaded():
    model._loaded.clear()
    yield
    model._loaded.clear()


async def store_model(repo: str = REPO, **fields) -> None:
    await mongo.ranking_models().insert_one({
        "_id": repo, "status": RankingModelStatus.ACTIVE, "model": "text", "fact_names": list(FACT_NAMES),
        "trained_at": T0, **fields,
    })


# --- serving ----------------------------------------------------------------------------


async def test_a_repo_with_a_model_in_use_is_ranked_by_it(client, ready, blast_radius_on, monkeypatch):  # noqa: F811
    async def active(_repo):
        return StandIn()

    monkeypatch.setattr(model, "active", active)

    body = (await get(client, ready, path="api.py")).json()["data"]

    assert body["ranked_by"] == "model"
    paths = [item["path"] for item in body["files"]]
    assert paths.index("models.py") < paths.index("service.py")  # the stand-in's order, not the rules'
    service_py = next(item for item in body["files"] if item["path"] == "service.py")
    assert service_py["together_share"] == 0.75
    assert service_py["reasons"] == ["Changed in 6 of the 8 commits to api.py"]  # facts only, no model talk


async def test_how_long_since_is_measured_from_the_newest_counted_commit(client, ready, blast_radius_on, monkeypatch):  # noqa: F811
    seen = []

    class Watching(StandIn):
        def predict(self, rows):
            seen.extend(numpy.asarray(rows)[:, FACT_NAMES.index("days_since_together")])
            return super().predict(rows)

    async def active(_repo):
        return Watching()

    monkeypatch.setattr(model, "active", active)
    # the pairs last changed together on WHEN; the repo's newest commit came two days later, long ago
    await mongo.co_change_state().update_one({"_id": REPO}, {"$set": {"last_commit_at": WHEN + timedelta(days=2)}})

    await get(client, ready, path="api.py")

    assert 2.0 in seen


async def test_a_failing_model_leaves_the_rules_in_charge(client, ready, blast_radius_on, monkeypatch):  # noqa: F811
    async def broken(_repo):
        raise RuntimeError("a corrupt model")

    monkeypatch.setattr(model, "active", broken)

    response = await get(client, ready, path="api.py")

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["ranked_by"] == "rules"
    assert body["files"][0]["path"] == "service.py"


async def test_a_rejected_model_or_one_on_other_facts_is_not_used(lightgbm_present):
    await store_model(status=RankingModelStatus.REJECTED)
    assert await model.active(REPO) is None

    await mongo.ranking_models().update_one(
        {"_id": REPO}, {"$set": {"status": RankingModelStatus.ACTIVE, "fact_names": ["co_changes"]}},
    )
    assert await model.active(REPO) is None


async def test_without_lightgbm_nothing_is_trained_or_used(monkeypatch):
    monkeypatch.setattr(model, "available", lambda: False)
    await store_model()

    assert await model.active(REPO) is None
    assert await model.train_if_due(REPO) == {"outcome": "lightgbm_unavailable"}


# --- when to train ----------------------------------------------------------------------


async def test_a_repo_with_too_little_history_gets_no_model(lightgbm_present):
    await mongo.co_change_state().insert_one({"_id": REPO, "status": "ready", "commits": 40})

    assert await model.train_if_due(REPO) == {"outcome": "too_little_history", "commits": 40}


async def test_a_count_still_running_is_not_trained_on(lightgbm_present):
    await mongo.co_change_state().insert_one({"_id": REPO, "status": "counting", "commits": 900})

    assert (await model.train_if_due(REPO))["outcome"] == "too_little_history"


@pytest.mark.parametrize(("history_commits", "fact_names", "due"), [
    (850, FACT_NAMES, False),  # 50 new commits: not yet
    (800, FACT_NAMES, True),  # 100 new commits: retrain
    (None, FACT_NAMES, True),  # a record from before retraining: retrain
    (900, FACT_NAMES[:5], True),  # trained on other facts: retrain at once
])
async def test_a_model_is_retrained_after_enough_new_commits_or_new_facts(
    lightgbm_present, monkeypatch, history_commits, fact_names, due,
):
    await mongo.co_change_state().insert_one({"_id": REPO, "status": "ready", "commits": 900})
    trained = []

    async def train(repo, *, history_commits, **_):
        trained.append(history_commits)
        return {"outcome": "trained"}

    monkeypatch.setattr(model, "train", train)
    await store_model(status=RankingModelStatus.REJECTED, fact_names=list(fact_names),
                      **({} if history_commits is None else {"history_commits": history_commits}))

    outcome = await model.train_if_due(REPO)

    if due:
        assert (outcome, trained) == ({"outcome": "trained"}, [900])
    else:
        assert outcome == {"outcome": "up_to_date", "status": "rejected", "new_commits": 50}
        assert trained == []


@pytest.mark.parametrize(("trained_with", "now", "due"), [
    (None, 0, False),  # no vectors, then or now: nothing new to learn from
    (0, 49, False),  # a handful: too few to matter
    (0, 50, True),  # the first vectors came in
    (400, 599, False),  # less than half as many again
    (400, 600, True),
])
async def test_a_model_is_retrained_once_many_more_files_have_vectors(
    lightgbm_present, fake_embedder, monkeypatch, trained_with, now, due,
):
    await mongo.co_change_state().insert_one({"_id": REPO, "status": "ready", "commits": 900})
    trained = []

    async def train(repo, *, history_commits, **_):
        trained.append(history_commits)
        return {"outcome": "trained"}

    monkeypatch.setattr(model, "train", train)
    await store_model(history_commits=900, **({} if trained_with is None else {"code_vectors": trained_with}))
    if now:
        await mongo.embeddings().insert_many([
            {"repo": REPO, "kind": "code", "ref_id": f"{REPO}:f{index}.py", "model": "fake/embedder", "vector": [1.0]}
            for index in range(now)
        ])

    await model.train_if_due(REPO)

    assert trained == ([900] if due else [])


async def test_training_is_given_the_code_alike_and_notes_the_vectors_it_had(
    source, lightgbm_present, fake_embedder, monkeypatch,  # noqa: F811
):
    for _ in range(3):
        change(source, "api.py", "service.py")
    await blast_radius.update(REPO, "token")
    await mongo.embeddings().insert_many([
        {"repo": REPO, "kind": "code", "ref_id": f"{REPO}:{path}", "model": "fake/embedder", "vector": vector}
        for path, vector in (("api.py", [1.0, 0.0]), ("service.py", [0.9, 0.1]), ("api.py#handler", [0.0, 1.0]))
    ])
    given = []

    async def fit_isolated(_ordered, _code_map, *, max_files, current, similar=None, keep_alive=None):
        given.append(similar)
        return fitted_with({"model": 0.45, "history first": 0.40, "code first": 0.30})

    monkeypatch.setattr(model, "fit_isolated", fit_isolated)

    await model.train(REPO)

    assert list(given[0]) == ["api.py", "service.py"]
    assert given[0]["api.py"] == {"service.py": pytest.approx(0.9939, abs=1e-3)}  # its own function doesn't count
    assert (await mongo.ranking_models().find_one({"_id": REPO}))["code_vectors"] == 3


async def test_a_recount_doesnt_hold_back_retraining(lightgbm_present, monkeypatch):
    # trained at 3150 commits seen; a rename recounted the newest 2950 since, and 100 more came
    await mongo.co_change_state().insert_one(
        {"_id": REPO, "status": "ready", "commits": 2950, "seen_commits": 3250},
    )
    trained = []

    async def train(repo, *, history_commits, **_):
        trained.append(history_commits)
        return {"outcome": "trained"}

    monkeypatch.setattr(model, "train", train)
    await store_model(status=RankingModelStatus.ACTIVE, fact_names=list(FACT_NAMES), history_commits=3150)

    assert await model.train_if_due(REPO) == {"outcome": "trained"}
    assert trained == [3250]


@pytest.mark.parametrize(("ndcg", "used"), [
    ({"model": 0.40, "history first": 0.38, "code first": 0.30}, True),
    ({"model": 0.36, "history first": 0.38, "code first": 0.30}, False),  # finds more, but lower down
    ({}, True),  # a record from before order was measured
])
def test_a_model_must_also_put_what_changed_no_lower_than_the_rules(ndcg, used):
    recall = {"model": 0.45, "history first": 0.40, "code first": 0.30}
    fitted = model.Fitted("trees", recall, train_rows=900, test_questions=60, ndcg=ndcg)

    assert model.beats_rules(fitted, model.MODEL) is used


def test_more_change_together_never_lowers_a_score():
    rising = {name for name, sign in zip(FACT_NAMES, model.PARAMS["monotone_constraints"], strict=True) if sign}

    assert rising == {"co_changes", "together_share", "reverse_share", "found_by_history"}


@pytest.mark.parametrize(("recall", "status"), [
    ({"model": 0.45, "history first": 0.40, "code first": 0.30}, RankingModelStatus.ACTIVE),
    ({"model": 0.405, "history first": 0.40, "code first": 0.30}, RankingModelStatus.REJECTED),  # within MIN_GAIN
    ({"model": 0.41, "history first": 0.30, "code first": 0.42}, RankingModelStatus.REJECTED),  # behind one rule
])
async def test_a_model_is_used_only_if_it_beats_both_rules(source, lightgbm_present, monkeypatch, recall, status):  # noqa: F811
    for _ in range(3):
        change(source, "api.py", "service.py")
    await blast_radius.update(REPO, "token")
    monkeypatch.setattr(model, "fit_isolated", fits(model.Fitted("trees", recall, train_rows=900, test_questions=60)))
    model._loaded[REPO] = (T0, "an older model")

    outcome = await model.train(REPO)

    assert outcome["outcome"] == "trained"
    assert outcome["status"] == status
    record = await mongo.ranking_models().find_one({"_id": REPO})
    assert (record["status"], record["model"], record["recall"]) == (status, "trees", recall)
    assert record["fact_names"] == list(FACT_NAMES)
    assert REPO not in model._loaded  # the next request loads the new one


@pytest.fixture
async def counted(source):  # noqa: F811
    for _ in range(3):
        change(source, "api.py", "service.py")
    await blast_radius.update(REPO, "token")


def fitted_with(recall: dict) -> model.Fitted:
    return model.Fitted("new trees", recall, train_rows=900, test_questions=60)


@pytest.mark.parametrize(("recall", "outcome", "status", "kept"), [
    # the new one did better: it replaces the current one
    ({"model": 0.46, "current": 0.44, "history first": 0.40, "code first": 0.30}, "trained", "active", "new trees"),
    # the current one did better on the newest commits: it stays
    ({"model": 0.42, "current": 0.45, "history first": 0.40, "code first": 0.30}, "kept_current", "active", "old trees"),
    # the current one did better, but no longer beats the rules: the repo goes back to the rules
    ({"model": 0.38, "current": 0.40, "history first": 0.40, "code first": 0.30}, "kept_current", "rejected", "old trees"),
])
async def test_a_retrain_keeps_whichever_model_did_better_on_the_newest_commits(
    counted, lightgbm_present, monkeypatch, recall, outcome, status, kept,
):
    await store_model(model="old trees", history_commits=0)
    competing = []
    monkeypatch.setattr(model, "fit_isolated", fits(fitted_with(recall), competing))
    model._loaded[REPO] = (T0, "the current booster")

    result = await model.train(REPO, history_commits=300)

    assert competing == ["old trees"]  # the stored model, sent to compete
    assert (result["outcome"], result["status"]) == (outcome, status)
    record = await mongo.ranking_models().find_one({"_id": REPO})
    assert (record["model"], record["status"], record["history_commits"]) == (kept, status, 300)
    assert record["recall"] == recall
    assert (REPO in model._loaded) == (kept == "old trees")  # a replaced model is loaded afresh


async def test_too_few_questions_is_noted_so_the_history_isnt_replayed_every_push(counted, lightgbm_present, monkeypatch):
    monkeypatch.setattr(model, "fit_isolated", fits(None))

    assert await model.train(REPO, history_commits=250) == {"outcome": "too_few_questions"}

    record = await mongo.ranking_models().find_one({"_id": REPO})
    assert (record["status"], record["history_commits"], record.get("model")) == ("rejected", 250, None)
    await mongo.co_change_state().update_one({"_id": REPO}, {"$set": {"commits": 300}})
    assert (await model.train_if_due(REPO))["outcome"] == "up_to_date"


async def test_too_few_questions_on_a_retrain_leaves_a_working_model_in_use(counted, lightgbm_present, monkeypatch):
    await store_model(model="old trees", history_commits=0)
    monkeypatch.setattr(model, "fit_isolated", fits(None))

    await model.train(REPO, history_commits=250)

    record = await mongo.ranking_models().find_one({"_id": REPO})
    assert (record["status"], record["model"], record["history_commits"]) == ("active", "old trees", 250)


def test_a_current_model_that_wont_load_doesnt_compete(monkeypatch):
    def unreadable(_text):
        raise ValueError("corrupt")

    competing = []
    monkeypatch.setattr(model, "_booster", unreadable)
    monkeypatch.setattr(model, "fit", lambda *_args, current, **_kw: competing.append(current))

    model._fit_from_text([], {}, {}, max_files=50, current="not a model")

    assert competing == [None]


async def test_a_current_model_on_other_facts_doesnt_compete():
    await store_model(model="old trees", fact_names=FACT_NAMES[:5])

    assert await model._current(REPO) is None


async def test_a_failed_training_waits_for_more_commits_before_trying_again(lightgbm_present, monkeypatch):
    await mongo.co_change_state().insert_one({"_id": REPO, "status": "ready", "commits": 300})
    tries = []

    async def failing(repo, *, history_commits, **_):
        tries.append(history_commits)
        raise TimeoutError("Neo4j")

    monkeypatch.setattr(model, "train", failing)

    with pytest.raises(TimeoutError):
        await model.train_if_due(REPO)
    record = await mongo.ranking_models().find_one({"_id": REPO})
    assert (record["status"], record["history_commits"], record["failed_at"] is not None) == ("rejected", 300, True)

    await mongo.co_change_state().update_one({"_id": REPO}, {"$set": {"commits": 350}})
    assert (await model.train_if_due(REPO))["outcome"] == "up_to_date"
    await mongo.co_change_state().update_one({"_id": REPO}, {"$set": {"commits": 400}})
    with pytest.raises(TimeoutError):
        await model.train_if_due(REPO)
    assert tries == [300, 400]


async def test_a_failed_retrain_leaves_the_model_in_use(lightgbm_present, monkeypatch):
    await mongo.co_change_state().insert_one({"_id": REPO, "status": "ready", "commits": 300})
    await store_model(history_commits=100)

    async def failing(_repo, *, history_commits, **_):
        raise MemoryError

    monkeypatch.setattr(model, "train", failing)

    with pytest.raises(MemoryError):
        await model.train_if_due(REPO)
    record = await mongo.ranking_models().find_one({"_id": REPO})
    assert (record["status"], record["model"], record["history_commits"]) == ("active", "text", 300)


async def test_disconnecting_forgets_the_model(source):  # noqa: F811
    await store_model()

    await blast_radius.delete_repo(REPO)

    assert await mongo.ranking_models().count_documents({}) == 0


def test_questions_come_from_the_newest_commits_that_can_ask(monkeypatch):
    monkeypatch.setattr(model, "MAX_QUESTION_COMMITS", 3)
    ordered = [(None, ["a"]), (None, ["a", "b"]), (None, ["a", "b", "c"]), (None, ["a", "b"]),
               (None, list("abcdefgh")), (None, ["a", "b"])]

    assert model.asking_commits(ordered, max_files=5) == [2, 3, 5]


def test_questions_stop_at_the_question_budget(monkeypatch):
    monkeypatch.setattr(model, "MAX_QUESTIONS", 5)
    ordered = [(None, ["a", "b"]), (None, ["a", "b", "c"]), (None, ["a", "b"]), (None, ["a", "b", "c"])]

    assert model.asking_commits(ordered, max_files=5) == [2, 3]  # 2 + 3 questions; one more commit would pass 5


# --- a real model -----------------------------------------------------------------------


def history_with_modules(commits: int = 150) -> list[tuple[Commit, list[str]]]:
    """Each commit changes one module's api and service, and every third its test too, plus a shared file now and then."""
    made = []
    for index in range(commits):
        module = f"pkg/m{index % 6}"
        paths = {f"{module}/api.py", f"{module}/service.py"}
        if index % 3 == 0:
            paths.add(f"tests/test_m{index % 6}.py")
        if index % 5 == 0:
            paths.add("pkg/settings.py")
        made.append(Commit(f"c{index}", T0 + timedelta(hours=index), frozenset(paths)))
    return replay.oldest_first(made[::-1])


@needs_lightgbm
def test_a_trained_model_ranks_and_explains_its_picks():
    fitted = model.fit(history_with_modules(), {}, max_files=50)

    assert fitted is not None
    assert fitted.test_questions >= model.MIN_TEST_QUESTIONS
    assert set(fitted.recall) == {"model", "history first", "code first"}
    assert isinstance(fitted.train_rows, int) and fitted.train_rows > 0
    assert fitted.recall["model"] > 0.8  # each api goes with its own service, which the facts make plain

    booster = model._lightgbm().Booster(model_str=fitted.model)
    candidates = [Candidate("pkg/m1/service.py", co_changes=20, co_changed_last=T0),
                  Candidate("pkg/m2/service.py", co_changes=0), Candidate("pkg/settings.py", co_changes=4)]
    ranked = model.rank(booster, "pkg/m1/api.py", candidates, changed_history=FileHistory(25, T0),
                        histories={"pkg/m1/service.py": FileHistory(25, T0)}, now=T0 + timedelta(days=1), limit=2)

    assert [item.candidate.path for item in ranked][0] == "pkg/m1/service.py"
    assert len(ranked) == 2
    assert ranked[0].reasons[0] == "Changed in 20 of the 25 commits to api.py"


@needs_lightgbm
def test_a_retrain_scores_the_current_model_on_the_same_questions():
    first = model.fit(history_with_modules(), {}, max_files=50)

    again = model.fit(history_with_modules(), {}, max_files=50, current=model._booster(first.model))

    assert again.recall[model.CURRENT] == again.recall[model.MODEL] == first.recall[model.MODEL]  # same data, same seed


@needs_lightgbm
def test_training_replays_the_code_alike(monkeypatch):
    seen = []
    real = replay.questions

    def questions(*args, similar, **kwargs):
        seen.append(similar)
        return real(*args, similar=similar, **kwargs)

    monkeypatch.setattr(replay, "questions", questions)
    similar = {"pkg/m1/api.py": {"pkg/m1/service.py": 0.8}}

    assert model.fit(history_with_modules(), {}, max_files=50, similar=similar) is not None
    assert seen == [similar]


@needs_lightgbm
def test_too_short_a_history_gives_no_model():
    assert model.fit(history_with_modules(20), {}, max_files=50) is None


@needs_lightgbm
async def test_a_real_history_trains_a_model_the_api_can_load(source, fake_embedder, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BLAST_RADIUS_MODEL_MIN_COMMITS", "10")
    get_settings.cache_clear()
    # training runs in a worker process, which sees none of this test's patches: enough history for real defaults
    for index in range(80):
        module = f"m{index % 4}"
        change(source, f"{module}/api.py", f"{module}/service.py", *(["shared.py"] if index % 4 == 0 else []))
    await blast_radius.update(REPO, "token")
    await mongo.embeddings().insert_many([  # the code alike goes to the worker with the rest
        {"repo": REPO, "kind": "code", "ref_id": f"{REPO}:m{index}/{name}.py", "model": "fake/embedder",
         "vector": [1.0, float(index), 0.5 if name == "api" else 0.0]}
        for index in range(4) for name in ("api", "service")
    ])

    outcome = await model.train_if_due(REPO)

    assert outcome["outcome"] == "trained"
    record = await mongo.ranking_models().find_one({"_id": REPO})
    assert record["test_questions"] >= model.MIN_TEST_QUESTIONS and record["model"].startswith("tree")
    assert record["code_vectors"] == 8
    await mongo.ranking_models().update_one({"_id": REPO}, {"$set": {"status": RankingModelStatus.ACTIVE}})
    booster = await model.active(REPO)
    assert booster is not None and await model.active(REPO) is booster  # loaded once
    assert (await model.train_if_due(REPO))["outcome"] == "up_to_date"
