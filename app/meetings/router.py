from fastapi import Depends, Query

from app.api.deps import workspace_member
from app.core.responses import WithMeta, api_router
from app.decisions.schemas import Decision
from app.meetings import decisions, service
from app.meetings.schemas import Meeting, MeetingSummary, ShareMeeting

router = api_router(prefix="/meetings", tags=["meetings"])


@router.get("")
async def list_meetings(
    offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200), member: dict = Depends(workspace_member()),
) -> WithMeta[list[MeetingSummary]]:
    meetings, total = await service.list_meetings(member["workspace_id"], offset=offset, limit=limit)
    return WithMeta(meetings, {"total": total, "offset": offset, "limit": limit})


@router.post("", status_code=201)
async def share_meeting(body: ShareMeeting, member: dict = Depends(workspace_member())) -> Meeting:
    """Share a meeting's transcript or notes; every member of the workspace can read it from then on."""
    return await service.share(member, body)


@router.get("/{meeting_id}")
async def get_meeting(meeting_id: str, member: dict = Depends(workspace_member())) -> Meeting:
    return await service.get(member["workspace_id"], meeting_id)


@router.post("/{meeting_id}/decisions", status_code=201)
async def find_decisions(meeting_id: str, member: dict = Depends(workspace_member())) -> list[Decision]:
    """Ask the AI to draft the decisions a meeting reached, as proposals to review, and the questions it left open."""
    return await decisions.find(member, meeting_id)


@router.delete("/{meeting_id}")
async def remove_meeting(meeting_id: str, member: dict = Depends(workspace_member())) -> None:
    """Take a shared meeting back; decisions quoting it keep their quotes, with the source shown as gone."""
    await service.remove(member, meeting_id)
