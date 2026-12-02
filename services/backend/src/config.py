import math
import os
from pathlib import Path
from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPOSITORY_ROOT = PROJECT_ROOT.parents[1]
load_dotenv(PROJECT_ROOT / ".env")
DATA_ROOT = Path(os.environ.get("RAG_DATA_DIR", str(REPOSITORY_ROOT / "runtime")))
INTERNAL_KNOWLEDGE_DIR = Path(os.environ.get(
    "RAG_KNOWLEDGE_DIR", str(REPOSITORY_ROOT / "knowledge" / "robot")
))

# PostgreSQL + pgvector. Schema initialization is a separate deployment step.
database_url = os.environ.get("DATABASE_URL", "")
embedding_dimensions = int(os.environ.get("EMBEDDING_DIMENSIONS", "1024"))
if not 1 <= embedding_dimensions <= 2000:
    raise ValueError("EMBEDDING_DIMENSIONS must be between 1 and 2000")

# Maximum entry size before recursive splitting; context prefixes are added afterward.
chunk_size = 1000
chunk_overlap = 100

retrieval_top_k = int(os.environ.get("RAG_RETRIEVAL_TOP_K", "6"))
if not 1 <= retrieval_top_k <= 20:
    raise ValueError("RAG_RETRIEVAL_TOP_K must be between 1 and 20")
sparse_backend = os.environ.get("RAG_SPARSE_BACKEND", "postgres")
if sparse_backend not in {"postgres", "memory"}:
    raise ValueError("RAG_SPARSE_BACKEND must be postgres or memory")
retrieval_mode = os.environ.get("RAG_RETRIEVAL_MODE", "hybrid")
_query_expansion = os.environ.get("RAG_QUERY_EXPANSION_ENABLED", "true").lower()
if _query_expansion not in {"true", "false", "1", "0"}:
    raise ValueError("RAG_QUERY_EXPANSION_ENABLED must be true, false, 1 or 0")
query_expansion_enabled = _query_expansion in {"true", "1"}
_metadata_prefilter = os.environ.get("RAG_METADATA_PREFILTER_ENABLED", "true").lower()
if _metadata_prefilter not in {"true", "false"}:
    raise ValueError("RAG_METADATA_PREFILTER_ENABLED must be true or false")
metadata_prefilter_enabled = _metadata_prefilter == "true"
if retrieval_mode not in {"vector", "keyword", "hybrid"}:
    raise ValueError("RAG_RETRIEVAL_MODE must be vector, keyword or hybrid")
retrieval_candidate_k = int(os.environ.get("RAG_RETRIEVAL_CANDIDATES", "10"))
retrieval_rrf_k = int(os.environ.get("RAG_RRF_K", "60"))
if not retrieval_top_k <= retrieval_candidate_k <= 100 or retrieval_rrf_k < 1:
    raise ValueError("Require retrieval_top_k <= retrieval_candidate_k <= 100 and positive RRF constant")

_rerank_enabled = os.environ.get("RAG_RERANK_ENABLED", "false").lower()
if _rerank_enabled not in {"true", "false"}:
    raise ValueError("RAG_RERANK_ENABLED must be true or false")
rerank_enabled = _rerank_enabled == "true"
rerank_min_score = float(os.environ.get("RAG_RERANK_MIN_SCORE", "0.45"))
if not math.isfinite(rerank_min_score) or not 0.0 <= rerank_min_score <= 1.0:
    raise ValueError("RAG_RERANK_MIN_SCORE must be finite and between 0 and 1")
rerank_model = os.environ.get("RAG_RERANK_MODEL", "qwen3-rerank")
rerank_url = os.environ.get("RAG_RERANK_URL",
    "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank")
rerank_timeout = float(os.environ.get("RAG_RERANK_TIMEOUT", "3"))
if not 0 < rerank_timeout <= 30:
    raise ValueError("RAG_RERANK_TIMEOUT must be greater than 0 and at most 30 seconds")

embedding_model_name = os.environ.get("EMBEDDING_MODEL", "text-embedding-v4")
chat_model_name = os.environ.get("CHAT_MODEL", "qwen-plus")

def model_configured() -> bool:
    key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    return bool(key and key != "your_dashscope_api_key_here")


def _ops_bool(name, default):
    value = os.environ.get(name, default).lower()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError(name + " must be true, false, 1 or 0")
    return value in {"true", "1"}

rate_limit_requests = int(os.environ.get("RAG_RATE_LIMIT_REQUESTS", "20"))
rate_limit_window_seconds = int(os.environ.get("RAG_RATE_LIMIT_WINDOW_SECONDS", "60"))
if rate_limit_requests < 0 or rate_limit_window_seconds <= 0:
    raise ValueError("Invalid rate limit settings")
trust_proxy_headers = _ops_bool("RAG_TRUST_PROXY_HEADERS", "false")
session_ownership_enabled = _ops_bool("RAG_SESSION_OWNERSHIP_ENABLED", "true")
session_secret = os.environ.get("RAG_SESSION_SECRET") or None

chat_url = os.environ.get("RAG_CHAT_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions")
