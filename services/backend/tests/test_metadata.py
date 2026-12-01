"""元数据、回填、SQL 过滤和自动召回保护。"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src import config, dependencies
from src.main import app
from src.crud import knowledge
from src.services import metadata, retrieval
from src.services.chunking import split_knowledge
from src.services.corpus import load_internal_files
from src.schemas.chat import ChatRequest


def test_all_builtin_chunks_keep_text_and_get_metadata():
    files = load_internal_files()
    assert {file.filename for file in files} == set(metadata.FILE_CATEGORIES)
    count = 0
    for file in files:
        values = []
        chunks = split_knowledge(file.text, file.filename, metadata_out=values)
        assert chunks == split_knowledge(file.text, file.filename)
        assert len(chunks) == len(values)
        assert all(value['doc_category'] != 'general' for value in values)
        assert all('section_title' in value for value in values)
        count += len(chunks)
    assert count == 810


def test_titles_categories_and_continuations(monkeypatch):
    monkeypatch.setattr(config, 'chunk_size', 40)
    monkeypatch.setattr(config, 'chunk_overlap', 5)
    values = []
    split_knowledge('### 升级与售后类\n87. **保修期限多久？**\n' + '解释。' * 50,
                    '扫地机器人100问2.txt', metadata_out=values)
    assert len(values) > 1
    assert all(value == {'doc_category': 'after_sales', 'section_title': '保修期限多久？',
                         'item_number': 87} for value in values)
    assert metadata.structured_metadata('无标题', '上传.txt') == {
        'doc_category': 'general', 'section_title': ''}
    assert metadata.structured_metadata('1. 故障现象：开机无反应；检测：电源', '故障排除.txt')['section_title'] == '开机无反应'


def test_backfill_is_idempotent_preserves_keys_and_never_embeds(monkeypatch):
    file = load_internal_files()[0]
    values = []
    content = split_knowledge(file.text, file.filename, metadata_out=values)[0]
    original = {'source': file.filename, 'create_time': 'old', 'chunk_index': 0, 'custom': 42}
    rows = [(content, original, file.document_hash, 'id')]
    monkeypatch.setattr(metadata, 'scoped_chunks', lambda *_: rows)
    def update(hashes, base, updates):
        assert file.document_hash in hashes
        for _, patch in updates:
            original.update(patch)
        return len(updates)
    monkeypatch.setattr(metadata, 'update_chunk_metadata', update)
    assert metadata.backfill_metadata() == {'scanned': 1, 'pending': 1, 'updated': 0}
    assert 'doc_category' not in original
    assert metadata.backfill_metadata(apply=True)['updated'] == 1
    assert original['custom'] == 42 and original['create_time'] == 'old'
    assert metadata.backfill_metadata(apply=True)['pending'] == 0
    assert all(original[key] == value for key, value in values[0].items())


@pytest.mark.parametrize('categories,sources', [(None, None), ([], []),
    (["x'); DROP TABLE rag_chunks;--"], ['维护保养.txt']), (['maintenance', 'usage'], None)])
def test_sql_filters_are_bound_values(monkeypatch, categories, sources):
    calls = []
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, sql, params):
            calls.append((sql, params))
            return SimpleNamespace(fetchall=lambda: [])
    monkeypatch.setattr(knowledge, 'connect', Connection)
    monkeypatch.setattr(knowledge, 'register_vector', lambda *_: None)
    monkeypatch.setattr(knowledge, 'check_embedding_configuration', lambda *_: None)
    assert knowledge.scoped_chunks(['hash'], 'base', doc_categories=categories, sources=sources) == []
    assert knowledge.nearest_chunks(['hash'], 'base', [1.0], 6, doc_categories=categories, sources=sources) == []
    if categories == [] or sources == []:
        assert calls == []
        return
    for sql, params in calls:
        assert 'DROP TABLE' not in sql
        bound_objs = [p.obj for p in params if hasattr(p, 'obj')]
        assert {'knowledge_base': 'base'} in bound_objs
        for value in (categories or []):
            assert {'doc_category': value} in bound_objs
        for value in (sources or []):
            assert {'source': value} in bound_objs


@pytest.mark.parametrize('query,expected', [
    ('整机保修期限多久？', 'after_sales'), ('质保范围包括拖地模组吗？', 'after_sales'),
    ('电池容量多少？', None), ('售后怎么修故障？', None),
    ('保修期多久以及怎么清洗？', None), ('选购参数和质保范围', None)])
def test_conservative_intent(query, expected):
    assert metadata.infer_category(query) == expected


@pytest.mark.parametrize('backend', ['memory', 'postgres'])
@pytest.mark.parametrize('mode', ['vector', 'keyword', 'hybrid'])
@pytest.mark.parametrize('kind', ['few', 'low', 'narrowed'])
def test_auto_prefilter_skips_baseline_when_confident_and_falls_back_when_weak(monkeypatch, mode, kind, backend):
    monkeypatch.setattr(config, "sparse_backend", backend)
    monkeypatch.setattr(config, 'retrieval_top_k', 2)
    monkeypatch.setattr(config, 'rerank_enabled', False)
    monkeypatch.setattr(config, 'metadata_prefilter_enabled', True)
    monkeypatch.setattr(retrieval, 'load_internal_files', lambda: [SimpleNamespace(document_hash='h')])
    baseline = [('保修期 多久 全库', {}, 'h', f'full-{i}') for i in range(3)]
    selected = (baseline[:1] if kind == 'few' else
                [('无关 内容', {}, 'h', f'sub-{i}') for i in range(3)] if kind == 'low' else
                [('保修期 多久 售后', {}, 'h', f'sub-{i}') for i in range(3)])
    queries = []
    def read(*args, **filters):
        queries.append(filters)
        return selected if filters else baseline
    monkeypatch.setattr(retrieval, 'nearest_chunks', read)
    monkeypatch.setattr(retrieval, 'search_sparse_chunks', read)
    monkeypatch.setattr(retrieval, 'scoped_chunks', read)
    class Embedding:
        calls = 0
        def embed_query(self, _):
            self.calls += 1
            return [1.0] + [0.0] * (config.embedding_dimensions - 1)
    embedding = Embedding()
    retriever = retrieval.InternalKnowledgeRetriever(embedding)
    result = retriever.search('保修期多久', mode)
    assert embedding.calls == (0 if mode == 'keyword' else 1)
    assert retriever.diagnostics['prefilter_applied']
    if kind in {'few', 'low'}:
        assert retriever.diagnostics['fallback']
        assert [doc.id for doc in result] == ['full-0', 'full-1']
        assert any(not q for q in queries)
    else:
        assert not retriever.diagnostics['fallback']
        assert [doc.id for doc in result] == ['sub-0', 'sub-1']
        assert all(q.get('doc_categories') == ['after_sales'] for q in queries)


def test_low_rerank_falls_back_to_baseline(monkeypatch):
    from langchain_core.documents import Document
    from src.services.rerank import RerankResult
    filtered = [Document(id=f'sub-{i}', page_content='保修期多久') for i in range(6)]
    full = [Document(id=f'full-{i}', page_content='保修期多久') for i in range(6)]
    calls = []
    class Ranker:
        def rerank(self, query, candidates):
            calls.append([d.id for d in candidates])
            scores = [0.2] * len(candidates) if candidates[0].id.startswith('sub-') else [0.8] * len(candidates)
            return RerankResult(candidates, 'success', None, 0, scores)
    retriever = retrieval.InternalKnowledgeRetriever(None, Ranker())
    monkeypatch.setattr(retriever, 'rankings', lambda *a, **kw: {'hybrid': filtered if kw.get('doc_categories') else full})
    monkeypatch.setattr(config, 'metadata_prefilter_enabled', True)
    monkeypatch.setattr(config, 'rerank_enabled', True)
    monkeypatch.setattr(config, 'rerank_min_score', 0.45)
    result = retriever.search('保修期多久')
    assert [d.id for d in result] == [f'full-{i}' for i in range(6)]
    assert len(calls) == 2
    assert retriever.diagnostics['fallback'] and retriever.diagnostics['reason'] == 'low_rerank_score'


def test_explicit_filter_is_never_relaxed_and_switch_disables_inference(monkeypatch):
    from langchain_core.documents import Document
    calls = []
    retriever = retrieval.InternalKnowledgeRetriever(None)
    monkeypatch.setattr(retriever, 'rankings', lambda *args, **kwargs:
                        calls.append(kwargs) or {'vector': [Document(id='1', page_content='x')]})
    retriever.search('保修期多久', 'vector', sources=[])
    assert len(calls) == 1 and calls[0]['sources'] == []
    assert not retriever.diagnostics['fallback']
    calls.clear()
    monkeypatch.setattr(config, 'metadata_prefilter_enabled', False)
    retriever.search('保修期多久', 'vector')
    assert calls == [{}] and not retriever.diagnostics['prefilter_applied']


def test_api_optional_filters_are_forwarded(monkeypatch):
    seen = []
    class Rag:
        def stream_answer(self, query, session_id, **filters):
            seen.append(filters)
            yield {'sources': []}
    monkeypatch.setenv('DASHSCOPE_API_KEY', 'test-only')
    app.dependency_overrides[dependencies.get_rag_factory] = lambda: lambda: Rag()
    app.dependency_overrides[dependencies.get_knowledge_status] = lambda: {'ready': True}
    try:
        client = TestClient(app)
        assert client.post('/api/chat', json={'input': '问题'}).status_code == 200
        assert client.post('/api/chat', json={'input': '问题', 'doc_categories': ['maintenance'],
                                            'sources': ['维护保养.txt']}).status_code == 200
        assert seen == [{}, {'doc_categories': ['maintenance'], 'sources': ['维护保养.txt']}]
    finally:
        app.dependency_overrides.clear()
    with pytest.raises(ValidationError):
        ChatRequest(input='问题', sources=[''])
