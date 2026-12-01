"""真实语料的本地 BM25 桥接回归；不连接数据库或模型服务。"""

import json
from pathlib import Path

from langchain_core.documents import Document

from src import config
from src.services.chunking import split_knowledge
from src.services.keyword import KeywordIndex
from src.services.query_expansion import expand_query
from src.services.retrieval import reciprocal_rank_fusion


# 固定口语样本与原文证据锚点；不参与运行时映射逻辑。
CASES = (
    ("回不去底座", "故障排除.txt", "充电座周围是否有遮挡"),
    ("原地打转", "故障排除.txt", "驱动轮、万向轮是否缠绕"),
    ("拖地不出水", "故障排除.txt", "水箱是否有水，出水量是否调至最低"),
    ("吸不干净", "故障排除.txt", "尘盒、滤网、风道是否堵塞"),
    ("连不上网", "故障排除.txt", "确认手机与机器人连同一2.4G网络"),
    ("毛发缠住", "维护保养.txt", "用剪刀剪断缠绕物，切勿强行拉扯"),
    ("乱撞", "故障排除.txt", "避障摄像头/传感器是否有灰尘、水渍"),
    ("声音很大", "故障排除.txt", "机器人工作时噪音过大"),
    ("墙边扫不到", "故障排除.txt", "边刷是否磨损，沿边传感器是否有灰尘"),
    ("过不了门槛", "故障排除.txt", "门槛高度是否超过机器人越障能力"),
    ("养猫买哪种", "选购指南.txt", "防缠绕主刷（带硅胶条）"),
    ("懒得倒垃圾", "选购指南.txt", "集尘袋容量≥2.5L"),
)


def corpus_documents():
    documents = []
    for path in sorted((config.REPOSITORY_ROOT / "knowledge" / "robot").glob("*.txt")):
        for i, text in enumerate(split_knowledge(path.read_text(encoding="utf-8"), path.name)):
            documents.append(Document(id=f"{path.name}:{i:04d}", page_content=text,
                                      metadata={"source": path.name}))
    return documents


def compare(index, query):
    original = index.search(query, 10)
    expansion = expand_query(query)
    expanded = (reciprocal_rank_fusion(
        [original, index.search(expansion.retrieval_query, 10)], 20, 60, weights=[1, 0.5])
        if expansion.expanded else original)
    return original, expanded


def evaluate():
    documents = corpus_documents()
    index = KeywordIndex(documents)
    rows = []
    seed = json.loads((Path(__file__).parent / "questions.json").read_text(encoding="utf-8"))
    cases = [("colloquial", *case) for case in CASES]
    cases += [("seed", q["query"], q["source"], q["evidence"]) for q in seed["questions"]]
    for group, query, source, evidence in cases:
        original, expanded = compare(index, query)
        targets = {d.id for d in documents if d.metadata["source"] == source and evidence in d.page_content}
        if not targets:
            raise ValueError(f"Missing evidence: {evidence}")
        def rank(docs):
            return next((i for i, d in enumerate(docs, 1) if d.id in targets), None)
        rows.append(dict(group=group, query=query, terms=expand_query(query).terms,
                         targets=sorted(targets), before=[d.id for d in original],
                         after=[d.id for d in expanded], before_rank=rank(original), after_rank=rank(expanded)))
    summary = {}
    for group in ("colloquial", "seed"):
        selected = [r for r in rows if r["group"] == group]
        summary[group] = {"count": len(selected)}
        for side in ("before", "after"):
            ranks = [r[f"{side}_rank"] for r in selected]
            for k in (6, 10):
                summary[group][f"{side}_hit@{k}"] = sum(r is not None and r <= k for r in ranks)
            summary[group][f"{side}_mrr@6"] = sum(1/r if r and r <= 6 else 0 for r in ranks) / len(ranks)
        summary[group]["unchanged_rankings"] = sum(r["before"] == r["after"] for r in selected)
    return dict(chunks=len(documents), candidate_k=10, top_k=6, rrf_k=60,
                weights=[1, 0.5], summary=summary, per_query=rows)


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
