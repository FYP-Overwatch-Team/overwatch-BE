"""Replay a repo's history in time order, asking at each commit what a blast radius would have said.

At every commit, for each file it changed, the replay builds the shortlist and facts from
**earlier commits only**, then notes which candidates the commit really did change. Only
after that does the commit join the counts. Nothing from the future leaks into a question,
which is what makes these questions fair to train a model on and to test one against.

The code map and code likeness are today's (history doesn't keep old graphs), the same for
every method compared, so they favour none of them.

Pure: commits in, questions out; the caller looks up the code map and likeness beforehand.
"""

from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime

from app.blast_radius import facts as fact_maker
from app.blast_radius.history import Commit, under_current_names
from app.blast_radius.shortlist import PER_SOURCE, SHORTLIST_SIZE, Candidate, take_in_turn


@dataclass(frozen=True)
class Question:
    """`changed` changed in the commit at `commit_index` (oldest is 0): which candidates changed with it?"""

    commit_index: int
    at: datetime
    changed: str
    candidates: tuple[Candidate, ...]
    facts: tuple[tuple[float, ...], ...]
    #: per candidate, whether the commit changed it too
    labels: tuple[bool, ...]
    #: every file the commit changed besides `changed`, shortlisted or not
    actual: frozenset[str]
    changed_commits: int


@dataclass(frozen=True)
class Replayed:
    """The questions, and how many commits the replay counted."""

    questions: list[Question]
    commits: int


def replay(
    commits: list[Commit],
    *,
    code_map: Mapping[str, Mapping[str, tuple[int, int]]],
    similar: Mapping[str, Mapping[str, float]],
    max_files: int,
    warmup: int = 0,
) -> Replayed:
    """Every question from `commits` (given newest first, as `git log` lists them), held in a list.

    For an eval of a modest repo; training on a large one streams `questions` instead.
    """
    ordered = oldest_first(commits)
    return Replayed(
        list(questions(ordered, code_map=code_map, similar=similar, max_files=max_files, warmup=warmup)),
        len(ordered),
    )


def oldest_first(commits: list[Commit]) -> list[tuple[Commit, list[str]]]:
    """`commits` (newest first) turned oldest first, each with its paths under their current names."""
    return list(under_current_names(commits))[::-1]


def questions(
    ordered: list[tuple[Commit, list[str]]],
    *,
    code_map: Mapping[str, Mapping[str, tuple[int, int]]],
    similar: Mapping[str, Mapping[str, float]],
    max_files: int,
    warmup: int = 0,
) -> Iterator[Question]:
    """The questions asked along `ordered` (from `oldest_first`), one at a time, once `warmup` commits are counted.

    `code_map[path]` is `{other: (steps, ties)}` and `similar[path]` is `{other: score}`,
    as the shortlist's own lookups give them.
    """
    counts = _Counts()
    for index, (commit, paths) in enumerate(ordered):
        if len(paths) > max_files:
            continue
        if index >= warmup and len(paths) >= 2:
            yield from _ask(index, commit, paths, counts, code_map, similar)
        counts.add(commit, paths)


class _Counts:
    """Co-change counts kept as the replay walks forward."""

    def __init__(self) -> None:
        self.files: Counter[str] = Counter()
        self.last_changed: dict[str, datetime] = {}
        self.partners: dict[str, Counter[str]] = defaultdict(Counter)
        self.together_last: dict[tuple[str, str], datetime] = {}

    def add(self, commit: Commit, paths: list[str]) -> None:
        for path in paths:
            self.files[path] += 1
            self.last_changed[path] = commit.at
        for index, first in enumerate(paths):
            for second in paths[index + 1:]:
                self.partners[first][second] += 1
                self.partners[second][first] += 1
                self.together_last[(first, second)] = commit.at

    def history(self, path: str) -> fact_maker.FileHistory:
        return fact_maker.FileHistory(self.files[path], self.last_changed.get(path))


def _ask(
    index: int, commit: Commit, paths: list[str], counts: _Counts,
    code_map: Mapping[str, Mapping[str, tuple[int, int]]], similar: Mapping[str, Mapping[str, float]],
) -> Iterator[Question]:
    for changed in paths:
        code = code_map.get(changed, {})
        likeness = similar.get(changed, {})
        partners = counts.partners.get(changed, Counter())
        history = [other for other, _ in partners.most_common(PER_SOURCE)]
        keep = (set(code) | set(history) | set(likeness)) - {changed}
        picked = take_in_turn([list(code), history, list(likeness)], keep=keep, size=SHORTLIST_SIZE)

        candidates = tuple(
            Candidate(
                path=other,
                code_steps=code[other][0] if other in code else None,
                code_ties=code[other][1] if other in code else 0,
                co_changes=partners[other],
                co_changed_last=counts.together_last.get(tuple(sorted((changed, other)))),
                similarity=likeness.get(other),
            )
            for other in picked
        )
        changed_history = counts.history(changed)
        actual = frozenset(paths) - {changed}
        yield Question(
            commit_index=index,
            at=commit.at,
            changed=changed,
            candidates=candidates,
            facts=tuple(
                fact_maker.facts(changed, candidate, changed_history=changed_history,
                                 candidate_history=counts.history(candidate.path), now=commit.at)
                for candidate in candidates
            ),
            labels=tuple(candidate.path in actual for candidate in candidates),
            actual=actual,
            changed_commits=changed_history.commits,
        )
