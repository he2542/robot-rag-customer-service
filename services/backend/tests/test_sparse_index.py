"""Offline contracts for persistent sparse retrieval; SQL execution is tested in PostgreSQL."""
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from src import config, cli
from src.crud import knowledge
from src.services import retrieval
from src.services.keyword import tokenize, sparse_document_text, sparse_query_tokens
from src.services.rerank import RerankResult


@pytest.mark.parametrize("value,ok", [("postgres", True), ("memory", True), ("invalid", False), ("", False)])
def test_config(value, ok):
    result = subprocess.run([sys.executable, "-c", "from src.config import sparse_backend; print(sparse_backend)"],
                            env={**os.environ, "RAG_SPARSE_BACKEND": value}, capture_output=True, text=True)
    assert (result.returncode == 0) == ok
    assert value in result.stdout if ok else "RAG_SPARSE_BACKEND" in result.stderr


def test_tokenizer_shared_and_safe():
    text = "ＷＩＦＩ ２.４Ｇ H13 E-01 电池 电池 的！: & | '"
    assert sparse_document_text(text).split() == tokenize(text)
    assert sparse_query_tokens(text) == list(dict.fromkeys(tokenize(text)))
    assert sparse_query_tokens("的 呢 | : '") == []


class RecordingConnection:
    def __init__(self, results=()):
        self.calls = []
        self.results = iter(results)
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def execute(self, sql, params):
        self.calls.append((sql, params))
        return next(self.results, SimpleNamespace(fetchall=lambda: []))


def bind(monkeypatch, connection):
    monkeypatch.setattr(knowledge, "connect", lambda: connection)
    monkeypatch.setattr(knowledge, "check_embedding_configuration", lambda *_: None)


def test_parameterized_or_query_and_scope(monkeypatch):
    connection = RecordingConnection()
    bind(monkeypatch, connection)
    terms = ["x'); DROP TABLE rag_chunks;--", "电池", ":|!", ""]
    assert knowledge.search_sparse_chunks(["hash"], "base", terms, 10,
                                          doc_categories=["maintenance"], sources=["a.txt"]) == []
    sql, params = connection.calls[0]
    assert "plainto_tsquery('simple', t)" in sql and "numnode(plainto_tsquery('simple', t)) > 0" in sql
    assert "c.search_vector @@ q_terms.tq" in sql and "ts_rank(c.search_vector, q_terms.tq, 1)" in sql
    assert "DROP TABLE" not in sql and "maintenance" not in sql
    assert terms[:-1] in params and params[-1] == 10
    json_params = [p.obj for p in params if hasattr(p, "obj")]
    expected_scope = [{"knowledge_base": "base"}, {"doc_category": "maintenance"}, {"source": "a.txt"}]
    assert json_params == expected_scope + expected_scope


@pytest.mark.parametrize("kwargs", [{"tokens": []}, {"tokens": [" "]}, {"doc_categories": []}, {"sources": []}])
def test_empty_search_never_connects(monkeypatch, kwargs):
    def forbidden(): raise AssertionError("empty search connected")
    monkeypatch.setattr(knowledge, "connect", forbidden)
    options = dict(document_hashes=["h"], knowledge_base="kb", tokens=["电池"], limit=10)
    options.update(kwargs)
    assert knowledge.search_sparse_chunks(**options) == []


@pytest.mark.parametrize("apply", [False, True])
def test_batched_backfill(monkeypatch, apply):
    rows = [("00000000-0000-0000-0000-000000000001", "ＷＩＦＩ 电池")]
    result = SimpleNamespace(rowcount=1, fetchone=lambda: (1,))
    connection = RecordingConnection([SimpleNamespace(fetchall=lambda: rows), result,
                                      SimpleNamespace(fetchall=lambda: [])])
    bind(monkeypatch, connection)
    assert knowledge.backfill_sparse_index(apply=apply, batch_size=1) == {
        "scanned": 1, "pending": 1, "updated": int(apply)}
    sql, params = connection.calls[1]
    assert "IS DISTINCT FROM" in sql and ("UPDATE" in sql) == apply
    assert params[1] == [sparse_document_text(rows[0][1])]
    assert connection.calls[2][1] == (rows[0][0], 1)


@pytest.mark.parametrize("apply", [False, True])
def test_cli(monkeypatch, capsys, apply):
    calls = []
    monkeypatch.setattr(knowledge, "backfill_sparse_index", lambda **kw: calls.append(kw) or {"updated": int(apply)})
    monkeypatch.setattr(cli, "init_database", lambda: pytest.fail("implicit DDL"))
    assert cli.main(["backfill-sparse-index"] + (["--apply"] if apply else [])) == 0
    assert calls == [{"apply": apply}]
    assert '"updated"' in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["keyword", "hybrid", "vector"])
@pytest.mark.parametrize("reason", [None, "insufficient_candidates", "low_overlap", "low_rerank_score"])
def test_postgres_routes_bridge_filters_and_fallback(monkeypatch, mode, reason):
    monkeypatch.setattr(config, "sparse_backend", "postgres")
    monkeypatch.setattr(config, "metadata_prefilter_enabled", True)
    monkeypatch.setattr(config, "query_expansion_enabled", True)
    monkeypatch.setattr(config, "rerank_enabled", True)
    monkeypatch.setattr(config, "retrieval_top_k", 1)
    monkeypatch.setattr(retrieval, "infer_category", lambda _: "after_sales")
    monkeypatch.setattr(retrieval, "load_internal_files", lambda: [SimpleNamespace(document_hash="h")])
    def forbidden(*a, **kw): raise AssertionError("postgres read memory corpus")
    monkeypatch.setattr(retrieval, "scoped_chunks", forbidden)
    monkeypatch.setattr(retrieval, "KeywordIndex", forbidden)
    calls, embeds, ranks = [], [], []
    def read(*args, **filters):
        calls.append((args, filters))
        if filters and reason == "insufficient_candidates": return []
        text = "无关" if filters and reason == "low_overlap" else "回不去底座 充电座"
        return [(text, {}, "h", "sub" if filters else "full")]
    monkeypatch.setattr(retrieval, "search_sparse_chunks", read)
    monkeypatch.setattr(retrieval, "nearest_chunks", read)
    def embed(q):
        embeds.append(q)
        return [1.] + [0.] * (config.embedding_dimensions - 1)
    def rerank(q, docs):
        ranks.append(q)
        low = docs and docs[0].id == "sub" and reason == "low_rerank_score"
        return RerankResult(docs, "success", None, 0, [0.1 if low else 0.9] * len(docs))
    instance = retrieval.InternalKnowledgeRetriever(SimpleNamespace(embed_query=embed), SimpleNamespace(rerank=rerank))
    instance.search("回不去底座", mode)
    assert instance.diagnostics["sparse_backend"] == "postgres"
    assert instance.diagnostics["query_expanded"] == (mode != "vector")
    assert len(embeds) == int(mode != "keyword")
    should_fallback = reason in {"insufficient_candidates", "low_overlap"} or (reason == "low_rerank_score" and mode == "hybrid")
    assert instance.diagnostics["fallback"] == should_fallback
    if should_fallback: assert instance.diagnostics["reason"] == reason
    assert all(q == "回不去底座" for q in ranks)
    assert any(filters == {"doc_categories": ["after_sales"]} for _, filters in calls)
    if mode != "vector":
        assert any(args[2] == sparse_query_tokens("回不去底座 充电座 回充传感器") for args, _ in calls)
    calls.clear()
    instance.search("回不去底座", mode, sources=["a.txt"])
    assert all(filters == {"sources": ["a.txt"]} for _, filters in calls)
    assert not instance.diagnostics["fallback"]
