"""Application settings."""

from functools import lru_cache
from typing import Optional
from pathlib import Path
import os

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator, model_validator

from backend.config.confidence import CONFIDENCE_THRESHOLD


class Settings(BaseSettings):
    """Application configuration."""
    
    # X API
    x_api_key: str = ""
    x_api_secret: str = ""
    x_bearer_token: str = ""
    
    # X API pricing
    x_post_read_cost: float = 0.005
    x_user_read_cost: float = 0.010
    x_post_create_cost: float = 0.015
    
    # E2E test fixtures (optional, for FakeXClient only)
    e2e_x_fixtures_path: str = ""
    
    # LLM
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    
    # Temporal
    temporal_host: str = "localhost:7233"
    temporal_namespace: str = "default"
    
    # API
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    api_reload: bool = False
    suggest_rate_limit_per_min: int = Field(default=10, ge=0)
    
    # Budget limits
    daily_spend_limit_usd: float = 5.0
    daily_inference_limit_usd: float = 10.0
    budget_kill_switch: bool = False
    
    # Inference pricing (per-token, NB3)
    inference_input_token_cost_usd: float = 0.00000015
    inference_output_token_cost_usd: float = 0.0000006
    
    # Max output tokens per inference call (issue #8). Sent with each request as
    # max_completion_tokens, so the provider enforces it, and used to size the
    # budget reservation (prompt estimate + this). Each is several times the
    # call's usual JSON output. A reasoning model counts its reasoning tokens
    # against this limit too; raise these before switching to one.
    research_max_output_tokens: int = 1500
    plan_max_output_tokens: int = 400
    draft_max_output_tokens: int = 400
    # The written-draft claim checker's answer (issue #12): one small object
    # per reply sentence, at most three sentences.
    check_max_output_tokens: int = 600
    # The brief-suggestion call (issue #42): at most 8 suggestions and the
    # flags, each a few short fields.
    suggest_max_output_tokens: int = 1500
    # The page text sent to that call, in UTF-8 bytes; a longer page is cut
    # and the form says so. 60 kB holds a long README.
    suggest_max_page_bytes: int = 60000
    
    # Draft mode (ADR-0006 amendment 2026-11-24, item 7; issue #12).
    # "assembled": fixed phrases plus one verbatim brief sentence (2026-11-21
    # amendment). "written": the model writes the reply and its product
    # claims are checked against the brief. Stays "assembled" until the
    # amendment's switch criteria pass. Read by the worker when a Review plans
    # its reply; a Review keeps the mode it was planned under. Written mode
    # needs the watch's product name: a watch started without one stays
    # assembled (docs/DEVELOPMENT.md, "Draft modes").
    draft_mode: str = "assembled"
    
    @field_validator("draft_mode")
    @classmethod
    def validate_draft_mode(cls, value: str) -> str:
        mode = value.strip().lower()
        if mode not in ("assembled", "written"):
            raise ValueError(f"draft_mode must be 'assembled' or 'written', got {value!r}")
        return mode
    
    # Database (B3: absolute path so worker and API resolve to same file)
    database_url: str = ""
    
    def get_resolved_database_url(self) -> str:
        """
        Resolve database_url to an absolute path.
        
        Per B3: Both worker and API must resolve to the same file.
        Default: sqlite:////<repo>/data/x_conversation_finder.db
        """
        if not self.database_url:
            # Default: data/ folder in repo root
            repo_root = Path(__file__).parent.parent.parent
            data_dir = repo_root / "data"
            data_dir.mkdir(exist_ok=True)
            db_path = data_dir / "x_conversation_finder.db"
            return f"sqlite:///{db_path.absolute()}"
        
        # If already starts with sqlite:///, parse and resolve
        if self.database_url.startswith("sqlite:///"):
            path_part = self.database_url[len("sqlite:///"):]
            if path_part.startswith("./") or not path_part.startswith("/"):
                # Relative path - resolve against repo root
                repo_root = Path(__file__).parent.parent.parent
                resolved = (repo_root / path_part).absolute()
                return f"sqlite:///{resolved}"
        
        return self.database_url
    
    # Topic watch settings (ADR-0005: X access polling)
    # Set 2026-11-21: 3h poll interval matches ADR-0005
    # R5-S3: Minimum 1 hour enforced for production (prevents excessive X API usage)
    watch_poll_interval_hours: int = 3
    watch_max_results: int = 10
    
    @model_validator(mode='after')
    def validate_poll_interval(self):
        """R5-S3: Enforce minimum poll interval of 1 hour for production.
        
        Exception: 0 hours is allowed only when x_client_adapter='fake' (for tests).
        This validation runs when Settings() is constructed, covering:
        - API endpoint creating TopicWatch via settings.watch_poll_interval_hours
        - Worker startup validation
        
        Limitation: Direct workflow starts that construct TopicWatchInput(config=TopicWatchConfig(poll_interval_hours=0))
        bypass this validator. Production workflows should use the API or worker settings, not direct starts.
        """
        # Allow 0 only for fake adapter
        if self.watch_poll_interval_hours == 0 and self.x_client_adapter == 'fake':
            return self  # Test mode: allow immediate poll
        if self.watch_poll_interval_hours < 1:
            raise ValueError(f"watch_poll_interval_hours must be at least 1, got {self.watch_poll_interval_hours}")
        return self
    
    # The author's thread around a post (backend/author_thread.py), read
    # once per Review after research and before the plan. Earlier posts: at
    # most this many post lookups (1 read each) up the chain of self-replies.
    # Later posts: at most this many, one recent search per post down the
    # chain (X bills only the posts it returns). 0 reads none on that side.
    # Posts kept: at most max_earlier + max_later. X bills every post a
    # search returns (up to 10, X's smallest page, though one is usually
    # all there is), so the worst case is max_earlier + 10 * max_later reads
    # (55, $0.275 at the defaults). max_chars: the thread's post text kept for the card and the
    # prompts, the posts nearest the matched post first.
    author_thread_enabled: bool = True
    author_thread_max_earlier: int = Field(default=5, ge=0, le=20)
    author_thread_max_later: int = Field(default=5, ge=0, le=20)
    author_thread_max_chars: int = Field(default=4000, ge=0, le=50000)

    # Daily read cap (ADR-0005: target ~300 posts/day across topics)
    # Set 2026-11-21: Cost is $0.005/post, so 300 posts = $1.50/day
    daily_post_read_cap: int = 300
    
    # Review settings
    review_timeout_hours: int = 48
    
    # Confidence threshold (ADR-0006: computed confidence)
    # Set 2026-11-21: Threshold 0.6 with guessed weights, revisit after first 50 real cards
    # Set 2026-11-24 (issue #4): 0.55 for confidence rule v2. The rule, its weights
    # and the reasons for this value are in backend/config/confidence.py.
    # An env value (CONFIDENCE_THRESHOLD) overrides this default.
    confidence_threshold: float = CONFIDENCE_THRESHOLD
    
    # Follow-up settings (ADR-0002: follow-up timer)
    # Set 2026-11-21: 3 days after confirmation
    followup_delay_days: int = 3
    # Optional: override with seconds for E2E testing (takes precedence over days)
    followup_delay_seconds: Optional[int] = None
    
    # Activity timeouts (Temporal)
    # Set 2026-11-21: timeouts for activity execution
    activity_timeout_short_sec: int = 10  # DB operations
    activity_timeout_medium_sec: int = 30  # X API reads
    activity_timeout_long_sec: int = 60  # LLM calls
    
    # Retry policy
    activity_max_attempts: int = 3
    
    # Claim gate settings. Draft attempts per post in both draft modes: 2 means
    # one redraft with the reasons, then skip, which is what ADR-0006 specifies
    # (2026-11-21 amendment, item 6; unchanged by the 2026-11-24 amendment).
    # Keep it at 2 outside experiments.
    claim_gate_max_attempts: int = 2
    
    # Continue-As-New threshold
    can_threshold_posts: int = 100
    
    # Adapter selection (B5: injected adapters, NB1: explicit selection)
    # Set 2026-11-21: "fake" for tests, "real" for production
    # Worker refuses to start if "real" is selected but X_BEARER_TOKEN is not configured
    x_client_adapter: str = "fake"
    reply_agent_adapter: str = "fake"
    
    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
    )


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
