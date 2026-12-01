"""Knowledge persistence. All values in queries are parameterized."""
import math
from uuid import NAMESPACE_URL, uuid5
from pgvector.psycopg import Vector, register_vector
from psycopg.types.json import Jsonb
from src import config
from src.database.connection import connect, check_embedding_configuration
def document_exists(document_hash: str) -> bool:
    with connect() as connection:
        check_embedding_configuration(connection)
        return connection.execute(
            "SELECT 1 FROM rag_documents WHERE document_hash = %s", (document_hash,)
        ).fetchone() is not None


def insert_document(document_hash, filename, chunks, vectors, metadata, *, chunk_metadata=None) -> bool:
    if not chunks or len(chunks) != len(vectors):
        raise ValueError("文本片段与向量数量不一致")
    if chunk_metadata is not None and len(chunk_metadata) != len(chunks):
        raise ValueError("元数据与文本片段数量不一致")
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
             Vector(vector), Jsonb({**metadata, **(chunk_metadata[index] if chunk_metadata else {}), "chunk_index": index}))
            for index, (text, vector) in enumerate(zip(chunks, vectors))
        ]
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO rag_chunks (id, document_hash, content, embedding, metadata) "
                "VALUES (%s, %s, %s, %s, %s)", rows,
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


def _where_clause(document_hashes, knowledge_base, doc_categories=None, sources=None):
    """构造命中 jsonb_path_ops GIN 索引的参数化条件；空列表表示零匹配。"""
    if (doc_categories is not None and not doc_categories) or (sources is not None and not sources):
        return None, None
    clauses = ["document_hash = ANY(%s)", "metadata @> %s"]
    params = [document_hashes, Jsonb({"knowledge_base": knowledge_base})]
    for key, values in (("doc_category", doc_categories), ("source", sources)):
        if values is not None:
            clauses.append("(" + " OR ".join("metadata @> %s" for _ in values) + ")")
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
