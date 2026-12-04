"""The facts a ranking reads about one pair: the file that changed, and a candidate that might change with it.

One function makes them for training and for answering a request alike, so a model is
always shown facts computed the same way it learned from. Pure: everything it needs is
passed in, including the time "now" is (a replay of history moves it back).

A fact that can't be known is NaN (no vector for the code, say), which a gradient-boosted
model treats as "missing" rather than as zero.
"""

import posixpath
import re
from dataclasses import dataclass
from datetime import datetime

from app.blast_radius.shortlist import Candidate

#: the order a model sees the facts in; append only, since a trained model reads them by position
FACT_NAMES = (
    "co_changes",
    "together_share",        # of the changed file's commits, the share that changed the candidate too
    "reverse_share",         # of the candidate's commits, the share that changed the changed file too
    "changed_commits",
    "candidate_commits",
    "days_since_together",
    "days_since_candidate_changed",
    "code_steps",            # 1 direct, 2 through another file, 0 not tied
    "code_ties",
    "similarity",
    "found_by_code",
    "found_by_history",
    "found_by_meaning",
    "same_folder",
    "folder_distance",       # folder steps between the two, through their nearest shared folder
    "same_top_folder",
    "same_extension",
    "candidate_is_test",
    "changed_is_test",
    "name_overlap",          # share of name words the two have in common (users.py, test_users.py)
)

#: each fact in words, for saying which facts made a model rank a file high
FACT_LABELS = {
    "co_changes": "how often they changed together",
    "together_share": "how often it changes when this file does",
    "reverse_share": "how often this file changes when it does",
    "changed_commits": "how often this file changes",
    "candidate_commits": "how often it changes",
    "days_since_together": "how recently they changed together",
    "days_since_candidate_changed": "how recently it changed",
    "code_steps": "how close it is in code",
    "code_ties": "how many code links they share",
    "similarity": "how alike their code reads",
    "found_by_code": "a code link between them",
    "found_by_history": "a shared change history",
    "found_by_meaning": "code that reads alike",
    "same_folder": "being in the same folder",
    "folder_distance": "how near their folders are",
    "same_top_folder": "being in the same part of the repo",
    "same_extension": "being the same kind of file",
    "candidate_is_test": "whether it is a test",
    "changed_is_test": "whether this file is a test",
    "name_overlap": "names that share words",
}

_NAN = float("nan")
_WORD_RE = re.compile(r"[a-z0-9]+")
_TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*$|_test\.[^/.]+$|\.(test|spec)\.[^/.]+$")
_SKIP_WORDS = frozenset({"test", "tests", "spec", "index", "init", "py", "ts", "tsx", "js", "jsx"})


@dataclass(frozen=True)
class FileHistory:
    """What the counts say about one file: how many counted commits changed it, and when last."""

    commits: int = 0
    last_changed: datetime | None = None


def facts(
    changed: str, candidate: Candidate, *, changed_history: FileHistory, candidate_history: FileHistory, now: datetime,
) -> tuple[float, ...]:
    """The facts about `candidate` when `changed` changes, in `FACT_NAMES` order."""
    together = candidate.co_changes
    values = {
        "co_changes": together,
        "together_share": _share(together, changed_history.commits),
        "reverse_share": _share(together, candidate_history.commits),
        "changed_commits": changed_history.commits,
        "candidate_commits": candidate_history.commits,
        "days_since_together": _days(now, candidate.co_changed_last),
        "days_since_candidate_changed": _days(now, candidate_history.last_changed),
        "code_steps": candidate.code_steps or 0,
        "code_ties": candidate.code_ties,
        "similarity": _NAN if candidate.similarity is None else candidate.similarity,
        "found_by_code": float(candidate.code_steps is not None),
        "found_by_history": float(together > 0),
        "found_by_meaning": float(candidate.similarity is not None),
        "same_folder": float(posixpath.dirname(changed) == posixpath.dirname(candidate.path)),
        "folder_distance": _folder_distance(changed, candidate.path),
        "same_top_folder": float(_top(changed) == _top(candidate.path)),
        "same_extension": float(posixpath.splitext(changed)[1] == posixpath.splitext(candidate.path)[1]),
        "candidate_is_test": float(is_test(candidate.path)),
        "changed_is_test": float(is_test(changed)),
        "name_overlap": _name_overlap(changed, candidate.path),
    }
    return tuple(float(values[name]) for name in FACT_NAMES)


def is_test(path: str) -> bool:
    return bool(_TEST_RE.search(path.lower()))


def _share(part: int, whole: int) -> float:
    return min(part / whole, 1.0) if whole else 0.0


def _days(now: datetime, then: datetime | None) -> float:
    return _NAN if then is None else max((now - then).total_seconds() / 86_400, 0.0)


def _folders(path: str) -> list[str]:
    return [part for part in posixpath.dirname(path).split("/") if part]


def _folder_distance(a: str, b: str) -> int:
    first, second = _folders(a), _folders(b)
    shared = 0
    for x, y in zip(first, second):
        if x != y:
            break
        shared += 1
    return (len(first) - shared) + (len(second) - shared)


def _top(path: str) -> str:
    return path.split("/", 1)[0] if "/" in path else ""


def _name_overlap(a: str, b: str) -> float:
    words_a, words_b = _name_words(a), _name_words(b)
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / len(words_a | words_b)


def _name_words(path: str) -> set[str]:
    stem = posixpath.splitext(posixpath.basename(path))[0].lower()
    return {word for word in _WORD_RE.findall(stem) if word not in _SKIP_WORDS}

