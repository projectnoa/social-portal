"""FastAPI application factory."""

from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from .. import media
from ..config import Config, load_config
from ..core import STATIC_DIR, TEMPLATES_DIR, Portal
from ..security import LoginThrottle
from ..timeutil import ago, until
from ..workers import Workers
from . import auth, engagement_routes, inbox, pages, post_routes, settings_routes
from .deps import LoginRequired, SetupRequired, context_processor, redirect, render

# blob: lets the new-post page preview and edit the chosen photos without uploading them first
CSP = ("default-src 'self'; img-src 'self' data: blob: https:; media-src 'self' blob: https:; style-src 'self'; "
       "script-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")


def _filesize(size) -> str:
    if not size:
        return "-"
    size = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def create_app(config: Config | None = None, portal: Portal | None = None) -> FastAPI:
    config = config or load_config()
    portal = portal or Portal(config)
    workers = Workers(portal)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if config.workers:
            workers.start()
        yield
        await workers.stop()
        await portal.close()

    app = FastAPI(title="Social portal", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.portal = portal
    app.state.workers = workers
    app.state.throttle = LoginThrottle()

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR), context_processors=[context_processor])
    templates.env.filters.update(dt=portal.format_time, ago=ago, until=until, filesize=_filesize)
    templates.env.globals.update(KIND_LABELS=media.KIND_LABELS, ratio_label=media.ratio_label)
    app.state.templates = templates

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.add_middleware(SessionMiddleware, secret_key=portal.session_key, session_cookie="social_portal",
                       max_age=30 * 86400, same_site="lax", https_only=config.tls)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        target = "/login" if exc.next_url in ("/", "") else f"/login?next={quote(exc.next_url, safe='/')}"
        return redirect(target)

    @app.exception_handler(SetupRequired)
    async def _setup_required(request: Request, exc: SetupRequired):
        return redirect("/setup")

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith(("/static/", "/healthz")):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        titles = {400: "Something's not right", 403: "Not allowed", 404: "Not found", 405: "Not allowed"}
        return render(request, "error.html", status_code=exc.status_code,
                      title=titles.get(exc.status_code, "Error"), detail=exc.detail)

    for module in (auth, pages, inbox, post_routes, engagement_routes, settings_routes):
        app.include_router(module.router)
    return app
