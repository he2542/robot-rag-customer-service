"""Application assembly. Run: uvicorn src.main:app."""
import os
from contextlib import asynccontextmanager
from src.text import warm_tokenizer
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from src.config import PROJECT_ROOT
from src import config
from src.services.rate_limit import RateLimiter
from src.services.session_auth import SessionAuth
from src.services.telemetry import ChatTelemetry
from src.routes.chat import router as chat_router
from src.routes.knowledge import router as knowledge_router
from src.routes.health import router as health_router


@asynccontextmanager
async def lifespan(app):
    warm_tokenizer()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="智能客服 RAG API", version="1.0.0", lifespan=lifespan)
    app.state.rate_limiter = RateLimiter(config.rate_limit_requests, config.rate_limit_window_seconds)
    app.state.session_auth = SessionAuth(config.DATA_ROOT, config.session_secret, config.session_ownership_enabled)
    app.add_middleware(ChatTelemetry)
    app.add_middleware(CORSMiddleware,
                       allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
                       expose_headers=["X-Session-Token"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
    app.include_router(health_router)
    app.include_router(knowledge_router)
    app.include_router(chat_router)
    frontend_dist = PROJECT_ROOT.parent / "frontend" / "dist"
    if os.environ.get("RAG_SERVE_FRONTEND") == "1" and frontend_dist.is_dir():
        app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="frontend")
    return app


app = create_app()
