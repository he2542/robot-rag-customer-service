"""Native pooled chat streaming and vector-compatible DashScope embeddings."""
import json
import math
import os
import warnings
from urllib.parse import urlsplit

# SDK root imports its unrelated deprecated Assistants API even for embeddings.
with warnings.catch_warnings():
    warnings.filterwarnings('ignore', message=r'The Assistants API \(dashscope.assistants\) is deprecated.*',
                            category=DeprecationWarning, module=r'dashscope')
    import dashscope
import httpx
from src import config


class DashScopeError(RuntimeError):
    """Safe provider error without upstream payloads or credentials."""


class DashScopeChatClient:
    def __init__(self, *, transport=None):
        self.url = config.chat_url
        try:
            url = urlsplit(self.url)
            url.port
            valid = url.scheme == 'https' and url.hostname and not (
                url.username or url.password or url.query or url.fragment)
        except ValueError:
            valid = False
        if not valid:
            raise ValueError('Invalid RAG_CHAT_URL HTTPS endpoint')
        self.client = httpx.Client(transport=transport or httpx.HTTPTransport(retries=1),
                                   timeout=httpx.Timeout(60, connect=5), follow_redirects=False)

    def close(self):
        self.client.close()

    def _body(self, prompt, stream):
        messages = prompt.to_messages() if hasattr(prompt, 'to_messages') else prompt
        roles = {'system': 'system', 'human': 'user', 'ai': 'assistant'}
        return dict(model=config.chat_model_name, max_tokens=1024, enable_thinking=False,
                    stream=stream, messages=[dict(role=roles[m.type], content=m.content) for m in messages])

    def _headers(self):
        return {'Authorization': 'Bearer ' + os.environ.get('DASHSCOPE_API_KEY', '')}

    def stream(self, prompt_value):
        try:
            with self.client.stream('POST', self.url, headers=self._headers(),
                                    json=self._body(prompt_value, True)) as response:
                if response.status_code != 200:
                    raise DashScopeError('Chat HTTP error ' + str(response.status_code))
                for line in response.iter_lines():
                    if not line.startswith('data:'):
                        continue
                    data = line[5:].strip()
                    if data == '[DONE]':
                        return
                    payload = json.loads(data)
                    if payload.get('error'):
                        raise DashScopeError('Chat provider error')
                    for choice in payload.get('choices', []):
                        content = (choice.get('delta') or {}).get('content')
                        if content:
                            if not isinstance(content, str):
                                raise ValueError()
                            yield content
                raise DashScopeError('Chat stream interrupted before DONE')
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            raise DashScopeError('Chat transport or response error') from None

    def invoke(self, prompt_value):
        try:
            response = self.client.post(self.url, headers=self._headers(), json=self._body(prompt_value, False))
            if response.status_code != 200:
                raise DashScopeError('Chat HTTP error ' + str(response.status_code))
            content = response.json()['choices'][0]['message']['content']
            if not isinstance(content, str):
                raise ValueError()
            return content
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            raise DashScopeError('Chat transport or response error') from None


class DashScopeEmbeddingClient:
    def _embed(self, texts, text_type):
        vectors = []
        for offset in range(0, len(texts), 10):
            batch = texts[offset:offset + 10]
            try:
                response = dashscope.TextEmbedding.call(model=config.embedding_model_name,
                    input=batch if text_type == 'document' else batch[0],
                    dimension=config.embedding_dimensions, text_type=text_type,
                    api_key=os.environ.get('DASHSCOPE_API_KEY', ''))
                if response.status_code != 200:
                    raise ValueError()
                items = sorted(response.output['embeddings'], key=lambda i: i['text_index'])
                if [i['text_index'] for i in items] != list(range(len(batch))):
                    raise ValueError()
                result = [i['embedding'] for i in items]
                if any(len(v) != config.embedding_dimensions or any(
                    type(x) not in (int, float) or not math.isfinite(x) for x in v) for v in result):
                    raise ValueError()
                vectors.extend(result)
            except Exception:
                raise DashScopeError('Embedding provider or response error') from None
        return vectors

    def embed_documents(self, texts):
        return self._embed(texts, 'document')

    def embed_query(self, text):
        return self._embed([text], 'query')[0]
