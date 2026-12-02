import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import models  # noqa: F401  (register tables)
from .config import settings
from .db import Base, engine
from .routes import LoginRequired, render, router


# Create tables at import time (idempotent). Serverless hosts may not run ASGI lifespan events.
try:
    Base.metadata.create_all(engine)
except Exception:  # pragma: no cover - surfaced in logs; requests will fail loudly if the DB is down
    logging.getLogger(__name__).exception("Could not create tables")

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
