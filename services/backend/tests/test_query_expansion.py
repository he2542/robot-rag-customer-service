import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from langchain_core.documents import Document

from evaluation.query_expansion import corpus_documents, evaluate
from src import config
from src.services import retrieval
from src.services.keyword import KeywordIndex
from src.services.query_expansion import BRIDGES, MAX_EXPANSION_TERMS, expand_query
from src.services.rerank import RerankResult


@pytest.mark.parametrize("query,terms", [
    ("回不去底座", ("充电座", "回充传感器")),
    ("转圈圈", ("驱动轮", "万向轮")),
    ("拖地不出水", ("水箱", "出水管", "出水量")),
    ("吸不干净", ("尘盒", "滤网", "风道", "吸力")),
    ("连不上网", ("WiFi", "2.4G", "路由器")),
    ("毛发缠住怎么清理", ("主刷", "边刷", "缠绕")),
    ("乱撞", ("避障摄像头", "防撞条")),
    ("声音很大", ("噪音", "异响")),
    ("养猫买哪种", ("防缠绕", "主刷")),
    ("懒得倒垃圾", ("自动集尘", "集尘袋")),
])
def test_bridges(query, terms):
    result = expand_query(query)
    assert result.query == query and result.expanded
    assert result.terms == terms
    assert result.retrieval_query == query + " " + " ".join(terms)
    assert not expand_query(result.retrieval_query).expanded


@pytest.mark.parametrize("query", [
    "充电座回不去底座怎么办", "水箱不出水", "主刷毛发缠住怎么清理",
    "ＷｉＦｉ连不上网", "2.4G配不上网", "滤网吸不干净", "今天星期几", "", "   ",
])
def test_standard_and_unmatched_queries_are_unchanged(query):
    result = expand_query(query)
    assert not result.expanded and not result.terms and result.retrieval_query == query


def test_bound_deduplication_and_compound_idempotence():
    query = "毛发缠住，头发缠住，墙边扫不到，转圈圈，连不上网"
    result = expand_query(query)
    assert len(result.terms) == MAX_EXPANSION_TERMS
    assert len(set(result.terms)) == len(result.terms)
    assert not expand_query(result.retrieval_query).expanded


@pytest.fixture(scope="module")
def documents():
    return corpus_documents()


def test_all_target_terms_exist_in_real_corpus(documents):
    text = "\n".join(d.page_content for d in documents)
    assert len(documents) == 810
    for _, targets in BRIDGES:
        assert all(term in text for term in targets)


@pytest.fixture
def retriever(monkeypatch):
    monkeypatch.setattr(config, "query_expansion_enabled", True)
    monkeypatch.setattr(config, "metadata_prefilter_enabled", False)
    monkeypatch.setattr(config, "rerank_enabled", True)
    monkeypatch.setattr(config, "retrieval_candidate_k", 10)
    monkeypatch.setattr(config, "retrieval_top_k", 6)
    monkeypatch.setattr(config, "retrieval_rrf_k", 60)
    monkeypatch.setattr(retrieval, "load_internal_files", lambda: [SimpleNamespace(document_hash="h")])
    rows = [("回不去底座", {}, "h", "original"),
            ("充电座 回充传感器", {}, "h", "bridge"), ("无关文本", {}, "h", "other")]
    reads, embeds, reranks = [], [], []
    def scoped(*args, **filters):
        reads.append(filters)
        return rows[:1] if filters.get("doc_categories") else rows
    def embed(query):
        embeds.append(query)
        return [1.0] + [0.0] * (config.embedding_dimensions - 1)
    def rerank(query, docs):
        reranks.append((query, list(docs)))
        return RerankResult(docs, "success", None, 0, [0.9] * len(docs))
    monkeypatch.setattr(retrieval, "scoped_chunks", scoped)
    monkeypatch.setattr(retrieval, "nearest_chunks", lambda *args, **kw: rows[:1])
    instance = retrieval.InternalKnowledgeRetriever(SimpleNamespace(embed_query=embed),
                                                   SimpleNamespace(rerank=rerank))
    return instance, reads, embeds, reranks


@pytest.mark.parametrize("mode", ["keyword", "hybrid", "vector"])
def test_routes_cost_original_query_and_diagnostics(retriever, monkeypatch, mode):
    instance, reads, embeds, reranks = retriever
    queries = []
    search = KeywordIndex.search
    def record(index, query, limit):
        queries.append(query)
        return search(index, query, limit)
    monkeypatch.setattr(KeywordIndex, "search", record)
    result = instance.search("回不去底座", mode)
    assert result[0].id == "original"
    assert embeds == ([] if mode == "keyword" else ["回不去底座"])
    assert len(reads) == (0 if mode == "vector" else 1)
    assert queries == ([] if mode == "vector" else ["回不去底座", "回不去底座 充电座 回充传感器"])
    assert ("bridge" in [d.id for d in result]) == (mode != "vector")
    assert instance.diagnostics["query_expanded"] == (mode != "vector")
    assert instance.diagnostics["expansion_terms"] == ([] if mode == "vector" else ["充电座", "回充传感器"])
    assert len(reranks) == (1 if mode == "hybrid" else 0)
    if reranks:
        assert reranks[0][0] == "回不去底座"
    instance.search("充电座", mode)
    assert not instance.diagnostics["query_expanded"] and instance.diagnostics["expansion_terms"] == []


def test_disabled_switch_skips_expansion_entirely(retriever, monkeypatch):
    instance, reads, embeds, reranks = retriever
    monkeypatch.setattr(config, "query_expansion_enabled", False)
    def forbidden(*args):
        raise AssertionError("Expansion called while disabled")
    monkeypatch.setattr(retrieval, "expand_query", forbidden)
    assert [d.id for d in instance.search("回不去底座", "keyword")] == ["original"]
    assert not instance.diagnostics["query_expanded"]


@pytest.mark.parametrize("value,expected", [("0", False), ("1", True), ("false", False), ("true", True)])
def test_environment_switch(value, expected):
    result = subprocess.run([sys.executable, "-c", "from src.config import query_expansion_enabled; print(query_expansion_enabled)"],
                            env={**os.environ, "RAG_QUERY_EXPANSION_ENABLED": value},
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == str(expected)


@pytest.mark.parametrize("mode", ["keyword", "hybrid"])
def test_prefilter_fallback_uses_original_overlap_and_cached_embedding(retriever, monkeypatch, mode):
    instance, reads, embeds, reranks = retriever
    monkeypatch.setattr(config, "metadata_prefilter_enabled", True)
    monkeypatch.setattr(retrieval, "infer_category", lambda q: "after_sales")
    instance.search("回不去底座", mode)
    assert instance.diagnostics["fallback"]
    assert instance.diagnostics["reason"] == "insufficient_candidates"
    assert instance.diagnostics["query_expanded"]
    assert reads == [{"doc_categories": ["after_sales"]}, {}]
    assert len(embeds) == (1 if mode == "hybrid" else 0)
    assert len(reranks) == (1 if mode == "hybrid" else 0)
    reads.clear()
    instance.search("回不去底座", mode, sources=["故障排除.txt"])
    assert reads == [{"sources": ["故障排除.txt"]}]
    assert not instance.diagnostics["fallback"]


def test_weighted_rrf_original_route_dominates_and_deduplicates():
    a, b = [Document(id=i, page_content=i) for i in ("a", "b")]
    assert retrieval.reciprocal_rank_fusion([[a], [b, b]], 10, weights=[1, .5]) == [a, b]
    assert retrieval.reciprocal_rank_fusion([[a, b], [b]], 10, weights=[1, .5]) == [b, a]
    for weights in ([1], [1, 0], [1, float("nan")]):
        with pytest.raises(ValueError):
            retrieval.reciprocal_rank_fusion([[a], [b]], 10, weights=weights)


def test_hybrid_fuses_three_independent_routes(retriever, monkeypatch):
    instance, _, _, _ = retriever
    docs = {key: Document(id=key, page_content=key) for key in ("vector", "original", "both", "extra")}
    monkeypatch.setattr(instance, "_vector_search", lambda *a, **kw: [docs["vector"], docs["both"]])
    def search(query, limit):
        return [docs["original"], docs["both"]] if query == "回不去底座" else [docs["both"], docs["extra"]]
    monkeypatch.setattr(instance, "_get_keyword_index", lambda *a, **kw: SimpleNamespace(search=search))
    ranked = instance.rankings("回不去底座")
    assert [d.id for d in ranked["vector"]] == ["vector", "both"]
    assert [d.id for d in ranked["hybrid"]] == ["both", "original", "vector", "extra"]
    assert [d.id for d in ranked["keyword"]] == ["both", "original", "extra"]


def test_overlap_remains_based_on_original_query(retriever, monkeypatch):
    instance, reads, _, _ = retriever
    monkeypatch.setattr(config, "metadata_prefilter_enabled", True)
    monkeypatch.setattr(config, "retrieval_top_k", 1)
    monkeypatch.setattr(retrieval, "infer_category", lambda q: "after_sales")
    document = Document(id="wifi", page_content="WiFi 2.4G 路由器")
    monkeypatch.setattr(KeywordIndex, "search", lambda *a: [document])
    instance.search("连不上网", "keyword")
    assert instance.diagnostics["reason"] == "low_overlap"
    assert reads == [{"doc_categories": ["after_sales"]}, {}]


def test_generation_receives_original_question(retriever):
    from langchain_core.chat_history import InMemoryChatMessageHistory
    from langchain_core.runnables import RunnableLambda
    from src.services.rag import RagService
    import json
    instance, _, _, _ = retriever
    payloads = []
    def model(prompt):
        payloads.append(json.loads(prompt.to_messages()[-1].content))
        return "回答[S1]"
    service = RagService(instance, RunnableLambda(model), lambda _: InMemoryChatMessageHistory())
    list(service.stream_answer("回不去底座", "expansion"))
    assert payloads[0]["question"] == "回不去底座"
    assert instance.diagnostics["query_expanded"]


def test_real_corpus_recall_and_standard_queries_never_change(documents):
    result = evaluate()
    assert result["summary"]["colloquial"]["after_hit@6"] == 8
    assert result["summary"]["colloquial"]["before_hit@6"] == 2
    index = KeywordIndex(documents)
    # 每个映射目标均作为标准问法验证完整候选顺序，而非仅比较命中率。
    for _, terms in BRIDGES:
        query = " ".join(terms) + "怎么检查？"
        assert not expand_query(query).expanded
        assert index.search(query, 10) == index.search(expand_query(query).retrieval_query, 10)
    for row in result["per_query"]:
        if not row["terms"]:
            assert row["before"] == row["after"]
        # 原题集保留所有已命中的指定证据，不允许 Hit@6 退化。
        if row["before_rank"] and row["before_rank"] <= 6:
            assert row["after_rank"] and row["after_rank"] <= 6


@pytest.fixture(autouse=True)
def memory_sparse_backend(monkeypatch):
    # These tests exercise immutable BM25 snapshots and their read counts.
    monkeypatch.setattr(config, "sparse_backend", "memory")
