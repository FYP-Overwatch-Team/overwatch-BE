"""How well an ordering of the shortlist finds the files that really changed, and the rules a model must beat.

The measure is recall in the top 10: of the files a commit really changed alongside a file,
how many were in the first 10 suggested, out of at most 10 (a commit of 30 files can't fit
29 into 10 places). Pooled over every question, so a question with more to find counts more.

Questions are split by time, never at random: a model is trained on older commits and
tested on newer ones, as it will be used.
"""

import math
from collections.abc import Callable, Sequence

from app.blast_radius import ranking
from app.blast_radius.replay import Question

TOP = 10

#: an ordering: the indexes of a question's candidates, likeliest first
Order = Callable[[Question], Sequence[int]]


def recall_at(questions: Sequence[Question], order: Order, *, top: int = TOP) -> float:
    """The share of findable co-changed files that `order` put in its first `top`, over all `questions`."""
    found = possible = 0
    for question in questions:
        found += sum(question.labels[index] for index in list(order(question))[:top])
        possible += min(top, len(question.actual))
    return found / possible if possible else 0.0


def ndcg(labels: Sequence[int], top: Sequence[int], possible: int) -> float:
    """How high the files that really changed came in `top` (1: all first), out of the best `possible` allowed."""
    if not possible:
        return 0.0
    found = sum(labels[index] / math.log2(place + 2) for place, index in enumerate(top))
    return found / sum(1 / math.log2(place + 2) for place in range(possible))


def split_by_time(questions: Sequence[Question], *, test_share: float = 0.2) -> tuple[list[Question], list[Question]]:
    """Questions from the older commits, and from the newest `test_share` of the commits that asked any."""
    commits = sorted({question.commit_index for question in questions})
    if not commits:
        return [], []
    cut = commits[max(0, len(commits) - max(1, round(len(commits) * test_share)))]
    return ([q for q in questions if q.commit_index < cut], [q for q in questions if q.commit_index >= cut])


def history_first(question: Question) -> list[int]:
    """The served rule (see `ranking`): share of the file's commits, then code closeness, then likeness."""
    ranked = ranking.rank(
        list(question.candidates), changed=question.changed, changes=question.changed_commits,
        limit=len(question.candidates),
    )
    position = {candidate.path: index for index, candidate in enumerate(question.candidates)}
    return [position[item.candidate.path] for item in ranked]


def code_first(question: Question) -> list[int]:
    """The other plain rule: code closeness first, then share of the file's commits, then likeness."""
    def key(index: int) -> tuple:
        candidate = question.candidates[index]
        tier = {1: 2, 2: 1}.get(candidate.code_steps, 0)
        return (-tier, -candidate.co_changes, -(candidate.similarity or 0.0), candidate.path)

    return sorted(range(len(question.candidates)), key=key)


BASELINES: dict[str, Order] = {"history first": history_first, "code first": code_first}
