"""Pure shared text normalization for sparse ingestion and queries."""
import re
import unicodedata

import jieba

_PARTS = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*|[\u3400-\u9fff]+")
_STOPWORDS = frozenset({"的", "了", "呢", "吗", "呀", "啊", "我", "你", "我们", "请", "一下",
                        "怎么", "如何", "为什么", "什么", "是否", "有没有", "一个"})


def tokenize(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    tokens = []
    for part in _PARTS.findall(text):
        words = jieba.lcut_for_search(part, HMM=False) if part[0] >= "\u3400" else [part]
        tokens.extend(word for word in words if word.strip() and word not in _STOPWORDS)
    return tokens


def sparse_document_text(text: str) -> str:
    """Preserve term frequency and positions for PostgreSQL's simple parser."""
    return " ".join(tokenize(text))


def sparse_query_tokens(query: str) -> list[str]:
    """Use the identical tokenizer, removing redundant OR operands only."""
    return list(dict.fromkeys(tokenize(query)))


def warm_tokenizer() -> None:
    """Initialize the shared dictionary; jieba initialization is idempotent."""
    jieba.initialize()
