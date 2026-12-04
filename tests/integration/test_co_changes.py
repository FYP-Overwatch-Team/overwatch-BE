"""Co-change counts kept from a real repo's history: first count, catching up, and starting over safely."""

import os
import subprocess
from pathlib import Path

import pytest

from app.blast_radius import service as blast_radius
from app.core.config import get_settings
from app.core.constants import CoChangeStatus
from app.db import mongo
from app.integrations import git_cli
from tests.git_fixtures import commit_all

REPO = "octocat/hello-world"


@pytest.fixture
def source(tmp_path, monkeypatch):
    """A local repo standing in for GitHub, and a repos dir for the history copy."""
    src = tmp_path / "src"
    src.mkdir()
    monkeypatch.setenv("REPOS_DIR", str(tmp_path / "repos"))
    monkeypatch.setenv("BLAST_RADIUS_ENABLED", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(git_cli, "remote_url", lambda _name: f"file://{src}")
    write(src, "README.md")
    commit_all(src, "first")  # a first commit is never counted
    return src


def write(root: Path, *paths: str) -> None:
    for path in paths:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a") as handle:
            handle.write(f"{path} {os.urandom(4).hex()}\n")


def change(root: Path, *paths: str) -> str:
    write(root, *paths)
    return commit_all(root, f"change {' '.join(paths)}")


def git(root: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)


async def pairs() -> dict[tuple[str, str], int]:
    return {(doc["a"], doc["b"]): doc["count"] async for doc in mongo.co_changes().find({"repo": REPO})}


async def files() -> dict[str, int]:
    return {doc["path"]: doc["count"] async for doc in mongo.file_changes().find({"repo": REPO})}


async def test_the_first_run_counts_the_history(source):
    change(source, "api.py", "service.py")
    change(source, "api.py", "service.py", "models.py")
    tip = change(source, "docs.md")

    outcome = await blast_radius.update(REPO, "token")

    assert outcome["outcome"] == "recounted"
    assert outcome["commits"] == 3
    assert await pairs() == {("api.py", "service.py"): 2, ("api.py", "models.py"): 1, ("models.py", "service.py"): 1}
    assert await files() == {"api.py": 2, "service.py": 2, "models.py": 1, "docs.md": 1}
    state = await mongo.co_change_state().find_one({"_id": REPO})
    assert state["status"] == CoChangeStatus.READY
    assert state["commit"] == tip


async def test_a_later_run_counts_only_the_new_commits(source):
    change(source, "api.py", "service.py")
    await blast_radius.update(REPO, "token")

    change(source, "api.py", "service.py")
    outcome = await blast_radius.update(REPO, "token")

    assert outcome["outcome"] == "caught_up"
    assert outcome["commits"] == 1
    assert await pairs() == {("api.py", "service.py"): 2}


async def test_nothing_new_changes_nothing(source):
    change(source, "api.py", "service.py")
    await blast_radius.update(REPO, "token")

    assert await blast_radius.update(REPO, "token") == {"outcome": "up_to_date"}
    assert await pairs() == {("api.py", "service.py"): 1}


async def test_a_run_that_died_partway_is_recounted_not_added_twice(source):
    change(source, "api.py", "service.py")
    await blast_radius.update(REPO, "token")
    # as if a run had written some counts and then the process died
    await mongo.co_change_state().update_one({"_id": REPO}, {"$set": {"status": CoChangeStatus.COUNTING}})
    await mongo.co_changes().update_one({"repo": REPO, "a": "api.py"}, {"$inc": {"count": 5}})

    change(source, "api.py", "service.py")
    outcome = await blast_radius.update(REPO, "token")

    assert outcome["outcome"] == "recounted"
    assert await pairs() == {("api.py", "service.py"): 2}


async def test_a_force_push_that_drops_counted_commits_starts_over(source):
    change(source, "api.py", "service.py")
    change(source, "api.py", "old.py")
    await blast_radius.update(REPO, "token")

    git(source, "reset", "--hard", "HEAD~1")  # the api.py + old.py commit is gone from the branch
    change(source, "api.py", "new.py")
    outcome = await blast_radius.update(REPO, "token")

    assert outcome["outcome"] == "recounted"
    assert await pairs() == {("api.py", "service.py"): 1, ("api.py", "new.py"): 1}


async def test_a_rename_moves_the_files_past_counts_to_its_new_name(source):
    change(source, "api.py", "util.py")
    await blast_radius.update(REPO, "token")

    (source / "util.py").rename(source / "core.py")
    commit_all(source, "rename util to core")
    change(source, "api.py", "core.py")
    outcome = await blast_radius.update(REPO, "token")

    assert outcome["outcome"] == "recounted"
    assert await pairs() == {("api.py", "core.py"): 2}
    assert "util.py" not in await files()


async def test_a_sweeping_commit_is_not_counted(source, monkeypatch):
    monkeypatch.setenv("CO_CHANGE_MAX_FILES_PER_COMMIT", "3")
    get_settings.cache_clear()
    change(source, "a.py", "b.py", "c.py", "d.py")
    change(source, "a.py", "b.py")

    outcome = await blast_radius.update(REPO, "token")

    assert outcome["skipped_large"] == 1
    assert await pairs() == {("a.py", "b.py"): 1}


async def test_a_full_repo_keeps_counting_its_pairs_but_adds_no_new_ones(source, monkeypatch):
    monkeypatch.setenv("CO_CHANGE_PAIR_LIMIT", "1")
    get_settings.cache_clear()
    change(source, "api.py", "service.py")
    await blast_radius.update(REPO, "token")

    change(source, "api.py", "service.py")
    change(source, "api.py", "models.py")
    outcome = await blast_radius.update(REPO, "token")

    assert outcome["pairs_not_kept"] == 1
    assert await pairs() == {("api.py", "service.py"): 2}


async def test_the_history_copy_is_kept_apart_from_the_checkout_and_has_no_file_contents(source):
    change(source, "api.py", "service.py")

    await blast_radius.update(REPO, "token")

    copy = blast_radius.history_dir(REPO)
    assert copy.parent.name == "_history"
    assert (copy / "HEAD").exists() and not (copy / "api.py").exists()  # bare: no working files


async def test_a_disconnected_repo_loses_its_counts_and_history_copy(source):
    change(source, "api.py", "service.py")
    await blast_radius.update(REPO, "token")

    await blast_radius.delete_repo(REPO)

    assert await pairs() == {}
    assert await files() == {}
    assert await mongo.co_change_state().find_one({"_id": REPO}) is None
    assert not blast_radius.history_dir(REPO).exists()


async def test_a_broken_history_copy_is_cloned_again(source):
    change(source, "api.py", "service.py")
    await blast_radius.update(REPO, "token")
    (blast_radius.history_dir(REPO) / "objects").rename(blast_radius.history_dir(REPO) / "objects-lost")

    change(source, "api.py", "service.py")
    outcome = await blast_radius.update(REPO, "token")

    # the fresh copy still has the commit counts reached, so only the new one is counted
    assert outcome["outcome"] == "caught_up"
    assert await pairs() == {("api.py", "service.py"): 2}


async def test_current_files_lists_every_file_on_the_branch_code_or_not(source):
    assert await blast_radius.current_files(REPO) is None  # no history copy yet
    change(source, "api.py", "docs/guide.md")
    (source / "api.py").unlink()
    commit_all(source, "remove api.py")

    await blast_radius.update(REPO, "token")

    assert await blast_radius.current_files(REPO) == {"README.md", "docs/guide.md"}
