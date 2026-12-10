from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from .api.routes import router
from .config import get_settings
from .db import create_all
from .services.execution import recover_interrupted

log = logging.getLogger("qa_agent")


@asynccontextmanager
async def lifespan(app: FastAPI):
    create_all()
    n = recover_interrupted()
    if n:
        log.warning("Marked %s interrupted execution(s) after restart; they can be retried.", n)
    from .services import scheduler

    scheduler.start_background()  # scheduled regression runs (QA_SCHEDULER=off disables it)
    yield
    scheduler.stop_background()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(title="Jira-Driven S2T QA Validation Agent", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=s.cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError):  # database down, locked or failing
        log.error("Database error on %s: %s", request.url.path, str(exc).splitlines()[0][:300])
        return JSONResponse({"detail": "The database is not available right now; nothing was changed. Try again shortly."}, status_code=503)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):  # never leak internals
        log.exception("Unhandled error on %s", request.url.path)
        return JSONResponse({"detail": "Internal error; see server logs"}, status_code=500)

    app.include_router(router)

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    def api_not_found(path: str):  # unknown API paths: JSON 404 for every method (never the page or a 405)
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    @app.get("/healthz")
    def health():
        return {"ok": True}

    dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if dist.exists():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        @app.get("/{path:path}")
        def spa(path: str):
            if path == "api":
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            f = (dist / path).resolve()
            if path and f.is_file() and dist in f.parents:
                return FileResponse(f)
            return FileResponse(dist / "index.html")

    return app


app = create_app()
