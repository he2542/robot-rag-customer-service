"""结构化资料分类与当前版本元数据回填。"""

import re

from src.crud.knowledge import scoped_chunks, update_chunk_metadata
from .corpus import KNOWLEDGE_BASE, load_internal_files

FILE_CATEGORIES = {
    "故障排除.txt": "troubleshooting",
    "维护保养.txt": "maintenance",
    "选购指南.txt": "buying_guide",
    "扫地机器人100问2.txt": "usage",
    "扫拖一体机器人100问.txt": "usage",
}
SECTION_CATEGORIES = {
    "耗材与维护类": "maintenance", "故障报警类": "troubleshooting",
    "硬件故障与报警类": "troubleshooting",
    "升级与售后类": "after_sales", "售后与升级类": "after_sales",
}


def structured_metadata(content: str, filename: str) -> dict:
    lines = content.splitlines()
    section = ""
    if lines and lines[0].startswith("[来源："):
        prefix = lines.pop(0)
        if " | 分类：" in prefix:
            section = prefix.split(" | 分类：", 1)[1].removesuffix("]")
    first = next((line.strip() for line in lines if line.strip()), "")
    match = re.match(r"^(\d+)\.\s+(.+)", first)
    title = section
    if match:
        entry = match[2].strip("* ")
        if first.count("**") >= 2:
            title = entry
        elif "：" in entry:
            title = entry.split("：", 1)[0]
            if title == "故障现象":
                title = entry.split("；", 1)[0].removeprefix("故障现象：")
    category = FILE_CATEGORIES.get(filename, "general")
    if category != "general":
        category = SECTION_CATEGORIES.get(section, category)
        if any(word in title for word in ("保修", "质保", "售后政策", "退换")):
            category = "after_sales"
    result = {"doc_category": category, "section_title": title[:120]}
    if match:
        result["item_number"] = int(match[1])
    return result


def backfill_metadata(*, apply: bool = False) -> dict:
    """仅更新当前资料版本的 JSON 字段，保留文本、向量及原有键。"""
    files = load_internal_files()
    hashes = [file.document_hash for file in files]
    names = {file.document_hash: file.filename for file in files}
    from .chunking import split_knowledge
    extracted = {}
    for file in files:
        values = []
        texts = split_knowledge(file.text, file.filename, metadata_out=values)
        extracted.update(((file.document_hash, text), value) for text, value in zip(texts, values))
    rows = scoped_chunks(hashes, KNOWLEDGE_BASE)
    updates = []
    for content, metadata, digest, chunk_id in rows:
        patch = extracted.get((digest, content), structured_metadata(content, names[digest]))
        patch = {key: value for key, value in patch.items() if metadata.get(key) != value}
        if patch:
            updates.append((chunk_id, patch))
    updated = update_chunk_metadata(hashes, KNOWLEDGE_BASE, updates) if apply and updates else 0
    return {"scanned": len(rows), "pending": len(updates), "updated": updated}


def infer_category(query: str) -> str | None:
    """仅识别独立的保修政策问句；复合问题继续全库召回。"""
    policy = ("保修期", "质保期", "保修范围", "质保范围", "退换货", "售后政策")
    mixed = ("怎么", "如何", "故障", "清洗", "维护", "设置", "参数", "尺寸", "容量", "吸力", "同时", "以及", "另外", "还有")
    if any(term in query for term in policy) and not any(term in query for term in mixed):
        return "after_sales"
    return None
