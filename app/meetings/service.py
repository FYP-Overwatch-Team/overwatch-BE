"""Meetings a member shared with the workspace: a transcript or notes that decisions can quote.

Only what someone shares is stored, and every member of the workspace can then read it. A transcript is
never edited here. Whoever shared it (or an admin) can take it back: its text goes, and decisions
quoting it keep their quotes but show the source as gone.
"""

import uuid

from app.core.constants import NATIVE_SOURCE, Role
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.time import utcnow
from app.db import mongo
from app.meetings.schemas import ShareMeeting
from app.workspaces.service import rank


def _to_meeting(doc: dict) -> dict:
    return {**doc, "id": doc["_id"]}


async def share(member: dict, body: ShareMeeting) -> dict:
    doc = {
        "_id": uuid.uuid4().hex, "workspace_id": member["workspace_id"], "source": NATIVE_SOURCE, **body.model_dump(),
        "shared_by": member["user_id"], "created_at": utcnow(),
    }
    await mongo.meetings().insert_one(doc)
    return await get(member["workspace_id"], doc["_id"])


async def list_meetings(workspace_id: str, *, offset: int, limit: int) -> tuple[list[dict], int]:
    """The latest meeting first, without their text."""
    query = {"workspace_id": workspace_id}
    cursor = mongo.meetings().find(query, {"text": 0}).sort([("held_at", -1), ("_id", 1)]).skip(offset).limit(limit)
    return [_to_meeting(doc) async for doc in cursor], await mongo.meetings().count_documents(query)


async def get(workspace_id: str, meeting_id: str) -> dict:
    doc = await mongo.meetings().find_one({"_id": meeting_id, "workspace_id": workspace_id})
    if doc is None:
        raise NotFoundError("meeting not found", error_code="meeting_not_found")
    return _to_meeting(doc)


async def remove(member: dict, meeting_id: str) -> None:
    meeting = await get(member["workspace_id"], meeting_id)
    if meeting["shared_by"] != member["user_id"] and rank(member["role"]) < rank(Role.ADMIN):
        raise ForbiddenError("only whoever shared a meeting, or an admin, can remove it", error_code="not_meeting_owner")
    await mongo.meetings().delete_one({"_id": meeting_id, "workspace_id": member["workspace_id"]})
