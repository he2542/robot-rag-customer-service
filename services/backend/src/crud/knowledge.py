"""Knowledge persistence. All values in queries are parameterized."""
import math
from uuid import NAMESPACE_URL, uuid5
from pgvector.psycopg import Vector, register_vector
from psycopg.types.json import Jsonb
from src import config
from src.text import sparse_document_text
from src.database.connection import connect, check_embedding_configuration
def document_exists(document_hash: str) -> bool:
    with connect() as connection:
        check_embedding_configuration(connection)
        return connection.execute(
            "SELECT 1 FROM rag_documents WHERE document_hash = %s", (document_hash,)
        ).fetchone() is not None


def insert_document(document_hash, filename, chunks, vectors, metadata, *, chunk_metadata=None, sparse_texts=None) -> bool:
    if not chunks or len(chunks) != len(vectors):
        raise ValueError("文本片段与向量数量不一致")
    if chunk_metadata is not None and len(chunk_metadata) != len(chunks):
        raise ValueError("元数据与文本片段数量不一致")
    if sparse_texts is None:
        sparse_texts = [sparse_document_text(text) for text in chunks]
    if len(sparse_texts) != len(chunks):
        raise ValueError("稀疏文本与文本片段数量不一致")
    for vector in vectors:
        if len(vector) != config.embedding_dimensions or not all(math.isfinite(v) for v in vector):
            raise ValueError("嵌入向量维度不正确或包含非有限值")
        if not any(vector):
            raise ValueError("嵌入向量不能全为零")
    with connect() as connection:
        register_vector(connection)
        check_embedding_configuration(connection)
        inserted = connection.execute(
            "INSERT INTO rag_documents (document_hash, filename, chunk_count) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING document_hash",
            (document_hash, filename, len(chunks)),
        ).fetchone()
        if inserted is None:
            return False
        rows = [
            (uuid5(NAMESPACE_URL, f"{document_hash}:{index}"), document_hash, text,
             Vector(vector), Jsonb({**metadata, **(chunk_metadata[index] if chunk_metadata else {}), "chunk_index": index}), sparse_texts[index])
            for index, (text, vector) in enumerate(zip(chunks, vectors))
        ]
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO rag_chunks (id, document_hash, content, embedding, metadata, search_vector) "
                "VALUES (%s, %s, %s, %s, %s, to_tsvector('simple', %s))", rows,
            )
    return True


def chunk_counts(document_hashes: list[str], knowledge_base: str) -> dict[str, int]:
    with connect() as connection:
        check_embedding_configuration(connection)
        rows = connection.execute(
            "SELECT document_hash, count(*) FROM rag_chunks "
            "WHERE document_hash = ANY(%s) AND metadata->>'knowledge_base' = %s "
            "GROUP BY document_hash", (document_hashes, knowledge_base),
        ).fetchall()
    return dict(rows)


def _where_clause(document_hashes, knowledge_base, doc_categories=None, sources=None, *, alias=""):
    """构造命中 jsonb_path_ops GIN 索引的参数化条件；空列表表示零匹配。"""
    if (doc_categories is not None and not doc_categories) or (sources is not None and not sources):
        return None, None
    prefix = f"{alias}." if alias else ""
    clauses = [f"{prefix}document_hash = ANY(%s)", f"{prefix}metadata @> %s"]
    params = [document_hashes, Jsonb({"knowledge_base": knowledge_base})]
    for key, values in (("doc_category", doc_categories), ("source", sources)):
        if values is not None:
            clauses.append("(" + " OR ".join(f"{prefix}metadata @> %s" for _ in values) + ")")
            params.extend(Jsonb({key: value}) for value in values)
    return " AND ".join(clauses), params


def nearest_chunks(document_hashes, knowledge_base, vector, limit, *, doc_categories=None, sources=None):
    where_sql, params = _where_clause(document_hashes, knowledge_base, doc_categories, sources)
    if where_sql is None:
        return []
    with connect() as connection:
        register_vector(connection)
        check_embedding_configuration(connection)
        return connection.execute(
            f"SELECT content, metadata, document_hash, id FROM rag_chunks WHERE {where_sql} "
            "ORDER BY embedding <=> %s, id LIMIT %s",
            (*params, Vector(vector), limit),
        ).fetchall()


def scoped_chunks(document_hashes, knowledge_base, *, doc_categories=None, sources=None):
    """Read the same authorized corpus as vector search, in stable UUID order."""
    where_sql, params = _where_clause(document_hashes, knowledge_base, doc_categories, sources)
    if where_sql is None:
        return []
    with connect() as connection:
        check_embedding_configuration(connection)
        return connection.execute(
            f"SELECT content, metadata, document_hash, id FROM rag_chunks WHERE {where_sql} ORDER BY id",
            tuple(params),
        ).fetchall()


def update_chunk_metadata(document_hashes, knowledge_base, updates):
    with connect() as connection:
        check_embedding_configuration(connection)
        with connection.cursor() as cursor:
            cursor.executemany(
                "UPDATE rag_chunks SET metadata = metadata || %s "
                "WHERE id = %s AND document_hash = ANY(%s) "
                "AND metadata->>'knowledge_base' = %s AND NOT metadata @> %s",
                [(Jsonb(patch), chunk_id, document_hashes, knowledge_base, Jsonb(patch))
                 for chunk_id, patch in updates],
            )
            return cursor.rowcount


def search_sparse_chunks(document_hashes, knowledge_base, tokens, limit, *, doc_categories=None, sources=None):
    """基于 PostgreSQL GIN 索引的 IDF 加权稀疏检索，所有条件与权限范围均在 SQL 层下推。"""
    where_sql, params = _where_clause(document_hashes, knowledge_base, doc_categories, sources)
    where_c, params_c = _where_clause(document_hashes, knowledge_base, doc_categories, sources, alias="c")
    tokens = list(dict.fromkeys(t for t in tokens if t.strip()))
    if where_sql is None or not document_hashes or not tokens or limit <= 0:
        return []
    with connect() as connection:
        check_embedding_configuration(connection)
        return connection.execute(
            "WITH scope_stats AS ("
            f"SELECT count(*)::double precision AS n_docs FROM rag_chunks WHERE {where_sql}"
            "), q_terms AS ("
            "SELECT DISTINCT plainto_tsquery('simple', t) AS tq "
            "FROM unnest(%s::text[]) AS input(t) "
            "WHERE numnode(plainto_tsquery('simple', t)) > 0"
            "), matches AS ("
            "SELECT c.id, "
            "ts_rank(c.search_vector, q_terms.tq, 1) AS tf_rank, "
            "count(*) OVER (PARTITION BY q_terms.tq)::double precision AS df "
            "FROM q_terms "
            f"JOIN rag_chunks c ON ({where_c} AND c.search_vector @@ q_terms.tq)"
            "), ranked AS ("
            "SELECT m.id, "
            "SUM(ln(1.0 + (s.n_docs - m.df + 0.5) / (m.df + 0.5)) * m.tf_rank) AS score "
            "FROM matches m CROSS JOIN scope_stats s "
            "GROUP BY m.id "
            "ORDER BY score DESC, m.id LIMIT %s"
            ") "
            "SELECT c.content, c.metadata, c.document_hash, c.id "
            "FROM ranked r JOIN rag_chunks c ON c.id = r.id "
            "ORDER BY r.score DESC, c.id",
            (*params, tokens, *params_c, limit),
        ).fetchall()


def backfill_sparse_index(*, apply=False, batch_size=500):
    """Compare all stored chunks in bounded batches; update only changed vectors.

    One transaction preserves rollback on failure. Includes historical versions and
    uploads so that every stored chunk follows the current tokenizer.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    scanned = pending = updated = 0
    last_id = None
    with connect() as connection:
        check_embedding_configuration(connection)
        while True:
            rows = connection.execute(
                "SELECT id, content FROM rag_chunks "
                + ("WHERE id > %s " if last_id is not None else "")
                + "ORDER BY id LIMIT %s",
                (last_id, batch_size) if last_id is not None else (batch_size,),
            ).fetchall()
            if not rows:
                break
            ids = [row[0] for row in rows]
            texts = [sparse_document_text(row[1]) for row in rows]
            prepared = ("WITH prepared AS (SELECT id, to_tsvector('simple', text) AS vector "
                        "FROM unnest(%s::uuid[], %s::text[]) AS input(id, text)) ")
            if apply:
                changed = connection.execute(
                    prepared + "UPDATE rag_chunks AS c SET search_vector = p.vector "
                    "FROM prepared AS p WHERE c.id = p.id "
                    "AND c.search_vector IS DISTINCT FROM p.vector", (ids, texts),
                ).rowcount
                updated += changed
            else:
                changed = connection.execute(
                    prepared + "SELECT count(*) FROM rag_chunks AS c JOIN prepared AS p ON c.id = p.id "
                    "WHERE c.search_vector IS DISTINCT FROM p.vector", (ids, texts),
                ).fetchone()[0]
            pending += changed
            scanned += len(rows)
            last_id = rows[-1][0]
    return {"scanned": scanned, "pending": pending, "updated": updated}
