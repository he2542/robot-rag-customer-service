"""Chinese BM25 over a single, version-scoped snapshot of database chunks."""
from langchain_core.documents import Document
from rank_bm25 import BM25Okapi


from src.text import tokenize, sparse_document_text, sparse_query_tokens


class KeywordIndex:
    """Immutable after construction; one instance may serve concurrent queries."""

    def __init__(self, documents: list[Document]):
        self.documents = tuple(documents)
        tokenized = [tokenize(document.page_content) for document in documents]
        self.terms = tuple(frozenset(tokens) for tokens in tokenized)
        self.model = BM25Okapi(tokenized) if any(tokenized) else None

    def search(self, query: str, limit: int) -> list[Document]:
        tokens = tokenize(query)
        if not tokens or self.model is None:
            return []
        terms = frozenset(tokens)
        scores = self.model.get_scores(tokens)
        # Actual overlap is required. Common terms can have zero/negative BM25
        # scores in a tiny corpus; their sign alone is not a match predicate.
        matched = [index for index, words in enumerate(self.terms) if words & terms]
        matched.sort(key=lambda index: (-float(scores[index]), self.documents[index].id))
        return [self.documents[index] for index in matched[:limit]]
