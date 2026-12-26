"""Values stored in Mongo and returned by the API, named once.

StrEnum members are plain strings, so they compare equal to, and are stored as, their values.
"""

from enum import IntEnum, StrEnum


class Role(StrEnum):
    """A workspace member's role, lowest first: the order is the rank."""

    MEMBER = "member"
    ADMIN = "admin"
    OWNER = "owner"


class Provider(StrEnum):
    GITHUB = "github"
    JIRA = "jira"
    CONFLUENCE = "confluence"
    SLACK = "slack"


class CredentialGroup(StrEnum):
    """Providers that share one OAuth app and one token: one consent covers every product in the group."""

    ATLASSIAN = "atlassian"


class ConnectorCategory(StrEnum):
    """What a connector brings in: tracker tickets into `work_items`, pages into `documents`, or chat it listens to.

    Chat isn't mirrored or polled: the provider pushes messages as they're posted.
    """

    WORK_ITEMS = "work_items"
    DOCUMENTS = "documents"
    CHAT = "chat"


# `work_items.source` for items created in Overwatch; tracker items carry their provider
NATIVE_SOURCE = "native"
# what a decision's short id starts with: D-1, D-2... per workspace
DECISION_KEY_PREFIX = "D-"


class AuthBackendName(StrEnum):
    """How a connection's requests are authenticated."""

    NATIVE_OAUTH = "native_oauth"


class ConnectionStatus(StrEnum):
    """An OAuth token's or a tracker connection's state."""

    ACTIVE = "active"
    NEEDS_REAUTH = "needs_reauth"
    DISCONNECTED = "disconnected"


class AccessStatus(StrEnum):
    """Whether the GitHub App can still read a connected repo."""

    ACTIVE = "active"
    REVOKED = "revoked"
    NEEDS_INSTALL = "needs_install"


class JobStatus(StrEnum):
    """A background job's state: repo indexing (`parse_status`) or a tracker sync (`sync_status`)."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"


class CoChangeStatus(StrEnum):
    """Where a repo's co-change counts stand; `counting` left behind by a crash means they can't be trusted."""

    COUNTING = "counting"
    READY = "ready"


class BlastRadiusMethod(StrEnum):
    """How a blast radius was ordered: a plain rule, or (once a repo has enough history) a model trained on it."""

    RULES = "rules"
    MODEL = "model"


class RankingModelStatus(StrEnum):
    """A repo's trained ranking model: used, or kept on record but not used because the rules did as well."""

    ACTIVE = "active"
    REJECTED = "rejected"


class IndexStage(StrEnum):
    """The step a running repository index is on, shown to members while it runs."""

    DOWNLOADING = "downloading"  # cloning or fetching the code from GitHub
    READING = "reading"  # parsing the files
    SAVING = "saving"  # writing the graph
    CLEANING = "cleaning"  # removing what a full rebuild no longer has
    EMBEDDING = "embedding"  # making the code findable by meaning
    HISTORY = "history"  # counting which files changed together (blast radius)
    TRAINING = "training"  # training the repo's blast-radius model, when it's due


class SlowService(StrEnum):
    """An outside service a running index is waiting on for longer than usual."""

    GITHUB = "github"
    GRAPH_DATABASE = "graph_database"
    EMBEDDINGS = "embeddings"


class StatusCategory(StrEnum):
    """A board column."""

    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"


class DocumentKind(StrEnum):
    """A docs tree node: folders hold other nodes, pages hold content (and may hold child pages)."""

    FOLDER = "folder"
    PAGE = "page"


class DocPushState(StrEnum):
    """Where a mirrored page's local edits are on their way back to the source."""

    NONE = "none"
    PENDING = "pending"
    PUSHING = "pushing"
    # the source changed too: its version is shown, the local edit kept for the user to resolve
    CONFLICT = "conflict"


class BoardKind(StrEnum):
    """`scrum` boards plan work in sprints; `kanban` boards are a continuous flow."""

    SCRUM = "scrum"
    KANBAN = "kanban"


class ColumnMode(StrEnum):
    """A board's columns: the three status categories, or the tracker's own columns."""

    DEFAULT = "default"
    TRACKER = "tracker"


class ColumnPrompt(StrEnum):
    """Whether the board asks an admin to import the tracker's columns."""

    NONE = "none"
    PENDING = "pending"
    DISMISSED = "dismissed"


class SprintState(StrEnum):
    FUTURE = "future"
    ACTIVE = "active"
    CLOSED = "closed"


class ColumnColor(StrEnum):
    """A board column's color, chosen on the board; none means the default for its name and category."""

    GRAY = "gray"
    BLUE = "blue"
    GREEN = "green"
    RED = "red"
    AMBER = "amber"
    PURPLE = "purple"
    ORANGE = "orange"
    SLATE = "slate"


class WorkItemIcon(StrEnum):
    """The icons a work item type can have (Phosphor icon names, drawn by the frontend)."""

    CHECK_SQUARE = "CheckSquare"
    BUG = "Bug"
    FLASK = "Flask"
    BOOKMARK = "BookmarkSimple"
    LIGHTNING = "Lightning"
    TREE = "TreeStructure"
    STAR = "Star"
    FLAG = "Flag"
    WRENCH = "Wrench"
    ROCKET = "Rocket"
    LIGHTBULB = "Lightbulb"
    SHIELD = "ShieldCheck"
    GEAR = "Gear"
    PAINT_BRUSH = "PaintBrush"
    FILE = "FileText"
    MEGAPHONE = "Megaphone"
    QUESTION = "Question"
    TARGET = "Target"
    PUZZLE = "PuzzlePiece"
    CODE = "Code"
    CIRCLE = "Circle"


class ChallengePurpose(StrEnum):
    """What an emailed one-time code proves: a new account's address, the right to reset a password, or an address
    added to a signed-in account."""

    VERIFY_EMAIL = "verify_email"
    RESET_PASSWORD = "reset_password"
    ADD_EMAIL = "add_email"


class InviteKind(StrEnum):
    """Who may accept an invite: anyone with the link, one GitHub account, or one email address."""

    LINK = "link"
    GITHUB = "github"
    EMAIL = "email"


class AuthErrorCode(StrEnum):
    """Error codes of the email and password flows the frontend reacts to."""

    INVALID_CREDENTIALS = "invalid_credentials"
    EMAIL_NOT_VERIFIED = "email_not_verified"
    INVALID_CODE = "invalid_code"
    OTP_ATTEMPTS_EXCEEDED = "otp_attempts_exceeded"
    OTP_RESEND_COOLDOWN = "otp_resend_cooldown"
    OTP_RESEND_LIMIT = "otp_resend_limit"
    USERNAME_ALREADY_SET = "username_already_set"
    GITHUB_ACCOUNT_IN_USE = "github_account_in_use"
    ACCOUNT_EXISTS = "account_exists"
    EMAIL_ALREADY_SET = "email_already_set"
    MERGE_NOT_FOUND = "merge_not_found"
    MERGE_CONFLICT = "merge_conflict"
    MERGE_IN_PROGRESS = "merge_in_progress"
    ACCOUNT_MERGING = "account_merging"
    LAST_LOGIN_METHOD = "last_login_method"


class MergeStatus(StrEnum):
    """A merge in the audit trail: still running (and resumed if interrupted), or finished."""

    RUNNING = "running"
    DONE = "done"


class MergeProof(StrEnum):
    """How the other account was proven: its emailed code, or signing in to its GitHub."""

    EMAIL_OTP = "email_otp"
    GITHUB_OAUTH = "github_oauth"


class KeepProfile(StrEnum):
    """Whose name, username and picture a merged account keeps."""

    CURRENT = "current"
    OTHER = "other"


class Product(StrEnum):
    """The brand a deployment presents itself as; `PRODUCT_NAMES` holds how each is written."""

    OVERWATCH = "overwatch"
    BEARINGS = "bearings"


PRODUCT_NAMES = {Product.OVERWATCH: "Overwatch", Product.BEARINGS: "Bearings"}


class HeardFrom(StrEnum):
    """Where someone on the waitlist heard about the product."""

    FRIEND = "friend"
    LINKEDIN = "linkedin"
    X = "x"
    SEARCH = "search"
    UNIVERSITY = "university"
    OTHER = "other"


class UsageFeature(StrEnum):
    """What a model call was made for, as AI usage is split by."""

    CHAT = "chat"
    DECISION_SUGGEST = "decision_suggest"
    DECISION_CHECK = "decision_check"
    #: turning items, pages and decisions into vectors, so related ones can be found by meaning
    EMBEDDINGS = "embeddings"


class UsageLimitKind(StrEnum):
    """A limit on how much the AI may be used, as the usage page shows it."""

    #: AI actions (questions, suggestion runs, sources checked), per workspace per month
    AI_ACTIONS = "ai_actions"
    #: questions to the AI chat, per workspace per day
    CHAT_QUESTIONS = "chat_questions"
    #: questions to the AI chat, per member per hour
    MEMBER_CHAT_QUESTIONS = "member_chat_questions"
    #: "Suggest decisions" runs, per workspace per day
    DECISION_SUGGESTIONS = "decision_suggestions"
    #: sources read by decision checks, automatic or asked for, per workspace per day
    DECISION_CHECKS = "decision_checks"


class DecisionStatus(StrEnum):
    """Where a decision stands. Only people move it; a suggestion from the AI starts as `proposed`."""

    OPEN = "open"
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class InboxTab(StrEnum):
    """Where a decision sits in the Decisions inbox, for the member looking at it."""

    #: a proposal to settle, an open one they own or whose review date has come, or an accepted
    #: one whose evidence broke or was contradicted since it was settled
    NEEDS_YOU = "needs_you"
    OPEN = "open"
    DECIDED = "decided"


class DecisionOrigin(StrEnum):
    MANUAL = "manual"
    SUGGESTED = "suggested"
    #: recorded by an AI tool connected over MCP, for the person using it
    AGENT = "agent"


class CaptureKind(StrEnum):
    """What an AI tool records: something settled (a proposal to review), or a question still open."""

    DECISION = "decision"
    OPEN_QUESTION = "open_question"


# where dismissed AI-tool records are remembered in `decision_scans`, next to each source's dismissed quotes
CAPTURE_REF = "agent"


class EvidenceKind(StrEnum):
    """What a piece of evidence quotes: a board item, a docs page, a chat conversation (a Slack thread), or a shared meeting."""

    WORK_ITEM = "work_item"
    DOCUMENT = "document"
    CHAT_THREAD = "chat_thread"
    MEETING = "meeting"


class ChatQuestionStatus(StrEnum):
    """Where a question raised in chat but not settled there stands."""

    #: found, waiting for the next daily digest
    PENDING = "pending"
    #: listed in a digest, nobody has acted on it yet
    POSTED = "posted"
    #: someone said they'll settle it in the conversation
    SETTLING = "settling"
    #: someone made an open decision of it
    TRACKED = "tracked"
    #: the conversation went on to state a decision
    SETTLED = "settled"
    #: nobody acted on it in time
    EXPIRED = "expired"
    #: the message that raised it was deleted or edited away in the chat
    WITHDRAWN = "withdrawn"


# questions still waiting on someone; their conversation is kept for them
ACTIVE_QUESTION_STATUSES = (ChatQuestionStatus.PENDING, ChatQuestionStatus.POSTED, ChatQuestionStatus.SETTLING)


class EvidenceStance(StrEnum):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"


class EvidenceState(StrEnum):
    """How a quote compares with its source now: worked out each time a decision is read."""

    #: the source hasn't changed since it was quoted
    CURRENT = "current"
    #: the source changed, but still says what was quoted
    CHANGED = "changed"
    #: the source no longer says what was quoted
    QUOTE_MISSING = "quote_missing"
    #: the source was deleted or archived
    SOURCE_GONE = "source_gone"


class SearchResultKind(StrEnum):
    """What a ⌘K search result opens: a board item, a docs page, or a decision."""

    WORK_ITEM = "work_item"
    DOCUMENT = "document"
    DECISION = "decision"


class ChatRecordKind(StrEnum):
    """What an AI answer cites from the workspace with `[rN]`."""

    WORK_ITEM = "work_item"
    DOCUMENT = "document"
    DECISION = "decision"
    #: a repository's files and functions; kept per repository, not per workspace
    CODE = "code"


class ChatActionKind(StrEnum):
    """A button under an AI answer, added by the server from what the lookups found, never by the model."""

    #: no tracker is connected
    CONNECT_TRACKER = "connect_tracker"
    #: no ticket matched
    CREATE_TICKET = "create_ticket"


class ProposalStatus(StrEnum):
    """Where a ticket, page or decision the AI chat drafted stands; only the person who asked moves it."""

    PENDING = "pending"
    #: being created right now
    APPLYING = "applying"
    APPLIED = "applied"
    CANCELLED = "cancelled"
    #: still pending past its expiry; worked out when read, never stored
    EXPIRED = "expired"


class MoveState(StrEnum):
    """Where one ticket the AI chat moves stands."""

    PENDING = "pending"
    MOVED = "moved"
    FAILED = "failed"
    #: unticked when the rest were approved
    LEFT_OUT = "left_out"
    UNDONE = "undone"


class CheckMatch(StrEnum):
    """Why a decision check read a source against a decision, strongest first."""

    #: a decision quotes it
    QUOTED = "quoted"
    #: it's the parent, a subtask or an issue link of an item a decision quotes
    LINKED = "linked"
    #: it names a quoted item's key or links a quoted page, or a quoted source names it
    MENTIONED = "mentioned"
    #: it reads close in meaning to the decision
    SIMILAR = "similar"


#: who background work (decision checks, indexing) acts as, in usage and on what it adds
SYSTEM_USER = "system"


class EmbeddingKind(StrEnum):
    """What an embedding was made from."""

    WORK_ITEM = "work_item"
    DOCUMENT = "document"
    DECISION = "decision"
    #: a repository's files and functions; kept per repository, not per workspace
    CODE = "code"


class EmbedPurpose(StrEnum):
    """How a text is embedded: as something to find, or as what's searched with."""

    DOCUMENT = "document"
    QUERY = "query"
    #: a question or ticket, searched with for the code it's about
    CODE_QUERY = "code_query"


class VectorSearch(StrEnum):
    """Where nearest embeddings are found: Atlas Vector Search, or compared here (dev and tests)."""

    ATLAS = "atlas"
    LOCAL = "local"


class McpScope(StrEnum):
    """What an AI tool connected over MCP may do in its workspace."""

    READ = "decisions:read"
    RECORD = "decisions:record"


class McpGrantKind(StrEnum):
    """How an AI tool was connected: a personal token pasted into it, or its own OAuth sign-in."""

    TOKEN = "token"
    OAUTH = "oauth"


class McpTokenKind(StrEnum):
    """What a stored MCP token is for: calling the server, or getting the next access token."""

    ACCESS = "access"
    REFRESH = "refresh"


class OAuthRegistration(StrEnum):
    """How an AI tool's OAuth client is known: it registered itself, or it's a document at the client id's URL."""

    DYNAMIC = "dynamic"
    METADATA_DOCUMENT = "metadata_document"


# what a personal MCP token starts with, so one pasted somewhere public can be recognised
MCP_TOKEN_PREFIX = "bwp_"


class DecisionCheckInterval(IntEnum):
    """How often a workspace's accepted decisions are checked against what changed, in minutes."""

    HALF_HOUR = 30
    HOUR = 60
    HALF_DAY = 720
    DAY = 1440
