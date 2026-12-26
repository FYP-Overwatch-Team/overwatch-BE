"""Disconnecting a repository must leave nothing of it behind."""

import shutil
from datetime import datetime, timezone

import pytest

from app.core.config import get_settings
from app.db import mongo
from app.knowledge_graph.build.model import EdgeType, GraphDelta, GraphEdge, GraphNode, NodeLabel
from app.knowledge_graph.facts import FileFacts
from app.knowledge_graph.pipeline import IndexingPipeline, IndexResult
from app.blast_radius import service as blast_radius
from app.github import checkout as checkouts
from app.services.facts_repository import InMemoryFactsStore, use_facts_store
from app.db.knowledge_graph_store import (
    InMemoryKnowledgeGraphStore,
    use_knowledge_graph_store,
)
from app.workers import jobs
from tests.integration.test_auth_flow import auth_headers, login
from tests.integration.test_indexing_jobs import _stub_checkout

REPO = "octocat/hello-world"


@pytest.fixture
def stores():
    facts, graph = InMemoryFactsStore(), InMemoryKnowledgeGraphStore()
    use_facts_store(facts)
    use_knowledge_graph_store(graph)
    yield facts, graph
    use_facts_store(None)
    use_knowledge_graph_store(None)


async def seed_everything(user_id: str, facts, graph, checkout_root) -> None:
    now = datetime.now(timezone.utc)
    await mongo.repos().insert_one({
        "workspace_id": user_id, "repo_full_name": REPO, "default_branch": "main",
        "installation_id": 9, "access_status": "active", "parse_status": "done",
        "connected_at": now, "updated_at": now,
    })
    await facts.save_many(REPO, [FileFacts(path="a.py", language="python", content_hash="h")])
    await graph.apply(
        GraphDelta(
            repo_full_name=REPO,
            version="sha-1",
            upserted_nodes=(GraphNode(f"{REPO}:api", NodeLabel.MODULE, {"name": "api", "kind": "module"}),),
        )
    )
    checkout = checkouts.repo_workdir(REPO)
    (checkout / "src").mkdir(parents=True, exist_ok=True)
    (checkout / "src" / "a.py").write_text("x = 1\n")
    await mongo.co_changes().insert_one({"repo": REPO, "a": "a.py", "b": "b.py", "count": 2, "last_at": now})
    await mongo.file_changes().insert_one({"repo": REPO, "path": "a.py", "count": 2, "last_at": now})
    await mongo.co_change_state().insert_one({"_id": REPO, "status": "ready", "commit": "sha-1"})
    blast_radius.history_dir(REPO).mkdir(parents=True)


@pytest.fixture
def checkout_root(tmp_path, monkeypatch):
    monkeypatch.setenv("REPOS_DIR", str(tmp_path / "repos"))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


async def test_disconnect_removes_every_trace(client, stores, checkout_root):
    facts, graph = stores
    access = await login(client)
    user = await mongo.users().find_one({})
    await seed_everything(user["_id"], facts, graph, checkout_root)
    checkout = checkouts.repo_workdir(REPO)
    assert checkout.exists()

    response = await client.delete(
        f"/github/repos/{REPO}", headers=auth_headers(access),
    )

    assert response.status_code == 200
    assert response.json() == {"status": "success", "code": 200, "data": None, "meta": {}}
    assert await mongo.repos().find_one({"repo_full_name": REPO}) is None
    assert await facts.load_all(REPO) == {}
    assert await graph.node_ids(REPO) == set()
    assert not checkout.exists()  # the source code is gone from disk
    # which files changed together, and the history copy they were counted from
    assert await mongo.co_changes().count_documents({"repo": REPO}) == 0
    assert await mongo.file_changes().count_documents({"repo": REPO}) == 0
    assert await mongo.co_change_state().count_documents({"_id": REPO}) == 0
    assert not blast_radius.history_dir(REPO).exists()


async def test_disconnecting_mid_index_leaves_nothing_the_index_wrote(client, stores, checkout_root, monkeypatch):
    facts, graph = stores
    headers = auth_headers(await login(client))
    user = await mongo.users().find_one({})
    await seed_everything(user["_id"], facts, graph, checkout_root)

    async def disconnected_then_written(self, repo_full_name, workdir, version, *, full, progress):
        """The disconnect's purge runs first; the index then writes what it had read."""
        assert (await client.delete(f"/github/repos/{REPO}", headers=headers)).status_code == 200
        await seed_everything("nobody", facts, graph, checkout_root)
        await mongo.repos().delete_many({"workspace_id": "nobody"})
        return IndexResult(repo_full_name, version, files_indexed=1)

    _stub_checkout(monkeypatch, checkouts.repo_workdir(REPO))
    monkeypatch.setattr(IndexingPipeline, "index", disconnected_then_written)
    await jobs.run_index(REPO, full=True)

    assert await facts.load_all(REPO) == {}
    assert await graph.node_ids(REPO) == set()
    assert not checkouts.repo_workdir(REPO).exists()


async def test_disconnecting_finishes_when_the_stopping_index_deletes_the_checkout_first(
    client, stores, checkout_root, monkeypatch,
):
    facts, graph = stores
    headers = auth_headers(await login(client))
    user = await mongo.users().find_one({})
    await seed_everything(user["_id"], facts, graph, checkout_root)
    checkout = checkouts.repo_workdir(REPO)
    assert checkout.exists()
    rmtree = shutil.rmtree

    def beaten_to_it(path, **options):
        rmtree(path)
        rmtree(path, **options)

    monkeypatch.setattr(shutil, "rmtree", beaten_to_it)

    resp = await client.delete(f"/github/repos/{REPO}", headers=headers)

    assert resp.status_code == 200
    assert not checkout.exists()
    assert await mongo.co_changes().count_documents({"repo": REPO}) == 0


async def test_disconnecting_an_unconnected_repository_is_a_404(client, stores, checkout_root):
    access = await login(client)

    response = await client.delete(
        "/github/repos/someone/never-connected",
        headers=auth_headers(access),
    )

    assert response.status_code == 404
    assert response.json()["meta"]["error_code"] == "repo_not_connected"


async def test_one_user_cannot_disconnect_another_users_repository(client, stores, checkout_root):
    facts, graph = stores
    access = await login(client)
    user = await mongo.users().find_one({})
    await seed_everything("someone-else", facts, graph, checkout_root)

    response = await client.delete(
        f"/github/repos/{REPO}", headers=auth_headers(access),
    )

    assert response.status_code == 404
    # The other user's connection and data are untouched.
    assert await mongo.repos().find_one({"workspace_id": "someone-else"}) is not None
    assert await graph.node_ids(REPO) != set()


async def test_shared_repositories_keep_their_data_until_the_last_user_leaves(
    client, stores, checkout_root,
):
    facts, graph = stores
    access = await login(client)
    user = await mongo.users().find_one({})
    await seed_everything(user["_id"], facts, graph, checkout_root)
    now = datetime.now(timezone.utc)
    await mongo.repos().insert_one({
        "workspace_id": "other-user", "repo_full_name": REPO, "default_branch": "main",
        "installation_id": 9, "access_status": "active", "parse_status": "done",
        "connected_at": now, "updated_at": now,
    })

    await client.delete(f"/github/repos/{REPO}", headers=auth_headers(access))

    # The graph and facts are shared; the other user still has it connected.
    assert await graph.node_ids(REPO) != set()
    assert await facts.load_all(REPO) != {}
    assert await mongo.repos().find_one({"workspace_id": "other-user"}) is not None


@pytest.mark.parametrize("path", ["/github/repos/../../etc/passwd", "/github/repos/owner/..%2F.."])
async def test_disconnect_rejects_path_traversal(client, stores, checkout_root, path):
    access = await login(client)

    response = await client.delete(path, headers=auth_headers(access))

    assert response.status_code in (400, 404, 422)
