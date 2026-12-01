"""Query embedding and document adaptation for the managed corpus."""
import math
from contextvars import ContextVar
from threading import Lock
import psycopg
from langchain_core.documents import Document
from src import config
from .corpus import KNOWLEDGE_BASE, SCOPE_NOTE, load_internal_files
from src.crud.knowledge import nearest_chunks, chunk_counts, scoped_chunks, search_sparse_chunks
from .keyword import KeywordIndex
from .rerank import Reranker
from .telemetry import timed, stage, diagnostics, rerank_status
from .metadata import infer_category
from .keyword import tokenize, sparse_query_tokens
from .query_expansion import expand_query

_diagnostics = ContextVar("metadata_prefilter_diagnostics", default=None)


def as_documents(rows) -> list[Document]:
    return [Document(id=str(chunk_id), page_content=content,
                     metadata={**metadata, "document_hash": digest})
            for content, metadata, digest, chunk_id in rows]


def reciprocal_rank_fusion(rankings: list[list[Document]], limit: int,
                           constant: int = 60, *, weights=None) -> list[Document]:
    """RRF with optional route weights; duplicates within a route count once."""
    if constant < 1 or limit < 1:
        raise ValueError("RRF constant and limit must be positive")
    weights = [1.0] * len(rankings) if weights is None else weights
    if len(weights) != len(rankings) or any(not math.isfinite(w) or w <= 0 for w in weights):
        raise ValueError("RRF requires one positive finite weight per route")
    scores, documents = {}, {}
    for ranking, weight in zip(rankings, weights):
        seen = set()
        for rank, document in enumerate(ranking, 1):
            if not document.id:
                raise ValueError("RRF requires a stable chunk ID")
            if document.id in seen:
                continue
            seen.add(document.id)
            documents.setdefault(document.id, document)
            scores[document.id] = scores.get(document.id, 0.0) + weight / (constant + rank)
    ordered = sorted(scores, key=lambda key: (-scores[key], key))
    return [documents[key] for key in ordered[:limit]]


class InternalKnowledgeRetriever:
    def __init__(self, embedding, reranker=None):
        self.embedding = embedding
        self.reranker = reranker if reranker is not None else Reranker()
        self._keyword_lock = Lock()
        self._keyword_signature = None
        self._keyword_index = None

    @property
    def diagnostics(self):
        return dict(_diagnostics.get() or {})

    def invoke(self, query: str, **filters) -> list[Document]:
        with stage("retrieval"):
            try:
                return self.search(query, **filters)
            finally:
                diagnostics(self.diagnostics)

    def search(self, query: str, mode: str | None = None, *, doc_categories=None, sources=None) -> list[Document]:
        mode = config.retrieval_mode if mode is None else mode
        if mode not in {"vector", "keyword", "hybrid"}:
            raise ValueError("Unknown retrieval mode")
        automatic = (config.metadata_prefilter_enabled and doc_categories is None and sources is None)
        category = infer_category(query) if automatic else None
        filters = {key: value for key, value in {
            "doc_categories": [category] if category else doc_categories, "sources": sources,
        }.items() if value is not None}
        diagnostics = {"prefilter_applied": bool(category), "fallback": False,
                       "category": category, "reason": None, "explicit_filter": bool(filters) and not category,
                       "query_expanded": False, "expansion_terms": [], "sparse_backend": config.sparse_backend}
        _diagnostics.set(diagnostics)
        cache = {}
        candidates = (self.rankings(query, mode, **filters, _embedding_cache=cache)[mode]
                      if filters else self.rankings(query, mode)[mode])
        if category:
            terms = set(tokenize(query))
            overlap = max((len(terms & set(tokenize(doc.page_content))) / max(len(terms), 1)
                           for doc in candidates), default=0)
            reason = ("insufficient_candidates" if len(candidates) < config.retrieval_top_k else
                      "low_overlap" if overlap < 0.35 else None)
            if reason:
                diagnostics.update(fallback=True, reason=reason)
                candidates = self.rankings(query, mode, _embedding_cache=cache)[mode]
        if mode == "hybrid" and config.rerank_enabled:
            result = self._rerank(query, candidates)
            if (category and not diagnostics["fallback"] and result.status == "success"
                    and (not result.scores or result.scores[0] < max(config.rerank_min_score, 0.5))):
                diagnostics.update(fallback=True, reason="low_rerank_score")
                baseline = self.rankings(query, mode, _embedding_cache=cache)[mode]
                if [doc.id for doc in baseline] != [doc.id for doc in candidates]:
                    result = self._rerank(query, baseline)
            if (result.status == "success" and result.scores
                    and config.rerank_min_score > 0
                    and result.scores[0] < config.rerank_min_score):
                return []
            candidates = result.documents
        return candidates[:config.retrieval_top_k]

    @timed("rerank")
    def _rerank(self, query, documents):
        result = self.reranker.rerank(query, documents)
        rerank_status(result.status)
        return result

    def rankings(self, query: str, mode: str = "hybrid", *, doc_categories=None, sources=None,
                 _embedding_cache=None) -> dict[str, list[Document]]:
        """Internal diagnostics for evaluation, never exposed as a public route."""
        if mode not in {"vector", "keyword", "hybrid"}:
            raise ValueError("Unknown retrieval mode")
        if len(query) > 4000:
            raise ValueError("Query must not exceed 4000 characters")
        if not query.strip():
            return {"vector": [], "keyword": [], "hybrid": []}
        files = load_internal_files()
        hashes = [file.document_hash for file in files]
        filters = {key: value for key, value in {"doc_categories": doc_categories, "sources": sources}.items()
                   if value is not None}
        vector_documents = self._vector_search(query, hashes, _embedding_cache, **filters) if mode != "keyword" else []
        index = (self._get_keyword_index(hashes, **filters)
                 if mode != "vector" and config.sparse_backend == "memory" else None)
        @timed("sparse")
        def sparse_search(text):
            if config.sparse_backend == "memory":
                return index.search(text, config.retrieval_candidate_k)
            return as_documents(search_sparse_chunks(
                hashes, KNOWLEDGE_BASE, sparse_query_tokens(text), config.retrieval_candidate_k, **filters))
        keyword_documents = sparse_search(query) if mode != "vector" else []
        expansion_documents = []
        expansion = expand_query(query) if mode != "vector" and config.query_expansion_enabled else None
        if expansion and expansion.expanded:
            # memory 后端复用同一快照；postgres 后端直接走持久化稀疏索引查询。
            expansion_documents = sparse_search(expansion.retrieval_query)
            diagnostics = _diagnostics.get()
            if diagnostics is not None:
                diagnostics.update(query_expanded=True, expansion_terms=list(expansion.terms))
        routes = [vector_documents, keyword_documents]
        weights = [1.0, 1.0]
        if expansion_documents:
            routes.append(expansion_documents)
            weights.append(0.5)
        fused = (reciprocal_rank_fusion(routes,
                                       config.retrieval_candidate_k * 2, config.retrieval_rrf_k, weights=weights)
                 if mode == "hybrid" else [])
        if expansion_documents:
            keyword_documents = reciprocal_rank_fusion(
                [keyword_documents, expansion_documents], config.retrieval_candidate_k * 2,
                config.retrieval_rrf_k, weights=[1.0, 0.5])
        return {"vector": vector_documents, "keyword": keyword_documents, "hybrid": fused}

    @timed("vector")
    def _vector_search(self, query, hashes, cache=None, **filters):
        vector = cache.get("vector") if cache is not None else None
        if vector is None:
            vector = self.embedding.embed_query(query)
        if (len(vector) != config.embedding_dimensions
                or not all(math.isfinite(value) for value in vector) or not any(vector)):
            raise ValueError("查询向量维度或数值无效")
        if cache is not None:
            cache["vector"] = vector
        return as_documents(nearest_chunks(hashes, KNOWLEDGE_BASE, vector,
                                          config.retrieval_candidate_k, **filters))

    @timed("sparse")
    def _get_keyword_index(self, hashes, **filters):
        # Query the database each time: an import completing under unchanged file
        # hashes must invalidate a previously empty/partial cached index too.
        rows = scoped_chunks(hashes, KNOWLEDGE_BASE, **filters)
        signature = tuple((str(row[3]), row[0], repr(row[1])) for row in rows)
        with self._keyword_lock:
            if signature != self._keyword_signature:
                self._keyword_index = KeywordIndex(as_documents(rows))
                self._keyword_signature = signature
            index = self._keyword_index
        return index

def internal_knowledge_status() -> dict:
    try:
        files = load_internal_files()
        counts = chunk_counts([file.document_hash for file in files], KNOWLEDGE_BASE)
        items = [{"filename": file.filename, "chunks": counts.get(file.document_hash, 0)}
                 for file in files]
        return {"ready": all(item["chunks"] > 0 for item in items),
                "files": items, "chunk_count": sum(counts.values()), "scope_note": SCOPE_NOTE}
    except (OSError, UnicodeError, psycopg.Error, ValueError):
        return {"ready": False, "files": [], "chunk_count": 0, "scope_note": SCOPE_NOTE}
