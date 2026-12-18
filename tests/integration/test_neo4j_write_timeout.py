"""Graph writes are bounded by the database itself, so a write can't wait on another's locks forever.

This morning's failure on a flaky connection: a write cut off mid-way kept its locks on the server,
and the driver's retry waited behind them with no end. The server ends a write that overruns
`NEO4J_WRITE_TIMEOUT_SECONDS`, the cut-off one included, which frees the locks.

Needs a real Neo4j (`docker compose up -d neo4j`); skipped without one.
"""

import os
import time

import pytest
from neo4j import AsyncGraphDatabase
from neo4j.exceptions import Neo4jError

from app.core.config import get_settings
from app.db.neo4j_client import Neo4jStore
from app.workers import jobs

NODE = "write-timeout-test"


def _connection() -> tuple[str, tuple[str, str]]:
    uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
    return uri, (os.getenv("NEO4J_USER", "neo4j"), os.getenv("NEO4J_PASSWORD", "localdevpassword"))


@pytest.fixture
async def store(monkeypatch):
    monkeypatch.setenv("NEO4J_WRITE_TIMEOUT_SECONDS", "1")
    get_settings.cache_clear()
    uri, (user, password) = _connection()
    store = Neo4jStore(uri=uri, user=user, password=password)
    try:
        await store.run("RETURN 1")
    except Exception as exc:
        await store.close()
        pytest.skip(f"Neo4j unavailable: {type(exc).__name__}")
    await store.run("MERGE (n:WriteTimeoutTest {id: $id})", id=NODE)
    yield store
    await store.run("MATCH (n:WriteTimeoutTest) DELETE n")
    await store.close()
    get_settings.cache_clear()


async def test_a_write_stuck_behind_another_writes_locks_gives_up_at_the_limit(store):
    uri, auth = _connection()
    # another transaction takes the node's lock and sits on it, as a cut-off write does on the server
    driver = AsyncGraphDatabase.driver(uri, auth=auth)
    session = driver.session()
    holder = await session.begin_transaction()
    await holder.run("MATCH (n:WriteTimeoutTest {id: $id}) SET n.held = true", id=NODE)
    try:
        began = time.monotonic()
        with pytest.raises(Neo4jError) as raised:
            await store.run_write([("MATCH (n:WriteTimeoutTest {id: $id}) SET n.waited = true", {"id": NODE})])
        waited = time.monotonic() - began
    finally:
        await holder.rollback()
        await session.close()
        await driver.close()

    # a write ended by its limit while it waited on a lock is reported as the lock wait stopping
    assert any(word in (raised.value.code or "") for word in jobs.GRAPH_WRITE_ENDED)
    assert waited < 15  # ended by the limit (1 s, plus the server's check interval), not left waiting
