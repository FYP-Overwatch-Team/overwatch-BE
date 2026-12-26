"""Facts about a pair, replaying history without peeking, and the measure every ranking is judged by."""

import math
from datetime import UTC, datetime, timedelta

import pytest

from app.blast_radius import evaluation
from app.blast_radius.facts import FACT_NAMES, FileHistory, facts, is_test
from app.blast_radius.history import Commit
from app.blast_radius.replay import Question, replay
from app.blast_radius.shortlist import Candidate

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def fact(values: tuple[float, ...], name: str) -> float:
    return values[FACT_NAMES.index(name)]


def test_facts_come_in_the_published_order():
    candidate = Candidate("app/service.py", code_steps=1, code_ties=2, co_changes=3,
                          co_changed_last=T0, similarity=0.7)

    values = facts("app/api.py", candidate, changed_history=FileHistory(6, T0),
                   candidate_history=FileHistory(4, T0 - timedelta(days=2)), now=T0 + timedelta(days=10))

    assert len(values) == len(FACT_NAMES) == 20
    assert fact(values, "together_share") == 0.5
    assert fact(values, "reverse_share") == 0.75
    assert fact(values, "days_since_together") == 10
    assert fact(values, "days_since_candidate_changed") == 12
    assert (fact(values, "code_steps"), fact(values, "code_ties"), fact(values, "similarity")) == (1, 2, 0.7)
    assert (fact(values, "found_by_code"), fact(values, "found_by_history"), fact(values, "found_by_meaning")) == (1, 1, 1)
    assert (fact(values, "same_folder"), fact(values, "folder_distance")) == (1, 0)


def test_what_isnt_known_is_missing_not_zero():
    values = facts("a.py", Candidate("b.py"), changed_history=FileHistory(), candidate_history=FileHistory(), now=T0)

    assert math.isnan(fact(values, "similarity"))
    assert math.isnan(fact(values, "days_since_together"))
    assert fact(values, "together_share") == 0.0
    assert fact(values, "found_by_history") == 0.0


def test_where_two_files_sit_and_what_they_are_called():
    values = facts("app/users/api.py", Candidate("tests/users/test_api.py"),
                   changed_history=FileHistory(), candidate_history=FileHistory(), now=T0)

    assert fact(values, "folder_distance") == 4  # up two folders, down two
    assert fact(values, "same_top_folder") == 0
    assert fact(values, "same_extension") == 1
    assert (fact(values, "candidate_is_test"), fact(values, "changed_is_test")) == (1, 0)
    assert fact(values, "name_overlap") == 1.0  # "api" and "api", once "test" is set aside


@pytest.mark.parametrize("path", ["tests/a.py", "test_a.py", "src/a_test.go", "web/a.test.ts", "x/__tests__/a.js"])
def test_test_files_are_recognised(path):
    assert is_test(path)


@pytest.mark.parametrize("path", ["latest.py", "contest/a.py", "app/testing_utils.py"])
def test_ordinary_files_are_not_tests(path):
    assert not is_test(path)


def commit(n: int, *paths: str, renames=()) -> Commit:
    return Commit(sha=f"c{n}", at=T0 + timedelta(days=n), paths=frozenset(paths), renames=renames)


def newest_first(*commits: Commit) -> list[Commit]:
    return sorted(commits, key=lambda c: c.at, reverse=True)


def ask(result, n: int, changed: str) -> Question:
    return next(q for q in result.questions if q.commit_index == n and q.changed == changed)


def test_a_question_only_knows_about_earlier_commits():
    result = replay(newest_first(commit(0, "a.py", "b.py"), commit(1, "a.py", "b.py"), commit(2, "a.py", "c.py")),
                    code_map={}, similar={}, max_files=50)

    first = ask(result, 0, "a.py")
    assert first.candidates == ()  # nothing counted before the first commit
    assert first.actual == {"b.py"}

    second = ask(result, 1, "a.py")
    assert [(c.path, c.co_changes) for c in second.candidates] == [("b.py", 1)]  # the commit itself isn't counted
    assert second.labels == (True,)
    assert second.changed_commits == 1

    third = ask(result, 2, "a.py")
    assert [(c.path, c.co_changes) for c in third.candidates] == [("b.py", 2)]
    assert third.labels == (False,)  # c.py really changed, but nothing earlier suggested it
    assert third.actual == {"c.py"}


def test_todays_code_map_and_likeness_offer_candidates_history_has_not():
    result = replay(newest_first(commit(0, "a.py", "b.py")),
                    code_map={"a.py": {"b.py": (1, 3)}}, similar={"b.py": {"a.py": 0.9}}, max_files=50)

    [from_code] = ask(result, 0, "a.py").candidates
    assert (from_code.path, from_code.code_steps, from_code.code_ties, from_code.co_changes) == ("b.py", 1, 3, 0)
    [from_meaning] = ask(result, 0, "b.py").candidates
    assert (from_meaning.path, from_meaning.similarity) == ("a.py", 0.9)


def test_warmup_large_and_single_file_commits_ask_nothing():
    result = replay(
        newest_first(commit(0, "a.py", "b.py"), commit(1, "x.py", "y.py", "z.py"), commit(2, "a.py"),
                     commit(3, "a.py", "b.py")),
        code_map={}, similar={}, max_files=2, warmup=1,
    )

    assert {(q.commit_index, q.changed) for q in result.questions} == {(3, "a.py"), (3, "b.py")}
    assert ask(result, 3, "a.py").changed_commits == 2  # the single-file commit still counts as a change


def test_history_is_replayed_under_current_names():
    result = replay(
        newest_first(commit(0, "util.py", "api.py"), commit(1, "core.py", renames=(("util.py", "core.py"),)),
                     commit(2, "core.py", "api.py")),
        code_map={}, similar={}, max_files=50,
    )

    assert [(c.path, c.co_changes) for c in ask(result, 2, "api.py").candidates] == [("core.py", 1)]


def question(n: int, labels: tuple[bool, ...], actual: int) -> Question:
    candidates = tuple(Candidate(f"f{i}.py") for i in range(len(labels)))
    return Question(commit_index=n, at=T0, changed="x.py", candidates=candidates, facts=(), labels=labels,
                    actual=frozenset(f"real{i}.py" for i in range(actual)), changed_commits=0)


def test_recall_counts_hits_in_the_top_out_of_at_most_that_many():
    questions = [question(0, (True, False, True), actual=2), question(1, (False, True), actual=5)]

    # first: 2 of 2 found; second: 1 found, at most 2 findable in a top 2
    assert evaluation.recall_at(questions, lambda q: range(len(q.candidates)), top=2) == pytest.approx(2 / 4)


def test_nothing_to_find_scores_zero_not_an_error():
    assert evaluation.recall_at([], lambda q: []) == 0.0


def test_the_split_keeps_the_newest_commits_for_testing():
    questions = [question(n, (), actual=1) for n in (0, 0, 3, 5, 8, 9)]

    train, test = evaluation.split_by_time(questions, test_share=0.4)

    assert {q.commit_index for q in train} == {0, 3, 5}
    assert {q.commit_index for q in test} == {8, 9}


def test_the_two_baselines_order_differently():
    q = Question(
        commit_index=0, at=T0, changed="x.py", facts=(), labels=(False, True), actual=frozenset({"often.py"}),
        candidates=(Candidate("tied.py", code_steps=1, code_ties=1), Candidate("often.py", co_changes=5)),
        changed_commits=5,
    )

    assert evaluation.history_first(q) == [1, 0]
    assert evaluation.code_first(q) == [0, 1]


def test_ndcg_rewards_what_changed_coming_first():
    labels = [1, 0, 1, 0]

    assert evaluation.ndcg(labels, [0, 2, 1, 3], 2) == 1.0
    assert 0 < evaluation.ndcg(labels, [1, 3, 0, 2], 2) < evaluation.ndcg(labels, [0, 1, 2, 3], 2) < 1.0
    assert evaluation.ndcg(labels, [1, 3], 2) == 0.0
    assert evaluation.ndcg(labels, [0], 0) == 0.0
