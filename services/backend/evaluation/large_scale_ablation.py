"""Layer 1：300 题四组检索与精排全量消融评测脚本。

在真实 PostgreSQL 17（pgvector HNSW + tsvector GIN）、text-embedding-v4 与
qwen3-rerank 上对比四组策略：
  1. vector_only  : 纯向量检索（无口语桥接、无元数据预过滤、无精排）
  2. sparse_only  : 纯稀疏检索（PG17 GIN + SQL 实时 BM25 IDF）
  3. hybrid_rrf   : 双路 RRF 融合（无口语桥接、无元数据预过滤、无精排）
  4. v2_full      : 完整 v2.0.0（口语桥接 + 元数据预过滤及三档懒降级 + 加权 RRF + qwen3-rerank）

支持：
  - --dry-run：完全离线校验题集、语料锚点、去重、聚类结构与 API 调用预算，不连库、不计费；
  - Embedding / Rerank 本地持久化缓存（默认位于 .local/ 下），避免重复付费调用；
  - 复用 evaluation.paired_statistics.paired_binary 输出 95% 分源聚类置信区间与配对 p 值。

示例：
    python -m evaluation.large_scale_ablation --dry-run
    python -m evaluation.large_scale_ablation \
        --cache-dir ../../.local/large-scale-eval-20261206/cache \
        --output ../../.local/large-scale-eval-20261206/layer1_ablation.json
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import random
import time

from evaluation.paired_statistics import paired_binary, percentile


DEFAULT_DATASET = Path(__file__).resolve().parent / "benchmark_300.json"
DEFAULT_TOP_K = 6
STRATEGIES = ("vector_only", "sparse_only", "hybrid_rrf", "v2_full")

# 阿里云百炼公开参考单价（元 / 千 tokens，仅用于预算预估与开销透明披露）
EMBEDDING_PRICE_PER_1K = 0.0005
RERANK_PRICE_PER_1K = 0.0005


def _load_dataset(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    questions = data.get("questions", [])
    if not isinstance(questions, list) or not questions:
        raise ValueError(f"题集为空或格式非法: {path}")
    return data


def _load_corpus_texts(repo_root: Path) -> dict[str, str]:
    knowledge_dir = repo_root / "knowledge" / "robot"
    return {
        p.name: p.read_text(encoding="utf-8").replace("\r\n", "\n")
        for p in sorted(knowledge_dir.glob("*.txt"))
    }


def validate_dataset_offline(dataset_path: Path, repo_root: Path) -> dict:
    """离线校验题集格式、去重、标签完整性、语料锚点覆盖率与预估费用。"""
    data = _load_dataset(dataset_path)
    questions = data["questions"]
    corpus = _load_corpus_texts(repo_root)

    ids = [q["id"] for q in questions]
    queries = [q["query"] for q in questions]
    missing_fields = []
    missing_evidence = []
    sources = Counter()
    styles = Counter()
    clusters = defaultdict(set)

    required = ("id", "source", "cluster", "query", "evidence")
    for q in questions:
        for field in required:
            if not q.get(field):
                missing_fields.append((q.get("id"), field))
        src = q.get("source", "")
        ev = (q.get("evidence") or "").replace("\r\n", "\n")
        sources[src] += 1
        styles[q.get("style") or "unspecified"] += 1
        if src and q.get("cluster"):
            clusters[src].add(q["cluster"])
        if src not in corpus or ev not in corpus[src]:
            missing_evidence.append(q.get("id"))

    n = len(questions)
    est_embed_tokens = sum(max(8, int(len(q["query"]) * 1.2)) for q in questions)
    # 仅 v2_full 调用 qwen3-rerank；每题候选约 15–20 条切片，约 3500–4500 tokens
    est_rerank_calls_min = n
    est_rerank_calls_max = int(n * 1.12)  # 预留元数据预过滤回退触发少量二次精排
    est_rerank_tokens_max = est_rerank_calls_max * 4500
    est_embed_cost = est_embed_tokens / 1000 * EMBEDDING_PRICE_PER_1K
    est_rerank_cost_max = est_rerank_tokens_max / 1000 * RERANK_PRICE_PER_1K

    report = {
        "mode": "dry-run",
        "dataset": str(dataset_path),
        "version": data.get("version"),
        "total_questions": n,
        "unique_ids": len(set(ids)),
        "unique_queries": len(set(queries)),
        "duplicate_queries": n - len(set(queries)),
        "source_distribution": dict(sorted(sources.items())),
        "style_distribution": dict(sorted(styles.items())),
        "clusters_per_source": {k: len(v) for k, v in sorted(clusters.items())},
        "total_clusters": sum(len(v) for v in clusters.values()),
        "missing_required_fields": missing_fields,
        "missing_evidence_ids": missing_evidence,
        "valid": (
            n == len(set(ids)) == len(set(queries))
            and not missing_fields
            and not missing_evidence
            and len(sources) == 5
        ),
        "estimated_api_usage": {
            "embedding_calls": n,
            "estimated_embedding_tokens": est_embed_tokens,
            "estimated_embedding_cost_cny": round(est_embed_cost, 4),
            "rerank_calls_range": [est_rerank_calls_min, est_rerank_calls_max],
            "estimated_rerank_tokens_max": est_rerank_tokens_max,
            "estimated_rerank_cost_cny_max": round(est_rerank_cost_max, 4),
            "estimated_layer1_total_cny_max": round(est_embed_cost + est_rerank_cost_max, 4),
        },
    }
    return report


def _doc_matches_evidence(doc, source: str, evidence: str) -> bool:
    doc_src = str(doc.metadata.get("source", ""))
    if doc_src != source:
        return False
    return evidence.replace("\r\n", "\n") in doc.page_content.replace("\r\n", "\n")


def _compute_ndcg_at_k(ranked_docs: list, target_ids: set[str], k: int = 6) -> float:
    if not target_ids:
        return 0.0
    dcg = 0.0
    seen = set()
    for rank, doc in enumerate(ranked_docs[:k], 1):
        if doc.id in target_ids and doc.id not in seen:
            seen.add(doc.id)
            dcg += 1.0 / math.log2(rank + 1)
    ideal_hits = min(len(target_ids), k)
    idcg = sum(1.0 / math.log2(i + 1) for i in range(1, ideal_hits + 1))
    return dcg / idcg if idcg > 0 else 0.0


def _score_ranking(ranked_docs: list, target_ids: set[str], top_k: int = 6) -> dict:
    first_rank = next(
        (idx for idx, doc in enumerate(ranked_docs[:top_k], 1) if doc.id in target_ids),
        None,
    )
    return {
        "first_rank": first_rank,
        "hit@1": first_rank is not None and first_rank <= 1,
        "hit@4": first_rank is not None and first_rank <= 4,
        "hit@6": first_rank is not None and first_rank <= 6,
        "mrr@6": (1.0 / first_rank) if (first_rank is not None and first_rank <= 6) else 0.0,
        "ndcg@6": _compute_ndcg_at_k(ranked_docs, target_ids, top_k),
        "returned_ids": [doc.id for doc in ranked_docs[:top_k]],
        "returned_sources": [str(doc.metadata.get("source", "")) for doc in ranked_docs[:top_k]],
    }


def paired_continuous(rows: list[dict], replicates: int = 20000, seed: int = 20261111) -> dict:
    """对 MRR@6 / NDCG@6 等连续指标执行分源聚类 Bootstrap（95% CI）与配对聚类置换检验。"""
    groups: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    n = len(rows)
    before_mean = sum(r["before"] for r in rows) / n
    after_mean = sum(r["after"] for r in rows) / n
    obs_delta = after_mean - before_mean

    for r in rows:
        groups[r["source"]][r["cluster"]].append(float(r["after"]) - float(r["before"]))

    strata = []
    cluster_diffs = []
    for clusters in groups.values():
        aggregates = [(sum(vals), len(vals)) for vals in clusters.values()]
        weight = sum(size for _, size in aggregates) / n
        strata.append((aggregates, weight))
        for diff_sum, _ in aggregates:
            cluster_diffs.append(diff_sum / n)

    rng = random.Random(seed)
    boot_deltas = []
    for _ in range(replicates):
        total = 0.0
        for aggregates, weight in strata:
            resampled = rng.choices(aggregates, k=len(aggregates))
            total += weight * sum(s for s, _ in resampled) / sum(sz for _, sz in resampled)
        boot_deltas.append(total)

    # 聚类级别双侧符号翻转置换检验（保持源内聚类相关性）
    perm_rng = random.Random(seed + 1)
    extreme = 0
    abs_obs = abs(obs_delta)
    for _ in range(replicates):
        signed = sum(d if perm_rng.random() < 0.5 else -d for d in cluster_diffs)
        if abs(signed) >= abs_obs - 1e-12:
            extreme += 1
    p_value = (extreme + 1) / (replicates + 1)

    return {
        "n": n,
        "before_mean": round(before_mean, 4),
        "after_mean": round(after_mean, 4),
        "delta": round(obs_delta, 4),
        "delta_95_cluster_bootstrap": [
            round(percentile(boot_deltas, 0.025), 4),
            round(percentile(boot_deltas, 0.975), 4),
        ],
        "cluster_sign_flip_p": round(p_value, 6),
    }


class CachedEmbeddingClient:
    """持久化 Embedding 客户端包装，保证同一查询在 4 组消融间只计费一次。"""

    def __init__(self, inner, cache_path: Path, model_name: str):
        self.inner = inner
        self.cache_path = cache_path
        self.model_name = model_name
        self.api_calls = 0
        self.cache_hits = 0
        self.estimated_tokens = 0
        self._cache: dict[str, list[float]] = {}
        if cache_path.exists():
            self._cache = json.loads(cache_path.read_text(encoding="utf-8"))
        self._dirty = 0

    def _key(self, text: str) -> str:
        return hashlib.sha256(f"{self.model_name}\0{text}".encode("utf-8")).hexdigest()

    def embed_query(self, text: str) -> list[float]:
        key = self._key(text)
        if key in self._cache:
            self.cache_hits += 1
            return self._cache[key]
        vector = self.inner.embed_query(text)
        self._cache[key] = vector
        self.api_calls += 1
        self.estimated_tokens += max(8, int(len(text) * 1.2))
        self._dirty += 1
        if self._dirty >= 10:
            self.flush()
        return vector

    def flush(self) -> None:
        if self._dirty > 0 or not self.cache_path.exists():
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps(self._cache, ensure_ascii=False), encoding="utf-8"
            )
            self._dirty = 0


class CachedReranker:
    """持久化 Reranker 包装，记录原始排序、分数与 token 消耗并避免重复调用。"""

    def __init__(self, inner, cache_path: Path, model_name: str):
        self.inner = inner
        self.cache_path = cache_path
        self.model_name = model_name
        self.api_calls = 0
        self.cache_hits = 0
        self.total_usage_tokens = 0
        self.last_result = None
        self._cache: dict[str, dict] = {}
        if cache_path.exists():
            self._cache = json.loads(cache_path.read_text(encoding="utf-8"))
        self._dirty = 0

    def _key(self, query: str, documents: list) -> str:
        payload = f"{self.model_name}\0{query}\0" + ",".join(str(d.id) for d in documents)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def rerank(self, query: str, documents: list):
        from src.services.rerank import RerankResult

        key = self._key(query, documents)
        if key in self._cache:
            self.cache_hits += 1
            entry = self._cache[key]
            doc_map = {str(d.id): d for d in documents}
            ordered = [doc_map[cid] for cid in entry["ordered_ids"] if cid in doc_map]
            result = RerankResult(
                documents=ordered,
                status=entry["status"],
                reason=entry.get("reason"),
                elapsed_ms=float(entry.get("elapsed_ms", 0.0)),
                scores=[float(s) for s in entry.get("scores", [])],
                usage_tokens=entry.get("usage_tokens"),
            )
            self.last_result = result
            return result

        result = self.inner.rerank(query, documents)
        self.api_calls += 1
        if isinstance(result.usage_tokens, int):
            self.total_usage_tokens += result.usage_tokens
        if result.status == "success":
            self._cache[key] = {
                "status": result.status,
                "reason": result.reason,
                "elapsed_ms": round(result.elapsed_ms, 2),
                "ordered_ids": [str(d.id) for d in result.documents],
                "scores": [round(float(s), 6) for s in result.scores],
                "usage_tokens": result.usage_tokens,
            }
            self._dirty += 1
            if self._dirty >= 10:
                self.flush()
        self.last_result = result
        return result

    def flush(self) -> None:
        if self._dirty > 0 or not self.cache_path.exists():
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps(self._cache, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._dirty = 0


def run_ablation(dataset_path: Path, cache_dir: Path, output_path: Path, top_k: int = DEFAULT_TOP_K) -> dict:
    """连接真实 PG17 与 DashScope，执行 300 题四组完整对照消融。"""
    from src import config
    from src.crud.knowledge import scoped_chunks
    from src.services.corpus import KNOWLEDGE_BASE, load_internal_files
    from src.services.dashscope_client import DashScopeEmbeddingClient
    from src.services.rerank import Reranker
    from src.services.retrieval import InternalKnowledgeRetriever, as_documents

    data = _load_dataset(dataset_path)
    questions = data["questions"]

    # 1. 加载当前活跃 PG17 切片并建立每题的目标切片集合
    files = load_internal_files()
    hashes = [f.document_hash for f in files]
    active_docs = as_documents(scoped_chunks(hashes, KNOWLEDGE_BASE))
    if not active_docs:
        raise RuntimeError("当前数据库未找到活跃内置语料切片，请先执行 import-knowledge。")

    target_map: dict[str, set[str]] = {}
    for q in questions:
        targets = {
            doc.id for doc in active_docs if _doc_matches_evidence(doc, q["source"], q["evidence"])
        }
        if not targets:
            raise ValueError(f"活跃切片中未匹配到证据锚点: {q['id']} ({q['source']})")
        target_map[q["id"]] = targets

    cache_dir.mkdir(parents=True, exist_ok=True)
    emb_client = CachedEmbeddingClient(
        DashScopeEmbeddingClient(), cache_dir / "embeddings_layer1.json", config.embedding_model_name
    )
    rerank_client = CachedReranker(
        Reranker(), cache_dir / "rerank_layer1.json", config.rerank_model
    )
    retriever = InternalKnowledgeRetriever(emb_client, reranker=rerank_client)

    # 保存原始 config 以便运行结束恢复
    orig_cfg = (
        config.sparse_backend,
        config.query_expansion_enabled,
        config.metadata_prefilter_enabled,
        config.rerank_enabled,
        config.rerank_min_score,
        config.retrieval_top_k,
    )

    per_query_results: list[dict] = []
    started_all = time.perf_counter()

    try:
        config.sparse_backend = "postgres"
        config.retrieval_top_k = top_k

        for idx, q in enumerate(questions, 1):
            qid = q["id"]
            query = q["query"]
            targets = target_map[qid]
            row = {
                "id": qid,
                "source": q["source"],
                "style": q.get("style", ""),
                "cluster": q["cluster"],
                "query": query,
                "target_chunk_ids": sorted(targets),
                "strategies": {},
            }

            # 基线 1/2/3：关闭口语桥接、元数据预过滤与精排，一次 rankings 调用获取三路基线
            config.query_expansion_enabled = False
            config.metadata_prefilter_enabled = False
            config.rerank_enabled = False
            config.rerank_min_score = 0.0

            t0 = time.perf_counter()
            base_rankings = retriever.rankings(query, mode="hybrid")
            base_ms = round((time.perf_counter() - t0) * 1000, 2)

            row["strategies"]["vector_only"] = _score_ranking(base_rankings["vector"], targets, top_k)
            row["strategies"]["sparse_only"] = _score_ranking(base_rankings["keyword"], targets, top_k)
            row["strategies"]["hybrid_rrf"] = _score_ranking(base_rankings["hybrid"], targets, top_k)

            # 完整 v2.0.0：开启口语桥接 + 元数据预过滤及懒降级 + 加权 RRF + qwen3-rerank
            # 将 rerank_min_score 设为 0.0 以捕获完整精排排序与原始分数，
            # 同时额外按线上默认 0.45 阈值记录有效召回与误拒情况。
            config.query_expansion_enabled = True
            config.metadata_prefilter_enabled = True
            config.rerank_enabled = True
            config.rerank_min_score = 0.0

            rerank_client.last_result = None
            t1 = time.perf_counter()
            v2_docs = retriever.search(query, mode="hybrid")
            v2_ms = round((time.perf_counter() - t1) * 1000, 2)
            diag = retriever.diagnostics
            rr = rerank_client.last_result

            top1_score = float(rr.scores[0]) if (rr and rr.status == "success" and rr.scores) else None
            top_scores = [round(float(s), 6) for s in (rr.scores[:top_k] if (rr and rr.scores) else [])]

            v2_metrics = _score_ranking(v2_docs, targets, top_k)
            v2_metrics.update({
                "top1_score": round(top1_score, 6) if top1_score is not None else None,
                "top_scores": top_scores,
                "rerank_status": rr.status if rr else "none",
                "rerank_usage_tokens": rr.usage_tokens if rr else None,
                "diagnostics": diag,
                "elapsed_ms": v2_ms,
                "baseline_elapsed_ms": base_ms,
            })
            row["strategies"]["v2_full"] = v2_metrics

            # 按线上默认阈值 0.45 评估有效召回（分数 < 0.45 视为误拒空返回）
            v2_docs_045 = [] if (top1_score is not None and top1_score < 0.45) else v2_docs
            v2_045_metrics = _score_ranking(v2_docs_045, targets, top_k)
            v2_045_metrics["refused"] = top1_score is not None and top1_score < 0.45
            row["strategies"]["v2_full_threshold_0.45"] = v2_045_metrics

            per_query_results.append(row)
            if idx % 30 == 0 or idx == len(questions):
                emb_client.flush()
                rerank_client.flush()
                elapsed = round(time.perf_counter() - started_all, 1)
                print(
                    f"[Layer 1] 进度 {idx}/{len(questions)} | "
                    f"embed_api={emb_client.api_calls} (hit={emb_client.cache_hits}) | "
                    f"rerank_api={rerank_client.api_calls} (hit={rerank_client.cache_hits}) | "
                    f"已耗时 {elapsed}s",
                    flush=True,
                )
    finally:
        (
            config.sparse_backend,
            config.query_expansion_enabled,
            config.metadata_prefilter_enabled,
            config.rerank_enabled,
            config.rerank_min_score,
            config.retrieval_top_k,
        ) = orig_cfg
        emb_client.flush()
        rerank_client.flush()

    # 汇总各组指标
    all_strategy_keys = (*STRATEGIES, "v2_full_threshold_0.45")
    summary = {}
    n = len(per_query_results)
    for name in all_strategy_keys:
        items = [r["strategies"][name] for r in per_query_results]
        s = {
            "n": n,
            "hit@1": round(sum(x["hit@1"] for x in items) / n, 4),
            "hit@1_count": sum(x["hit@1"] for x in items),
            "hit@4": round(sum(x["hit@4"] for x in items) / n, 4),
            "hit@4_count": sum(x["hit@4"] for x in items),
            "hit@6": round(sum(x["hit@6"] for x in items) / n, 4),
            "hit@6_count": sum(x["hit@6"] for x in items),
            "mrr@6": round(sum(x["mrr@6"] for x in items) / n, 4),
            "ndcg@6": round(sum(x["ndcg@6"] for x in items) / n, 4),
        }
        if name == "v2_full_threshold_0.45":
            refused_cnt = sum(1 for x in items if x.get("refused"))
            s["false_refusal_count"] = refused_cnt
            s["false_refusal_rate"] = round(refused_cnt / n, 4)
        summary[name] = s

    # 按来源文件与问法风格拆解 v2_full
    by_source = {}
    for src in sorted({r["source"] for r in per_query_results}):
        sub = [r["strategies"]["v2_full"] for r in per_query_results if r["source"] == src]
        by_source[src] = {
            "n": len(sub),
            "hit@1": round(sum(x["hit@1"] for x in sub) / len(sub), 4),
            "hit@4": round(sum(x["hit@4"] for x in sub) / len(sub), 4),
            "hit@6": round(sum(x["hit@6"] for x in sub) / len(sub), 4),
            "mrr@6": round(sum(x["mrr@6"] for x in sub) / len(sub), 4),
            "ndcg@6": round(sum(x["ndcg@6"] for x in sub) / len(sub), 4),
        }

    # 配对统计显著性检验（v2_full 与 v2_full_threshold_0.45 分别对比三个基线）
    significance = {}
    for target_name in ("v2_full", "v2_full_threshold_0.45"):
        significance[target_name] = {}
        for baseline in ("vector_only", "sparse_only", "hybrid_rrf"):
            comp = {}
            for metric in ("hit@1", "hit@4", "hit@6"):
                rows = [
                    {
                        "before": bool(r["strategies"][baseline][metric]),
                        "after": bool(r["strategies"][target_name][metric]),
                        "source": r["source"],
                        "cluster": r["cluster"],
                    }
                    for r in per_query_results
                ]
                comp[metric] = paired_binary(rows, replicates=20000, seed=20261111)
            for metric in ("mrr@6", "ndcg@6"):
                rows = [
                    {
                        "before": float(r["strategies"][baseline][metric]),
                        "after": float(r["strategies"][target_name][metric]),
                        "source": r["source"],
                        "cluster": r["cluster"],
                    }
                    for r in per_query_results
                ]
                comp[metric] = paired_continuous(rows, replicates=20000, seed=20261111)
            significance[target_name][f"vs_{baseline}"] = comp

    # 统计实际 API 消耗与预估费用
    all_rerank_tokens = sum(
        (r["strategies"]["v2_full"].get("rerank_usage_tokens") or 0) for r in per_query_results
    )
    est_embed_cost = emb_client.estimated_tokens / 1000 * EMBEDDING_PRICE_PER_1K
    est_rerank_cost = (
        rerank_client.total_usage_tokens / 1000 * RERANK_PRICE_PER_1K
        if rerank_client.total_usage_tokens > 0
        else rerank_client.api_calls * 4.0 * RERANK_PRICE_PER_1K
    )

    result = {
        "version": data.get("version"),
        "dataset": str(dataset_path.name),
        "active_chunks": len(active_docs),
        "top_k": top_k,
        "elapsed_seconds": round(time.perf_counter() - started_all, 2),
        "api_usage": {
            "embedding_new_calls": emb_client.api_calls,
            "embedding_cache_hits": emb_client.cache_hits,
            "embedding_estimated_new_tokens": emb_client.estimated_tokens,
            "rerank_new_calls": rerank_client.api_calls,
            "rerank_cache_hits": rerank_client.cache_hits,
            "rerank_new_usage_tokens": rerank_client.total_usage_tokens,
            "rerank_total_tokens_incl_cache": all_rerank_tokens,
            "estimated_new_cost_cny": round(est_embed_cost + est_rerank_cost, 4),
        },
        "summary": summary,
        "v2_full_by_source": by_source,
        "paired_significance": significance,
        "per_query": per_query_results,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Layer 1：300 题四组检索与精排全量消融评测")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="300 题基准 JSON 路径")
    parser.add_argument("--cache-dir", type=Path, default=Path(".local/large-scale-eval-20261206/cache"), help="Embedding/Rerank 本地缓存目录")
    parser.add_argument("--output", type=Path, default=Path(".local/large-scale-eval-20261206/layer1_ablation.json"), help="结果输出 JSON 路径")
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K, help="最终评估截断深度（默认 6）")
    parser.add_argument("--dry-run", action="store_true", help="离线校验题集与核算预算，不访问数据库和付费 API")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[3]
    if args.dry_run:
        report = validate_dataset_offline(args.dataset, repo_root)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if not report["valid"]:
            raise SystemExit(1)
        return

    res = run_ablation(args.dataset, args.cache_dir, args.output, top_k=args.top_k)
    print(json.dumps({
        "summary": res["summary"],
        "v2_full_by_source": res["v2_full_by_source"],
        "api_usage": res["api_usage"],
        "elapsed_seconds": res["elapsed_seconds"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
