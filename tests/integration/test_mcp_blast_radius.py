"""The blast_radius tool: offered only where blast radius is on, and reading only repos the grant's workspace connected."""

from datetime import UTC, datetime

import pytest

from app.core.config import get_settings
from app.db import mongo
from app.main import create_app
from tests.integration.test_blast_radius_api import OTHER_REPO, REPO, seed
from tests.integration.test_mcp_server import call, connected, rpc, running  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("running")


@pytest.fixture
def blast_radius_enabled() -> bool:
    return True


@pytest.fixture
def app(test_env, monkeypatch, blast_radius_enabled):
    """The server's tools are fixed when it's built, so the flag is set before."""
    monkeypatch.setenv("BLAST_RADIUS_ENABLED", "true" if blast_radius_enabled else "false")
    get_settings.cache_clear()
    return create_app(manage_db=False)


async def connect_repo(headers: dict, repo: str) -> None:
    now = datetime.now(UTC)
    await mongo.repos().insert_one({
        "workspace_id": headers["X-Workspace-Id"], "repo_full_name": repo, "default_branch": "main",
        "parse_status": "done", "graph_version": "sha-1", "connected_at": now, "updated_at": now,
    })


@pytest.fixture
async def tool(client, graph_store):
    """A tool connected to a workspace that connected REPO, whose history and code map are counted."""
    headers, raw = await connected(client)
    await connect_repo(headers, REPO)
    await seed(REPO, graph_store)
    return headers, raw


async def tool_names(client, raw: str) -> set[str]:
    return {item["name"] for item in (await rpc(client, raw, "tools/list")).json()["result"]["tools"]}


async def instructions(client, raw: str) -> str:
    hello = await rpc(client, raw, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"},
    })
    return hello.json()["result"]["instructions"]


async def test_it_lists_the_files_likely_to_change_with_their_reasons(client, tool):
    _headers, raw = tool

    result = await call(client, raw, "blast_radius", path="./api.py")

    assert (result["repo"], result["path"], result["ranked_by"]) == (REPO, "api.py", "rules")
    assert result["commits_with_this_file"] == 8
    first = result["files"][0]
    assert first == {"path": "service.py", "changed_together": "75%",
                     "reasons": ["Changed in 6 of the 8 commits to api.py"]}
    assert {item["path"] for item in result["files"]} == {"service.py", "models.py", "util.py"}
    assert result["workspace"] == "Acme" and result["note"]


async def test_limit_keeps_only_the_top_files(client, tool):
    _headers, raw = tool

    result = await call(client, raw, "blast_radius", path="api.py", limit=1)

    assert [item["path"] for item in result["files"]] == ["service.py"]


async def test_with_several_repos_it_asks_which(client, tool, graph_store):
    headers, raw = tool
    await connect_repo(headers, "octocat/other")

    refused = await call(client, raw, "blast_radius", path="api.py")
    named = await call(client, raw, "blast_radius", path="api.py", repo=REPO)

    assert f"repo_required: pass repo as one of {REPO}, octocat/other." in refused["error"]
    assert named["files"][0]["path"] == "service.py"


async def test_a_repo_this_workspace_hasnt_connected_reveals_nothing(client, tool, graph_store):
    _headers, raw = tool
    await seed(OTHER_REPO, graph_store)  # counted, but for some other workspace

    refused = await call(client, raw, "blast_radius", path="api.py", repo=OTHER_REPO)
    missing = await call(client, raw, "blast_radius", path="api.py", repo="nobody/nothing")

    assert f"repo_not_found: {OTHER_REPO} isn't a repository this workspace can read." in refused["error"]
    assert "repo_not_found: nobody/nothing" in missing["error"]
    assert "service.py" not in refused["error"]


async def test_a_revoked_repo_is_not_read(client, tool):
    _headers, raw = tool
    await mongo.repos().update_one({"repo_full_name": REPO}, {"$set": {"access_status": "revoked"}})

    refused = await call(client, raw, "blast_radius", path="api.py")

    assert f"repo_not_found: {REPO}" in refused["error"]


async def test_a_file_the_repo_doesnt_have_is_named(client, tool):
    _headers, raw = tool

    refused = await call(client, raw, "blast_radius", path="nope.py")

    assert f"file_not_found: {REPO} has no file nope.py as of its latest index." in refused["error"]


async def test_a_workspace_without_a_repo_is_told_so(client):
    _headers, raw = await connected(client)

    refused = await call(client, raw, "blast_radius", path="api.py")

    assert "no_repository: this workspace has no repository connected." in refused["error"]


async def test_it_is_offered_and_explained_while_blast_radius_is_on(client, tool):
    _headers, raw = tool

    assert "blast_radius" in await tool_names(client, raw)
    assert "call blast_radius with its path" in await instructions(client, raw)


@pytest.mark.parametrize("blast_radius_enabled", [False])
async def test_it_is_not_offered_while_blast_radius_is_off(client, blast_radius_enabled):
    _headers, raw = await connected(client)

    names = await tool_names(client, raw)

    assert "blast_radius" not in names and "start_task" in names
    assert "blast_radius" not in await instructions(client, raw)
