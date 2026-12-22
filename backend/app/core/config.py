import os
import secrets
from typing import Annotated, List, Union
from pydantic import AnyHttpUrl, Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from cryptography.fernet import Fernet

class Settings(BaseSettings):
    PROJECT_NAME: str = "AI Job Application Automation Agent"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"
    
    # Environment
    ENVIRONMENT: str = "development"
    DEBUG: bool = False
    
    # Security
    SECRET_KEY: str = Field(
        default=os.getenv("SECRET_KEY", "insecure-dev-secret-key-job-agent-change-in-prod"),
        validate_default=True,
    )
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    # Required in production; generated per process in development only.
    FERNET_KEY: str = Field(default="", validate_default=True)
    
    # Database (TiDB Cloud / SQLite fallback)
    DATABASE_URL: str = "sqlite+aiosqlite:///./job_automation.db"
    TIDB_HOST: str = ""
    TIDB_PORT: int = 4000
    TIDB_USER: str = ""
    TIDB_PASSWORD: str = ""
    TIDB_DATABASE: str = "job_automation"
    TIDB_CA_PATH: str = ""
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_RECYCLE: int = 300
    # Postgres/Supabase TLS posture: "require" | "verify-full" | "disable".
    # Supabase rejects non-TLS connections, so require is the sane default.
    DB_SSL_MODE: str = "require"
    
    # Redis / Celery (Optional)
    REDIS_URL: str = "redis://localhost:6379/0"
    
    # Google Gemini AI Decision Engine
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_EMBEDDING_MODEL: str = "gemini-embedding-001"
    GEMINI_TEMPERATURE: float = 0.1
    
    # Legacy / Alternative AI Engine Configuration
    OPENAI_API_KEY: str = ""
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_EMBEDDING_MODEL: str = "text-embedding-3-small"
    # Hugging Face configuration
    AI_PROVIDER: str = "gemini"  # "gemini", "openai", or "huggingface"
    HF_API_TOKEN: str = ""
    HF_LLM_MODEL: str = "meta-llama/Meta-Llama-3-8B-Instruct"
    HF_EMBEDDING_MODEL: str = "sentence-transformers/all-MiniLM-L6-v2"
    
    # Decision Engine Thresholds (Scores between 0.0 and 1.0)
    HIGH_MATCH_THRESHOLD: float = 0.85
    REVIEW_THRESHOLD: float = 0.70
    MIN_CONFIDENCE: float = 0.60
    
    # Streamlit Auth & App Security
    APP_PASSWORD_HASH: str = ""  # bcrypt / argon2 hash for secure login gate

    # Public sign-up. Closed by default: with ALLOW_PUBLIC_SIGNUP false, a new
    # account needs one of the comma-separated SIGNUP_INVITE_CODES.
    ALLOW_PUBLIC_SIGNUP: bool = False
    SIGNUP_INVITE_CODES: str = ""
    # Emails (comma-separated) that become admins when they register.
    ADMIN_EMAILS: str = ""
    PASSWORD_MIN_LENGTH: int = 8
    # Login throttling: failed attempts allowed per email+IP per window.
    LOGIN_MAX_FAILED_ATTEMPTS: int = 8
    LOGIN_LOCKOUT_SECONDS: int = 900
    # Users may trigger their own matching run at most this often.
    USER_RUN_COOLDOWN_SECONDS: int = 600
    # Resume uploads are stored in the database, capped at this size.
    MAX_RESUME_BYTES: int = 5 * 1024 * 1024
    
    # Storage
    UPLOAD_DIR: str = "uploads"
    BROWSER_DATA_DIR: str = "browser_profiles"
    SCREENSHOTS_DIR: str = "uploads/screenshots"
    
    # Automation Modes
    AUTOMATION_MODE: str = "SAFE_MODE"  # SAFE_MODE, ASSISTED_MODE, AUTHORIZED_AUTO_MODE
    DEFAULT_MONITOR_INTERVAL_MINUTES: int = 10
    DEFAULT_MIN_MATCH_SCORE: int = 75
    DEFAULT_HIGH_MATCH_THRESHOLD: int = 90
    
    # Daily Safety Limits
    MAX_APPLICATIONS_PER_DAY: int = 30
    MAX_APPLICATIONS_PER_RUN: int = 10
    MIN_MATCH_SCORE: int = 85
    COOLDOWN_SECONDS: int = 3600
    MAX_RETRIES: int = 3
    
    # Seed Control
    SEED_DEMO_DATA: bool = False
    
    # Automation
    AUTOMATION_TIMEZONE: str = "Asia/Karachi"
    DRY_RUN: bool = True
    # Hard master switch for unattended submissions. Even when False, every
    # application must additionally be in a READY_TO_SUBMIT/approved state and
    # pass the human-approval rules. Default stays False.
    AUTO_SUBMIT_ENABLED: bool = False
    # When True, no cycle may ever submit: it can only prepare + request review.
    REQUIRE_HUMAN_APPROVAL: bool = True
    
    # ATS job boards to follow (comma-separated board slugs). Examples:
    #   GREENHOUSE_BOARDS=stripe,airbnb   (from boards.greenhouse.io/<slug>)
    #   LEVER_COMPANIES=palantir          (from jobs.lever.co/<slug>)
    #   ASHBY_BOARDS=ramp,notion          (from jobs.ashbyhq.com/<slug>)
    GREENHOUSE_BOARDS: str = ""
    LEVER_COMPANIES: str = ""
    ASHBY_BOARDS: str = ""
    # Only ingest postings whose title contains one of these (empty = all),
    # and skip titles containing any excluded word.
    ATS_TITLE_KEYWORDS: str = ""
    ATS_EXCLUDE_KEYWORDS: str = ""

    # Browser form filler (Greenhouse / Lever / Ashby hosted forms)
    BROWSER_HEADLESS: bool = True
    FORM_FILL_TIMEOUT_SECONDS: int = 60

    # Scheduler
    SCHEDULER_LOCK_TIMEOUT_SECONDS: int = 3600
    
    # CORS
    # NoDecode: let the validator below parse the raw env string, so a plain
    # comma-separated value works instead of failing JSON decoding.
    CORS_ORIGINS: Annotated[List[str], NoDecode] = [
        "http://localhost:5173",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:3000",
    ]
    
    # Notifications (SMTP / Telegram)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = "alerts@jobautomation.local"
    NOTIFICATION_EMAIL_TO: str = ""
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore"
    )

    @field_validator("CORS_ORIGINS", mode="before")
    def parse_cors_origins(cls, v):
        # Accept a comma-separated string as well as a JSON list.
        if isinstance(v, str):
            if v.strip().startswith("["):
                import json
                return json.loads(v)
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @field_validator("SMTP_PORT", mode="before")
    def default_blank_smtp_port(cls, v):
        # An unset GitHub Actions secret arrives as "", not as missing.
        return 587 if isinstance(v, str) and not v.strip() else v

    @field_validator("SECRET_KEY", mode="before")
    def validate_secret_key(cls, v, info):
        insecure_defaults = {
            "super-secret-key-change-in-production-job-agent-2026",
            "insecure-dev-secret-key-job-agent-change-in-prod",
            "change-this-to-a-strong-random-secret-key-32-chars-min",
            "default-secret-key-please-change-in-production",
            "secret",
            "",
        }
        too_short = len(str(v or "")) < 32
        if v in insecure_defaults or (too_short and _is_production(info)):
            # A random per-process key would log every user out on each restart
            # and break tokens across API replicas, so production refuses it.
            if _is_production(info):
                raise ValueError(
                    "SECRET_KEY must be set to a random value of at least 32 characters in production"
                )
            return secrets.token_urlsafe(48)
        return v

    @field_validator("FERNET_KEY", mode="before")
    def ensure_valid_fernet_key(cls, v, info):
        if not v or v == "dGVzdC1rZXktMzItYnl0ZXMtc3RyaW5nLWZvci1mZXJuZXQ=":
            # A generated key makes everything encrypted earlier unreadable.
            if _is_production(info):
                raise ValueError("FERNET_KEY must be set in production")
            return Fernet.generate_key().decode()
        try:
            Fernet(v.encode() if isinstance(v, str) else v)
        except Exception as e:
            raise ValueError(f"FERNET_KEY is not a valid Fernet key: {e}")
        return v

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.lower() == "production"

    @property
    def invite_codes(self) -> List[str]:
        return [c.strip() for c in self.SIGNUP_INVITE_CODES.split(",") if c.strip()]

    @property
    def admin_emails(self) -> List[str]:
        return [e.strip().lower() for e in self.ADMIN_EMAILS.split(",") if e.strip()]


def _is_production(info) -> bool:
    env = (info.data or {}).get("ENVIRONMENT") or os.getenv("ENVIRONMENT", "")
    return str(env).lower() == "production"

settings = Settings()

# Ensure directories exist. Serverless hosts (e.g. Vercel) have a read-only
# code directory; resumes live in the database, so a missing local dir must
# not stop the API from starting.
for _dir in (settings.UPLOAD_DIR, settings.BROWSER_DATA_DIR, settings.SCREENSHOTS_DIR):
    try:
        os.makedirs(_dir, exist_ok=True)
    except OSError:
        pass
