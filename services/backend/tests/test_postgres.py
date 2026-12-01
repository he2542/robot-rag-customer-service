"""Integration checks run against a separate disposable PostgreSQL database."""

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from langchain_core.embeddings import Embeddings

from src import config
from src.database import connection as database
from src.database.schema import init_database
from src.crud import knowledge as repository
from src.services.retrieval import internal_knowledge_status
from src.services.ingestion import KnowledgeBaseService
from src.services.retrieval import InternalKnowledgeRetriever

pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    os.environ.get("RAG_RUN_DB_TESTS") != "1", reason="requires an isolated test database"
)]


class StubEmbeddings(Embeddings):
    def __init__(self):
        self.batch_sizes = []

    def embed_query(self, text):
        return ([1.0, 0.0] if "电池" in text else [0.0, 1.0]) + [0.0] * (config.embedding_dimensions - 2)

    def embed_documents(self, texts):
        self.batch_sizes.append(len(texts))
        return [self.embed_query(text) for text in texts]


@pytest.fixture(autouse=True)
def isolated_database():
    # Refuse destructive fixture cleanup unless pointed at the dedicated test DB.
    from urllib.parse import urlsplit
    assert urlsplit(config.database_url).path.lstrip("/") in {"robot_rag_test", "robot_rag_test_internal_20261107"}
    init_database()
    with database.connect() as connection:
        connection.execute("TRUNCATE rag_documents CASCADE")
    yield
    with database.connect() as connection:
        connection.execute("TRUNCATE rag_documents CASCADE")


def counts():
    with database.connect() as connection:
        return connection.execute(
            "SELECT (SELECT count(*) FROM rag_documents), (SELECT count(*) FROM rag_chunks)"
        ).fetchone()


def test_metadata_gin_backfill_and_sql_filters(tmp_path, monkeypatch):
    from src.services.metadata import backfill_metadata
    from src.services.corpus import load_internal_files, KNOWLEDGE_BASE
    monkeypatch.setattr(config, 'INTERNAL_KNOWLEDGE_DIR', tmp_path)
    for name in ('维护保养.txt', '故障排除.txt'):
        (tmp_path / name).write_text('### 测试小节\n1. 电池维护资料。', encoding='utf-8')
    files = load_internal_files()
    service = KnowledgeBaseService(StubEmbeddings())
    for file in files:
        service.upload_by_str(file.text, file.filename, internal=True)
    with database.connect() as connection:
        before = connection.execute('SELECT id, content, embedding::text, metadata FROM rag_chunks ORDER BY id').fetchall()
        connection.execute("UPDATE rag_chunks SET metadata = metadata - 'doc_category' - 'section_title' - 'item_number'")
    init_database()
    with database.connect() as connection:
        index = connection.execute("SELECT indexdef FROM pg_indexes WHERE indexname = %s",
                                   ('rag_chunks_metadata_gin',)).fetchone()
        assert 'gin (metadata jsonb_path_ops)' in index[0]
    assert backfill_metadata(apply=True)['updated'] == 2
    assert backfill_metadata(apply=True)['updated'] == 0
    with database.connect() as connection:
        after = connection.execute('SELECT id, content, embedding::text, metadata FROM rag_chunks ORDER BY id').fetchall()
    assert before == after
    hashes = [file.document_hash for file in files]
    for categories, sources, expected in [(['maintenance'], None, 1), (None, ['故障排除.txt'], 1),
                                           (['maintenance'], ['故障排除.txt'], 0), ([], None, 0),
                                           (None, None, 2)]:
        filters = dict(doc_categories=categories, sources=sources)
        rows = repository.nearest_chunks(hashes, KNOWLEDGE_BASE, StubEmbeddings().embed_query('电池'), 6, **filters)
        assert len(rows) == expected
        assert len(repository.scoped_chunks(hashes, KNOWLEDGE_BASE, **filters)) == expected
        assert all(categories is None or row[1]['doc_category'] in categories for row in rows)
        assert all(sources is None or row[1]['source'] in sources for row in rows)


def test_upload_retrieve_and_deduplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "INTERNAL_KNOWLEDGE_DIR", tmp_path)
    (tmp_path / "电池.txt").write_text("电池保修一年。", encoding="utf-8")
    (tmp_path / "拖布.txt").write_text("拖布可拆卸清洗。", encoding="utf-8")
    embedding = StubEmbeddings()
    service = KnowledgeBaseService(embedding)
    service.upload_by_str("电池保修一年。", "电池.txt", internal=True)
    service.upload_by_str("拖布可拆卸清洗。", "拖布.txt", internal=True)
    result = InternalKnowledgeRetriever(embedding).invoke("电池保修多久？")
    assert result[0].page_content == "[来源：电池.txt]\n电池保修一年。"
    assert result[0].metadata["source"] == "电池.txt"
    assert "跳过" in service.upload_by_str("电池保修一年。", "电池.txt", internal=True)
    assert counts() == (2, 2)


def test_embedding_failure_does_not_leave_dedup_record():
    class FailedEmbeddings(StubEmbeddings):
        def embed_documents(self, texts):
            raise RuntimeError("simulated embedding failure")
    with pytest.raises(RuntimeError):
        KnowledgeBaseService(FailedEmbeddings()).upload_by_str("电池资料", "test.txt")
    assert counts() == (0, 0)
    assert "成功" in KnowledgeBaseService(StubEmbeddings()).upload_by_str("电池资料", "test.txt")


def test_metadata_backfill_excludes_superseded_versions_and_uploads(tmp_path, monkeypatch):
    from src.services.metadata import backfill_metadata
    monkeypatch.setattr(config, 'INTERNAL_KNOWLEDGE_DIR', tmp_path)
    path = tmp_path / '维护保养.txt'
    service = KnowledgeBaseService(StubEmbeddings())
    path.write_text('1. 旧版电池资料', encoding='utf-8')
    service.upload_by_str(path.read_text(encoding='utf-8'), path.name, internal=True)
    path.write_text('1. 新版电池资料', encoding='utf-8')
    service.upload_by_str(path.read_text(encoding='utf-8'), path.name, internal=True)
    service.upload_by_str('1. 自定义资料', '上传.txt')
    with database.connect() as connection:
        connection.execute("UPDATE rag_chunks SET metadata = metadata - 'doc_category' - 'section_title' - 'item_number'")
    assert backfill_metadata(apply=True) == {'scanned': 1, 'pending': 1, 'updated': 1}
    with database.connect() as connection:
        rows = connection.execute('SELECT content, metadata FROM rag_chunks').fetchall()
    assert sum('doc_category' in row[1] for row in rows) == 1
    assert all('doc_category' not in meta for content, meta in rows if '新版' not in content)


def test_database_failure_rolls_back_document_and_chunks():
    # PostgreSQL text fields reject NUL; the document ledger must roll back too.
    with pytest.raises(Exception):
        repository.insert_document("invalid", "test.txt", ["valid", "invalid\0text"],
                                 StubEmbeddings().embed_documents(["valid", "invalid"]), {})
    assert counts() == (0, 0)


def test_concurrent_upload_has_one_document():
    content = "电池资料"
    digest = hashlib.sha256(content.encode()).hexdigest()
    vector = StubEmbeddings().embed_query(content)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: repository.insert_document(
            digest, "test.txt", [content], [vector], {}), range(2)))
    assert sorted(results) == [False, True]
    assert counts() == (1, 1)


def test_incompatible_embedding_dimensions_rejected():
    with pytest.raises(ValueError, match="维度"):
        repository.insert_document("bad-dim", "test.txt", ["text"], [[1.0, 0.0]], {})
    assert counts() == (0, 0)


def test_model_change_rejected(monkeypatch):
    monkeypatch.setattr(config, "embedding_model_name", "different-model")
    with pytest.raises(ValueError, match="不匹配"):
        database.check_embedding_configuration()


def test_upload_batches_at_most_ten_chunks():
    embedding = StubEmbeddings()
    service = KnowledgeBaseService(embedding)
    service.upload_by_str("电池资料。" * 3000, "long.txt")
    assert len(embedding.batch_sizes) > 1
    assert max(embedding.batch_sizes) <= 10


@pytest.mark.parametrize("mode", ["vector", "keyword", "hybrid"])
def test_internal_retrieval_excludes_uploads_and_superseded_versions(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(config, "retrieval_mode", mode)
    monkeypatch.setattr(config, "INTERNAL_KNOWLEDGE_DIR", tmp_path)
    source = tmp_path / "电池.txt"
    source.write_text("电池维护旧版资料。", encoding="utf-8")
    embedding = StubEmbeddings()
    service = KnowledgeBaseService(embedding)
    service.upload_by_str("电池维护旧版资料。", source.name, internal=True)
    service.upload_by_str("电池保修虚构政策，不能混入内部问答。", "历史上传.txt")
    retriever = InternalKnowledgeRetriever(embedding)
    assert internal_knowledge_status()["ready"] is True
    assert [doc.page_content for doc in retriever.invoke("电池")] == ["[来源：电池.txt]\n电池维护旧版资料。"]
    assert "跳过" in service.upload_by_str("电池维护旧版资料。", source.name, internal=True)

    source.write_text("电池维护新版资料。", encoding="utf-8")
    assert internal_knowledge_status()["ready"] is False
    assert retriever.invoke("电池") == []
    service.upload_by_str("电池维护新版资料。", source.name, internal=True)
    assert internal_knowledge_status()["ready"] is True
    assert [doc.page_content for doc in retriever.invoke("电池")] == ["[来源：电池.txt]\n电池维护新版资料。"]
    assert counts() == (3, 3)  # Historical rows are preserved but excluded from retrieval.


def test_sparse_schema_migration_search_and_backfill():
    from src.text import sparse_query_tokens
    with database.connect() as connection:
        connection.execute("ALTER TABLE rag_chunks DROP COLUMN search_vector")
    init_database()
    init_database()
    with database.connect() as connection:
        column = connection.execute("SELECT is_nullable, column_default FROM information_schema.columns "
                                    "WHERE table_name='rag_chunks' AND column_name='search_vector'").fetchone()
        assert column[0] == 'NO' and 'tsvector' in column[1]
        index = connection.execute("SELECT indexdef FROM pg_indexes WHERE indexname='rag_chunks_search_vector_gin'").fetchone()
        assert 'gin (search_vector)' in index[0]
    for digest, text, category in [('a', '电池 WiFi 2.4G E-01', 'maintenance'),
                                    ('b', '滤网 H13', 'usage'), ('c', '的 呢！', 'general')]:
        repository.insert_document(digest, digest, [text], [StubEmbeddings().embed_query(text)],
                                   {'knowledge_base': 'kb', 'doc_category': category, 'source': digest})
    def search(tokens, **filters):
        return repository.search_sparse_chunks(['a', 'b', 'c'], 'kb', tokens, 10, **filters)
    assert search(sparse_query_tokens('电池 WIFI'))[0][2] == 'a'
    assert search(['电池', 'h13']) and len(search(['电池', 'h13'])) == 2
    assert len(search(['电池', 'h13'], doc_categories=['maintenance'], sources=['a'])) == 1
    assert search(['电池'], sources=['b']) == []
    assert search(['电池'], doc_categories=[]) == []
    assert repository.search_sparse_chunks(['b'], 'kb', ['电池'], 10) == []
    assert repository.search_sparse_chunks(['a'], 'other', ['电池'], 10) == []
    assert search(["'", ':', '|', '&', '!', "x');DROP TABLE rag_chunks;--"]) == []
    assert search(sparse_query_tokens('? ? | :')) == []
    with database.connect() as connection:
        before = connection.execute('SELECT id, content, embedding::text, metadata FROM rag_chunks ORDER BY id').fetchall()
        connection.execute("UPDATE rag_chunks SET search_vector=''::tsvector")
    assert repository.backfill_sparse_index(batch_size=1) == {'scanned': 3, 'pending': 2, 'updated': 0}
    assert search(['电池']) == []
    assert repository.backfill_sparse_index(apply=True, batch_size=1)['updated'] == 2
    assert repository.backfill_sparse_index(apply=True)['updated'] == 0
    assert search(['电池'])[0][2] == 'a'
    with database.connect() as connection:
        after = connection.execute('SELECT id, content, embedding::text, metadata FROM rag_chunks ORDER BY id').fetchall()
    assert before == after
