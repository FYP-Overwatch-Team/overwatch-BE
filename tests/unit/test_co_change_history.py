"""Reading `git log` into commits, and counting which files changed together."""

from datetime import UTC, datetime

from app.blast_radius import history

ZERO = "0" * 40


def _blob(n: int) -> str:
    return f"{n:040x}"


def _entry(status: str, path: str, old: str = ZERO, new: str = ZERO) -> str:
    return f":100644 100644 {old} {new} {status}\0{path}\0"


def _commit(sha: str, at: int, entries: list[str], parents: str = "p1") -> str:
    return f"{history.COMMIT_MARK}{sha} {at} {parents}\0\n" + "".join(entries)


def _at(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def test_a_commit_lists_the_files_it_changed_and_when():
    raw = _commit("c1", 100, [_entry("M", "a.py", _blob(1), _blob(2)), _entry("A", "b c.py", new=_blob(3))])

    [commit] = history.parse_log(raw)

    assert commit.sha == "c1"
    assert commit.at == _at(100)
    assert commit.paths == {"a.py", "b c.py"}
    assert commit.renames == ()


def test_a_file_deleted_and_added_with_the_same_contents_is_a_rename():
    raw = _commit("c1", 100, [_entry("D", "old.py", old=_blob(7)), _entry("A", "new.py", new=_blob(7)),
                              _entry("M", "other.py", _blob(1), _blob(2))])

    [commit] = history.parse_log(raw)

    assert commit.renames == (("old.py", "new.py"),)
    assert commit.paths == {"new.py", "other.py"}


def test_a_delete_and_an_unrelated_add_are_not_a_rename():
    raw = _commit("c1", 100, [_entry("D", "gone.py", old=_blob(1)), _entry("A", "fresh.py", new=_blob(2))])

    [commit] = history.parse_log(raw)

    assert commit.renames == ()
    assert commit.paths == {"gone.py", "fresh.py"}


def test_moving_empty_files_is_not_a_rename():
    """Every empty file has one blob id; moving `__init__.py`s must not force a recount of the whole history."""
    empty = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    raw = _commit("c1", 100, [_entry("D", "old/__init__.py", old=empty), _entry("A", "new/__init__.py", new=empty)])

    [commit] = history.parse_log(raw)

    assert commit.renames == ()
    assert commit.paths == {"old/__init__.py", "new/__init__.py"}


def test_identical_files_moved_together_are_not_guessed_at():
    raw = _commit("c1", 100, [_entry("D", "a/x.json", old=_blob(5)), _entry("D", "b/x.json", old=_blob(5)),
                              _entry("A", "c/x.json", new=_blob(5)), _entry("A", "d/x.json", new=_blob(5))])

    [commit] = history.parse_log(raw)

    assert commit.renames == ()


def test_commits_without_a_parent_are_left_out():
    """The first commit, or where a shortened history starts, shows every file as added."""
    raw = _commit("root", 50, [_entry("A", "a.py", new=_blob(1))], parents="") + _commit(
        "c1", 100, [_entry("M", "a.py", _blob(1), _blob(2))],
    )

    assert [commit.sha for commit in history.parse_log(raw)] == ["c1"]


def test_garbage_and_empty_output_give_no_commits():
    assert history.parse_log("") == []
    assert history.parse_log(f"{history.COMMIT_MARK}nonsense\0") == []


def _c(sha: str, at: int, *paths: str, renames: tuple = ()) -> history.Commit:
    return history.Commit(sha=sha, at=_at(at), paths=frozenset(paths), renames=renames)


def test_files_changed_in_the_same_commit_are_counted_as_a_pair():
    counts = history.tally([_c("c2", 200, "a.py", "b.py", "c.py"), _c("c1", 100, "b.py", "a.py")], max_files=50)

    assert counts.commits == 2
    assert counts.files == {"a.py": 2, "b.py": 2, "c.py": 1}
    assert counts.pairs == {("a.py", "b.py"): 2, ("a.py", "c.py"): 1, ("b.py", "c.py"): 1}
    assert counts.pair_last[("a.py", "b.py")] == _at(200)
    assert counts.file_last["c.py"] == _at(200)


def test_a_commit_touching_too_many_files_teaches_nothing():
    counts = history.tally([_c("sweep", 100, *[f"f{n}.py" for n in range(4)]), _c("c1", 50, "a.py")], max_files=3)

    assert counts.skipped_large == 1
    assert counts.commits == 1
    assert counts.files == {"a.py": 1}
    assert not counts.pairs


def test_a_renamed_files_past_is_counted_under_its_current_name():
    commits = [  # newest first
        _c("c3", 300, "core.py", "api.py"),
        _c("c2", 200, "core.py", renames=(("util.py", "core.py"),)),
        _c("c1", 100, "util.py", "api.py"),
    ]

    counts = history.tally(commits, max_files=50, )

    assert counts.pairs == {("api.py", "core.py"): 2}
    assert "util.py" not in counts.files


def test_a_chain_of_renames_lands_on_the_newest_name():
    commits = [
        _c("c2", 200, "c.py", renames=(("b.py", "c.py"),)),
        _c("c1", 100, "b.py", renames=(("a.py", "b.py"),)),
    ]

    assert history.tally(commits, max_files=50).names == {"b.py": "c.py", "a.py": "c.py"}


def test_renames_carry_from_one_batch_to_the_next_older_one():
    newer = history.tally([_c("c2", 200, "core.py", renames=(("util.py", "core.py"),))], max_files=50)
    older = history.tally([_c("c1", 100, "util.py", "api.py")], max_files=50, names=newer.names)

    assert older.pairs == {("api.py", "core.py"): 1}


def test_a_path_reused_after_a_rename_keeps_its_own_history():
    commits = [
        _c("c3", 300, "util.py", "x.py"),  # a new util.py, made after the old one was renamed
        _c("c2", 200, "core.py", renames=(("util.py", "core.py"),)),
        _c("c1", 100, "util.py", "y.py"),
    ]

    counts = history.tally(commits, max_files=50, )

    assert counts.pairs == {("util.py", "x.py"): 1, ("core.py", "y.py"): 1}
