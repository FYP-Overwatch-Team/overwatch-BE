"""Order a shortlist by a plain rule, and say why each file is there.

The rule ranks by history first: the share of the changed file's commits that also changed
the candidate. Ties go to the closer code tie, then to code that reads more alike. Measured
on this repo's newest fifth of commits (counted from the older four fifths), it put 32% of
the truly co-changed files in the top 10, against 25% for code-map closeness first and 29%
for a blend of the three. It is what a repo too young for a model gets, and the bar a model
has to clear.

Pure code: candidates in, ranked files out.
"""

from dataclasses import dataclass

from app.blast_radius.shortlist import Candidate

#: code-map closeness as a rank: a direct tie beats a tie through another file, which beats none
_CODE_TIER = {1: 2, 2: 1}


@dataclass(frozen=True)
class Ranked:
    """A file likely to change too, with the share of the changed file's commits it was in, and why."""

    candidate: Candidate
    together_share: float
    reasons: tuple[str, ...]


def rank(candidates: list[Candidate], *, changed: str, changes: int, limit: int) -> list[Ranked]:
    """The `limit` files most likely to change with `changed`, which itself changed in `changes` counted commits."""
    ordered = sorted(candidates, key=lambda candidate: (
        -together_share(candidate, changes),
        -_CODE_TIER.get(candidate.code_steps, 0),
        -(candidate.similarity or 0.0),
        candidate.path,
    ))
    return [Ranked(candidate, together_share(candidate, changes), reasons(candidate, changed, changes))
            for candidate in ordered[:limit]]


def together_share(candidate: Candidate, changes: int) -> float:
    """The share of the changed file's `changes` commits that changed `candidate` too."""
    return min(candidate.co_changes / changes, 1.0) if changes else 0.0


def reasons(candidate: Candidate, changed: str, changes: int) -> tuple[str, ...]:
    """What's known about a candidate, in words naming `changed` by its file name; the same whichever ranking put it there.

    Facts only, no scores: the list's order says how likely each file is, the reasons say why.
    """
    name = file_name(changed)
    said = []
    if candidate.co_changes:
        said.append(_together(candidate.co_changes, changes, name))
    if candidate.code_steps == 1:
        links = "link" if candidate.code_ties == 1 else "links"
        said.append(f"Linked to {name} in code ({candidate.code_ties} {links})")
    elif candidate.code_steps == 2:
        said.append(f"Linked to {name} in code through one other file")
    if candidate.similarity is not None:
        said.append(f"Its code is similar to {name} ({candidate.similarity:.2f} out of 1)")
    return tuple(said)


def file_name(path: str) -> str:
    """The last part of a repo path: `app/db/mongo.py` is `mongo.py`."""
    return path.rsplit("/", 1)[-1]


def _together(co_changes: int, changes: int, name: str) -> str:
    if changes <= 0:  # counts older than the file's own total (mid-recount): say only what's known
        return f"Changed with {name} in {co_changes} {'commit' if co_changes == 1 else 'commits'}"
    if changes == 1:
        return f"Changed in the only commit to {name}"
    if co_changes >= changes:
        return f"Changed in all {changes} commits to {name}"
    return f"Changed in {co_changes} of the {changes} commits to {name}"
