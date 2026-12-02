import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.documents import Document
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
from langchain_core.prompt_values import ChatPromptValue
from tests.memory_history import MemoryHistory
from src import config
from src.services.dashscope_client import DashScopeChatClient, DashScopeEmbeddingClient, DashScopeError
from src.services.rag import RagService


def test_sse_is_lazy_and_parameters_and_roles(monkeypatch):
    consumed = []
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            for text in ('first', 'second'):
                consumed.append(text)
                yield ('data: ' + json.dumps({'choices': [{'delta': {'content': text}}]}) + '\n\n').encode()
            yield b'data: [DONE]\n\n'
        def close(self):
            consumed.append('closed')
    def handler(request):
        body = json.loads(request.content)
        assert body['stream'] is True
        assert body['enable_thinking'] is False and body['max_tokens'] == 1024
        assert [m['role'] for m in body['messages']] == ['system', 'user', 'assistant']
        return httpx.Response(200, stream=Body())
    client = DashScopeChatClient(transport=httpx.MockTransport(handler))
    stream = client.stream(ChatPromptValue(messages=[SystemMessage(content='s'), HumanMessage(content='q'), AIMessage(content='a')]))
    assert next(stream) == 'first'
    assert consumed == ['first']
    assert list(stream) == ['second']
    assert consumed[-1] == 'closed'
    client.close()


@pytest.mark.parametrize('stream', [True, False])
def test_errors_redact_credentials(monkeypatch, stream):
    monkeypatch.setenv('DASHSCOPE_API_KEY', 'private-secret')
    client = DashScopeChatClient(transport=httpx.MockTransport(lambda _: httpx.Response(401, text='private-secret raw-body')))
    with pytest.raises(DashScopeError) as error:
        list(client.stream([HumanMessage(content='q')])) if stream else client.invoke([HumanMessage(content='q')])
    assert 'private-secret' not in str(error.value) and 'raw-body' not in str(error.value)
    client.close()


@pytest.mark.parametrize('url', ['http://host/a', 'https://user:pass@host/a', 'https://host/a?q=1', 'https://host/a#f', 'https://host:bad/a'])
def test_endpoint_validation(monkeypatch, url):
    monkeypatch.setattr(config, 'chat_url', url)
    with pytest.raises(ValueError):
        DashScopeChatClient()


@pytest.mark.parametrize('body', ['data: {broken}\n\n', 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'])
def test_invalid_or_truncated_stream_raises(body):
    client = DashScopeChatClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)))
    with pytest.raises(DashScopeError):
        list(client.stream([HumanMessage(content='q')]))
    client.close()


def test_default_rewrite_uses_invoke_and_topic_isolation():
    prompts = []
    def handler(request):
        body = json.loads(request.content)
        prompts.append(body)
        if not body['stream']:
            return httpx.Response(200, json={'choices': [{'message': {'content': '{"query":"new topic","topic_changed":true}'}}]})
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"answer"}}]}\n\ndata: [DONE]\n\n')
    history = MemoryHistory([HumanMessage(content='old'), AIMessage(content='old answer')])
    client = DashScopeChatClient(transport=httpx.MockTransport(handler))
    service = RagService(SimpleNamespace(invoke=lambda _: [Document(page_content='evidence')]), client, lambda _: history)
    assert list(service.stream_answer('question', 's'))[-1] == {'content': 'answer'}
    assert [p['stream'] for p in prompts] == [False, True]
    assert len(prompts[1]['messages']) == 2
    assert len(history.messages) == 4
    client.close()


@pytest.mark.parametrize('failure', [False, True])
def test_rag_incremental_citations_and_atomic_history(failure):
    history = MemoryHistory()
    class Model:
        def stream(self, prompt):
            yield 'answer[S'
            yield '1] bad[S99]'
            if failure:
                raise RuntimeError('interrupted')
    service = RagService(SimpleNamespace(invoke=lambda _: [Document(page_content='evidence')]), Model(), lambda _: history)
    events = service.stream_answer('question', 's')
    next(events)
    assert next(events) == {'content': 'answer'}
    assert not history.messages
    assert next(events) == {'content': '[S1] bad'}
    if failure:
        with pytest.raises(RuntimeError):
            next(events)
        assert not history.messages and not service._session_states
    else:
        assert list(events) == []
        assert history.messages[1].content == 'answer[S1] bad[S99]'


def test_embedding_batch_dimensions_roles_and_order(monkeypatch):
    calls = []
    def call(**kwargs):
        calls.append(kwargs)
        texts = kwargs['input'] if isinstance(kwargs['input'], list) else [kwargs['input']]
        return SimpleNamespace(status_code=200, output={'embeddings': [
            {'text_index': i, 'embedding': [float(i)] * config.embedding_dimensions} for i in reversed(range(len(texts)))]})
    monkeypatch.setattr('dashscope.TextEmbedding.call', call)
    client = DashScopeEmbeddingClient()
    assert len(client.embed_documents(['text'] * 21)) == 21
    assert [len(c['input']) for c in calls] == [10, 10, 1]
    assert all(c['dimension'] == config.embedding_dimensions and c['model'] == config.embedding_model_name and c['text_type'] == 'document' for c in calls)
    assert len(client.embed_query('query')) == config.embedding_dimensions
    assert calls[-1]['input'] == 'query' and calls[-1]['text_type'] == 'query'


@pytest.mark.parametrize('mode', ['status', 'exception', 'dimension', 'count'])
def test_embedding_safe_failures(monkeypatch, mode):
    def call(**kwargs):
        if mode == 'exception':
            raise RuntimeError('secret')
        return SimpleNamespace(status_code=400 if mode == 'status' else 200,
            output={'embeddings': [] if mode == 'count' else [{'text_index': 0, 'embedding': [1]}]})
    monkeypatch.setattr('dashscope.TextEmbedding.call', call)
    with pytest.raises(DashScopeError, match='Embedding provider or response error'):
        DashScopeEmbeddingClient().embed_query('q')


def test_warm_tokenizer_and_lifespan(monkeypatch):
    from src import text, main
    text.warm_tokenizer()
    dictionary = text.jieba.dt.FREQ
    text.warm_tokenizer()
    assert text.jieba.dt.FREQ is dictionary
    calls = []
    monkeypatch.setattr(main, 'warm_tokenizer', lambda: calls.append('warm'))
    with TestClient(main.create_app()):
        assert calls == ['warm']
