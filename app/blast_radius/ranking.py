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


def rank(candidates: list[Candidate], *, changes: int, limit: int) -> list[Ranked]:
    """The `limit` files most likely to change with a file that itself changed in `changes` counted commits."""
    ordered = sorted(candidates, key=lambda candidate: (
        -together_share(candidate, changes),
        -_CODE_TIER.get(candidate.code_steps, 0),
        -(candidate.similarity or 0.0),
        candidate.path,
    ))
    return [Ranked(candidate, together_share(candidate, changes), reasons(candidate, changes))
            for candidate in ordered[:limit]]


def together_share(candidate: Candidate, changes: int) -> float:
    """The share of the changed file's `changes` commits that changed `candidate` too."""
    return min(candidate.co_changes / changes, 1.0) if changes else 0.0


def reasons(candidate: Candidate, changes: int) -> tuple[str, ...]:
    """What's known about a candidate, in words; the same whichever ranking put it there."""
    said = []
    if candidate.co_changes:
        said.append(f"Changed with it in {candidate.co_changes} of its {changes} commits")
    if candidate.code_steps == 1:
        links = "link" if candidate.code_ties == 1 else "links"
        said.append(f"Tied to it in code ({candidate.code_ties} {links})")
    elif candidate.code_steps == 2:
        said.append("Tied to it in code through another file")
    if candidate.similarity is not None:
        said.append(f"Its code reads alike ({candidate.similarity:.2f})")
    return tuple(said)
