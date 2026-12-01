"""Request-local numeric telemetry across ASGI streaming and worker threads."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
import logging
from time import perf_counter
from uuid import uuid4

logger = logging.getLogger("robot_rag.telemetry")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)
from src import config
current = ContextVar("chat_telemetry", default=None)


@contextmanager
def stage(name):
    record = current.get()
    start = perf_counter()
    try:
        yield
    finally:
        if record is not None:
            record["timings_ms"][name + "_ms"] += (perf_counter() - start) * 1000


def timed(name):
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with stage(name):
                return function(*args, **kwargs)
        return wrapped
    return decorate


def observe(payload):
    record = current.get()
    if record is None:
        return
    if "sources" in payload:
        record["retrieval_meta"]["source_count"] = len(payload["sources"])
    if payload.get("content") and record["timings_ms"]["ttft_ms"] == 0:
        record["timings_ms"]["ttft_ms"] = (perf_counter() - record["started"]) * 1000
    if "error" in payload:
        record["status"] = "error"


class ChatTelemetry:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/api/chat" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        record = dict(request_id=uuid4().hex, status="error", mode=config.retrieval_mode,
                      sparse_backend=config.sparse_backend, started=perf_counter(),
                      timings_ms={key + "_ms": 0.0 for key in
                                  ("rewrite", "vector", "sparse", "rerank", "retrieval", "ttft", "total")},
                      retrieval_meta=dict(source_count=0, prefilter_applied=False,
                          prefilter_fallback=False, prefilter_reason=None, query_expanded=False,
                          expansion_term_count=0, rerank_status="disabled"))
        token = current.set(record)

        async def measured_send(message):
            if message["type"] == "http.response.start":
                code = message["status"]
                record["status"] = {429: "rate_limited", 403: "forbidden"}.get(code, "ok" if code < 400 else "error")
            await send(message)
        try:
            await self.app(scope, receive, measured_send)
        finally:
            record["timings_ms"]["total_ms"] = (perf_counter() - record.pop("started")) * 1000
            logger.info(json.dumps(record, ensure_ascii=False))
            current.reset(token)


def diagnostics(values):
    record = current.get()
    if record is not None:
        record["retrieval_meta"].update(
            prefilter_applied=bool(values.get("prefilter_applied")),
            prefilter_fallback=bool(values.get("fallback")),
            prefilter_reason=values.get("reason"),
            query_expanded=bool(values.get("query_expanded")),
            expansion_term_count=len(values.get("expansion_terms", [])))


def refused():
    record = current.get()
    if record is not None:
        record["status"] = "refused"


def rerank_status(status):
    record = current.get()
    if record is not None:
        record["retrieval_meta"]["rerank_status"] = status
