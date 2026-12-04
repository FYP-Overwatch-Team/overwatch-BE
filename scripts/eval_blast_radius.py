"""Offline eval of blast radius on any local git repository; not part of the test suite.

Replays the repository's history in time order (see `app/blast_radius/replay.py`), then
scores each ranking on the newest commits: of the files a commit really changed alongside
one, how many were in the top 10 suggested. Everything runs in memory: no database, no
network and no model calls, and nothing is written. Code likeness is left out, since it
would need the embedding API.

    uv run python scripts/eval_blast_radius.py .                 # this repository
    uv run python scripts/eval_blast_radius.py ../other-repo --test-share 0.3
"""

import argparse
import asyncio
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.blast_radius import evaluation, history, shortlist  # noqa: E402
from app.blast_radius.replay import replay  # noqa: E402
from app.db.knowledge_graph_store import InMemoryKnowledgeGraphStore, use_knowledge_graph_store  # noqa: E402
from app.knowledge_graph.pipeline import IndexingPipeline  # noqa: E402
from app.services.facts_repository import InMemoryFactsStore  # noqa: E402

REPO = "eval/repo"


async def main(args) -> None:
    root = Path(args.repo).resolve()
    started = time.perf_counter()

    commits = history.parse_log(_git(root, "log", "--no-merges", "--raw", "--no-renames", "--no-abbrev", "-z",
                                     f"--max-count={args.max_commits}", "--format=%x01%H %ct %P", "HEAD"))
    graph = InMemoryKnowledgeGraphStore()
    use_knowledge_graph_store(graph)
    await IndexingPipeline(InMemoryFactsStore(), graph).index(REPO, root, "HEAD", full=True)
    paths = {path for commit in commits for path in commit.paths}
    code_map = {path: await shortlist.code_map(REPO, path) for path in sorted(paths)}

    replayed = replay(commits, code_map=code_map, similar={}, max_files=args.max_files, warmup=args.warmup)
    train, test = evaluation.split_by_time(replayed.questions, test_share=args.test_share)
    test_commits = len({question.commit_index for question in test})
    print(f"{root.name}: {replayed.commits} commits replayed, {len(replayed.questions)} questions; "
          f"testing on the newest {test_commits} commits ({len(test)} questions), "
          f"{len(train)} older questions to learn from")
    in_shortlist = sum(sum(q.labels) for q in test) / max(sum(len(q.actual) for q in test), 1)
    print(f"  co-changed files the shortlist held: {in_shortlist:.0%}")
    for name, order in evaluation.BASELINES.items():
        print(f"  {name:14s} recall@{evaluation.TOP}: {evaluation.recall_at(test, order):.1%}")
    print(f"  ({time.perf_counter() - started:.1f}s)")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


if __name__ == "__main__":  # the indexer's worker processes import this file again
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo", help="path to a local git repository")
    parser.add_argument("--test-share", type=float, default=0.2, help="newest share of commits to test on")
    parser.add_argument("--max-commits", type=int, default=3000)
    parser.add_argument("--max-files", type=int, default=50, help="commits touching more files are skipped")
    parser.add_argument("--warmup", type=int, default=0, help="commits counted before questions are asked")
    asyncio.run(main(parser.parse_args()))
