import json
import logging
from concurrent.futures import ThreadPoolExecutor
import pytest
from fastapi.testclient import TestClient
from src import config, dependencies
from src.main import create_app
from src.services.rate_limit import RateLimiter, client_key
from src.services.session_auth import SessionAuth


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(config, "rate_limit_requests", 2)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "private-api-key")
    calls = []
    class Fake:
        def stream_answer(self, query, session_id, **kwargs):
            calls.append(session_id)
            yield {"sources": []}
            yield {"content": "private-answer"}
    app = create_app()
    app.dependency_overrides[dependencies.get_knowledge_status] = lambda: {"ready": True}
    app.dependency_overrides[dependencies.get_rag_factory] = lambda: lambda: Fake()
    return app, calls


def post(client, session="one", **kwargs):
    return client.post("/api/chat", json={"input": "private-question", "session_id": session}, **kwargs)


def test_rate_window_and_bounds():
    now = [0]
    limiter = RateLimiter(1, 10, 2, lambda: now[0])
    assert limiter.check("a") == 0
    assert limiter.check("a") == 10
    assert limiter.check("b") == 0
    assert limiter.check("c") > 0
    assert len(limiter._clients) == 2
    now[0] = 10
    assert limiter.check("a") == 0
    assert all(RateLimiter(0).check("a") == 0 for _ in range(30))


def test_proxy_key():
    assert client_key("host", "1.2.3.4, 5.6.7.8", False) == "host"
    assert client_key("host", "1.2.3.4, 5.6.7.8", True) == "1.2.3.4"
    assert client_key("host", "invalid", True) == "host"


def test_rate_http_and_expiry(setup):
    app, calls = setup
    now = [0]
    app.state.rate_limiter.clock = lambda: now[0]
    client = TestClient(app)
    assert post(client).status_code == 200
    assert post(client).status_code == 200
    response = post(client)
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0
    assert len(calls) == 2
    now[0] = 61
    assert post(client).status_code == 200


@pytest.mark.parametrize("token", [None, "forged", "0" * 64 + "." + "1" * 64])
def test_ownership_blocks_before_model(setup, token):
    app, calls = setup
    app.state.rate_limiter = RateLimiter(0)
    first = TestClient(app)
    response = post(first)
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["set-cookie"]
    assert post(first).status_code == 200
    other = TestClient(app)
    assert post(other, headers={"X-Session-Token": token} if token else {}).status_code == 403
    assert len(calls) == 2
    assert post(other, "other").status_code == 200
    assert post(TestClient(app), headers={"X-Session-Token": response.headers["X-Session-Token"]}).status_code == 200


def test_restart_and_concurrent_binding(tmp_path):
    def claim(_):
        try:
            return SessionAuth(tmp_path).authorize("shared", [])
        except PermissionError:
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        tokens = list(pool.map(claim, range(4)))
    token = next(t for t in tokens if t)
    assert sum(t is not None for t in tokens) == 1
    assert SessionAuth(tmp_path).authorize("shared", [token]) == token
    assert SessionAuth(tmp_path, enabled=False).authorize("shared", []) is None


def test_telemetry(setup, caplog):
    app, _ = setup
    caplog.set_level(logging.INFO, logger="robot_rag.telemetry")
    response = post(TestClient(app))
    records = [json.loads(r.message) for r in caplog.records if r.name == "robot_rag.telemetry"]
    assert len(records) == 1
    record = records[0]
    assert record["status"] == "ok"
    assert record["request_id"] and record["mode"] and record["sparse_backend"]
    assert set(record["timings_ms"]) == {x + "_ms" for x in ["rewrite", "vector", "sparse", "rerank", "retrieval", "ttft", "total"]}
    assert all(v >= 0 for v in record["timings_ms"].values())
    assert set(record["retrieval_meta"]) == {"source_count", "prefilter_applied", "prefilter_fallback", "prefilter_reason", "query_expanded", "expansion_term_count", "rerank_status"}
    text = json.dumps(records)
    for secret in ["private-api-key", "private-question", "private-answer", response.headers["X-Session-Token"]]:
        assert secret not in text
