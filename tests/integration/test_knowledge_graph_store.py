"""The graph store, checked against both implementations.

The Neo4j variant runs whenever a database is reachable (always in CI, where a
Neo4j service container is configured). It is skipped otherwise, so the suite
still runs on a laptop with nothing started.
"""

import os

import pytest

from app.db.neo4j_client import Neo4jStore
from app.knowledge_graph.build.ids import EXTERNAL_MODULE, module_id
from app.knowledge_graph.build.model import (
    EdgeType,
    GraphDelta,
    GraphEdge,
    GraphNode,
    NodeLabel,
)
from app.core.constants import IndexStage
from app.db import knowledge_graph_store
from app.db.knowledge_graph_store import (
    BASE_LABEL,
    InMemoryKnowledgeGraphStore,
    Neo4jKnowledgeGraphStore,
)
from app.knowledge_graph.progress import IndexProgress
from app.knowledge_graph.search_text import SEARCH_PROPERTIES

REPO = "octocat/hello-world"
OTHER_REPO = "someone-else/private"
#: a name that contains REPO's, which a careless repository filter would mix up
NEAR_REPO = "octocat/hello-world-v2"


def module_node(repo: str, name: str, kind: str = "module", **properties) -> GraphNode:
    return GraphNode(
        id=module_id(repo, name),
        label=NodeLabel.MODULE,
        properties={
            "name": name, "kind": kind, "file_count": 1, "definition_count": 2, **properties,
        },
    )


def file_node(repo: str, path: str) -> GraphNode:
    return GraphNode(
        id=f"{repo}:{path}",
        label=NodeLabel.FILE,
        properties={"path": path, "language": "python", "loc": 10},
    )


def starter_delta(repo: str = REPO, version: str = "sha-1") -> GraphDelta:
    return GraphDelta(
        repo_full_name=repo,
        version=version,
        upserted_nodes=(
            module_node(repo, "api"),
            module_node(repo, "services"),
            module_node(repo, EXTERNAL_MODULE, kind="external", file_count=0, definition_count=0),
            file_node(repo, "api/handlers.py"),
        ),
        upserted_edges=(
            GraphEdge(module_id(repo, "api"), module_id(repo, "services"), EdgeType.DEPENDS_ON, {"weight": 3}),
            GraphEdge(module_id(repo, "api"), module_id(repo, EXTERNAL_MODULE), EdgeType.USES_EXTERNAL, {"weight": 5}),
            GraphEdge(module_id(repo, "api"), f"{repo}:api/handlers.py", EdgeType.CONTAINS, origin_file="api/handlers.py"),
        ),
    )


async def _neo4j_store():
    uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
    password = os.getenv("NEO4J_PASSWORD", "localdevpassword")
    store = Neo4jStore(uri=uri, user=os.getenv("NEO4J_USER", "neo4j"), password=password)
    try:
        await store.run("RETURN 1")
    except Exception as exc:  # not running locally
        await store.close()
        pytest.skip(f"Neo4j unavailable: {type(exc).__name__}")
    return store


@pytest.fixture(params=["memory", "neo4j"])
async def store(request):
    if request.param == "memory":
        yield InMemoryKnowledgeGraphStore()
        return

    driver = await _neo4j_store()
    graph_store = Neo4jKnowledgeGraphStore(driver)
    await graph_store.ensure_schema()
    await driver.run("CALL db.awaitIndexes(60)")  # a new full-text index fills in the background
    for repo in (REPO, OTHER_REPO, NEAR_REPO):
        await graph_store.delete_repository(repo)
    yield graph_store
    for repo in (REPO, OTHER_REPO, NEAR_REPO):
        await graph_store.delete_repository(repo)
    await driver.close()


async def test_applying_a_delta_stores_nodes_and_edges(store):
    await store.apply(starter_delta())

    assert await store.node_ids(REPO) == {
        module_id(REPO, "api"), module_id(REPO, "services"),
        module_id(REPO, EXTERNAL_MODULE), f"{REPO}:api/handlers.py",
    }


async def test_module_view_returns_the_shape_the_dashboard_expects(store):
    await store.apply(starter_delta())

    view = await store.module_view(REPO)

    assert {node["name"] for node in view["nodes"]} == {"api", "services", EXTERNAL_MODULE}
    assert {node["kind"] for node in view["nodes"]} == {"module", "external"}
    assert next(node for node in view["nodes"] if node["name"] == "api")["file_count"] == 1

    by_type = {edge["type"]: edge for edge in view["edges"]}
    assert by_type["DEPENDS_ON"]["weight"] == 3
    # The wire name the frontend already knows, not the internal type.
    assert by_type["EXTERNAL_DEPENDENCY"]["weight"] == 5
    assert "CONTAINS" not in by_type  # structural edges stay out of the view


async def test_re_applying_the_same_delta_is_idempotent(store):
    await store.apply(starter_delta())
    await store.apply(starter_delta())

    view = await store.module_view(REPO)
    assert len(view["nodes"]) == 3
    assert len(view["edges"]) == 2


async def test_upserts_update_properties_in_place(store):
    await store.apply(starter_delta())

    await store.apply(
        GraphDelta(
            repo_full_name=REPO,
            version="sha-2",
            upserted_nodes=(module_node(REPO, "api", file_count=42),),
            upserted_edges=(
                GraphEdge(module_id(REPO, "api"), module_id(REPO, "services"), EdgeType.DEPENDS_ON, {"weight": 9}),
            ),
        )
    )

    view = await store.module_view(REPO)
    api = next(node for node in view["nodes"] if node["name"] == "api")
    assert api["file_count"] == 42
    assert next(e for e in view["edges"] if e["type"] == "DEPENDS_ON")["weight"] == 9
    assert len(view["nodes"]) == 3  # no duplicates created


async def test_deletions_remove_nodes_and_their_edges(store):
    await store.apply(starter_delta())

    await store.apply(
        GraphDelta(
            repo_full_name=REPO,
            version="sha-2",
            deleted_node_ids=(f"{REPO}:api/handlers.py",),
            deleted_edge_keys=((module_id(REPO, "api"), module_id(REPO, "services"), "DEPENDS_ON"),),
        )
    )

    assert f"{REPO}:api/handlers.py" not in await store.node_ids(REPO)
    view = await store.module_view(REPO)
    assert [edge["type"] for edge in view["edges"]] == ["EXTERNAL_DEPENDENCY"]


async def test_one_repository_cannot_touch_another(store):
    await store.apply(starter_delta(REPO))
    await store.apply(starter_delta(OTHER_REPO))

    # A delta that names another repository's node ids must not delete them.
    await store.apply(
        GraphDelta(
            repo_full_name=REPO,
            version="sha-2",
            deleted_node_ids=(module_id(OTHER_REPO, "api"),),
            deleted_edge_keys=((module_id(OTHER_REPO, "api"), module_id(OTHER_REPO, "services"), "DEPENDS_ON"),),
        )
    )

    assert module_id(OTHER_REPO, "api") in await store.node_ids(OTHER_REPO)
    assert len((await store.module_view(OTHER_REPO))["edges"]) == 2


async def test_deleting_a_repository_leaves_others_intact(store):
    await store.apply(starter_delta(REPO))
    await store.apply(starter_delta(OTHER_REPO))

    await store.delete_repository(REPO)

    assert await store.node_ids(REPO) == set()
    assert len(await store.node_ids(OTHER_REPO)) == 4


async def test_an_empty_delta_is_a_no_op(store):
    await store.apply(starter_delta())

    await store.apply(GraphDelta(repo_full_name=REPO, version="sha-2"))

    assert len(await store.node_ids(REPO)) == 4


def detail_delta(repo: str = REPO) -> GraphDelta:
    """A module containing a file that defines two symbols, one calling the other."""
    module, file = module_id(repo, "api"), f"{repo}:api/handlers.py"
    handler, helper = f"{file}#handle", f"{file}#helper"
    return GraphDelta(
        repo_full_name=repo,
        version="sha-1",
        upserted_nodes=(
            module_node(repo, "api"),
            GraphNode(file, NodeLabel.FILE, {"name": "handlers.py", "path": "api/handlers.py", "language": "python"}),
            GraphNode(handler, NodeLabel.SYMBOL, {"name": "handle", "kind": "function", "signature": "handle(request)"}),
            GraphNode(helper, NodeLabel.SYMBOL, {"name": "helper", "kind": "function", "signature": "helper()"}),
        ),
        upserted_edges=(
            GraphEdge(module, file, EdgeType.CONTAINS),
            GraphEdge(file, handler, EdgeType.DEFINES),
            GraphEdge(file, helper, EdgeType.DEFINES),
            GraphEdge(handler, helper, EdgeType.CALLS, {"count": 2}),
        ),
    )


async def test_node_detail_returns_the_node_and_its_children(store):
    await store.apply(detail_delta())

    detail = await store.node_detail(REPO, f"{REPO}:api/handlers.py")

    assert detail["properties"]["path"] == "api/handlers.py"
    assert "File" in detail["labels"]
    assert {child["name"] for child in detail["children"]} == {"handle", "helper"}


async def test_node_detail_is_scoped_to_the_repository(store):
    await store.apply(detail_delta(OTHER_REPO))

    assert await store.node_detail(REPO, f"{OTHER_REPO}:api/handlers.py") is None
    assert await store.node_detail(REPO, "no/such:node") is None


async def test_neighbours_follow_direction(store):
    await store.apply(detail_delta())
    handler = f"{REPO}:api/handlers.py#handle"

    outgoing = await store.neighbours(REPO, handler, direction="out", depth=1)
    incoming = await store.neighbours(REPO, handler, direction="in", depth=1)

    assert {node["name"] for node in outgoing["nodes"]} == {"helper"}
    assert {node["name"] for node in incoming["nodes"]} == {"handlers.py"}


async def test_neighbours_can_filter_by_edge_type(store):
    await store.apply(detail_delta())
    file_id = f"{REPO}:api/handlers.py"

    only_calls = await store.neighbours(REPO, file_id, edge_types=["CALLS"], depth=1)

    assert only_calls["nodes"] == []  # the file defines, it does not call


async def test_neighbours_reach_further_with_depth(store):
    await store.apply(detail_delta())
    module = module_id(REPO, "api")

    shallow = await store.neighbours(REPO, module, depth=1)
    deeper = await store.neighbours(REPO, module, depth=2)

    assert {node["name"] for node in shallow["nodes"]} == {"handlers.py"}
    assert {node["name"] for node in deeper["nodes"]} == {"handlers.py", "handle", "helper"}


async def test_neighbours_stay_inside_the_repository(store):
    await store.apply(detail_delta())
    await store.apply(detail_delta(OTHER_REPO))

    result = await store.neighbours(REPO, module_id(OTHER_REPO, "api"), depth=2)

    assert result == {"nodes": [], "edges": []}


async def test_existing_edges_are_those_the_repository_has(store):
    await store.apply(detail_delta())
    await store.apply(detail_delta(OTHER_REPO))
    api, file_id = module_id(REPO, "api"), f"{REPO}:api/handlers.py"

    found = await store.existing_edges(REPO, [
        (api, "CONTAINS", file_id),
        (file_id, "CONTAINS", api),  # backwards
        (api, "CALLS", file_id),  # another type
        (module_id(OTHER_REPO, "api"), "CONTAINS", f"{OTHER_REPO}:api/handlers.py"),  # another repository
    ])

    assert found == {(api, "CONTAINS", file_id)}
    assert await store.existing_edges(REPO, []) == set()


async def test_search_matches_symbols_and_files_by_name(store):
    await store.apply(detail_delta())

    assert {row["name"] for row in await store.search(REPO, "help")} == {"helper"}
    assert {row["name"] for row in await store.search(REPO, "handlers")} == {"handlers.py"}
    assert await store.search(REPO, "nothing-matches") == []


async def test_search_finds_folders_and_matches_paths(store):
    await store.apply(detail_delta())
    await store.apply(GraphDelta(
        repo_full_name=REPO, version="sha-2",
        upserted_nodes=(module_node(REPO, "api/v1", path="api/v1"),),
    ))

    assert {row["name"] for row in await store.search(REPO, "v1")} == {"api/v1"}
    # a file is found by a folder in its path, a symbol only by its own name
    assert {row["id"] for row in await store.search(REPO, "api/hand")} == {f"{REPO}:api/handlers.py"}


async def test_search_returns_a_symbols_line_range(store):
    file = f"{REPO}:api/handlers.py"
    await store.apply(GraphDelta(
        repo_full_name=REPO, version="sha-1",
        upserted_nodes=(GraphNode(f"{file}#login", NodeLabel.SYMBOL, {
            "name": "login", "kind": "function", "file_path": "api/handlers.py", "start_line": 3, "end_line": 9,
        }),),
    ))

    [row] = await store.search(REPO, "login")

    assert (row["start_line"], row["end_line"]) == (3, 9)


async def test_subtree_walks_down_from_the_roots_shallowest_first(store):
    await store.apply(detail_delta())
    module, file = module_id(REPO, "api"), f"{REPO}:api/handlers.py"

    rows = await store.subtree(REPO, [module, file])

    assert [(row["id"], row["parent"], row["depth"]) for row in rows] == [
        (module, None, 0),
        # the file is a root too, so it's listed once, as a root
        (file, None, 0),
        (f"{file}#handle", file, 1),
        (f"{file}#helper", file, 1),
    ]
    rows = await store.subtree(REPO, [module], limit=3)
    assert [(row["name"], row["depth"]) for row in rows] == [("api", 0), ("handlers.py", 1), ("handle", 2)]
    assert "File" in rows[1]["labels"]


async def test_subtree_stays_inside_the_repository(store):
    await store.apply(detail_delta(OTHER_REPO))

    assert await store.subtree(REPO, [module_id(OTHER_REPO, "api")]) == []


async def test_search_does_not_cross_repositories(store):
    await store.apply(detail_delta(OTHER_REPO))

    assert await store.search(REPO, "helper") == []


async def test_counts_report_what_is_stored(store):
    await store.apply(detail_delta())

    counts = await store.counts(REPO)

    assert counts["nodes_by_label"] == {"Module": 1, "File": 1, "Symbol": 2}
    assert counts["edges_by_type"] == {"CONTAINS": 1, "DEFINES": 2, "CALLS": 1}


def test_labels_and_types_are_rejected_unless_they_come_from_the_enums():
    from app.db.knowledge_graph_store import _safe_label, _safe_type

    assert _safe_label(NodeLabel.SYMBOL) == "Symbol"
    assert _safe_type(EdgeType.CALLS) == "CALLS"
    for hostile in ("Symbol) DETACH DELETE (n", "`Symbol`", 1, None):
        with pytest.raises(ValueError):
            _safe_label(hostile)
        with pytest.raises(ValueError):
            _safe_type(hostile)


# -- Queries the interactive view is built from ----------------------------

def nested_delta(repo: str = REPO) -> GraphDelta:
    """Two nested modules, a file in each, and a call across them."""
    routes, store_dir = module_id(repo, "api/routes"), module_id(repo, "api/services")
    users, storage = f"{repo}:api/routes/users.py", f"{repo}:api/services/store.py"
    list_users, fetch = f"{users}#list_users", f"{storage}#fetch"

    return GraphDelta(
        repo_full_name=repo,
        version="sha-2",
        upserted_nodes=(
            module_node(repo, "api", depth=1, file_count=2),
            module_node(repo, "api/routes", depth=2),
            module_node(repo, "api/services", depth=2),
            file_node(repo, "api/routes/users.py"),
            file_node(repo, "api/services/store.py"),
            GraphNode(list_users, NodeLabel.SYMBOL, {
                "name": "list_users", "kind": "function", "file_path": "api/routes/users.py",
                "start_line": 3, "end_line": 9,
            }),
            GraphNode(fetch, NodeLabel.SYMBOL, {
                "name": "fetch", "kind": "function", "file_path": "api/services/store.py",
            }),
        ),
        upserted_edges=(
            GraphEdge(module_id(repo, "api"), routes, EdgeType.CONTAINS),
            GraphEdge(module_id(repo, "api"), store_dir, EdgeType.CONTAINS),
            GraphEdge(routes, users, EdgeType.CONTAINS),
            GraphEdge(store_dir, storage, EdgeType.CONTAINS),
            GraphEdge(users, list_users, EdgeType.DEFINES),
            GraphEdge(storage, fetch, EdgeType.DEFINES),
            GraphEdge(list_users, fetch, EdgeType.CALLS, {"count": 4}),
        ),
    )


async def test_view_children_returns_one_level_with_labels_and_counts(store):
    await store.apply(nested_delta())

    children = await store.view_children(REPO, [module_id(REPO, "api")])
    inside_api = children[module_id(REPO, "api")]

    assert [node.id for node in inside_api] == [
        module_id(REPO, "api/routes"), module_id(REPO, "api/services"),
    ]
    assert all(node.label is NodeLabel.MODULE for node in inside_api)
    # Each holds one file, so each is still worth opening.
    assert all(node.child_count == 1 for node in inside_api)


async def test_view_children_reports_a_leaf_as_having_nothing_to_open(store):
    await store.apply(nested_delta())

    children = await store.view_children(REPO, [f"{REPO}:api/routes/users.py"])
    symbols = children[f"{REPO}:api/routes/users.py"]

    assert [node.name for node in symbols] == ["list_users"]
    assert symbols[0].child_count == 0
    # what opening it at its lines needs
    assert (symbols[0].path, symbols[0].start_line, symbols[0].end_line) == ("api/routes/users.py", 3, 9)


async def test_view_children_never_crosses_into_another_repository(store):
    await store.apply(nested_delta(REPO))
    await store.apply(nested_delta(OTHER_REPO))

    children = await store.view_children(REPO, [module_id(OTHER_REPO, "api")])

    assert children == {}


async def test_rollup_folds_a_call_into_the_files_that_hold_the_symbols(store):
    await store.apply(nested_delta())

    edges = await store.rollup_edges(REPO, edge_types=[str(EdgeType.CALLS)])

    assert len(edges) == 1
    assert edges[0].source == f"{REPO}:api/routes/users.py"
    assert edges[0].target == f"{REPO}:api/services/store.py"
    assert edges[0].source_label is NodeLabel.FILE
    assert edges[0].weight == 4  # the call count travels with the edge


async def test_rollup_keeps_symbols_apart_once_their_file_is_open(store):
    await store.apply(nested_delta())

    edges = await store.rollup_edges(
        REPO,
        edge_types=[str(EdgeType.CALLS)],
        expanded_files=["api/routes/users.py", "api/services/store.py"],
    )

    assert edges[0].source == f"{REPO}:api/routes/users.py#list_users"
    assert edges[0].source_label is NodeLabel.SYMBOL


async def test_rollup_is_scoped_to_one_repository(store):
    await store.apply(nested_delta(REPO))
    await store.apply(nested_delta(OTHER_REPO))

    edges = await store.rollup_edges(REPO, edge_types=[str(EdgeType.CALLS)])

    assert {edge.source for edge in edges} == {f"{REPO}:api/routes/users.py"}


async def test_rollup_rejects_an_edge_type_we_do_not_define(store):
    with pytest.raises(ValueError):
        await store.rollup_edges(REPO, edge_types=["DROP DATABASE"])


async def test_follow_takes_one_hop_along_the_asked_edges_each_way(store):
    await store.apply(detail_delta())
    file, handler, helper = f"{REPO}:api/handlers.py", f"{REPO}:api/handlers.py#handle", f"{REPO}:api/handlers.py#helper"

    defined = await store.follow(REPO, [file], out_types=["DEFINES"])
    called = await store.follow(REPO, [handler], out_types=["CALLS"])
    callers = await store.follow(REPO, [helper], in_types=["CALLS"])

    assert {row["id"] for row in defined} == {handler, helper}
    assert [(row["origin"], row["source"], row["target"], row["type"], row["count"]) for row in called] == [
        (handler, handler, helper, "CALLS", 2),
    ]
    assert called[0]["name"] == "helper" and "Symbol" in called[0]["labels"]
    assert [row["id"] for row in callers] == [handler]


async def test_follow_keeps_the_most_used_edges_of_each_node(store):
    await store.apply(detail_delta())
    file = f"{REPO}:api/handlers.py"

    rows = await store.follow(REPO, [file], out_types=["DEFINES"], per_node=1)

    assert len(rows) == 1


async def test_follow_doesnt_let_a_busy_node_crowd_out_the_others(store):
    hub, quiet = f"{REPO}:a.py#hub", f"{REPO}:b.py#quiet"
    callees = [f"{REPO}:c.py#f{index}" for index in range(5)]
    await store.apply(GraphDelta(
        repo_full_name=REPO, version="sha-1",
        upserted_nodes=tuple(
            GraphNode(node_id, NodeLabel.SYMBOL, {"name": node_id.rsplit("#", 1)[1]}) for node_id in [hub, quiet, *callees]
        ),
        upserted_edges=(
            *(GraphEdge(hub, callee, EdgeType.CALLS, {"count": 9}) for callee in callees),
            GraphEdge(quiet, callees[0], EdgeType.CALLS, {"count": 1}),
        ),
    ))

    rows = await store.follow(REPO, [hub, quiet], out_types=["CALLS"], per_node=2, limit=3)

    assert sorted(row["origin"] for row in rows) == [hub, hub, quiet]


async def test_follow_stays_inside_its_repository(store):
    await store.apply(detail_delta())
    await store.apply(detail_delta(OTHER_REPO))

    rows = await store.follow(REPO, [f"{OTHER_REPO}:api/handlers.py"], out_types=["DEFINES"])

    assert rows == []


async def test_repo_map_lists_files_near_the_given_folders_then_the_most_used(store):
    await store.apply(GraphDelta(
        repo_full_name=REPO, version="sha-1",
        upserted_nodes=tuple(
            GraphNode(f"{REPO}:{path}", NodeLabel.FILE, {"path": path, "rank": rank, "key_symbols": symbols})
            for path, rank, symbols in (
                ("api/handlers.py", 1, ["handle"]), ("lib/db.py", 9, ["query", "connect"]), ("lib/log.py", 3, []),
            )
        ),
    ))

    anywhere = await store.repo_map(REPO)
    near_api = await store.repo_map(REPO, near=["api"], limit=2)

    assert [row["path"] for row in anywhere] == ["lib/db.py", "lib/log.py", "api/handlers.py"]
    assert anywhere[0]["key_symbols"] == ["query", "connect"]
    assert [row["path"] for row in near_api] == ["api/handlers.py", "lib/db.py"]


def keyword_delta(repo: str = REPO) -> GraphDelta:
    """Code a keyword search should tell apart: names to split, and a word found only in a docstring."""
    form = f"{repo}:web/signup/form.tsx"
    return GraphDelta(
        repo_full_name=repo,
        version="sha-1",
        upserted_nodes=(
            GraphNode(form, NodeLabel.FILE, {"name": "form.tsx", "path": "web/signup/form.tsx"}),
            GraphNode(f"{form}#SignupForm", NodeLabel.SYMBOL, {
                "name": "SignupForm", "kind": "component", "file_path": "web/signup/form.tsx",
            }),
            GraphNode(f"{repo}:api/rate_limit.py#rate_limit", NodeLabel.SYMBOL, {
                "name": "rate_limit", "kind": "function", "file_path": "api/rate_limit.py",
            }),
            GraphNode(f"{repo}:api/chat.py#take", NodeLabel.SYMBOL, {
                "name": "take", "kind": "function", "file_path": "api/chat.py",
                "docstring": "Count one question against every limit.",
            }),
        ),
    )


async def test_keyword_search_finds_a_code_name_by_its_words_and_their_start(store):
    await store.apply(keyword_delta())

    signup = await store.search_text(REPO, ["signup"])
    sign = await store.search_text(REPO, ["sign"])

    assert signup[0]["name"] == "SignupForm"
    assert "SignupForm" in {row["name"] for row in sign}
    assert await store.search_text(REPO, ["nothing"]) == []


async def test_keyword_search_ranks_a_name_above_a_docstring(store):
    await store.apply(keyword_delta())

    names = [row["name"] for row in await store.search_text(REPO, ["limit"])]

    assert names.index("rate_limit") < names.index("take")


async def test_keyword_search_never_crosses_repositories(store):
    for repo in (REPO, NEAR_REPO, OTHER_REPO):
        await store.apply(keyword_delta(repo))

    found = await store.search_text(REPO, ["signup", "limit"])

    assert found and all(row["id"].startswith(f"{REPO}:") for row in found)


async def test_search_properties_stay_out_of_node_detail(store):
    await store.apply(keyword_delta())

    detail = await store.node_detail(REPO, f"{REPO}:web/signup/form.tsx#SignupForm")

    assert detail["properties"]["name"] == "SignupForm"
    assert not set(SEARCH_PROPERTIES) & set(detail["properties"])


async def test_nodes_stored_before_keyword_search_are_backfilled_once():
    driver = await _neo4j_store()
    graph_store = Neo4jKnowledgeGraphStore(driver)
    await graph_store.ensure_schema()
    await graph_store.ensure_schema()  # boot runs it every time
    await driver.run("CALL db.awaitIndexes(60)")
    await graph_store.delete_repository(REPO)
    await driver.run(
        f"CREATE (:{BASE_LABEL}:{NodeLabel.SYMBOL} {{id: $id, repo: $repo, name: 'LegacyHandler'}})",
        id=f"{REPO}:old.py#LegacyHandler", repo=REPO,
    )

    try:
        assert await graph_store.search_text(REPO, ["legacy"]) == []
        assert await graph_store.backfill_search_properties() >= 1
        assert await graph_store.backfill_search_properties() == 0
        assert [row["name"] for row in await graph_store.search_text(REPO, ["legacy"])] == ["LegacyHandler"]
    finally:
        await graph_store.delete_repository(REPO)
        await driver.close()


async def test_an_in_memory_store_has_nothing_to_backfill():
    assert await InMemoryKnowledgeGraphStore().backfill_search_properties() == 0


def symbol_node(repo: str, path: str, name: str) -> GraphNode:
    return GraphNode(
        id=f"{repo}:{path}#{name}", label=NodeLabel.SYMBOL,
        properties={"name": name, "kind": "function", "file_path": path},
    )


def route_node(repo: str, method: str, path: str, served_by: str) -> GraphNode:
    return GraphNode(
        id=f"{repo}:route:{method} {path}", label=NodeLabel.ROUTE,
        properties={"name": f"{method} {path}", "method": method, "path": path, "file_path": served_by},
    )


def tied_files_delta(repo: str = REPO) -> GraphDelta:
    """api.py imports service.py twice over and calls into db.py; web.ts requests a route api.py serves."""
    def sym(path: str, name: str) -> str:
        return f"{repo}:{path}#{name}"

    def edge(source: str, target: str, kind: EdgeType) -> GraphEdge:
        return GraphEdge(source, target, kind)

    route = route_node(repo, "GET", "/items", served_by="api.py")
    return GraphDelta(
        repo_full_name=repo,
        version="sha-1",
        upserted_nodes=(
            *(file_node(repo, path) for path in ("api.py", "service.py", "db.py", "web.ts", "lonely.py", "util.py")),
            symbol_node(repo, "api.py", "Items"), symbol_node(repo, "api.py", "Items.get"),
            symbol_node(repo, "api.py", "list_items"),
            symbol_node(repo, "service.py", "fetch"), symbol_node(repo, "db.py", "query"),
            symbol_node(repo, "web.ts", "loadItems"), route,
        ),
        upserted_edges=(
            edge(f"{repo}:api.py", sym("api.py", "Items"), EdgeType.DEFINES),
            edge(sym("api.py", "Items"), sym("api.py", "Items.get"), EdgeType.HAS_MEMBER),
            edge(f"{repo}:api.py", sym("api.py", "list_items"), EdgeType.DEFINES),
            edge(f"{repo}:service.py", sym("service.py", "fetch"), EdgeType.DEFINES),
            edge(f"{repo}:db.py", sym("db.py", "query"), EdgeType.DEFINES),
            edge(f"{repo}:web.ts", sym("web.ts", "loadItems"), EdgeType.DEFINES),
            edge(f"{repo}:api.py", f"{repo}:service.py", EdgeType.IMPORTS),
            edge(sym("api.py", "list_items"), sym("service.py", "fetch"), EdgeType.CALLS),
            edge(sym("api.py", "Items.get"), sym("db.py", "query"), EdgeType.CALLS),  # a method, two levels down
            edge(sym("api.py", "list_items"), sym("api.py", "Items.get"), EdgeType.CALLS),  # inside its own file
            edge(f"{repo}:service.py", f"{repo}:util.py", EdgeType.IMPORTS),  # two steps away from api.py
            edge(sym("api.py", "list_items"), route.id, EdgeType.HANDLES),
            edge(sym("web.ts", "loadItems"), route.id, EdgeType.REQUESTS),
        ),
    )


async def test_linked_files_are_tied_by_imports_calls_and_routes(store):
    await store.apply(tied_files_delta())

    assert await store.linked_files(REPO, ["api.py"]) == {"service.py": 2, "db.py": 1, "web.ts": 1}


async def test_a_file_that_requests_a_route_is_tied_to_the_file_serving_it(store):
    await store.apply(tied_files_delta())

    assert await store.linked_files(REPO, ["web.ts"]) == {"api.py": 1}


async def test_linked_files_from_several_files_leave_those_files_out(store):
    await store.apply(tied_files_delta())

    assert await store.linked_files(REPO, ["api.py", "service.py"]) == {"db.py": 1, "web.ts": 1, "util.py": 1}


async def test_linked_files_are_strongest_first_and_bounded(store):
    await store.apply(tied_files_delta())

    assert list(await store.linked_files(REPO, ["api.py"], limit=1)) == ["service.py"]


async def test_linked_files_stay_inside_the_repository(store):
    await store.apply(tied_files_delta(NEAR_REPO))
    await store.apply(starter_delta())

    assert await store.linked_files(REPO, ["api.py"]) == {}
    assert await store.linked_files(REPO, ["nowhere.py"]) == {}
    assert await store.linked_files(REPO, []) == {}


def rebuilt_delta(repo: str = REPO) -> GraphDelta:
    """The starter graph rebuilt after `services` was deleted and `api` changed: one node and its edge are gone."""
    return GraphDelta(
        repo_full_name=repo,
        version="sha-2",
        upserted_nodes=(
            GraphNode(id=module_id(repo, "api"), label=NodeLabel.MODULE, properties={"name": "api", "kind": "module", "file_count": 7}),
            module_node(repo, EXTERNAL_MODULE, kind="external", file_count=0, definition_count=0),
            file_node(repo, "api/handlers.py"),
        ),
        upserted_edges=(
            GraphEdge(module_id(repo, "api"), module_id(repo, EXTERNAL_MODULE), EdgeType.USES_EXTERNAL, {"weight": 6}),
            GraphEdge(module_id(repo, "api"), f"{repo}:api/handlers.py", EdgeType.CONTAINS, origin_file="api/handlers.py"),
        ),
    )


async def test_a_replace_keeps_what_is_still_there_and_removes_only_what_is_gone(store):
    await store.apply(starter_delta())

    await store.replace(rebuilt_delta())

    assert await store.node_ids(REPO) == {
        module_id(REPO, "api"), module_id(REPO, EXTERNAL_MODULE), f"{REPO}:api/handlers.py",
    }
    view = await store.module_view(REPO)
    assert [(edge["type"], edge["weight"]) for edge in view["edges"]] == [("EXTERNAL_DEPENDENCY", 6)]
    api = await store.node_detail(REPO, module_id(REPO, "api"))
    assert api["properties"]["file_count"] == 7
    # replaced whole: a property the new code no longer has doesn't linger, and the rebuild's stamp isn't shown
    assert "definition_count" not in api["properties"]
    assert "build" not in api["properties"]


async def test_a_replace_leaves_other_repositories_alone(store):
    for repo in (REPO, OTHER_REPO, NEAR_REPO):
        await store.apply(starter_delta(repo))

    await store.replace(rebuilt_delta())

    assert len(await store.node_ids(OTHER_REPO)) == 4
    assert len(await store.node_ids(NEAR_REPO)) == 4


async def test_a_replace_twice_in_a_row_removes_nothing_still_there(store):
    """Each rebuild stamps its own id: a second one at the same commit must not sweep the first one's nodes."""
    await store.replace(rebuilt_delta())
    await store.replace(rebuilt_delta())

    assert len(await store.node_ids(REPO)) == 3
    assert len((await store.module_view(REPO))["edges"]) == 1


async def test_a_rebuild_of_the_same_commit_still_removes_what_it_no_longer_has(store):
    """A parser change rebuilds an unchanged commit: what the old parser made and the new one doesn't must go."""
    await store.replace(starter_delta(version="sha-2"))

    await store.replace(rebuilt_delta())  # also sha-2

    assert module_id(REPO, "services") not in await store.node_ids(REPO)


async def test_a_replace_that_stops_before_the_sweep_leaves_the_old_graph_whole(store):
    """A rebuild cancelled or failed part way must never leave the diagram with holes."""
    if isinstance(store, InMemoryKnowledgeGraphStore):
        pytest.skip("only a database write can stop part way")
    await store.apply(starter_delta())

    async def sweep_fails(*args, **kwargs):
        raise RuntimeError("connection dropped")

    # set and removed here, not with monkeypatch: the fixture's cleanup deletes through the real method
    store._delete_in_batches = sweep_fails
    try:
        with pytest.raises(RuntimeError):
            await store.replace(rebuilt_delta())
    finally:
        del store._delete_in_batches

    # nothing old is missing: `services` and its edge are still there, next to the rewritten nodes
    assert module_id(REPO, "services") in await store.node_ids(REPO)
    assert {edge["type"] for edge in (await store.module_view(REPO))["edges"]} == {"DEPENDS_ON", "EXTERNAL_DEPENDENCY"}


async def test_a_replace_reports_its_progress(store):
    progress = IndexProgress()
    delta = rebuilt_delta()
    progress.start(IndexStage.SAVING, total=len(delta.upserted_nodes) + len(delta.upserted_edges))
    await store.apply(starter_delta())

    await store.replace(delta, progress)

    if isinstance(store, Neo4jKnowledgeGraphStore):
        # the sweep, counted as its own step: the gone edge, then the gone node, and nothing else
        assert progress.stage == IndexStage.CLEANING
        assert progress.done == 2
    assert progress.graph_touched


async def test_deleting_a_repository_goes_in_batches(store, monkeypatch):
    monkeypatch.setattr(knowledge_graph_store, "DELETE_BATCH", 3)
    await store.apply(starter_delta())
    await store.apply(starter_delta(OTHER_REPO))

    await store.delete_repository(REPO)

    assert await store.node_ids(REPO) == set()
    assert len(await store.node_ids(OTHER_REPO)) == 4
