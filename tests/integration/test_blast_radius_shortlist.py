"""The shortlist of files worth weighing when one changes: three lookups, merged fairly, current files only."""

from datetime import UTC, datetime

import pytest

from app.blast_radius import service, shortlist as shortlists
from app.blast_radius.shortlist import shortlist
from app.db import mongo
from app.embeddings.service import encode
from app.knowledge_graph.build.model import EdgeType, GraphDelta, GraphEdge, GraphNode, NodeLabel
from app.knowledge_graph.facts import FileFacts
from app.services.facts_repository import get_facts_store

REPO = "octocat/hello-world"
WHEN = datetime(2026, 11, 1, tzinfo=UTC)


async def files_exist(*paths: str) -> None:
    await get_facts_store().save_many(REPO, [FileFacts(path=path, language="python", content_hash="h") for path in paths])


async def tie(graph_store, *pairs: tuple[str, str]) -> None:
    """File nodes, and an import from the first of each pair to the second."""
    paths = sorted({path for pair in pairs for path in pair})
    await graph_store.apply(GraphDelta(
        repo_full_name=REPO,
        version="sha-1",
        upserted_nodes=tuple(GraphNode(f"{REPO}:{path}", NodeLabel.FILE, {"path": path}) for path in paths),
        upserted_edges=tuple(GraphEdge(f"{REPO}:{a}", f"{REPO}:{b}", EdgeType.IMPORTS) for a, b in pairs),
    ))


async def co_changed(a: str, b: str, count: int) -> None:
    first, second = sorted((a, b))
    await mongo.co_changes().insert_one({"repo": REPO, "a": first, "b": second, "count": count, "last_at": WHEN})


async def vector(ref: str, values: list[float]) -> None:
    await mongo.embeddings().insert_one({
        "repo": REPO, "kind": "code", "ref_id": f"{REPO}:{ref}", "model": "fake/embedder",
        "vector": encode(values + [0.0] * (8 - len(values))),
    })


async def test_the_code_map_gives_direct_ties_then_the_ties_of_those(graph_store):
    await files_exist("api.py", "service.py", "db.py", "far.py")
    await tie(graph_store, ("api.py", "service.py"), ("service.py", "db.py"), ("db.py", "far.py"))

    found = {c.path: (c.code_steps, c.code_ties) for c in await shortlist(REPO, "api.py")}

    assert found == {"service.py": (1, 1), "db.py": (2, 1)}  # far.py is three steps away


async def test_a_widely_tied_file_skips_the_second_step(graph_store, monkeypatch):
    monkeypatch.setattr(shortlists, "SECOND_STEP_BELOW", 2)
    await files_exist("config.py", "a.py", "b.py", "far.py")
    await tie(graph_store, ("a.py", "config.py"), ("b.py", "config.py"), ("a.py", "far.py"))

    found = {c.path: c.code_steps for c in await shortlist(REPO, "config.py")}

    assert found == {"a.py": 1, "b.py": 1}  # enough direct ties: far.py, two steps away, isn't looked for


async def test_the_second_step_fills_the_room_left_by_direct_ties(graph_store, monkeypatch):
    monkeypatch.setattr(shortlists, "PER_SOURCE", 3)
    await files_exist("api.py", "a.py", "b.py", "c.py", "d.py")
    await tie(graph_store, ("api.py", "a.py"), ("api.py", "b.py"), ("a.py", "c.py"), ("a.py", "d.py"))

    found = await shortlists.code_map(REPO, "api.py")

    assert (len(found), found["a.py"][0], found["b.py"][0]) == (3, 1, 1)  # one two-step file fills the room


async def test_history_gives_the_files_changed_together_from_either_side_of_the_pair(graph_store):
    await files_exist("api.py", "service.py", "models.py")
    await co_changed("api.py", "service.py", 5)
    await co_changed("models.py", "api.py", 2)

    found = await shortlist(REPO, "api.py")

    assert [(c.path, c.co_changes, c.co_changed_last) for c in found] == [
        ("service.py", 5, WHEN), ("models.py", 2, WHEN),
    ]


async def test_similar_code_comes_from_the_vectors_already_kept(graph_store, fake_embedder):
    await files_exist("export.py", "pdf.py", "billing.py")
    await vector("export.py", [1.0, 0.0, 1.0])
    await vector("pdf.py#render", [1.0, 0.0, 0.9])  # a function's vector speaks for its file
    await vector("billing.py", [0.0, 1.0, 0.0])

    found = {c.path: c.similarity for c in await shortlist(REPO, "export.py")}

    assert set(found) == {"pdf.py"}  # billing.py reads nothing like it
    assert found["pdf.py"] == pytest.approx(0.9986, abs=1e-3)
    assert fake_embedder.calls == []  # nothing new was embedded


async def test_without_a_stored_vector_or_embeddings_there_is_no_similar_code(graph_store, fake_embedder):
    await files_exist("export.py", "pdf.py")
    await vector("pdf.py", [1.0])

    assert await shortlist(REPO, "export.py") == []


async def test_what_each_lookup_knew_is_kept_on_one_candidate(graph_store, fake_embedder):
    await files_exist("api.py", "service.py")
    await tie(graph_store, ("api.py", "service.py"))
    await co_changed("api.py", "service.py", 3)
    await vector("api.py", [1.0, 1.0])
    await vector("service.py", [1.0, 1.0])

    [candidate] = await shortlist(REPO, "api.py")

    assert (candidate.code_steps, candidate.co_changes) == (1, 3)
    assert candidate.similarity == pytest.approx(1.0)


async def test_files_that_no_longer_exist_are_left_out(graph_store):
    await files_exist("api.py", "service.py")
    await co_changed("api.py", "service.py", 2)
    await co_changed("api.py", "deleted.py", 9)

    assert [c.path for c in await shortlist(REPO, "api.py")] == ["service.py"]


async def test_non_code_files_count_once_the_history_copy_lists_them(graph_store, monkeypatch):
    await files_exist("config.py")  # the graph parses code only
    await co_changed("config.py", ".env.example", 22)

    async def every_file(_repo):
        return {"config.py", ".env.example"}

    monkeypatch.setattr(service, "current_files", every_file)

    assert [c.path for c in await shortlist(REPO, "config.py")] == [".env.example"]


async def test_no_lookup_crowds_out_the_others(graph_store):
    code = [f"code{n}.py" for n in range(5)]
    history = [f"hist{n}.py" for n in range(5)]
    await files_exist("api.py", *code, *history)
    await tie(graph_store, *(("api.py", path) for path in code))
    for strength, path in enumerate(reversed(history), start=1):
        await co_changed("api.py", path, strength)

    found = [c.path for c in await shortlist(REPO, "api.py", size=4)]

    assert len(found) == 4
    assert sum(path.startswith("code") for path in found) == 2
    assert [path for path in found if path.startswith("hist")] == ["hist0.py", "hist1.py"]  # the strongest


async def test_a_file_with_nothing_known_about_it_has_an_empty_shortlist(graph_store):
    await files_exist("lonely.py", "other.py")

    assert await shortlist(REPO, "lonely.py") == []


def test_take_in_turn_skips_repeats_and_stops_at_the_size():
    picked = shortlists.take_in_turn([["a", "b", "c"], ["a", "d"], []], keep={"a", "b", "c", "d"}, size=3)

    assert picked == ["a", "d", "b"]


async def test_similar_for_many_files_finds_what_similar_finds_for_each(graph_store, fake_embedder):
    await vector("export.py", [1.0, 0.0, 1.0])
    await vector("pdf.py#render", [1.0, 0.0, 0.9])  # only a function's vector: it speaks for its file
    await vector("billing.py", [0.0, 1.0, 0.0])
    await vector("csv.py", [0.9, 0.2, 1.0])
    await mongo.embeddings().insert_one({  # written before vectors were packed, and empty: reads like nothing
        "repo": REPO, "kind": "code", "ref_id": f"{REPO}:blank.py", "model": "fake/embedder", "vector": [0.0] * 8,
    })

    many = await shortlists.similar_many(REPO, ["export.py", "billing.py", "csv.py", "blank.py", "gone.py", "csv.py"])

    assert set(many) == {"export.py", "csv.py"}  # billing.py and blank.py read like nothing; gone.py has no vector
    for path in ("export.py", "billing.py", "csv.py", "blank.py"):
        one = await shortlists.similar(REPO, path)
        assert list(many.get(path, {})) == list(one)  # the same files, closest first
        assert many.get(path, {}) == pytest.approx(one)


async def test_similar_for_many_files_keeps_to_the_same_number_of_nearest(graph_store, fake_embedder, monkeypatch):
    monkeypatch.setattr(shortlists, "PER_SOURCE", 2)  # the file itself and its closest
    await vector("export.py", [1.0, 0.0, 1.0])
    await vector("pdf.py", [1.0, 0.0, 0.9])
    await vector("csv.py", [0.9, 0.3, 1.0])

    many = await shortlists.similar_many(REPO, ["export.py"])

    assert list(many["export.py"]) == list(await shortlists.similar(REPO, "export.py")) == ["pdf.py"]


async def test_similar_for_many_files_without_embeddings_is_empty():
    assert await shortlists.similar_many(REPO, ["export.py"]) == {}
