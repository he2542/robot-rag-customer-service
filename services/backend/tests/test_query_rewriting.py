import json

import pytest
from langchain_core.chat_history import InMemoryChatMessageHistory
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableLambda

from src.services.rag import RagService, _compact_history, _parse_rewrite_result


@pytest.mark.parametrize("result", [
    " 扫地机器人滤网怎么清洗？ ", "", "   ", "超长回答" * 40, RuntimeError("unavailable")])
def test_rewrite_only_followups_and_preserve_original_history(result):
    history = InMemoryChatMessageHistory()
    queries, calls = [], []

    class Retriever:
        def invoke(self, query):
            queries.append(query)
            return [Document(page_content="维护资料")]

    def rewrite(value):
        calls.append(value)
        if isinstance(result, Exception):
            raise result
        return result

    service = RagService(Retriever(), RunnableLambda(lambda _: "回答[S1]"), lambda _: history,
                         query_rewriter=RunnableLambda(rewrite))
    list(service.stream_answer("机器人怎么保养？", "test"))
    assert not calls
    list(service.stream_answer("那滤网呢？", "test"))
    assert len(calls) == 1
    assert calls[0]["query"] == "那滤网呢？"
    assert calls[0]["history"][0].content == "机器人怎么保养？"
    expected = (result.strip().splitlines()[0].strip()
                if isinstance(result, str) and result.strip()
                and len(result.strip().splitlines()[0].strip()) <= 120
                else "那滤网呢？")
    assert queries == ["机器人怎么保养？", expected]
    assert [message.content for message in history.messages if message.type == "human"] == [
        "机器人怎么保养？", "那滤网呢？"]


def test_rewriter_receives_only_recent_messages():
    history = InMemoryChatMessageHistory(messages=[HumanMessage(content=str(i)) for i in range(20)])
    calls = []

    class EmptyRetriever:
        def invoke(self, query):
            return []

    service = RagService(EmptyRetriever(), RunnableLambda(lambda _: "unused"), lambda _: history,
                         query_rewriter=RunnableLambda(lambda value: calls.append(value) or "独立问题"))
    list(service.stream_answer("那它呢？", "test"))
    assert [message.content for message in calls[0]["history"]] == [str(i) for i in range(8, 20)]


@pytest.mark.parametrize("raw,expected", [
    ('{"topic_changed": true, "topic": "WiFi连接", "query": " 机器人怎么连WiFi？\\n不要解释 "}',
     ("机器人怎么连WiFi？", True, "WiFi连接")),
    ('```json\n{"topic_changed": false, "topic": "主刷维护", "query": "主刷多久清理一次？"}\n```',
     ("主刷多久清理一次？", False, "主刷维护")),
    ('{"topic_changed": true, "topic": "拖布", "query": "   "}', ("原问题", True, "拖布")),
    ('{"topic_changed": "true", "query": "合法问句"}', ("合法问句", False, "")),
    ('{"broken": ', ("原问题", False, "")),
    ('```json\n{"broken": ', ("原问题", False, "")),
    ("普通纯文本改写\n多余解释", ("普通纯文本改写", False, "")),
])
def test_parse_rewrite_result_handles_json_fences_and_fallbacks(raw, expected):
    assert _parse_rewrite_result(raw, "原问题") == expected


def test_topic_switch_isolates_generation_and_followup_window():
    history = InMemoryChatMessageHistory()
    rewrite_histories, gen_histories, queries = [], [], []
    rewrite_plan = iter([
        json.dumps({"topic_changed": False, "topic": "主刷维护", "query": "主刷多久清理一次？"}, ensure_ascii=False),
        json.dumps({"topic_changed": True, "topic": "WiFi连接", "query": "连不上家里WiFi怎么办？"}, ensure_ascii=False),
        json.dumps({"topic_changed": False, "topic": "WiFi连接", "query": "改密码后怎么重置WiFi？"}, ensure_ascii=False),
    ])

    class Retriever:
        def invoke(self, query):
            queries.append(query)
            return [Document(page_content=f"资料:{query}", metadata={"source": "测试.txt", "chunk_index": 0})]

    def rewrite(value):
        rewrite_histories.append([m.content for m in value["history"]])
        return next(rewrite_plan)

    def model(prompt):
        messages = prompt.to_messages()
        gen_histories.append([m.content for m in messages[1:-1]])
        return f"答复-{len(gen_histories)}[S1]"

    service = RagService(Retriever(), RunnableLambda(model), lambda _: history,
                         query_rewriter=RunnableLambda(rewrite))

    list(service.stream_answer("主刷缠绕头发怎么办？", "s1"))
    list(service.stream_answer("多久清理一次？", "s1"))
    list(service.stream_answer("连不上家里WiFi怎么办？", "s1"))
    list(service.stream_answer("密码改了怎么重置？", "s1"))

    assert queries == [
        "主刷缠绕头发怎么办？",
        "主刷多久清理一次？",
        "连不上家里WiFi怎么办？",
        "改密码后怎么重置WiFi？",
    ]
    # 第 2 轮同话题追问看到第 1 轮；第 3 轮切话题生成历史为空；第 4 轮仅看到第 3 轮新话题
    assert gen_histories[0] == []
    assert gen_histories[1] == ["主刷缠绕头发怎么办？", "答复-1[S1]"]
    assert gen_histories[2] == []
    assert gen_histories[3] == ["连不上家里WiFi怎么办？", "答复-3[S1]"]
    assert rewrite_histories[2] == ["连不上家里WiFi怎么办？", "答复-3[S1]"]


def test_empty_retrieval_refusal_preserves_existing_topic_state():
    history = InMemoryChatMessageHistory()
    rewrite_histories = []
    rewrite_plan = iter([
        json.dumps({"topic_changed": True, "topic": "无关", "query": "今天北京天气怎么样？"}, ensure_ascii=False),
        json.dumps({"topic_changed": False, "topic": "WiFi连接", "query": "扫地机器人支持5G WiFi吗？"}, ensure_ascii=False),
    ])

    class Retriever:
        def invoke(self, query):
            if "天气" in query:
                return []
            return [Document(page_content="WiFi资料", metadata={"source": "测试.txt", "chunk_index": 0})]

    def rewrite(value):
        rewrite_histories.append([m.content for m in value["history"]])
        return next(rewrite_plan)

    service = RagService(Retriever(), RunnableLambda(lambda _: "仅支持2.4G[S1]"), lambda _: history,
                         query_rewriter=RunnableLambda(rewrite))

    list(service.stream_answer("连不上WiFi怎么办？", "s2"))
    ood_events = list(service.stream_answer("今天北京天气怎么样？", "s2"))
    assert ood_events[0] == {"sources": []}
    list(service.stream_answer("那5G能连吗？", "s2"))

    # 早退拒答后原有 WiFi 话题历史保持完整
    assert rewrite_histories[1] == ["连不上WiFi怎么办？", "仅支持2.4G[S1]"]
    assert service._session_states["s2"]["active_turns"] == 2
    assert service._session_states["s2"]["topic"] == "WiFi连接"


def test_compact_history_shortens_only_older_long_ai_messages():
    long_old_ai = "甲" * 240
    long_recent_ai = "乙" * 240
    long_old_human = "问" * 240
    messages = [
        HumanMessage(content=long_old_human),
        AIMessage(content=long_old_ai),
        HumanMessage(content="第2轮问题"),
        AIMessage(content=long_recent_ai),
        HumanMessage(content="第3轮问题"),
        AIMessage(content="短回复"),
    ]
    compacted = _compact_history(messages, keep_recent=4, max_ai_chars=180)
    assert compacted[0].content == long_old_human
    assert compacted[1].content == "甲" * 180 + "…"
    assert messages[1].content == long_old_ai  # 不修改原始持久化对象
    assert compacted[3].content == long_recent_ai
    assert compacted[5].content == "短回复"

