from datetime import datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

#: about two hours of speech; read whole, so a longer one is refused rather than cut without saying so
MAX_TEXT_CHARS = 120_000


class ShareMeeting(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    held_at: AwareDatetime
    #: a transcript or notes, as the notetaker exports them
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    external_url: str | None = Field(default=None, max_length=2000, pattern=r"^https?://")


class MeetingSummary(BaseModel):
    id: str
    title: str
    held_at: datetime
    #: where the text came from; `native` when it was pasted here
    source: str
    external_url: str | None
    shared_by: str
    created_at: datetime


class Meeting(MeetingSummary):
    text: str
