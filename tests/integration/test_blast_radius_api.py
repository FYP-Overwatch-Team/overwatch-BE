"""`GET /graph/blast-radius`: the files likely to change with one, for members of a workspace that connected the repo."""

from datetime import UTC, datetime

import pytest

from app.blast_radius import service
from app.core.config import get_settings
from app.db import mongo
from app.knowledge_graph.build.model import EdgeType, GraphDelta, GraphEdge, GraphNode, NodeLabel
from app.knowledge_graph.facts import FileFacts
from app.services.facts_repository import get_facts_store
from tests.integration.test_auth_flow import auth_headers, login

REPO = "octocat/hello-world"
OTHER_REPO = "someone-else/private"
WHEN = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.fixture
def blast_radius_on(monkeypatch):
    monkeypatch.setenv("BLAST_RADIUS_ENABLED", "true")
    get_settings.cache_clear()


async def seed(repo: str, graph_store) -> None:
    """api.py changed in 8 commits: 6 with service.py, 2 with models.py; it imports util.py."""
    paths = ("api.py", "service.py", "models.py", "util.py")
    await get_facts_store().save_many(repo, [FileFacts(path=p, language="python", content_hash="h") for p in paths])
    await graph_store.apply(GraphDelta(
        repo_full_name=repo,
        version="sha-1",
        upserted_nodes=tuple(GraphNode(f"{repo}:{p}", NodeLabel.FILE, {"path": p}) for p in paths),
        upserted_edges=(GraphEdge(f"{repo}:api.py", f"{repo}:util.py", EdgeType.IMPORTS),),
    ))
    await mongo.co_changes().insert_many([
        {"repo": repo, "a": "api.py", "b": "service.py", "count": 6, "last_at": WHEN},
        {"repo": repo, "a": "api.py", "b": "models.py", "count": 2, "last_at": WHEN},
    ])
    await mongo.file_changes().insert_one({"repo": repo, "path": "api.py", "count": 8, "last_at": WHEN})
    await mongo.co_change_state().insert_one({"_id": repo, "status": "ready", "commit": "sha-1", "commits": 40})


@pytest.fixture
async def ready(client, graph_store):
    access = await login(client)
    user = await mongo.users().find_one({})
    now = datetime.now(UTC)
    await mongo.repos().insert_one({
        "workspace_id": user["_id"], "repo_full_name": REPO, "default_branch": "main",
        "parse_status": "done", "graph_version": "sha-1", "connected_at": now, "updated_at": now,
    })
    await seed(REPO, graph_store)
    return auth_headers(access)


async def get(client, headers, repo: str = REPO, **params):
    return await client.get("/graph/blast-radius", params={"repo_full_name": repo, **params}, headers=headers)


async def test_the_likeliest_files_come_first_with_their_reasons(client, ready, blast_radius_on):
    response = await get(client, ready, path="api.py")

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert (body["path"], body["ranked_by"], body["history_commits"], body["file_commits"]) == ("api.py", "rules", 40, 8)
    assert [f["path"] for f in body["files"]] == ["service.py", "models.py", "util.py"]
    service_py, _, util = body["files"]
    assert service_py["together_share"] == 0.75
    assert service_py["co_changes"] == 6
    assert service_py["reasons"] == ["Changed in 6 of the 8 commits to api.py"]
    assert (util["code_steps"], util["co_changes"], util["reasons"]) == (1, 0, ["Linked to api.py in code (1 link)"])
    assert all(f["on_diagram"] for f in body["files"])  # all code the indexer parsed


async def test_a_catch_up_keeps_serving_the_history_already_counted(client, ready, blast_radius_on):
    await mongo.co_change_state().update_one({"_id": REPO}, {"$set": {"status": "counting", "run": "r"}})

    body = (await get(client, ready, path="api.py")).json()["data"]

    assert body["history_commits"] == 40  # not 0, which would read as "still reading the history"


async def test_a_file_the_diagram_doesnt_have_is_said_so(client, ready, blast_radius_on, monkeypatch):
    async def every_file(_repo):
        return {"api.py", "service.py", "models.py", "util.py", ".env.example"}

    monkeypatch.setattr(service, "current_files", every_file)  # the history copy lists non-code files too
    await mongo.co_changes().insert_one({"repo": REPO, "a": ".env.example", "b": "api.py", "count": 7, "last_at": WHEN})

    files = (await get(client, ready, path="api.py")).json()["data"]["files"]

    assert {f["path"]: f["on_diagram"] for f in files}[".env.example"] is False
    assert {f["path"]: f["on_diagram"] for f in files}["service.py"] is True


async def test_limit_keeps_only_the_top_files(client, ready, blast_radius_on):
    response = await get(client, ready, path="api.py", limit=1)

    assert [f["path"] for f in response.json()["data"]["files"]] == ["service.py"]


async def test_it_is_not_there_while_the_feature_is_off(client, ready):
    response = await get(client, ready, path="api.py")

    assert response.status_code == 404
    assert response.json()["meta"]["error_code"] == "blast_radius_unavailable"


async def test_a_file_the_repository_does_not_have_is_a_404(client, ready, blast_radius_on):
    response = await get(client, ready, path="nowhere.py")

    assert response.status_code == 404
    assert response.json()["meta"]["error_code"] == "file_not_found"


async def test_a_repository_the_workspace_has_not_connected_reveals_nothing(client, ready, graph_store, blast_radius_on):
    await seed(OTHER_REPO, graph_store)  # its data exists, but this workspace never connected it

    response = await get(client, ready, repo=OTHER_REPO, path="api.py")

    assert response.status_code == 404
    assert "service.py" not in response.text


@pytest.mark.parametrize("params", [{"path": ""}, {"path": "api.py", "limit": 0}, {"path": "api.py", "limit": 51}])
async def test_bad_requests_are_refused(client, ready, blast_radius_on, params):
    assert (await get(client, ready, **params)).status_code == 422


async def test_signing_in_is_required(client, ready, blast_radius_on):
    assert (await get(client, {}, path="api.py")).status_code == 401
