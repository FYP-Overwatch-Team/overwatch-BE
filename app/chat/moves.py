"""Tickets the AI chat moves between columns (`chat_moves`): one record per answer, listing each ticket.

The model only names the tickets and where they go (`query.workspace_tools`). They move at once when the
member clearly ordered it (`chat.orders`), otherwise once they approve. Either way it's the board's own move,
made as that member, so workflow rules and the tracker apply as they do on the board. Each ticket keeps its own
outcome, so one the tracker refuses doesn't stop the rest and can be tried again. A ticket someone moved
meanwhile is left where they put it.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Collection
from datetime import timedelta

import structlog
from pymongo import ReturnDocument

from app.chat.proposals import EXPIRY
from app.chat.repository import RETENTION
from app.core.constants import MoveState, ProposalStatus
from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.core.time import utcnow
from app.db import mongo
from app.work_items import service as work_items
from app.work_items.schemas import MoveWorkItem

logger = structlog.get_logger("app.chat")

#: tickets moved at the same time; each may take a few calls to the tracker
AT_ONCE = 5
#: a run still marked as going after this died with its server, so what it didn't reach can be tried again
STUCK_AFTER = timedelta(minutes=5)
RETRYABLE = (MoveState.PENDING, MoveState.FAILED)
CHANGED_SINCE = "Someone moved it since, so it was left where it is."
FAILED = "It couldn't be moved. Try again in a moment."


def to_moves(doc: dict) -> dict:
    now, status = utcnow(), doc["status"]
    if status == ProposalStatus.PENDING and doc["expires_at"] <= now:
        status = ProposalStatus.EXPIRED
    elif status == ProposalStatus.APPLYING and doc["started_at"] <= now - STUCK_AFTER:
        status = ProposalStatus.APPLIED
    return {**doc, "id": doc["_id"], "status": status}


async def save(member: dict, conversation_id: str, message_id: str, items: list[dict]) -> dict | None:
    """Store what an answer would move, as `{item_id, key, title, href, before, target, from, to}` each."""
    if not items:
        return None
    now = utcnow()
    doc = {
        "_id": uuid.uuid4().hex, "workspace_id": member["workspace_id"], "user_id": member["user_id"],
        "conversation_id": conversation_id, "message_id": message_id,
        "items": [{**item, "after": None, "state": MoveState.PENDING, "error": None} for item in items],
        "status": ProposalStatus.PENDING, "started_at": None,
        "created_at": now, "expires_at": now + EXPIRY, "purge_at": now + RETENTION,
    }
    await mongo.chat_moves().insert_one(doc)
    return to_moves(doc)


async def by_message(member: dict, conversation_id: str) -> dict[str, dict]:
    """A conversation's moves, by the answer that made them."""
    cursor = mongo.chat_moves().find(
        {"workspace_id": member["workspace_id"], "user_id": member["user_id"], "conversation_id": conversation_id},
    )
    return {doc["message_id"]: to_moves(doc) async for doc in cursor}


async def apply(member: dict, moves_id: str, item_ids: Collection[str]) -> dict:
    """Move these tickets, the rest being left out; run again, it retries those that failed."""
    now = utcnow()
    doc = await _claim(member, moves_id, [
        {"status": ProposalStatus.PENDING, "expires_at": {"$gt": now}},
        {"status": ProposalStatus.APPLIED},
    ])
    items = [item for item in doc["items"] if item["state"] in RETRYABLE]
    for item in items:
        if item["item_id"] not in item_ids and item["state"] == MoveState.PENDING:
            await _set(doc, item, state=MoveState.LEFT_OUT)
    return await _run(doc, [item for item in items if item["item_id"] in item_ids], lambda item: _move(member, item))


async def undo(member: dict, moves_id: str) -> dict:
    """Put the tickets that moved back where they were; one the tracker won't move back stays, saying why."""
    doc = await _claim(member, moves_id, [{"status": ProposalStatus.APPLIED}])
    moved = [item for item in doc["items"] if item["state"] == MoveState.MOVED]
    return await _run(doc, moved, lambda item: _move_back(member, item))


async def cancel(member: dict, moves_id: str) -> dict:
    owned = _owned(member, moves_id)
    doc = await mongo.chat_moves().find_one_and_update(
        {**owned, "status": ProposalStatus.PENDING}, {"$set": {"status": ProposalStatus.CANCELLED}},
        return_document=ReturnDocument.AFTER,
    )
    if doc is None:
        raise await _refusal(owned)
    return to_moves(doc)


async def _claim(member: dict, moves_id: str, allowed: list[dict]) -> dict:
    """Take the moves for one run in a single update, so two clicks never run them twice."""
    owned, now = _owned(member, moves_id), utcnow()
    doc = await mongo.chat_moves().find_one_and_update(
        {**owned, "$or": [*allowed, {"status": ProposalStatus.APPLYING, "started_at": {"$lte": now - STUCK_AFTER}}]},
        {"$set": {"status": ProposalStatus.APPLYING, "started_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    if doc is None:
        raise await _refusal(owned)
    return doc


async def _run(doc: dict, items: list[dict], change: Callable[[dict], Awaitable[dict]]) -> dict:
    """Make each change, keeping its outcome as it lands; one that fails keeps its state and says why."""
    room = asyncio.Semaphore(AT_ONCE)

    async def one(item: dict) -> None:
        async with room:
            try:
                outcome = await change(item)
            except AppError as exc:
                outcome = {"error": exc.message}
            except Exception:
                logger.exception("chat_move_failed", item_id=item["item_id"])
                outcome = {"error": FAILED}
            if "error" in outcome and item["state"] == MoveState.PENDING:
                outcome["state"] = MoveState.FAILED
            await _set(doc, item, **{"error": None, **outcome})

    try:
        await asyncio.gather(*(one(item) for item in items))
    finally:
        done = await mongo.chat_moves().find_one_and_update(
            {"_id": doc["_id"]}, {"$set": {"status": ProposalStatus.APPLIED}}, return_document=ReturnDocument.AFTER,
        )
    return to_moves(done)


async def _move(member: dict, item: dict) -> dict:
    now = work_items.position(await work_items.get_visible(member["workspace_id"], item["item_id"]))
    if now != item["before"]:
        return {"error": CHANGED_SINCE}
    moved = await work_items.move(member, item["item_id"], MoveWorkItem(**item["target"]))
    # the tracker decides the status it lands in, so what's shown is where it is now
    return {"state": MoveState.MOVED, "after": work_items.position(moved), "to": moved.get("status") or item["to"]}


async def _move_back(member: dict, item: dict) -> dict:
    now = work_items.position(await work_items.get_visible(member["workspace_id"], item["item_id"]))
    if now != item["after"]:
        return {"error": CHANGED_SINCE}
    await work_items.move(member, item["item_id"], MoveWorkItem(**item["before"]))
    return {"state": MoveState.UNDONE}


async def _set(doc: dict, item: dict, **fields) -> None:
    await mongo.chat_moves().update_one(
        {"_id": doc["_id"], "items.item_id": item["item_id"]},
        {"$set": {f"items.$.{name}": value for name, value in fields.items()}},
    )


def _owned(member: dict, moves_id: str) -> dict:
    return {"_id": moves_id, "workspace_id": member["workspace_id"], "user_id": member["user_id"]}


async def _refusal(owned: dict) -> AppError:
    """Why these can't be taken; someone else's are simply not found."""
    doc = await mongo.chat_moves().find_one(owned)
    if doc is None:
        return NotFoundError("moves not found", error_code="moves_not_found")
    return ConflictError(f"These moves are {to_moves(doc)['status']}", error_code="moves_not_pending")
