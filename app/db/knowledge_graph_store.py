"""Persisting the knowledge graph (the `KnowledgeGraphStore` port).

Neo4j for production, an in-memory implementation for tests; both satisfy the
same suite.

**Injection safety.** Cypher cannot parameterise a label or a relationship
type, so those are concatenated into the query string. Every one comes from
`NodeLabel` / `EdgeType` — closed enums defined in our own code — and is
checked before use. Nothing derived from repository content is ever
concatenated; ids, properties and repository names are always parameters.

**Tenant safety.** Every statement is scoped to one repository, including the
deletes, so a write for one repository can neither read nor remove another's
nodes.

**Write shape.** Rows are chunked and each chunk runs in one transaction. A
first index writes everything; later syncs write only a delta, because
measurement showed the write — not parsing — is the slow stage.
"""

import asyncio
from collections import Counter
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

import structlog
from neo4j.exceptions import ClientError

from app.core.constants import IndexStage, SlowService
from app.db.neo4j_client import get_graph_store
from app.knowledge_graph.build.ids import EXTERNAL_MODULE, file_id
from app.knowledge_graph.progress import IndexProgress
from app.knowledge_graph.build.model import (
    EdgeType,
    GraphDelta,
    GraphEdge,
    GraphNode,
    NodeLabel,
)
from app.knowledge_graph.search_text import (
    FIELD_BOOSTS,
    SEARCH_PROPERTIES,
    SEARCH_SCOPE,
    SEARCHABLE_LABELS,
    TEXT_INDEX,
    lucene_query,
    search_properties,
    text_score,
)
from app.knowledge_graph.view.model import (
    CONTAINMENT_EDGE_TYPES,
    VIEWABLE_EDGE_TYPES,
    RollupEdge,
    ViewNode,
)

logger = structlog.get_logger("app.knowledge_graph.store")

#: Shared label so an edge can find its endpoints through one index, whatever
#: kind of node they are.
BASE_LABEL = "GraphNode"
#: Label written by the first version of the graph. Superseded, and removed
#: once at boot so an upgraded deployment does not keep serving stale nodes.
LEGACY_LABEL = "Service"
#: Rows per statement. Large enough to amortise round trips, small enough that
#: one transaction stays modest.
WRITE_CHUNK = 1_000
#: Nodes or edges removed per write when deleting whole sets (a sweep, a disconnect).
DELETE_BATCH = 2_000

#: Read caps. Every query is bounded so one request cannot pull a whole
#: repository into memory, whatever the caller asks for.
CHILDREN_LIMIT = 500
#: Containers one view request may open, and rolled-up rows it may pull back.
VIEW_PARENTS_LIMIT = 64
VIEW_EDGE_LIMIT = 20_000
NEIGHBOUR_LIMIT = 500
#: How far down, and how many nodes, one subtree request may reach.
SUBTREE_DEPTH = 4
SUBTREE_LIMIT = 200
SEARCH_LIMIT = 50
#: Traversal depth is concatenated into the query, so it is allow-listed.
ALLOWED_DEPTHS = (1, 2, 3)

# what ties two files together for `linked_files`: references between their code, both ways
FILE_TIE_TYPES = (
    EdgeType.IMPORTS, EdgeType.CALLS, EdgeType.RENDERS, EdgeType.EXTENDS, EdgeType.IMPLEMENTS,
)
# how deep a file's own code sits: file → class → method → nested definition
OWN_CODE_DEPTH = 3
#: the tie types as one typed pattern, from the enum: Neo4j follows only these, rather than every relationship
_TIE_PATTERN = "|".join(str(edge_type) for edge_type in FILE_TIE_TYPES)
ALLOWED_DIRECTIONS = ("in", "out", "both")


def validate_depth(depth: int) -> int:
    if isinstance(depth, bool) or not isinstance(depth, int) or depth not in ALLOWED_DEPTHS:
        raise ValueError(f"depth must be one of {ALLOWED_DEPTHS}, got {depth!r}")
    return depth


def _traversal_pattern(direction: str, depth: int) -> str:
    """The arrow part of a variable-length match, built from checked values."""
    if direction not in ALLOWED_DIRECTIONS:
        raise ValueError(f"direction must be one of {ALLOWED_DIRECTIONS}, got {direction!r}")
    hops = f"[*1..{depth}]"
    if direction == "out":
        return f"-{hops}->"
    if direction == "in":
        return f"<-{hops}-"
    return f"-{hops}-"


def _type_pattern(edge_types) -> str:
    """Relationship types as a match pattern, built from the enum.

    Types cannot be parameterised, so this is concatenated into the query —
    which is safe precisely because every part of it comes from `EdgeType` and
    is checked by `_safe_type`. Sorted so the query text is stable and the
    database can reuse its plan.
    """
    return "|".join(sorted(_safe_type(edge_type) for edge_type in edge_types))


def _without_base_label(row: dict) -> dict:
    return {**row, "labels": [label for label in row["labels"] if label != BASE_LABEL]}


def _containment_pattern() -> str:
    """`CONTAINS|DEFINES|HAS_MEMBER`: the edges that build the hierarchy."""
    return _type_pattern(CONTAINMENT_EDGE_TYPES)


def _viewable_pattern() -> str:
    """The edges a view can draw, which is what makes a node worth drawing."""
    return _type_pattern(VIEWABLE_EDGE_TYPES)


def _followed(rows: list[dict], per_node: int, limit: int) -> list[dict]:
    """The most used edges first, at most `per_node` from each origin and `limit` in all."""
    taken: dict[str, int] = {}
    kept = []
    for row in sorted(rows, key=lambda row: (-(row["count"] or 1), row["origin"], row["id"])):
        if taken.get(row["origin"], 0) < per_node and len(kept) < limit:
            taken[row["origin"]] = taken.get(row["origin"], 0) + 1
            kept.append(row)
    return kept


def _validated_edge_types(edge_types: Sequence[str] | None) -> list[str] | None:
    """Filter a caller's edge-type list down to types we actually define."""
    if not edge_types:
        return None
    known = {str(edge_type) for edge_type in EdgeType}
    unknown = [value for value in edge_types if value not in known]
    if unknown:
        raise ValueError(f"unknown edge types: {sorted(unknown)}")
    return list(edge_types)

#: Edge types the dashboard's module view is built from, mapped to the wire
#: names the frontend already understands.
_MODULE_EDGE_WIRE_NAMES = {
    EdgeType.DEPENDS_ON: "DEPENDS_ON",
    EdgeType.USES_EXTERNAL: "EXTERNAL_DEPENDENCY",
}

SCHEMA_STATEMENTS = (
    f"CREATE CONSTRAINT graph_node_id IF NOT EXISTS "
    f"FOR (n:{BASE_LABEL}) REQUIRE n.id IS UNIQUE",
    f"CREATE INDEX graph_node_repo IF NOT EXISTS FOR (n:{BASE_LABEL}) ON (n.repo)",
    f"CREATE INDEX graph_symbol_name IF NOT EXISTS "
    f"FOR (n:{NodeLabel.SYMBOL}) ON (n.name)",
    # keyword search (BM25); no stop words, so names like `get` or `is_set` are kept
    f"CREATE FULLTEXT INDEX {TEXT_INDEX} IF NOT EXISTS "
    f"FOR (n:{'|'.join(SEARCHABLE_LABELS)}) ON EACH [{', '.join(f'n.{field}' for field in (*FIELD_BOOSTS, SEARCH_SCOPE))}] "
    f"OPTIONS {{indexConfig: {{`fulltext.analyzer`: 'standard-no-stop-words'}}}}",
)

#: What a search returns for each node it finds.
_SEARCH_FIELDS = """n.id AS id, n.name AS name, n.kind AS kind, n.path AS path,
                   n.file_path AS file_path, n.signature AS signature,
                   properties(n)['docstring'] AS docstring, properties(n)['start_line'] AS start_line,
                   properties(n)['end_line'] AS end_line, labels(n) AS labels"""
_SEARCHABLE = " OR ".join(f"n:{label}" for label in SEARCHABLE_LABELS)


def _safe_label(label: NodeLabel) -> str:
    if not isinstance(label, NodeLabel):
        raise ValueError(f"unknown node label: {label!r}")
    return label.value


def _safe_type(edge_type: EdgeType) -> str:
    if not isinstance(edge_type, EdgeType):
        raise ValueError(f"unknown edge type: {edge_type!r}")
    return edge_type.value


def _without_base_label(row: dict) -> dict:
    return {**row, "labels": [label for label in row["labels"] if label != BASE_LABEL]}


def _search_row(node: dict) -> dict:
    """An in-memory node in the shape a search returns."""
    return {
        "id": node["id"], "name": node.get("name"), "kind": node.get("kind"),
        "path": node.get("path"), "file_path": node.get("file_path"),
        "signature": node.get("signature"), "docstring": node.get("docstring"),
        "start_line": node.get("start_line"), "end_line": node.get("end_line"),
        "labels": [node["label"]],
    }


def _chunks(rows: Sequence[Any]) -> list[Sequence[Any]]:
    return [rows[start:start + WRITE_CHUNK] for start in range(0, len(rows), WRITE_CHUNK)]


#: Folds a Symbol endpoint into its File unless that file is open. Written
#: once and formatted per endpoint so the two ends cannot drift apart; every
#: value inside it is a query parameter.
_FOLD_TO_FILE = (
    "CASE WHEN $symbol IN labels({node}) AND {node}.file_path IS NOT NULL "
    "AND NOT {node}.file_path IN $expanded_files "
    "THEN {folded} ELSE {plain} END"
)


def _fold_fragment(node: str, field: str) -> str:
    folded = f"$prefix + {node}.file_path" if field == "id" else "$file"
    plain = f"{node}.id" if field == "id" else f"[label IN labels({node}) WHERE label <> $base][0]"
    return _FOLD_TO_FILE.format(node=node, folded=folded, plain=plain)


def _view_node(row: dict) -> ViewNode | None:
    """One row of a children query as a `ViewNode`, or None if unrecognised."""
    try:
        label = NodeLabel(row["label"])
    except ValueError:
        return None  # a label this version does not know: leave it out
    return ViewNode(
        id=row["id"],
        name=row.get("name") or row.get("path") or row["id"],
        label=label,
        kind=row.get("kind"),
        path=row.get("path") or row.get("file_path"),
        start_line=row.get("start_line"),
        end_line=row.get("end_line"),
        depth=row.get("depth") or 0,
        file_count=row.get("file_count") or 0,
        definition_count=row.get("definition_count") or 0,
        child_count=row.get("child_count") or 0,
        language=row.get("language"),
        degree=row.get("degree") or 0,
    )


def _group_children(rows: Sequence[dict]) -> dict[str, list[ViewNode]]:
    grouped: dict[str, list[ViewNode]] = {}
    for row in rows:
        node = _view_node(row)
        if node is not None:
            grouped.setdefault(row["parent"], []).append(node)
    return grouped


def _rollup_edges_from_rows(rows: Sequence[dict]) -> list[RollupEdge]:
    edges: list[RollupEdge] = []
    for row in rows:
        try:
            edges.append(
                RollupEdge(
                    source=row["source"],
                    target=row["target"],
                    type=EdgeType(row["type"]),
                    source_label=NodeLabel(row["source_label"]),
                    target_label=NodeLabel(row["target_label"]),
                    weight=int(row.get("weight") or 1),
                )
            )
        except (ValueError, TypeError):
            continue  # a type or label this version does not know
    return edges


class Neo4jKnowledgeGraphStore:
    """The knowledge graph as stored in Neo4j."""

    def __init__(self, store=None):
        self._store = store or get_graph_store()

    async def ensure_schema(self) -> None:
        for statement in SCHEMA_STATEMENTS:
            await self._store.run(statement)

    async def apply(self, delta: GraphDelta, progress: IndexProgress | None = None) -> None:
        """Write a delta: upserts first, then deletions."""
        if delta.is_empty:
            return

        repo, version = delta.repo_full_name, delta.version
        await self._upsert_nodes(repo, version, delta.upserted_nodes, progress)
        await self._upsert_edges(repo, version, delta.upserted_edges, progress)
        await self._delete_edges(repo, delta.deleted_edge_keys, progress)
        await self._delete_nodes(repo, delta.deleted_node_ids, progress)

        logger.info("graph_delta_applied", repo=repo, version=version, **delta.summary())

    async def replace(self, delta: GraphDelta, progress: IndexProgress | None = None) -> None:
        """Make the repo's graph exactly the delta's upserts, without emptying it first.

        Everything written is stamped with this rebuild's id and has its properties replaced whole; then
        what wasn't stamped (gone since the last index) is swept away in batches. Until the sweep, the
        old graph is all still there, so a rebuild that stops part way never leaves a hole in the diagram.
        """
        repo, version, build = delta.repo_full_name, delta.version, uuid4().hex
        await self._upsert_nodes(repo, version, delta.upserted_nodes, progress, build=build)
        await self._upsert_edges(repo, version, delta.upserted_edges, progress, build=build)
        if progress is not None:
            progress.start(IndexStage.CLEANING)
        stale_edges = await self._delete_in_batches(
            f"MATCH (:{BASE_LABEL} {{repo: $repo}})-[e]->() "
            f"WHERE e.repo = $repo AND (e.build IS NULL OR e.build <> $build) "
            f"RETURN elementId(e) AS id LIMIT $batch",
            "UNWIND $ids AS id MATCH ()-[e]->() WHERE elementId(e) = id DELETE e",
            {"repo": repo, "build": build}, progress,
        )
        stale_nodes = await self._delete_in_batches(
            f"MATCH (n:{BASE_LABEL} {{repo: $repo}}) WHERE n.build IS NULL OR n.build <> $build "
            f"RETURN n.id AS id LIMIT $batch",
            f"UNWIND $ids AS id MATCH (n:{BASE_LABEL} {{id: id, repo: $repo}}) DETACH DELETE n",
            {"repo": repo, "build": build}, progress,
        )
        logger.info(
            "graph_replaced", repo=repo, version=version, nodes=len(delta.upserted_nodes),
            edges=len(delta.upserted_edges), stale_nodes=stale_nodes, stale_edges=stale_edges,
        )

    async def delete_repository(self, repo_full_name: str) -> None:
        """Remove a repository's graph, e.g. when it is disconnected, a batch per write so none overruns."""
        await self._delete_in_batches(
            f"MATCH (n:{BASE_LABEL} {{repo: $repo}}) RETURN n.id AS id LIMIT $batch",
            f"UNWIND $ids AS id MATCH (n:{BASE_LABEL} {{id: id, repo: $repo}}) DETACH DELETE n",
            {"repo": repo_full_name},
        )

    async def _delete_in_batches(
        self, find: str, delete: str, params: dict, progress: IndexProgress | None = None,
    ) -> int:
        """Delete what `find` returns (as `id`s), `DELETE_BATCH` at a time, until it finds nothing; how many went."""
        deleted = 0
        while True:
            ids = [row["id"] for row in await self._store.run(find, **params, batch=DELETE_BATCH)]
            if ids:
                await self._write(delete, {**params, "ids": ids}, progress, len(ids))
                deleted += len(ids)
            if len(ids) < DELETE_BATCH:
                return deleted

    async def _write(self, query: str, params: dict, progress: IndexProgress | None, rows: int) -> None:
        """One write transaction, timed for the slow-database warning and counted in the progress."""
        if progress is None:
            await self._store.run_write([(query, params)])
            return
        with progress.waiting_on(SlowService.GRAPH_DATABASE):
            await self._store.run_write([(query, params)])
        progress.advance(rows)

    async def module_view(self, repo_full_name: str) -> dict:
        """The module-level payload the dashboard renders, in its existing shape."""
        nodes = await self._store.run(
            f"""
            MATCH (n:{NodeLabel.MODULE} {{repo: $repo}})
            WHERE coalesce(n.depth, 1) = 1
            RETURN n.id AS id, n.name AS name, n.kind AS kind,
                   n.file_count AS file_count, n.definition_count AS definition_count
            ORDER BY id
            """,
            repo=repo_full_name,
        )
        edges = await self._store.run(
            f"""
            MATCH (a:{NodeLabel.MODULE} {{repo: $repo}})-[e]->(b:{NodeLabel.MODULE})
            WHERE type(e) IN $types
            RETURN a.id AS source, b.id AS target, type(e) AS type, e.weight AS weight
            ORDER BY source, target
            """,
            repo=repo_full_name,
            types=[str(edge_type) for edge_type in _MODULE_EDGE_WIRE_NAMES],
        )
        return {
            "nodes": nodes,
            "edges": [
                {**edge, "type": _MODULE_EDGE_WIRE_NAMES.get(EdgeType(edge["type"]), edge["type"])}
                for edge in edges
            ],
        }

    async def node_ids(self, repo_full_name: str) -> set[str]:
        rows = await self._store.run(
            f"MATCH (n:{BASE_LABEL} {{repo: $repo}}) RETURN n.id AS id", repo=repo_full_name,
        )
        return {row["id"] for row in rows}

    async def purge_legacy_nodes(self, batch: int = 5_000) -> int:
        """Delete nodes left by the previous graph, in bounded batches.

        Runs once at boot. Batched so an upgrade on a large database cannot
        build one enormous transaction.
        """
        total = 0
        while True:
            rows = await self._store.run(
                f"MATCH (n:{LEGACY_LABEL}) WITH n LIMIT $batch "
                f"DETACH DELETE n RETURN count(*) AS deleted",
                batch=batch,
            )
            deleted = rows[0]["deleted"] if rows else 0
            total += deleted
            if deleted < batch:
                return total

    async def backfill_search_properties(self, batch: int = 2_000) -> int:
        """Give nodes written before keyword search its derived properties, in bounded batches.

        Runs at boot; finds nothing to do once every node has them.
        """
        total = 0
        while True:
            rows = await self._store.run(
                f"""
                MATCH (n:{BASE_LABEL}) WHERE ({_SEARCHABLE}) AND n.{SEARCH_SCOPE} IS NULL
                RETURN n.id AS id, n.repo AS repo, n.name AS name, n.path AS path,
                       n.file_path AS file_path, properties(n)['qualified_name'] AS qualified_name
                LIMIT $batch
                """,
                batch=batch,
            )
            updates = [{"id": row["id"], "properties": search_properties(row["repo"], row)} for row in rows]
            if updates:
                await self._store.run_write([(
                    f"UNWIND $rows AS row MATCH (n:{BASE_LABEL} {{id: row.id}}) SET n += row.properties",
                    {"rows": updates},
                )])
            total += len(rows)
            if len(rows) < batch:
                return total

    async def node_detail(self, repo_full_name: str, node_id: str) -> dict | None:
        """A node plus the nodes it contains (module → files → symbols).

        Both the id and the repository are matched, so an id belonging to
        another repository simply finds nothing.
        """
        rows = await self._store.run(
            f"""
            MATCH (n:{BASE_LABEL} {{id: $id, repo: $repo}})
            OPTIONAL MATCH (n)-[r]->(child:{BASE_LABEL})
            WHERE type(r) IN $containment
            RETURN n AS node, labels(n) AS labels,
                   collect(DISTINCT {{id: child.id, name: child.name,
                                      kind: child.kind, path: child.path}})[..$limit] AS children
            """,
            id=node_id,
            repo=repo_full_name,
            containment=[str(EdgeType.CONTAINS), str(EdgeType.DEFINES), str(EdgeType.HAS_MEMBER)],
            limit=CHILDREN_LIMIT,
        )
        if not rows:
            return None
        row = rows[0]
        # `build` only marks which rebuild last wrote the node
        node = {key: value for key, value in dict(row["node"]).items() if key not in SEARCH_PROPERTIES and key != "build"}
        return {
            "id": node.pop("id"),
            "labels": [label for label in row["labels"] if label != BASE_LABEL],
            "properties": node,
            "children": [child for child in row["children"] if child.get("id")],
        }

    async def subtree(
        self, repo_full_name: str, root_ids: Sequence[str], *, limit: int = 100,
    ) -> list[dict]:
        """Each root (depth 0), then what it contains, one level per query.

        A level only reads the children of what the previous level kept, and stops at the
        limit, so opening a huge folder never walks everything beneath it.
        """
        limit = min(limit, SUBTREE_LIMIT)
        fields = """n.id AS id, n.name AS name, n.kind AS kind, n.path AS path,
                   properties(n)['file_path'] AS file_path, properties(n)['start_line'] AS start_line,
                   properties(n)['end_line'] AS end_line, labels(n) AS labels"""
        rows = await self._store.run(
            f"""
            MATCH (n:{BASE_LABEL} {{repo: $repo}}) WHERE n.id IN $roots
            RETURN {fields}, null AS parent, 0 AS depth
            ORDER BY id LIMIT $limit
            """,
            repo=repo_full_name, roots=list(root_ids), limit=limit,
        )
        found = [_without_base_label(row) for row in rows]
        frontier = [row["id"] for row in found]
        seen = set(frontier)
        for depth in range(1, SUBTREE_DEPTH + 1):
            if not frontier or len(found) >= limit:
                break
            rows = await self._store.run(
                f"""
                MATCH (p:{BASE_LABEL} {{repo: $repo}})-[:{_containment_pattern()}]->(n:{BASE_LABEL} {{repo: $repo}})
                WHERE p.id IN $frontier AND NOT n.id IN $seen
                WITH n, min(p.id) AS parent
                RETURN {fields}, parent, $depth AS depth
                ORDER BY id LIMIT $limit
                """,
                repo=repo_full_name, frontier=frontier, seen=list(seen), depth=depth, limit=limit - len(found),
            )
            level = [_without_base_label(row) for row in rows]
            found.extend(level)
            frontier = [row["id"] for row in level]
            seen.update(frontier)
        return found

    async def neighbours(
        self,
        repo_full_name: str,
        node_id: str,
        *,
        direction: str = "both",
        edge_types: Sequence[str] | None = None,
        depth: int = 1,
        limit: int = 200,
    ) -> dict:
        """The subgraph around a node, bounded by depth and result count."""
        pattern = _traversal_pattern(direction, validate_depth(depth))
        types = _validated_edge_types(edge_types)

        rows = await self._store.run(
            f"""
            MATCH path = (n:{BASE_LABEL} {{id: $id, repo: $repo}}){pattern}(m:{BASE_LABEL})
            WHERE m.repo = $repo
              AND ($types IS NULL OR all(r IN relationships(path) WHERE type(r) IN $types))
            WITH DISTINCT m, relationships(path) AS rels
            LIMIT $limit
            RETURN m.id AS id, m.name AS name, m.kind AS kind, labels(m) AS labels,
                   [r IN rels | {{source: startNode(r).id, target: endNode(r).id,
                                  type: type(r), count: r.count, weight: r.weight}}] AS edges
            """,
            id=node_id, repo=repo_full_name, types=types, limit=min(limit, NEIGHBOUR_LIMIT),
        )

        nodes: dict[str, dict] = {}
        edges: dict[tuple, dict] = {}
        for row in rows:
            nodes[row["id"]] = {
                "id": row["id"],
                "name": row["name"],
                "kind": row["kind"],
                "labels": [label for label in row["labels"] if label != BASE_LABEL],
            }
            for edge in row["edges"]:
                edges[(edge["source"], edge["target"], edge["type"])] = edge
        return {
            "nodes": sorted(nodes.values(), key=lambda n: n["id"]),
            "edges": sorted(edges.values(), key=lambda e: (e["source"], e["target"], e["type"])),
        }

    async def linked_files(
        self, repo_full_name: str, paths: Sequence[str], *, limit: int = 200,
    ) -> dict[str, int]:
        if not paths:
            return {}
        rows = await self._store.run(
            f"""
            UNWIND $ids AS file_id
            MATCH (:{BASE_LABEL} {{id: file_id, repo: $repo}})
                  -[:{EdgeType.DEFINES}|{EdgeType.HAS_MEMBER}*0..{OWN_CODE_DEPTH}]->(own:{BASE_LABEL})
            WITH collect(DISTINCT own) AS owned
            UNWIND owned AS own
            // the repo is checked after the walk, not in it: given `other.repo` inside, Neo4j starts
            // from every node of the repo and checks each for a link (millions of reads), rather
            // than walking out from the file's own code
            CALL (own) {{
                MATCH (own)-[:{_TIE_PATTERN}]-(other)
                RETURN other
                UNION ALL
                MATCH (own)-[:{EdgeType.REQUESTS}]->(other:{NodeLabel.ROUTE})
                RETURN other
                UNION ALL
                MATCH (own)-[:{EdgeType.HANDLES}]->(:{NodeLabel.ROUTE})<-[:{EdgeType.REQUESTS}]-(other)
                RETURN other
            }}
            WITH other WHERE other:{BASE_LABEL} AND other.repo = $repo
            WITH CASE WHEN other:{NodeLabel.FILE} THEN other.path ELSE other.file_path END AS path
            WHERE path IS NOT NULL AND NOT path IN $paths
            RETURN path, count(*) AS ties
            ORDER BY ties DESC, path
            LIMIT $limit
            """,
            repo=repo_full_name, ids=[file_id(repo_full_name, path) for path in paths], paths=list(paths),
            limit=min(limit, NEIGHBOUR_LIMIT),
        )
        return {row["path"]: row["ties"] for row in rows}

    async def existing_edges(
        self, repo_full_name: str, edges: Sequence[tuple[str, str, str]],
    ) -> set[tuple[str, str, str]]:
        if not edges:
            return set()
        rows = await self._store.run(
            f"""
            UNWIND $edges AS e
            MATCH (a:{BASE_LABEL} {{id: e[0], repo: $repo}})-[r]->(b:{BASE_LABEL} {{id: e[2], repo: $repo}})
            WHERE type(r) = e[1]
            RETURN DISTINCT e[0] AS source, e[1] AS type, e[2] AS target
            """,
            repo=repo_full_name, edges=[list(edge) for edge in edges],
        )
        return {(row["source"], row["type"], row["target"]) for row in rows}

    async def follow(
        self,
        repo_full_name: str,
        node_ids: Sequence[str],
        *,
        out_types: Sequence[str] = (),
        in_types: Sequence[str] = (),
        per_node: int = 6,
        limit: int = 40,
    ) -> list[dict]:
        """Two bounded queries, one per direction; each node keeps its `per_node` most used edges."""
        limit = min(limit, NEIGHBOUR_LIMIT)
        rows: list[dict] = []
        for arrow, types in (("-[r]->", out_types), ("<-[r]-", in_types)):
            if not types or not node_ids:
                continue
            rows += await self._store.run(
                f"""
                MATCH (a:{BASE_LABEL} {{repo: $repo}}){arrow}(b:{BASE_LABEL} {{repo: $repo}})
                WHERE a.id IN $ids AND type(r) IN $types
                WITH a, r, b ORDER BY coalesce(r.count, 1) DESC, b.id
                WITH a, collect({{r: r, b: b}})[..$per_node] AS hits
                UNWIND hits AS hit
                WITH a, hit.r AS r, hit.b AS b
                RETURN a.id AS origin, startNode(r).id AS source, endNode(r).id AS target,
                       type(r) AS type, r.count AS count,
                       b.id AS id, b.name AS name, b.kind AS kind, b.path AS path,
                       properties(b)['file_path'] AS file_path, properties(b)['start_line'] AS start_line,
                       properties(b)['end_line'] AS end_line, properties(b)['signature'] AS signature,
                       properties(b)['docstring'] AS docstring, labels(b) AS labels
                ORDER BY coalesce(r.count, 1) DESC, id
                LIMIT $limit
                """,
                repo=repo_full_name, ids=list(node_ids), types=_validated_edge_types(types),
                per_node=per_node, limit=limit,
            )
        return _followed(
            [{**row, "labels": [label for label in row["labels"] if label != BASE_LABEL]} for row in rows],
            per_node, limit,
        )

    async def repo_map(
        self, repo_full_name: str, *, near: Sequence[str] = (), limit: int = 40,
    ) -> list[dict]:
        rows = await self._store.run(
            f"""
            MATCH (f:{BASE_LABEL}:{NodeLabel.FILE} {{repo: $repo}})
            WITH f, any(folder IN $near WHERE f.path STARTS WITH folder) AS nearby
            RETURN f.id AS id, f.path AS path, coalesce(f.rank, 0) AS rank,
                   coalesce(f.key_symbols, []) AS key_symbols
            ORDER BY nearby DESC, rank DESC, path
            LIMIT $limit
            """,
            repo=repo_full_name, near=[f"{folder}/" for folder in near], limit=min(limit, SUBTREE_LIMIT),
        )
        return [dict(row) for row in rows]

    async def search(self, repo_full_name: str, term: str, *, limit: int = 20) -> list[dict]:
        rows = await self._store.run(
            f"""
            MATCH (n:{BASE_LABEL} {{repo: $repo}})
            WHERE ({_SEARCHABLE})
              AND (toLower(coalesce(n.name, '')) CONTAINS toLower($term)
                   OR toLower(coalesce(n.path, '')) CONTAINS toLower($term))
            RETURN {_SEARCH_FIELDS}
            ORDER BY size(coalesce(n.name, n.path, '')), id
            LIMIT $limit
            """,
            repo=repo_full_name, term=term, limit=min(limit, SEARCH_LIMIT),
        )
        return [_without_base_label(row) for row in rows]

    async def search_text(self, repo_full_name: str, words: Sequence[str], *, limit: int = 20) -> list[dict]:
        if not words:
            return []
        try:
            rows = await self._store.run(
                f"""
                CALL db.index.fulltext.queryNodes($index, $lucene, {{limit: $limit}}) YIELD node AS n, score
                WHERE n.repo = $repo
                RETURN {_SEARCH_FIELDS}, score
                ORDER BY score DESC, id
                """,
                index=TEXT_INDEX, lucene=lucene_query(words, repo_full_name), repo=repo_full_name,
                limit=min(limit, SEARCH_LIMIT),
            )
        except ClientError:
            # the index is missing or still being built: substring search still answers
            logger.warning("graph_text_search_unavailable", repo=repo_full_name)
            found = await asyncio.gather(*(self.search(repo_full_name, word, limit=limit) for word in words))
            return list({row["id"]: row for rows in found for row in rows}.values())[:limit]
        return [_without_base_label(row) for row in rows]

    async def counts(self, repo_full_name: str) -> dict:
        node_rows = await self._store.run(
            f"""
            MATCH (n:{BASE_LABEL} {{repo: $repo}})
            UNWIND labels(n) AS label
            WITH label, count(*) AS total WHERE label <> $base
            RETURN label, total ORDER BY label
            """,
            repo=repo_full_name, base=BASE_LABEL,
        )
        edge_rows = await self._store.run(
            f"""
            MATCH (:{BASE_LABEL} {{repo: $repo}})-[r]->(:{BASE_LABEL})
            RETURN type(r) AS type, count(*) AS total ORDER BY type
            """,
            repo=repo_full_name,
        )
        return {
            "nodes_by_label": {row["label"]: row["total"] for row in node_rows},
            "edges_by_type": {row["type"]: row["total"] for row in edge_rows},
        }


    # -- interactive view --------------------------------------------------

    async def view_children(
        self, repo_full_name: str, parent_ids: Sequence[str],
    ) -> dict[str, list[ViewNode]]:
        """What each of these nodes contains, one level down.

        The result is capped *per parent*, so one enormous directory cannot
        starve the others of the request's budget.
        """
        parents = list(dict.fromkeys(parent_ids))[:VIEW_PARENTS_LIMIT]
        if not parents:
            return {}

        containment = _containment_pattern()
        viewable = _viewable_pattern()
        rows = await self._store.run(
            f"""
            MATCH (p:{BASE_LABEL} {{repo: $repo}})-[:{containment}]->(c:{BASE_LABEL})
            WHERE p.id IN $parents AND c.repo = $repo
            WITH p.id AS parent, c,
                 size([(c)-[:{viewable}]-(y:{BASE_LABEL}) | y]) AS degree
            // Most connected first, so a cap keeps what is worth drawing
            // rather than whatever sorts earliest.
            ORDER BY degree DESC, c.id
            WITH parent, collect({{node: c, degree: degree}})[..$per_parent] AS children
            UNWIND children AS child
            WITH parent, child.node AS c, child.degree AS degree
            RETURN parent,
                   c.id AS id, c.name AS name, c.kind AS kind, c.path AS path,
                   properties(c)['file_path'] AS file_path,
                   properties(c)['start_line'] AS start_line,
                   properties(c)['end_line'] AS end_line,
                   [label IN labels(c) WHERE label <> $base][0] AS label,
                   coalesce(c.depth, 0) AS depth,
                   coalesce(c.file_count, 0) AS file_count,
                   coalesce(c.definition_count, 0) AS definition_count,
                   c.language AS language, degree,
                   size([(c)-[:{containment}]->(x:{BASE_LABEL}) | x]) AS child_count
            ORDER BY parent, degree DESC, id
            """,
            repo=repo_full_name,
            parents=parents,
            per_parent=CHILDREN_LIMIT,
            base=BASE_LABEL,
        )
        return _group_children(rows)

    async def rollup_edges(
        self,
        repo_full_name: str,
        *,
        edge_types: Sequence[str],
        expanded_files: Sequence[str] = (),
        limit: int = VIEW_EDGE_LIMIT,
    ) -> list[RollupEdge]:
        """Every relationship of these types, pre-aggregated for the view.

        Symbols are folded into their file *in the database* unless that file
        is open, which is what keeps a repository with a hundred thousand
        definitions from shipping a hundred thousand rows to render a picture
        of a dozen boxes. The remaining rollup — file into folder into folder —
        is arithmetic on ids and happens in the projection.
        """
        types = _validated_edge_types(edge_types)
        if not types:
            return []

        rows = await self._store.run(
            f"""
            MATCH (a:{BASE_LABEL} {{repo: $repo}})-[e]->(b:{BASE_LABEL} {{repo: $repo}})
            WHERE type(e) IN $types
            WITH e,
                 {_fold_fragment("a", "id")} AS source,
                 {_fold_fragment("a", "label")} AS source_label,
                 {_fold_fragment("b", "id")} AS target,
                 {_fold_fragment("b", "label")} AS target_label
            RETURN source, source_label, target, target_label, type(e) AS type,
                   sum(coalesce(e.count, e.weight, 1)) AS weight
            ORDER BY source, target, type
            LIMIT $limit
            """,
            repo=repo_full_name,
            types=types,
            expanded_files=list(expanded_files),
            prefix=f"{repo_full_name}:",
            symbol=str(NodeLabel.SYMBOL),
            file=str(NodeLabel.FILE),
            base=BASE_LABEL,
            limit=min(limit, VIEW_EDGE_LIMIT),
        )
        return _rollup_edges_from_rows(rows)


    # -- writes ------------------------------------------------------------

    async def _upsert_nodes(
        self, repo: str, version: str, nodes: Sequence[GraphNode], progress: IndexProgress | None,
        *, build: str | None = None,
    ) -> None:
        by_label: dict[NodeLabel, list[dict]] = {}
        for node in nodes:
            properties = dict(node.properties)
            if node.label in SEARCHABLE_LABELS:
                properties |= search_properties(repo, properties)
            by_label.setdefault(node.label, []).append({"id": node.id, "properties": properties})

        # a rebuild replaces the properties whole, so none the new code no longer has survives on a kept node
        properties = "n = row.properties, n.id = row.id, n.build = $build" if build else "n += row.properties"
        for label, rows in by_label.items():
            query = (
                f"UNWIND $rows AS row "
                f"MERGE (n:{BASE_LABEL} {{id: row.id}}) "
                f"SET n:{_safe_label(label)}, {properties}, "
                f"    n.repo = $repo, n.version = $version"
            )
            for chunk in _chunks(rows):
                params = {"rows": list(chunk), "repo": repo, "version": version, "build": build}
                await self._write(query, params, progress, len(chunk))

    async def _upsert_edges(
        self, repo: str, version: str, edges: Sequence[GraphEdge], progress: IndexProgress | None,
        *, build: str | None = None,
    ) -> None:
        by_type: dict[EdgeType, list[dict]] = {}
        for edge in edges:
            by_type.setdefault(edge.type, []).append({
                "source": edge.source,
                "target": edge.target,
                "properties": dict(edge.properties),
                "origin_file": edge.origin_file,
            })

        properties = "e = row.properties, e.build = $build" if build else "e += row.properties"
        for edge_type, rows in by_type.items():
            query = (
                f"UNWIND $rows AS row "
                f"MATCH (a:{BASE_LABEL} {{id: row.source}}), (b:{BASE_LABEL} {{id: row.target}}) "
                f"MERGE (a)-[e:{_safe_type(edge_type)}]->(b) "
                f"SET {properties}, e.repo = $repo, e.version = $version, "
                f"    e.origin_file = row.origin_file"
            )
            for chunk in _chunks(rows):
                params = {"rows": list(chunk), "repo": repo, "version": version, "build": build}
                await self._write(query, params, progress, len(chunk))

    async def _delete_edges(
        self, repo: str, keys: Sequence[tuple[str, str, str]], progress: IndexProgress | None,
    ) -> None:
        rows = [{"source": source, "target": target, "type": edge_type} for source, target, edge_type in keys]
        query = (
            f"UNWIND $rows AS row "
            f"MATCH (a:{BASE_LABEL} {{id: row.source}})-[e]->(b:{BASE_LABEL} {{id: row.target}}) "
            f"WHERE type(e) = row.type AND e.repo = $repo "
            f"DELETE e"
        )
        for chunk in _chunks(rows):
            await self._write(query, {"rows": list(chunk), "repo": repo}, progress, len(chunk))

    async def _delete_nodes(self, repo: str, node_ids: Sequence[str], progress: IndexProgress | None) -> None:
        query = (
            f"UNWIND $ids AS id "
            f"MATCH (n:{BASE_LABEL} {{id: id, repo: $repo}}) "
            f"DETACH DELETE n"
        )
        for chunk in _chunks(node_ids):
            await self._write(query, {"ids": list(chunk), "repo": repo}, progress, len(chunk))


class InMemoryKnowledgeGraphStore:
    """Dict-backed store: the same behaviour, without a database."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {}
        self.edges: dict[tuple[str, str, str], dict] = {}
        self.schema_ensured = False

    async def ensure_schema(self) -> None:
        self.schema_ensured = True

    async def apply(self, delta: GraphDelta, progress: IndexProgress | None = None) -> None:
        for node in delta.upserted_nodes:
            self.nodes[node.id] = {
                "id": node.id,
                "label": str(node.label),
                "repo": delta.repo_full_name,
                "version": delta.version,
                **dict(node.properties),
            }
        for edge in delta.upserted_edges:
            if edge.source in self.nodes and edge.target in self.nodes:
                self.edges[edge.key] = {
                    "source": edge.source,
                    "target": edge.target,
                    "type": str(edge.type),
                    "repo": delta.repo_full_name,
                    "version": delta.version,
                    "origin_file": edge.origin_file,
                    **dict(edge.properties),
                }
        for key in delta.deleted_edge_keys:
            stored = self.edges.get(key)
            if stored and stored["repo"] == delta.repo_full_name:
                del self.edges[key]
        for node_id in delta.deleted_node_ids:
            stored = self.nodes.get(node_id)
            if stored and stored["repo"] == delta.repo_full_name:
                del self.nodes[node_id]
                self.edges = {
                    key: edge for key, edge in self.edges.items()
                    if node_id not in (edge["source"], edge["target"])
                }

    async def replace(self, delta: GraphDelta, progress: IndexProgress | None = None) -> None:
        kept_nodes = {node.id for node in delta.upserted_nodes}
        kept_edges = {edge.key for edge in delta.upserted_edges}
        self.nodes = {
            node_id: node for node_id, node in self.nodes.items()
            if node["repo"] != delta.repo_full_name or node_id in kept_nodes
        }
        self.edges = {
            key: edge for key, edge in self.edges.items()
            if edge["repo"] != delta.repo_full_name or (
                key in kept_edges and edge["source"] in self.nodes and edge["target"] in self.nodes
            )
        }
        await self.apply(delta, progress)
        if progress is not None:
            progress.start(IndexStage.CLEANING)  # the same steps as the database store reports

    async def delete_repository(self, repo_full_name: str) -> None:
        removed = {node_id for node_id, node in self.nodes.items() if node["repo"] == repo_full_name}
        self.nodes = {node_id: node for node_id, node in self.nodes.items() if node_id not in removed}
        self.edges = {
            key: edge for key, edge in self.edges.items()
            if edge["source"] not in removed and edge["target"] not in removed
        }

    async def module_view(self, repo_full_name: str) -> dict:
        modules = {
            node_id: node for node_id, node in self.nodes.items()
            if node["repo"] == repo_full_name
            and node["label"] == str(NodeLabel.MODULE)
            and node.get("depth", 1) == 1
        }
        nodes = [
            {
                "id": node["id"], "name": node["name"], "kind": node["kind"],
                "file_count": node.get("file_count", 0),
                "definition_count": node.get("definition_count", 0),
            }
            for node in sorted(modules.values(), key=lambda n: n["id"])
        ]
        edges = [
            {
                "source": edge["source"], "target": edge["target"],
                "type": _MODULE_EDGE_WIRE_NAMES[EdgeType(edge["type"])],
                "weight": edge.get("weight"),
            }
            for edge in sorted(self.edges.values(), key=lambda e: (e["source"], e["target"]))
            if EdgeType(edge["type"]) in _MODULE_EDGE_WIRE_NAMES
            and edge["source"] in modules and edge["target"] in modules
        ]
        return {"nodes": nodes, "edges": edges}

    async def node_ids(self, repo_full_name: str) -> set[str]:
        return {node_id for node_id, node in self.nodes.items() if node["repo"] == repo_full_name}

    async def purge_legacy_nodes(self, batch: int = 5_000) -> int:
        return 0  # an in-memory store never held the previous version

    async def backfill_search_properties(self, batch: int = 2_000) -> int:
        return 0  # nothing is stored for search; `search_text` scores nodes as it goes

    async def node_detail(self, repo_full_name: str, node_id: str) -> dict | None:
        node = self.nodes.get(node_id)
        if node is None or node["repo"] != repo_full_name:
            return None

        containment = {str(EdgeType.CONTAINS), str(EdgeType.DEFINES), str(EdgeType.HAS_MEMBER)}
        children = [
            {
                "id": child["id"], "name": child.get("name"),
                "kind": child.get("kind"), "path": child.get("path"),
            }
            for edge in self.edges.values()
            if edge["source"] == node_id and edge["type"] in containment
            for child in [self.nodes.get(edge["target"], {})]
            if child.get("id")
        ][:CHILDREN_LIMIT]

        properties = {
            key: value for key, value in node.items()
            if key not in ("id", "label", "repo", "version")
        }
        return {
            "id": node_id,
            "labels": [node["label"]],
            "properties": properties,
            "children": children,
        }

    async def linked_files(
        self, repo_full_name: str, paths: Sequence[str], *, limit: int = 200,
    ) -> dict[str, int]:
        owned: set[str] = set()
        frontier = {file_id(repo_full_name, path) for path in paths} & self.nodes.keys()
        for _ in range(OWN_CODE_DEPTH + 1):
            owned |= frontier
            frontier = {
                edge["target"] for edge in self.edges.values()
                if edge["source"] in frontier and edge["type"] in (EdgeType.DEFINES, EdgeType.HAS_MEMBER)
            } - owned

        reached: list[str] = []
        for edge in self.edges.values():
            source, target, kind = edge["source"], edge["target"], edge["type"]
            if kind in FILE_TIE_TYPES:
                if source in owned:
                    reached.append(target)
                if target in owned:
                    reached.append(source)
            elif kind == EdgeType.REQUESTS and source in owned:
                reached.append(target)
            elif kind == EdgeType.HANDLES and source in owned:
                reached += [
                    other["source"] for other in self.edges.values()
                    if other["type"] == EdgeType.REQUESTS and other["target"] == target
                ]

        ties: Counter[str] = Counter()
        for node_id in reached:
            node = self.nodes.get(node_id)
            if node is None or node.get("repo") != repo_full_name:
                continue
            path = node.get("path") if node["label"] == NodeLabel.FILE else node.get("file_path")
            if path and path not in paths:
                ties[path] += 1
        ordered = sorted(ties.items(), key=lambda item: (-item[1], item[0]))
        return dict(ordered[:min(limit, NEIGHBOUR_LIMIT)])

    async def existing_edges(
        self, repo_full_name: str, edges: Sequence[tuple[str, str, str]],
    ) -> set[tuple[str, str, str]]:
        stored = {
            (edge["source"], edge["type"], edge["target"])
            for edge in self.edges.values() if edge["repo"] == repo_full_name
        }
        return {edge for edge in edges if edge in stored}

    async def subtree(
        self, repo_full_name: str, root_ids: Sequence[str], *, limit: int = 100,
    ) -> list[dict]:
        wanted = {str(edge_type) for edge_type in CONTAINMENT_EDGE_TYPES}
        children: dict[str, list[str]] = {}
        for edge in self.edges.values():
            if edge["repo"] == repo_full_name and edge["type"] in wanted:
                children.setdefault(edge["source"], []).append(edge["target"])

        def row(node_id: str, parent: str | None, depth: int) -> dict:
            node = self.nodes[node_id]
            return {
                "id": node_id, "name": node.get("name"), "kind": node.get("kind"), "path": node.get("path"),
                "file_path": node.get("file_path"), "start_line": node.get("start_line"),
                "end_line": node.get("end_line"), "labels": [node["label"]], "parent": parent, "depth": depth,
            }

        frontier = sorted({root for root in root_ids if self.nodes.get(root, {}).get("repo") == repo_full_name})
        found = {root: row(root, None, 0) for root in frontier}
        for depth in range(1, SUBTREE_DEPTH + 1):
            next_frontier = []
            for parent in sorted(frontier):
                for child in sorted(children.get(parent, [])):
                    if child not in self.nodes or child in found:
                        continue
                    found[child] = row(child, parent, depth)
                    next_frontier.append(child)
            frontier = next_frontier
        ordered = sorted(found.values(), key=lambda row: (row["depth"], row["id"]))
        return ordered[:min(limit, SUBTREE_LIMIT)]

    async def neighbours(
        self,
        repo_full_name: str,
        node_id: str,
        *,
        direction: str = "both",
        edge_types: Sequence[str] | None = None,
        depth: int = 1,
        limit: int = 200,
    ) -> dict:
        validate_depth(depth)
        if direction not in ALLOWED_DIRECTIONS:
            raise ValueError(f"direction must be one of {ALLOWED_DIRECTIONS}")
        wanted = set(_validated_edge_types(edge_types) or ())

        start = self.nodes.get(node_id)
        if start is None or start["repo"] != repo_full_name:
            return {"nodes": [], "edges": []}

        reached = {node_id}
        collected: dict[tuple, dict] = {}
        frontier = {node_id}
        for _ in range(depth):
            next_frontier: set[str] = set()
            for edge in self.edges.values():
                if edge["repo"] != repo_full_name or (wanted and edge["type"] not in wanted):
                    continue
                for origin, other in (("source", "target"), ("target", "source")):
                    if edge[origin] not in frontier:
                        continue
                    if direction == "out" and origin != "source":
                        continue
                    if direction == "in" and origin != "target":
                        continue
                    collected[(edge["source"], edge["target"], edge["type"])] = edge
                    next_frontier.add(edge[other])
            frontier = next_frontier - reached
            reached |= next_frontier

        nodes = [
            {
                "id": self.nodes[found]["id"], "name": self.nodes[found].get("name"),
                "kind": self.nodes[found].get("kind"), "labels": [self.nodes[found]["label"]],
            }
            for found in sorted(reached)
            if found in self.nodes and found != node_id
        ][:min(limit, NEIGHBOUR_LIMIT)]
        kept = {node["id"] for node in nodes} | {node_id}
        edges = [
            {
                "source": edge["source"], "target": edge["target"], "type": edge["type"],
                "count": edge.get("count"), "weight": edge.get("weight"),
            }
            for key, edge in sorted(collected.items())
            if edge["source"] in kept and edge["target"] in kept
        ]
        return {"nodes": nodes, "edges": edges}

    async def follow(
        self,
        repo_full_name: str,
        node_ids: Sequence[str],
        *,
        out_types: Sequence[str] = (),
        in_types: Sequence[str] = (),
        per_node: int = 6,
        limit: int = 40,
    ) -> list[dict]:
        outward = set(_validated_edge_types(out_types) or ())
        inward = set(_validated_edge_types(in_types) or ())
        origins = set(node_ids)
        rows = []
        for edge in self.edges.values():
            if edge["repo"] != repo_full_name:
                continue
            for origin, other, wanted in (("source", "target", outward), ("target", "source", inward)):
                node = self.nodes.get(edge[other])
                if edge[origin] in origins and edge["type"] in wanted and node is not None:
                    rows.append({
                        "origin": edge[origin], "source": edge["source"], "target": edge["target"],
                        "type": edge["type"], "count": edge.get("count"),
                        "id": node["id"], "name": node.get("name"), "kind": node.get("kind"),
                        "path": node.get("path"), "file_path": node.get("file_path"),
                        "start_line": node.get("start_line"), "end_line": node.get("end_line"),
                        "signature": node.get("signature"), "docstring": node.get("docstring"),
                        "labels": [node["label"]],
                    })
        rows.sort(key=lambda row: (-(row["count"] or 1), row["id"]))
        return _followed(rows, per_node, min(limit, NEIGHBOUR_LIMIT))

    async def repo_map(
        self, repo_full_name: str, *, near: Sequence[str] = (), limit: int = 40,
    ) -> list[dict]:
        folders = tuple(f"{folder}/" for folder in near)
        files = [
            {
                "id": node["id"], "path": node.get("path"), "rank": node.get("rank") or 0,
                "key_symbols": list(node.get("key_symbols") or []),
            }
            for node in self.nodes.values()
            if node["repo"] == repo_full_name and node["label"] == str(NodeLabel.FILE)
        ]
        files.sort(key=lambda row: (not str(row["path"]).startswith(folders) if folders else True, -row["rank"], row["path"]))
        return files[:min(limit, SUBTREE_LIMIT)]

    async def search(self, repo_full_name: str, term: str, *, limit: int = 20) -> list[dict]:
        needle = term.lower()
        matches = [
            _search_row(node)
            for node in self.nodes.values()
            if node["repo"] == repo_full_name
            and node["label"] in (str(NodeLabel.SYMBOL), str(NodeLabel.FILE), str(NodeLabel.MODULE))
            and (needle in str(node.get("name") or "").lower() or needle in str(node.get("path") or "").lower())
        ]
        matches.sort(key=lambda row: (len(str(row["name"] or row["path"] or "")), row["id"]))
        return matches[:min(limit, SEARCH_LIMIT)]

    async def search_text(self, repo_full_name: str, words: Sequence[str], *, limit: int = 20) -> list[dict]:
        searchable = {str(label) for label in SEARCHABLE_LABELS}
        scored = [
            ({**_search_row(node), "score": score}, score)
            for node in self.nodes.values()
            if node["repo"] == repo_full_name and node["label"] in searchable
            and (score := text_score(node, words)) > 0
        ]
        scored.sort(key=lambda pair: (-pair[1], len(str(pair[0]["name"] or pair[0]["path"] or "")), pair[0]["id"]))
        return [row for row, _ in scored[:min(limit, SEARCH_LIMIT)]]

    async def view_children(
        self, repo_full_name: str, parent_ids: Sequence[str],
    ) -> dict[str, list[ViewNode]]:
        parents = list(dict.fromkeys(parent_ids))[:VIEW_PARENTS_LIMIT]
        wanted = {str(edge_type) for edge_type in CONTAINMENT_EDGE_TYPES}
        grouped: dict[str, list[ViewNode]] = {}

        for edge in sorted(self.edges.values(), key=lambda e: (e["source"], e["target"])):
            if edge["repo"] != repo_full_name or edge["type"] not in wanted:
                continue
            if edge["source"] not in parents:
                continue
            child = self.nodes.get(edge["target"])
            if child is None or child["repo"] != repo_full_name:
                continue
            siblings = grouped.setdefault(edge["source"], [])
            if len(siblings) >= CHILDREN_LIMIT:
                continue
            node = _view_node({
                **child,
                "label": child["label"],
                "child_count": self._degree(repo_full_name, child["id"], CONTAINMENT_EDGE_TYPES, outgoing=True),
                "degree": self._degree(repo_full_name, child["id"], VIEWABLE_EDGE_TYPES),
            })
            if node is not None:
                siblings.append(node)

        for siblings in grouped.values():
            siblings.sort(key=lambda node: (-node.degree, node.id))
        return grouped

    async def rollup_edges(
        self,
        repo_full_name: str,
        *,
        edge_types: Sequence[str],
        expanded_files: Sequence[str] = (),
        limit: int = VIEW_EDGE_LIMIT,
    ) -> list[RollupEdge]:
        types = set(_validated_edge_types(edge_types) or ())
        if not types:
            return []
        open_files = set(expanded_files)
        weights: dict[tuple[str, str, str, str, str], int] = {}

        for edge in self.edges.values():
            if edge["repo"] != repo_full_name or edge["type"] not in types:
                continue
            source = self.nodes.get(edge["source"])
            target = self.nodes.get(edge["target"])
            if source is None or target is None:
                continue
            source_id, source_label = self._fold(repo_full_name, source, open_files)
            target_id, target_label = self._fold(repo_full_name, target, open_files)
            key = (source_id, source_label, target_id, target_label, edge["type"])
            weight = edge.get("count") or edge.get("weight") or 1
            weights[key] = weights.get(key, 0) + int(weight)

        rows = [
            {
                "source": source, "source_label": source_label,
                "target": target, "target_label": target_label,
                "type": edge_type, "weight": weight,
            }
            for (source, source_label, target, target_label, edge_type), weight
            in sorted(weights.items())
        ][:min(limit, VIEW_EDGE_LIMIT)]
        return _rollup_edges_from_rows(rows)

    def _degree(
        self, repo_full_name: str, node_id: str, edge_types, *, outgoing: bool = False,
    ) -> int:
        """How many edges of these types touch a node, in one or both directions."""
        wanted = {str(edge_type) for edge_type in edge_types}
        ends = ("source",) if outgoing else ("source", "target")
        return sum(
            1 for edge in self.edges.values()
            if edge["repo"] == repo_full_name
            and edge["type"] in wanted
            and any(edge[end] == node_id for end in ends)
        )

    @staticmethod
    def _fold(
        repo_full_name: str, node: dict, open_files: set[str],
    ) -> tuple[str, str]:
        """Mirror of the Neo4j CASE: a symbol becomes its file unless it is open."""
        file_path = node.get("file_path")
        if (
            node["label"] == str(NodeLabel.SYMBOL)
            and file_path
            and file_path not in open_files
        ):
            return f"{repo_full_name}:{file_path}", str(NodeLabel.FILE)
        return node["id"], node["label"]

    async def counts(self, repo_full_name: str) -> dict:
        nodes_by_label: dict[str, int] = {}
        for node in self.nodes.values():
            if node["repo"] == repo_full_name:
                nodes_by_label[node["label"]] = nodes_by_label.get(node["label"], 0) + 1
        edges_by_type: dict[str, int] = {}
        for edge in self.edges.values():
            if edge["repo"] == repo_full_name:
                edges_by_type[edge["type"]] = edges_by_type.get(edge["type"], 0) + 1
        return {
            "nodes_by_label": dict(sorted(nodes_by_label.items())),
            "edges_by_type": dict(sorted(edges_by_type.items())),
        }


_store: Any | None = None


def get_knowledge_graph_store():
    global _store
    if _store is None:
        _store = Neo4jKnowledgeGraphStore()
    return _store


def use_knowledge_graph_store(store) -> None:
    """Inject a store; tests use the in-memory implementation here."""
    global _store
    _store = store


__all__ = [
    "BASE_LABEL",
    "EXTERNAL_MODULE",
    "InMemoryKnowledgeGraphStore",
    "Neo4jKnowledgeGraphStore",
    "get_knowledge_graph_store",
    "use_knowledge_graph_store",
]
