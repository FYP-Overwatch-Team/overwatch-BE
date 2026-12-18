from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.core.constants import AccessStatus, IndexStage, JobStatus, SlowService
from app.core.repo_identity import REPO_FULL_NAME_PATTERN


class ConnectRepoRequest(BaseModel):
    # validated at the edge too: it ends up in a filesystem path and a GitHub URL
    repo_full_name: str = Field(pattern=REPO_FULL_NAME_PATTERN, max_length=140)


class Installation(BaseModel):
    id: int
    account_login: str
    account_type: str
    repository_selection: str | None


class Installations(BaseModel):
    install_url: str
    installations: list[Installation]


class AvailableRepo(BaseModel):
    """A repo the user can see through one of their installations."""

    id: int
    full_name: str
    private: bool
    default_branch: str | None
    installation_id: int
    connected: bool


class IndexProgress(BaseModel):
    """How far a running index has got. Only while one is running."""

    stage: IndexStage | None = None  # None for the moment between starting and the first heartbeat
    done: int = 0
    total: int | None = None  # None when the step has no count, like downloading
    slow: SlowService | None = None  # an outside service taking longer than usual
    elapsed_seconds: int = 0
    cancel_requested: bool = False


class ConnectedRepo(BaseModel):
    repo_full_name: str
    default_branch: str
    access_status: AccessStatus = AccessStatus.ACTIVE
    parse_status: JobStatus
    parse_error: str | None = None
    indexed_at: datetime | None = None
    graph_stats: dict[str, Any] | None = None
    progress: IndexProgress | None = None
    # the last index was cancelled: the graph is the one from before it (or there's none, on a first index)
    index_cancelled: bool = False


class WebhookResult(BaseModel):
    outcome: str  # accepted | ignored | duplicate_ignored
    repos: int | None = None
    event: str | None = None
