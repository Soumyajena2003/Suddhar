import os
from zoneinfo import ZoneInfo


def _db_url() -> str:
    # Vercel's Postgres/Neon integration may name the variable POSTGRES_URL instead of DATABASE_URL.
    url = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
           or os.environ.get("POSTGRES_URL_NON_POOLING") or "sqlite:///./sudhaar.db")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg2://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


class Settings:
    app_name = os.environ.get("APP_NAME", "Sudhaar")
    env = os.environ.get("APP_ENV", "development")
    secret_key = os.environ.get("SECRET_KEY", "dev-only-change-me")
    database_url = _db_url()

    # AI: set AI_MODE=mock for local dev without an API key.
    ai_mode = os.environ.get("AI_MODE", "")
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    ai_model = os.environ.get("AI_MODEL", "claude-sonnet-5-5")
    # Google AI Studio (Gemini) is the alternative provider. It is used when only a Gemini key is set,
    # or when AI_PROVIDER=gemini.
    gemini_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    # If the chosen model is retired or unavailable (HTTP 404), try these in order.
    gemini_fallbacks = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.6-flash"]
    # Forgiving setup: pick the provider by what the keys look like, so a Google key pasted into
    # ANTHROPIC_API_KEY, or a junk Anthropic value next to a good Gemini key, still works.
    if anthropic_key.startswith("AIza"):
        gemini_key, anthropic_key = gemini_key or anthropic_key, ""
    ai_provider = (os.environ.get("AI_PROVIDER")
                   or ("anthropic" if anthropic_key.startswith("sk-ant") else "gemini" if gemini_key else "anthropic")).lower()

    # Product limits
    daily_cap = int(os.environ.get("DAILY_REVIEW_CAP", "3"))  # revisit tasks shown per day
    uploads_per_day = int(os.environ.get("UPLOADS_PER_DAY", "5"))
    quick_per_day = int(os.environ.get("QUICK_PER_DAY", "20"))
    mocks_per_day = int(os.environ.get("MOCKS_PER_DAY", "4"))
    max_files = 6
    max_image_bytes = 5 * 1024 * 1024
    max_pdf_bytes = 20 * 1024 * 1024

    tz = ZoneInfo(os.environ.get("APP_TZ", "Asia/Kolkata"))

    # Serverless hosting (Vercel sets VERCEL=1). There, work after the response can be cut off,
    # request bodies are capped at ~4.5 MB, and connections should not be pooled.
    on_vercel = bool(os.environ.get("VERCEL"))
    max_total_upload_bytes = int(os.environ.get("MAX_UPLOAD_BYTES", 4_000_000 if on_vercel else 40_000_000))
    ai_timeout = float(os.environ.get("AI_TIMEOUT", 110 if on_vercel else 180))
    ai_retries = 1 if on_vercel else 2

    @property
    def is_prod(self) -> bool:
        return self.env == "production"


settings = Settings()

if settings.is_prod and settings.secret_key == "dev-only-change-me":
    raise RuntimeError("Set SECRET_KEY in production.")
