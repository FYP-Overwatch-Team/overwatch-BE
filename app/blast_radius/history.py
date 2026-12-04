"""Which files changed together in a repo's history, read from `git log` and counted.

Pure code: it parses text git already produced and counts it, so it never touches
a database, the network or the clock. The output it expects comes from

    git log --no-merges --raw --no-renames --no-abbrev -z --format=%x01%H %ct %P

Commits without a parent are left out: a repo's first commit, and the cut-off point of a
history copy that doesn't reach back that far, which git shows as adding every file.

Renames are found without reading file contents: a file deleted and a file added in
the same commit with the same blob id is the same file under a new name. Git's own
rename detection would compare contents, which a history copy without contents can't.
"""

from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime

COMMIT_MARK = "\x01"
# a blob id of all zeros: the side of an add or delete where the file doesn't exist
_MISSING_BLOB = frozenset({"0" * 40, "0" * 64})


@dataclass(frozen=True)
class Commit:
    """One commit: when it was made, the files it left changed, and the files it renamed (old path → new path)."""

    sha: str
    at: datetime
    paths: frozenset[str]
    renames: tuple[tuple[str, str], ...] = ()


@dataclass
class Tally:
    """How often each file changed and each pair of files changed together, with the last time it happened.

    A pair is stored once, with its paths in sorted order.
    """

    files: Counter[str] = field(default_factory=Counter)
    pairs: Counter[tuple[str, str]] = field(default_factory=Counter)
    file_last: dict[str, datetime] = field(default_factory=dict)
    pair_last: dict[tuple[str, str], datetime] = field(default_factory=dict)
    commits: int = 0
    skipped_large: int = 0
    # old path → the name its file has now, from the renames counted so far
    names: dict[str, str] = field(default_factory=dict)


def parse_log(raw: str) -> list[Commit]:
    """The commits in `git log` output (format in the module docstring), in the order git gave them."""
    return [commit for chunk in raw.split(COMMIT_MARK) if chunk and (commit := _parse_commit(chunk))]


def _parse_commit(chunk: str) -> Commit | None:
    header, _, body = chunk.partition("\0")
    words = header.split()  # sha, timestamp, then the parents
    if len(words) < 3 or not words[1].isdigit():
        return None
    sha, timestamp = words[0], words[1]
    fields = body.lstrip("\n").split("\0")
    deleted: dict[str, str] = {}  # blob id → path
    added: dict[str, str] = {}
    paths: set[str] = set()
    for meta, path in zip(fields[0::2], fields[1::2]):
        parts = meta.lstrip(":").split()
        if len(parts) < 5 or not path:
            continue
        old_blob, new_blob, status = parts[2], parts[3], parts[4]
        if status == "D":
            deleted.setdefault(old_blob, path)
        elif status == "A" and new_blob not in _MISSING_BLOB:
            added.setdefault(new_blob, path)
        paths.add(path)

    renames = tuple((old, added[blob]) for blob, old in deleted.items() if blob in added)
    # a renamed file counts once, under its new name
    paths -= {old for old, _ in renames}
    return Commit(sha=sha, at=datetime.fromtimestamp(int(timestamp), UTC), paths=frozenset(paths), renames=renames)


def tally(commits: Iterable[Commit], *, max_files: int, names: dict[str, str] | None = None) -> Tally:
    """Count `commits`, given newest first; commits touching more than `max_files` files are skipped.

    Each path is counted under the name its file has now. Walking back in time, a rename
    applies only to commits older than it, so a path reused for a new file keeps its own
    history. `names` carries the renames seen in newer commits, and the result's `names`
    is what to pass with the next, older batch.
    """
    result = Tally(names=dict(names or {}))
    for commit in commits:
        paths = sorted({result.names.get(path, path) for path in commit.paths})
        for old, new in commit.renames:
            result.names[old] = result.names.get(new, new)
        if len(paths) > max_files:
            result.skipped_large += 1
            continue
        result.commits += 1
        for path in paths:
            result.files[path] += 1
            _latest(result.file_last, path, commit.at)
        for pair in _pairs(paths):
            result.pairs[pair] += 1
            _latest(result.pair_last, pair, commit.at)
    return result


def _pairs(sorted_paths: list[str]) -> Iterator[tuple[str, str]]:
    for index, first in enumerate(sorted_paths):
        for second in sorted_paths[index + 1:]:
            yield first, second


def _latest(last: dict, key, at: datetime) -> None:
    if key not in last or at > last[key]:
        last[key] = at
