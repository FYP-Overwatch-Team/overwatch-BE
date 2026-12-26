"""Ports: what the pipeline needs from the outside world.

Declared here, in the domain, and implemented in app/services — so the
dependency points inward. The pipeline can be exercised end to end against
in-memory fakes, and swapping Mongo for something else touches one adapter.
"""

from collections.abc import Sequence
from typing import Protocol

from app.knowledge_graph.build.model import GraphDelta
from app.knowledge_graph.facts import FileFacts
from app.knowledge_graph.progress import IndexProgress
from app.knowledge_graph.view.model import RollupEdge, ViewNode


class FactsStore(Protocol):
    """Per-file extraction results, keyed by repository and path.

    This is a cache with a purpose: it is what makes an incremental sync cheap
    (only changed files are re-extracted) and what lets the linker re-run over
    a whole repository without touching the filesystem.

    Every method is scoped by `repo_full_name`. Nothing here may read or write
    across repositories.
    """

    async def fingerprints(self, repo_full_name: str) -> dict[str, str]:
        """Map of path -> content hash for facts that are still usable.

        Entries written by an older parser version are omitted, so a parser
        change re-extracts rather than mixing old and new facts.
        """

    async def load_all(self, repo_full_name: str) -> dict[str, FileFacts]:
        """Every stored fact for a repository, keyed by path."""

    async def save_many(self, repo_full_name: str, facts: Sequence[FileFacts]) -> None:
        """Insert or replace facts for the given files."""

    async def delete_paths(self, repo_full_name: str, paths: Sequence[str]) -> None:
        """Forget files that no longer exist in the repository."""

    async def replace_all(self, repo_full_name: str, facts: Sequence[FileFacts]) -> None:
        """Swap in a complete set of facts, dropping anything not included."""

    async def delete_repo(self, repo_full_name: str) -> None:
        """Remove everything for a repository, e.g. when it is disconnected."""


class KnowledgeGraphStore(Protocol):
    """The graph itself: nodes, edges, and the queries the API serves from.

    Implementations make the stored graph match a `GraphDelta`. They own the
    query language; the pipeline only hands them data. As with facts, every
    operation is scoped to one repository.
    """

    async def ensure_schema(self) -> None:
        """Create constraints and indexes. Idempotent; safe on every boot."""

    async def apply(self, delta: GraphDelta, progress: IndexProgress | None = None) -> None:
        """Write upserts and deletions for one repository."""

    async def replace(self, delta: GraphDelta, progress: IndexProgress | None = None) -> None:
        """Make the repository's graph exactly the delta's upserts. What isn't in it is removed only
        after everything in it is written, so a replace that stops part way leaves the old graph whole."""

    async def delete_repository(self, repo_full_name: str) -> None:
        """Remove a repository's graph entirely."""

    async def module_view(self, repo_full_name: str) -> dict:
        """The module-level nodes and edges the dashboard renders."""

    async def view_children(
        self, repo_full_name: str, parent_ids: Sequence[str],
    ) -> dict[str, list[ViewNode]]:
        """What each of these nodes directly contains, capped per parent."""

    async def rollup_edges(
        self,
        repo_full_name: str,
        *,
        edge_types: Sequence[str],
        expanded_files: Sequence[str] = (),
        limit: int = 20_000,
    ) -> list[RollupEdge]:
        """Relationships of these types, with symbols folded into closed files."""

    async def node_ids(self, repo_full_name: str) -> set[str]:
        """Every node id stored for a repository."""

    async def node_detail(self, repo_full_name: str, node_id: str) -> dict | None:
        """One node and what it contains, or None if it is not in this repository."""

    async def subtree(
        self, repo_full_name: str, root_ids: Sequence[str], *, limit: int = 100,
    ) -> list[dict]:
        """These nodes (depth 0) and what they contain a few levels down, shallowest first; one query."""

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
        """What a node references and what references it."""

    async def linked_files(
        self, repo_full_name: str, paths: Sequence[str], *, limit: int = 200,
    ) -> dict[str, int]:
        """Other files tied to these by code, each with how many ties, most first.

        A tie is an import either way, a call, render, extend or implement between code in
        the two files, or an HTTP route one file serves and the other requests.
        """

    async def existing_edges(
        self, repo_full_name: str, edges: Sequence[tuple[str, str, str]],
    ) -> set[tuple[str, str, str]]:
        """Which of these `(source id, edge type, target id)` edges the repository's graph has."""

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
        """One hop from each node: along `out_types` edges it starts, back along `in_types` edges that end at it.

        Each row is `origin` (the node followed from), the edge (`source`, `target`,
        `type`, `count`) and the node reached, with what's needed to read its code.
        The most used edges come first, at most `per_node` from each node.
        """

    async def repo_map(
        self, repo_full_name: str, *, near: Sequence[str] = (), limit: int = 40,
    ) -> list[dict]:
        """Files as `id`, `path`, `rank`, `key_symbols`: those under the `near` folders first, then the most used."""

    async def search(
        self, repo_full_name: str, term: str, *, limit: int = 20,
    ) -> list[dict]:
        """Folders, files and symbols whose name (or a folder's or file's path) matches."""

    async def search_text(
        self, repo_full_name: str, words: Sequence[str], *, limit: int = 20,
    ) -> list[dict]:
        """Folders, files and symbols matching any of `words`, best first by keyword relevance (BM25).

        Rows as `search` returns them, plus `score`.
        """

    async def backfill_search_properties(self, batch: int = 2_000) -> int:
        """Give nodes stored before keyword search what it needs; how many were updated."""

    async def counts(self, repo_full_name: str) -> dict:
        """Live node and edge counts, by label and type."""

    async def purge_legacy_nodes(self, batch: int = 5_000) -> int:
        """Remove nodes written by a superseded version of the graph."""
