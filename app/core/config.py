from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.constants import PRODUCT_NAMES, Product, VectorSearch


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "dev"
    # the brand users see (emails, sender name); internal names such as cookies and the database never change
    product_name: Product = Product.OVERWATCH
    app_base_url: str = "http://localhost:8000"
    frontend_origin: str = "http://localhost:3000"

    jwt_secret_key: str = "dev-only-secret"
    fernet_key: str = ""

    mongo_uri: str = "mongodb://localhost:27017"
    mongo_db_name: str = "overwatch"

    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = ""
    # Every graph write is bounded: one cut off by a dropped connection would otherwise keep its locks, and the
    # retry waiting on them, forever. The database cancels and undoes a write that overruns.
    neo4j_write_timeout_seconds: int = 120
    # a pooled connection idle this long is checked before reuse, so one a network change killed isn't handed out
    neo4j_liveness_check_seconds: int = 30

    # GitHub App (sign-in via user authorization, repo access via installations)
    github_app_client_id: str = ""
    github_app_client_secret: str = ""
    github_app_slug: str = ""
    github_app_private_key_path: str = ""
    github_webhook_secret: str = ""

    jira_client_id: str = ""
    jira_client_secret: str = ""

    # Slack app (bot installs); empty hides Slack from the integrations list
    slack_client_id: str = ""
    slack_client_secret: str = ""
    # verifies that events really come from Slack; empty rejects every event
    slack_signing_secret: str = ""
    # Slack conversations a workspace's decision finder may read a day (each one model call, also counted
    # against chat_daily_budget), and how often it looks for conversations that went quiet
    slack_decision_scans_per_day: int = 100
    slack_decision_tick_seconds: int = 300
    # how long a question raised in Slack but not settled waits for someone to act on it, and how often the
    # daily digests (each workspace picks its own time) are looked for
    slack_question_expiry_days: int = 3
    slack_digest_tick_seconds: int = 300

    # the AI chat's model: any OpenAI-compatible chat API (Groq, OpenRouter, DeepSeek...)
    model_api_key: str = ""
    model_base_url: str = "https://openrouter.ai/api/v1"
    model_name: str = "deepseek/deepseek-v4.1-flash"
    # sent as `reasoning_effort` when set; empty for providers that reject it
    model_reasoning_effort: str = "low"
    # AI chat limits; keep the global budget below the provider's daily quota
    chat_user_hourly_limit: int = 30
    chat_workspace_daily_limit: int = 200
    chat_daily_budget: int = 500
    # "Suggest decisions" runs a workspace may make a day; they also count against chat_daily_budget
    decision_suggest_workspace_daily_limit: int = 20
    # sources a workspace's decision checks may read a day (each one model call), and how often the
    # loop looks for workspaces due a check (each workspace picks its own interval)
    decision_check_workspace_daily_limit: int = 20
    decision_check_tick_seconds: int = 300
    # AI actions a workspace may take a month (a chat question, a suggestion run, a source a check reads);
    # a question's extra lookups and embeddings are free. 0 turns the AI off
    ai_workspace_monthly_limit: int = 1000
    # embeddings, for finding related items, pages and decisions by meaning; an empty model turns them off.
    # The adapter is the API shape ("openai_compatible": OpenRouter, OpenAI...); key and base URL are the model's.
    embedding_adapter: str = "openai_compatible"
    embedding_model: str = "qwen/qwen3-embedding-8b"
    embedding_dimensions: int = 1024
    # put before a text embedded to search with; models that take no instruction leave it empty
    embedding_query_instruction: str = (
        "Instruct: Given a decision or a passage, retrieve the work items, documents and decisions about the same subject\n"
        "Query: "
    )
    embedding_code_query_instruction: str = (
        "Instruct: Given a question or ticket about a software project, retrieve the code that implements it or "
        "must change for it\nQuery: "
    )
    # OpenRouter provider slugs to prefer, comma-separated, so stored vectors come from one provider
    embedding_provider_order: str = ""
    # "atlas" uses Atlas Vector Search (prod); "local" compares vectors here (dev, tests)
    vector_search: VectorSearch = VectorSearch.LOCAL
    # items and pages embedded per decision check; the first runs fill the backlog this many at a time
    embedding_batch_limit: int = 500
    # how close in meaning (cosine) a source must be to a decision to be read against it, and how many per source
    decision_similarity_threshold: float = 0.6
    decision_similar_per_source: int = 3
    # sources read against a decision when it's accepted: its closest matches among everything already there
    decision_accept_scan_limit: int = 5
    # a repository's files and functions embedded so the chat finds code by meaning: at most this many per repo
    # (0 turns it off), this many new ones per index run (the rest on later runs), and this many in all
    code_embedding_repo_limit: int = 4000
    code_embedding_run_limit: int = 1500
    code_embedding_total_limit: int = 20000
    # how close in meaning (cosine) code must be to a question to be shown with it, and how much is shown
    # measured on overwatch-BE (scripts/eval_chat.py retrieval): right answers score 0.59+, off-topic questions at most 0.42
    code_similarity_threshold: float = 0.45
    code_similar_per_question: int = 5
    # how long a question's search by meaning may take before the answer goes on without it; a query
    # embedding measured 0.8-4.3 s (median 1.5 s) on OpenRouter
    code_similar_timeout_seconds: float = 6
    # lookups (graph search, reading code) one answer may make before it must answer; 0 turns them off
    chat_max_lookups: int = 20
    # OpenRouter provider routing, empty to send nothing: sort by "latency", "throughput" or "price",
    # or a comma-separated order of provider slugs (an order turns off OpenRouter's cache-warm routing)
    model_provider_sort: str = ""
    model_provider_order: str = ""
    # send each conversation's id as `session_id`, so its calls stay on one provider and its cache
    model_session_routing: bool = False

    repos_dir: str = "./repos"

    doc_sync_interval_seconds: int = 30
    ticket_sync_interval_seconds: int = 120
    # a target sync running longer than this was lost (a restart mid-sync) and may be taken over
    sync_lock_stale_minutes: int = 15
    # a mirrored page's edits go to its source once nobody has typed for this long, as one version
    doc_push_idle_seconds: int = 20
    doc_push_interval_seconds: int = 10
    # archived docs are deleted for good this long after archiving
    doc_archive_retention_days: int = 30

    # Every git invocation is bounded; a hung clone must not pin a worker.
    git_command_timeout_seconds: int = 300

    # blast radius ("this file changed, what else usually changes?"); off until it's ready to show
    blast_radius_enabled: bool = False
    # how many recent commits are counted, a commit touching more files than this is a sweep (formatting,
    # renames) and teaches nothing about which files belong together, and the most file pairs kept per repo
    co_change_history_max_commits: int = 3000
    co_change_max_files_per_commit: int = 50
    # room for every pair in 3000 commits of the largest repos tried (up to 116,000); a full repo takes about 50 MB
    co_change_pair_limit: int = 150_000
    # once a repo nears its pair limit, pairs that changed together only once and not for this many days are
    # forgotten, so files new to the repo still find room
    co_change_prune_after_days: int = 180
    # a repo with at least this many counted commits gets a ranking model trained on its own history,
    # used only where it beats the plain rules on the repo's newest commits
    blast_radius_model_min_commits: int = 200
    # a repo's model is retrained after this many more counted commits; the new one replaces it only if it does better
    blast_radius_model_retrain_commits: int = 100

    # A re-index request finds a queued or running index older than this lost to a restart, and may queue another.
    parse_lock_stale_minutes: int = 15
    # A running index records that it's alive, with its progress, this often, and sees whether it was cancelled.
    index_heartbeat_seconds: float = 3
    # An index silent this long is taken for dead (a restart, a crash): its lock can be reclaimed, and the
    # recovery pass, every `index_recovery_interval_seconds`, restarts it once.
    index_stale_seconds: int = 120
    index_recovery_interval_seconds: int = 60

    # Where uploaded files (doc images) live: "local" (a folder, for dev), "s3" (AWS) or "r2" (Cloudflare).
    # Bucket credentials come from the standard AWS sources (env vars, instance role), never from here; an R2
    # API token supplies the same AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY pair.
    storage_backend: str = "local"
    uploads_dir: str = "./uploads"
    # the S3_* names are read too, until deploys have moved to STORAGE_*
    storage_bucket: str = Field("", validation_alias=AliasChoices("STORAGE_BUCKET", "S3_BUCKET"))
    storage_region: str = Field("", validation_alias=AliasChoices("STORAGE_REGION", "S3_REGION"))
    # required for R2 (https://<account_id>.r2.cloudflarestorage.com) and other S3-compatible stores; empty for AWS
    storage_endpoint_url: str = Field("", validation_alias=AliasChoices("STORAGE_ENDPOINT_URL", "S3_ENDPOINT_URL"))

    # How emails go out: "console" (logged, for dev and tests) or "smtp" (Gmail: an App Password, port 587 with STARTTLS)
    email_backend: str = "console"
    email_from: str = "noreply@overwatch.local"
    # empty sends as the product name
    email_from_name: str = ""
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    # new passwords are checked against Have I Been Pwned's breach corpus (k-anonymity: only a hash prefix leaves)
    hibp_enabled: bool = True
    # invite emails a workspace or one admin may send a day; Gmail caps an account at about 500 recipients a day
    invite_email_daily_limit_workspace: int = 50
    invite_email_daily_limit_user: int = 100

    # where AI tools reach the MCP server, when it isn't the API's own address (prod: https://mcp.usebearings.app)
    mcp_base_url: str = ""
    # a personal MCP token's life in days when none is asked for, and the longest one can ask for
    mcp_token_default_days: int = 90
    mcp_token_max_days: int = 365
    # AI tools one person may have connected at a time, across their workspaces
    mcp_max_connections_per_user: int = 20
    # an OAuth-connected tool's access token life in minutes, and how long it may go unused before signing in again
    mcp_access_token_minutes: int = 60
    mcp_refresh_token_days: int = 30
    # hosts whose client metadata documents are fetched (an AI tool whose client id is a URL), comma-separated;
    # any other tool registers itself. Fetching only named hosts keeps the server from being pointed at private addresses
    mcp_client_document_hosts: str = "claude.ai,chatgpt.com"
    # OAuth clients one address may register a day
    mcp_registrations_per_ip_daily: int = 20
    # how close in meaning (cosine) a record must be to an existing decision to be held as a likely duplicate
    mcp_dedupe_similarity: float = 0.8
    # lookups one connected tool may make a minute
    mcp_reads_per_connection_minute: int = 60
    # decisions and questions one connected tool may record an hour, and all of a workspace's tools a day
    mcp_writes_per_connection_hourly: int = 20
    mcp_writes_per_workspace_daily: int = 200

    @property
    def mcp_url(self) -> str:
        """The address an AI tool is given to connect to."""
        return f"{(self.mcp_base_url or self.app_base_url).rstrip('/')}/mcp"

    @property
    def product(self) -> str:
        """The product name as users see it."""
        return PRODUCT_NAMES[self.product_name]


@lru_cache
def get_settings() -> Settings:
    return Settings()
