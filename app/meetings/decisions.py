"""Finding decisions in a shared meeting.

The read is the Decisions suggest flow (`app.decisions.suggest`), with a prompt for meetings: what it
finds is saved as `proposed`, quotes checked word for word, exactly as for a ticket. An important
question the meeting raised but didn't settle becomes an open decision, owned by whoever asked for
the read, so it waits for them in Needs you.
"""

from pathlib import Path

from app.core.constants import DecisionOrigin, DecisionStatus, EvidenceKind
from app.decisions import quotes, service as decisions, suggest
from app.decisions.schemas import CreateDecision, NewEvidence
from app.decisions.suggest import Reply
from app.meetings import service
from app.meetings.schemas import MAX_TEXT_CHARS

MEETING_PROMPT = (Path(__file__).parent.parent / "decisions" / "prompts" / "meeting.md").read_text(encoding="utf-8")
MAX_QUESTIONS = 3
TITLE_CHARS = 200


async def find(member: dict, meeting_id: str) -> list[dict]:
    """The decisions drafted from a meeting, then its open questions; nothing found in it before comes back again."""
    await service.get(member["workspace_id"], meeting_id)
    asked: list[dict] = []

    async def keep_questions(reply: Reply, text: str) -> None:
        asked.extend(await _keep_questions(member, meeting_id, reply, text))

    drafted = await suggest.suggest(
        member, EvidenceKind.MEETING, meeting_id, system=MEETING_PROMPT, max_chars=MAX_TEXT_CHARS, on_reply=keep_questions,
    )
    return drafted + asked


async def _keep_questions(member: dict, meeting_id: str, reply: Reply, text: str) -> list[dict]:
    # includes the decisions just drafted: a passage that settles something isn't also a question
    known = await suggest.known_quotes(member["workspace_id"], [meeting_id])
    kept = []
    for found in reply.questions[:MAX_QUESTIONS]:
        question = found.question.strip()
        mark = (meeting_id, quotes.fingerprint(found.quote))
        # a passage the meeting doesn't contain is made up
        if not question or mark in known or not quotes.contains(text, found.quote):
            continue
        known.add(mark)
        kept.append(await decisions.create(member, CreateDecision(
            title=question[:TITLE_CHARS], statement=question, status=DecisionStatus.OPEN, owner_id=member["user_id"],
            evidence=[NewEvidence(kind=EvidenceKind.MEETING, ref_id=meeting_id, quote=found.quote)],
        ), DecisionOrigin.SUGGESTED))
    return kept
