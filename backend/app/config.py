from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://vigilist:vigilist_dev@localhost:5432/vigilist"
    # Firebase
    firebase_project_id: str = ""
    firebase_storage_bucket: str = ""
    # Local file storage root for converted images (will be replaced by Firebase Storage in a later plan)
    storage_root: str = "./storage"
    # CORS origins (Firebase Hosting domain added for prod)
    cors_origins: list[str] = [
        "http://localhost:5173",
        "https://ediscover.web.app",
        "https://ediscover.firebaseapp.com",
        "https://vigilist.co",
        "https://www.vigilist.co",
    ]
    # Regex for additional allowed origins — accepts vigilist.co and any
    # *.vigilist.co subdomain (app.vigilist.co, staging.app.vigilist.co, ...)
    # over https. Starlette matches this with fullmatch, so lookalike domains
    # (evilvigilist.co, vigilist.co.attacker.com) are rejected.
    cors_origin_regex: str = r"https://([a-z0-9-]+\.)*vigilist\.co"
    # Anthropic API key for AI features
    anthropic_api_key: str = ""
    # Voyage AI API key for embeddings (semantic search, clustering,
    # near-duplicate detection). Unset = those features degrade gracefully
    # (semantic search falls back to full-text).
    voyage_api_key: str = ""
    # Resend email
    resend_api_key: str = ""
    resend_from_email: str = "Vigilist <noreply@qndary.com>"
    app_url: str = "https://ediscover.web.app"
    # Claude connector (remote MCP server + its OAuth server).
    # Public base URL of this API as Claude reaches it (OAuth issuer, MCP
    # resource = <base>/mcp). Empty = derived from each request's host, so the
    # Cloud Run URL works without configuration. Must NOT be the Firebase
    # Hosting domain: Hosting buffers responses and cuts them off at 60 s.
    mcp_public_url: str = ""
    # Frontend consent page the authorize endpoint sends the browser to.
    # Empty = <app_url>/connect/claude.
    oauth_consent_url: str = ""
    # Cloud Tasks / GCP — used to fan out ingest work across separate
    # Cloud Run invocations so long-running ingests can't be killed by
    # container scale-down. When these are unset, ingest falls back to
    # an in-process BackgroundTask (fine for local dev, unreliable on
    # Cloud Run for long jobs).
    gcp_project_id: str = ""
    gcp_location: str = "us-central1"
    cloud_tasks_queue: str = "vigilist-ingest"
    cloud_run_service_url: str = ""
    cloud_tasks_service_account: str = ""
    # Separate Cloud Run service that receives every Cloud Task (ingest
    # batches, the ambient pipeline, re-OCR, rendering). Heavy work there
    # can't starve the web service that serves the app (incident
    # 2026-10-07: a mailbox ingest wedged every vigilist-api instance for
    # hours). Unset = tasks target cloud_run_service_url, as before.
    cloud_tasks_worker_url: str = ""

    # .pst/.ost at or above this many bytes take the large-container (unpack
    # once, chunked) path instead of readpst. Lowered only for local manual testing.
    large_container_bytes: int = 1_000_000_000
    # .mbox at or above this size takes the same path: the normal path holds
    # the file, a temp copy and every parsed message in memory at once.
    large_mbox_bytes: int = 250_000_000
    # Cloud Run Job that unpacks each large container once (backend-deploy.yml).
    explode_job_name: str = "vigilist-pst-explode"

    @property
    def tasks_target_url(self) -> str:
        """Base URL (and OIDC audience) that Cloud Tasks are sent to."""
        return self.cloud_tasks_worker_url or self.cloud_run_service_url

    model_config = {"env_prefix": "VIGILIST_", "env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()
