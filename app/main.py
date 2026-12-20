import logging
import os
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import ai, models  # noqa: F401  (register tables)
from .config import settings
from .db import Base, add_missing_columns, engine
from .routes import LoginRequired, render, router


log = logging.getLogger(__name__)
_db_error = ""


def _init_db() -> None:
    """Create tables (idempotent). Remembers the failure so /healthz and error pages can explain it."""
    global _db_error
    try:
        Base.metadata.create_all(engine)
        add_missing_columns()
        _db_error = ""
    except Exception as exc:  # pragma: no cover - depends on the hosting DB
        _db_error = f"{type(exc).__name__}: {str(exc).splitlines()[0][:200] if str(exc) else ''}"
        log.exception("Could not create tables")


# Serverless hosts may not run ASGI lifespan events, so create tables at import time.
_init_db()


def _db_hint() -> str:
    if engine.dialect.name == "sqlite" and settings.on_vercel:
        return ("DATABASE_URL is not set on Vercel, so the app fell back to SQLite, which cannot work there. "
                "Add DATABASE_URL (a Postgres connection string, e.g. from Neon) in Project Settings -> "
                "Environment Variables, then redeploy.")
    return "The database could not be reached or is misconfigured. Check DATABASE_URL and redeploy."

app = FastAPI(title=settings.app_name, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, same_site="lax",
                   https_only=settings.is_prod, max_age=60 * 60 * 24 * 30)
# On Vercel, files under public/ are served by the CDN at the same URL; locally FastAPI serves them.
_static = Path(__file__).resolve().parent.parent / "public" / "static"
app.mount("/static", StaticFiles(directory=str(_static), check_dir=False), name="static")
app.include_router(router)


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, exc: LoginRequired):
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404:
        title = "Page not found"
    elif exc.status_code == 403:
        title = "Please reload and try again"
    else:
        title = "Something went wrong"
    return render(request, "error.html", None, status_code=exc.status_code, title=title, message=str(exc.detail))


@app.get("/healthz")
def healthz(check: int = Query(0, alias="ai")):
    """Deployment check. Reports DB status without revealing any credentials."""
    check_ai = bool(check)
    if _db_error:
        _init_db()  # retry: the first attempt may have hit a cold DB
    info = {"db_dialect": engine.dialect.name, "on_vercel": settings.on_vercel,
            "secret_key_set": settings.secret_key != "dev-only-change-me",
            "ai_provider": settings.ai_provider, "ai_key_set": ai.configured(),
            "anthropic_key_kind": ("none" if not settings.anthropic_key else "sk-ant" if settings.anthropic_key.startswith("sk-ant") else "other"),
            "gemini_key_set": bool(settings.gemini_key),
            "build": (os.environ.get("VERCEL_GIT_COMMIT_SHA") or "local")[:7],
            "init_error": _db_error}
    try:
        with engine.connect() as conn:
            conn.execute(text("select 1"))
        info["db_ok"] = True
    except Exception as exc:
        info["db_ok"] = False
        info["db_error"] = f"{type(exc).__name__}: {str(exc).splitlines()[0][:200] if str(exc) else ''}"
        info["hint"] = _db_hint()
    if check_ai and ai.configured() and settings.ai_mode != "mock":  # one tiny real call: verifies key + model
        try:
            ai.ping()
            info["ai_ok"] = True
        except Exception as exc:
            info["ai_ok"] = False
            info["ai_error"] = f"{type(exc).__name__} {getattr(exc, 'status_code', '')}: {str(exc)[:200]}"
    info["ai_model"] = ai.model_name()
    return JSONResponse(info, status_code=200 if info["db_ok"] and not _db_error else 503)


@app.exception_handler(SQLAlchemyError)
async def _db_failure(request: Request, exc: SQLAlchemyError):
    log.exception("Database error on %s %s", request.method, request.url.path)
    body = ("<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<body style='font-family:system-ui;max-width:34rem;margin:3rem auto;padding:0 1rem'>"
            "<h1>We couldn't save that</h1><p>The database isn't available right now. Please try again shortly.</p>"
            f"<p style='color:#666;font-size:.9rem'>{_db_hint() if not settings.is_prod or settings.on_vercel else ''}</p>")
    return HTMLResponse(body, status_code=503)
