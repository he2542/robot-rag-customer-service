"""HTTP/SSE transport; business preconditions live in services/rag.py."""
import logging
import json
from collections.abc import Callable
from typing import Iterator
from fastapi import APIRouter, Depends, HTTPException, Request
from src import config
from src.services.rate_limit import client_key
from src.services.telemetry import observe
from fastapi.responses import StreamingResponse
from src.dependencies import get_rag_factory, get_knowledge_status
from src.schemas.chat import ChatRequest
from src.services.rag import RagService, prepare_question, ChatUnavailable, EmptyQuestion

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["chat"])


def protect(http: Request):
    retry = http.app.state.rate_limiter.check(client_key(
        http.client.host if http.client else None, http.headers.get("x-forwarded-for"), config.trust_proxy_headers))
    if retry:
        raise HTTPException(429, "请求过于频繁，请稍后再试", headers={"Retry-After": str(retry)})


@router.post("/chat", dependencies=[Depends(protect)])
def chat(request: ChatRequest, http: Request, factory: Callable[[], RagService] = Depends(get_rag_factory),
         status: dict = Depends(get_knowledge_status)) -> StreamingResponse:
    try:
        token = http.app.state.session_auth.authorize(request.session_id,
            [http.headers.get("x-session-token"), http.cookies.get("robot_rag_owner")])
    except PermissionError:
        raise HTTPException(403, "无权访问该会话，请新建会话后重试")
    try:
        query = prepare_question(request.input, status)
    except ChatUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except EmptyQuestion as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def stream() -> Iterator[str]:
        try:
            filters = {key: value for key, value in {
                "doc_categories": request.doc_categories, "sources": request.sources,
            }.items() if value is not None}
            for payload in factory().stream_answer(query, request.session_id, **filters):
                observe(payload)
                yield sse_event(payload)
            yield sse_event("[DONE]")
        except Exception as exc:
            observe({"error": True})
            logger.error("Chat request failed (%s)", type(exc).__name__)
            yield sse_event({"error": "问答服务暂时不可用，请稍后重试"})

    response = StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})
    if token:
        response.headers["X-Session-Token"] = token
        response.set_cookie("robot_rag_owner", token, httponly=True, samesite="lax", secure=http.url.scheme == "https")
    return response


def sse_event(payload: dict | str) -> str:
    if payload == "[DONE]":
        return "data: [DONE]\n\n"
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
