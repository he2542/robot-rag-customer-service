# 后端开发

所有命令均在 `services/backend` 执行，使用该目录的虚拟环境。完整安装流程见 [README](../README.md#快速开始)。

依赖以 `pyproject.toml` 声明，`constraints.txt` 记录已验证版本；版本约束不保证任意 Python 与操作系统组合均兼容。

## 配置

将 `.env.example` 复制为 `.env`。环境变量优先于 `.env`，不要将真实配置提交到版本库。

| 变量 | 默认值或用途 |
|---|---|
| `DATABASE_URL` | PostgreSQL 连接串，必须配置 |
| `DASHSCOPE_API_KEY` | 模型访问密钥，必须配置 |
| `EMBEDDING_MODEL` | `text-embedding-v4` |
| `EMBEDDING_DIMENSIONS` | `1024`，须与已建知识库一致 |
| `CHAT_MODEL` | `qwen-plus`，须在所用账号中可用 |
| `RAG_KNOWLEDGE_DIR` | 默认为仓库的 `knowledge/robot` |
| `RAG_DATA_DIR` | 默认为仓库的 `runtime`，保存会话历史 |
| `RAG_RETRIEVAL_MODE` | `hybrid`；也支持 `vector`、`keyword` |
| `RAG_RETRIEVAL_TOP_K` | `6`，最终片段数，范围 1—20 |
| `RAG_RETRIEVAL_CANDIDATES` | `10`，每路候选数，至少为 TOP_K，最大 100 |
| `RAG_RRF_K` | `60`，RRF 正整数平滑常数 |
| `RAG_QUERY_EXPANSION_ENABLED` | `true`，本地口语术语桥接；接受 `true/false/1/0`，`0` 关闭 |
| `RAG_RERANK_ENABLED` | `false`，设为 `true` 为 hybrid 模式启用精排 |
| `RAG_RERANK_MODEL` | `qwen3-rerank`，已验证的排序模型 |
| `RAG_RERANK_TIMEOUT` | `3` 秒，HTTP 阶段超时，范围大于 0 且不超过 30 |
| `RAG_RERANK_URL` | 默认北京地域 DashScope 原生文本排序接口；须与密钥地域匹配 |
| `RAG_RATE_LIMIT_REQUESTS` | `20`，单窗口允许的 `/api/chat` 请求数；`0` 关闭限流 |
| `RAG_RATE_LIMIT_WINDOW_SECONDS` | `60`，滑动限流窗口秒数，正整数 |
| `RAG_TRUST_PROXY_HEADERS` | `false`，仅在受信任反向代理覆写 `X-Forwarded-For` 时启用 |
| `RAG_SESSION_OWNERSHIP_ENABLED` | `true`，基于 HttpOnly Cookie 与 `X-Session-Token` 校验匿名会话归属 |
| `RAG_SESSION_SECRET` | 可选，会话签名密钥；未设置时首次自动生成并持久化在 `RAG_DATA_DIR` 下 |
| `RAG_SERVE_FRONTEND` | 设为 `1` 时托管已构建的前端 |

最终上下文片段数由 `RAG_RETRIEVAL_TOP_K` 控制。修改环境配置后重启应用。更换聊天模型不需要重建向量；更换嵌入模型或维度需要独立迁移和验证，不能直接覆盖已有配置记录。

## 启动

```bash
python -m uvicorn src.main:app --host 127.0.0.1 --port 8000
```

开发调试可以增加 `--reload`。IDE 运行配置使用模块 `uvicorn`，工作目录设为 `services/backend`，参数与上述命令一致。

## 管理知识库

由管理员在目标库启用 `vector` 扩展后执行：

```bash
python -m src.cli init-db
python -m src.cli import-knowledge
python -m src.cli import-knowledge --apply
```

- `init-db` 显式初始化业务表，不在应用启动时执行。
- `import-knowledge` 只预览文件和切块数量，不访问数据库或模型。
- `--apply` 才嵌入并写库，产生模型调用用量；相同版本跳过。
- 修改 TXT 后重新导入，新版本生效；旧记录保留但不召回。删除文件会将其移出当前检索范围。

安装项目后也可使用 `robot-rag init-db` 和 `robot-rag import-knowledge`，与模块命令共用同一实现。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 返回数据库、模型配置和知识库状态；数据库不可用时为 503 |
| GET | `/api/knowledge` | 当前资料列表、片段数、就绪状态与资料范围提示 |
| POST | `/api/chat` | 接收 `input` 与可选 `session_id`，返回 SSE |

`input` 长度为 1—4000；`session_id` 长度为 1—100，仅允许字母、数字、下划线和连字符，省略时自动生成。模型未配置或资料未就绪时禁止问答，空白问题会被拒绝。

SSE 先发送 `sources`，再发送 `content`，成功以 `data: [DONE]` 结束。流中出现 `error` 时应将回答标为未完成。来源字段为 `id`、`filename`、`chunk_index`、`excerpt`；不返回数据库 UUID、内部路径或原始异常。

应用不提供公开上传接口。风险关键词会触发固定安全提示；该规则不覆盖全部危险表达。来源编号过滤不等于逐句事实核验。

## 上下文消息结构

`RagService` 按以下顺序组织模型输入：

```text
system：固定的职责、回答约束和引用规则
history：最近 12 条历史消息，保留原生 user/assistant 角色
human：本轮问题和参考资料组成的 JSON
```

最后一条 human 消息的结构如下，这是服务内部的模型输入格式；客户端仍按原 API 发送 `input` 和 `session_id`。

```json
{
  "question": "主刷卡住了怎么办？",
  "references": [
    {
      "id": "S1",
      "filename": "维护保养.txt",
      "chunk_index": 0,
      "excerpt": "请清理主刷。"
    }
  ]
}
```

参考资料通过 `source_items()` 生成，与 SSE 的 `sources` 字段一致；`json.dumps(..., ensure_ascii=False)` 保留中文并转义引号、换行等内容。系统提示词定义这些字段的含义，引用使用资料 `id` 对应的 `[S1]` 等编号。

历史仍保存用户原始问题和模型回答，每轮重新检索并提供本轮资料。当前实现完成指令与资料分离，后续证据筛选、上下文预算和结构化会话状态分别演进。

## 检索模式

`hybrid` 将向量与稀疏检索的排名通过等权 RRF 融合；`vector` 保留纯向量模式，`keyword` 用于单独比较稀疏检索。两路均从数据库读取当前有效资料，按 UUID 去重。无关键词匹配时不凑足候选；系统故障沿用错误通道，不静默当作低相关性。

实现见 `src/services/retrieval.py` 和 `src/services/keyword.py`，方法见 [混合检索设计](specs/hybrid-retrieval_design.md)，验证见 [测试](testing.md)。

口语术语桥接由 `src/services/query_expansion.py` 的固定词表完成，覆盖回充、轮组、出水、吸尘、配网、缠绕、碰撞、噪音、沿边、越障、建图及选购表达。目标词直接采用内置语料中的“充电座、回充传感器、出水管、尘盒、WiFi、2.4G”等用词。仅明确短语命中才补词；原问包含任一映射规范词时整句保持原样。这一保守策略保护标准术语问法，也使重复扩展幂等。按词表顺序去重，最多补充 6 词。

`keyword` 保留原问稀疏路，并加入“原问 + 桥接词”的稀疏路；`hybrid` 同时保留原问向量路。各路最多取 `RAG_RETRIEVAL_CANDIDATES` 条，原问每路权重为 1，桥接路为 0.5，按 `weight / (RAG_RRF_K + rank)` 求和、按片段 ID 去重；keyword 融合候选上限为两路之和，hybrid 维持原有两倍候选上限。0.5 使桥接证据补充候选，并提升多路共同命中的片段，同时降低单独桥接命中的优先级。原问没有明确命中时不执行额外稀疏查询；`vector` 完全跳过桥接。memory 两路共用同一索引快照与一次读库；postgres 两路各执行一次带过滤的索引查询，不增加 Embedding、LLM 或精排调用次数。映射不作故障诊断，也不改变资料、切块、向量空间及提示词。

分类推断与 overlap 覆盖率始终使用原问，显式过滤同时约束两路稀疏查询；自动回退复用原问向量，继续应用同一桥接规则。`diagnostics` 增加 `query_expanded` 与 `expansion_terms`，每次 search 重置；精排与生成均接收原有问题，不接收拼接词。多轮对话原有的独立问题改写流程保持原样。

运行 `python -m evaluation.query_expansion` 可离线复现 810 切片上固定 12 条口语样本与原有 24 题的稀疏路 对比，输出参数、证据锚点、完整候选和逐题排名；无需数据库或 API。相关测试见 `tests/test_query_expansion.py`。固定样本的命中率衡量指定证据召回，真实向量混合检索与最终回答质量需单独评测。

## 模型精排

在 `.env` 中设置 `RAG_RERANK_ENABLED=true` 后重启应用，即可在 hybrid 模式对 RRF 的全部候选重新排序，再按 `RAG_RETRIEVAL_TOP_K` 选择最终片段。关闭开关可恢复原 RRF 结果；vector、keyword 不调用精排。使用已有 `DASHSCOPE_API_KEY`，请求会将问题和候选正文发送给配置的排序服务，每次非平凡候选查询增加一次 API 调用。

实现不自动重试，网络阶段超时、限流、服务错误、非法结果或输入预算超出时，保留 RRF 顺序并以分类原因记录回退。初始连接超时不超过 1 秒，读写等阶段超时为配置值，不是严格的端到端总时限。

初版按 UTF-8 字节做保守输入预算：单查询/片段不超过 4000 字节，请求总预算不超过 120000 字节（查询按候选数重复计入）。这不是精确 Token 计算，较长中文问题可能跳过精排；不会截断问题或原文。模型分数只用于本请求内排序，不是回答置信度或拒答阈值。更换模型需重新核验接口与输入限制。

设计见 [模型精排](specs/rerank_design.md)，效果与用量见 [精排评测](validation/rerank-20261111.md)。

## 知识条目与运行配置

内置 TXT 按编号条目切块，问题与后续回答保留在同一条目中，并附来源、分类前缀。单条超过 1000 字时递归切分，无编号文件使用递归切分；前缀不计入条目长度。支持二级、三级分类标题。

条目切块的语料身份为 `robot-internal-v2`。升级后需重新导入全部内置资料；旧版本记录保留，但不参与当前检索。导入会调用嵌入服务，管理员应先运行预览并安排用量。旧切块评测快照需使用对应旧版本复现，新版本应重新评测。

`RAG_RETRIEVAL_TOP_K` 默认 6，范围 1..20，且不得超过 `RAG_RETRIEVAL_CANDIDATES`（最大 100）。使用 ChatTongyi 时，有历史的追问会额外调用一次模型改写检索问句；首轮不调用改写，改写失败使用原问题。回答和历史仍保留用户原始问题。替代模型默认不启用改写，可通过构造参数 `query_rewriter` 注入接受 `query`、`history` 并返回字符串的 Runnable。

数据库连接池按需创建，进程退出释放，也可调用 `close_pool()` 主动关闭。历史文件采用同目录临时文件原子替换，保留最近 40 条消息；同一会话应顺序发送，原子替换不合并并发写入。


### PostgreSQL 持久化稀疏索引（Phase 2.2）

`RAG_SPARSE_BACKEND=postgres` 为默认值，另支持 `memory`，其他值在配置加载时报错。postgres 使用 PostgreSQL 17 原生 `tsvector` 与 GIN，无需新增扩展；memory 保留不可变中文 BM25，供离线验证与 A/B 比较。两者排序算法不同，应使用同一题集比较召回与延迟。

升级存量数据库时，在后端目录显式执行：

```bash
python -m src.cli init-db
python -m src.cli backfill-sparse-index
python -m src.cli backfill-sparse-index --apply
```

`init-db` 幂等增加 `search_vector tsvector NOT NULL DEFAULT ''::tsvector` 和 `rag_chunks_search_vector_gin`，应用启动不执行 DDL。新导入同步写入索引；旧切片在回填前不会命中全文检索。回填扫描全部存量切片（含历史版本与上传），以 UUID 游标分批读取，逐批比较实际向量，单事务只更新变化项；dry-run 输出 scanned/pending/updated 且不写入。重复 apply 的 updated 为 0；无有效词元的空向量同样可幂等处理。回填不调用任何模型，不改内容、向量或元数据。调整分词或停用词后重新回填。

分词实现位于纯文本模块 `src/text.py`，由 `services/keyword.py` 重新导出：NFKC、casefold、jieba 搜索分词（HMM=False）与去停用词。文档保留词频，查询去重；统一 `to_tsvector('simple', ...)`，标题和正文采用相同权重。CRUD 仅依赖该纯文本模块，不依赖 services、routes 或 schemas。

SQL 将词元列表绑定为 `text[]`，逐词经 `plainto_tsquery('simple', t)` 安全解析并忽略 `numnode=0` 的空项，原始用户输入不拼入 SQL 或查询语法。资料哈希、知识库、分类/来源与 `c.search_vector @@ q_terms.tq` 在同一条 SQL 中下推，通过窗口函数计算词项在当前授权范围内的文档频次 `df` 与 BM25 风格 IDF 权重 `ln(1 + (N - df + 0.5) / (df + 0.5))`，再与 `ts_rank(c.search_vector, q_terms.tq, 1)` 相乘累加排序、以 `id` 升序兜底。两个 GIN 索引（元数据与全文）均可直接参与索引扫描，postgres 请求不再读取 `scoped_chunks` 或构建内存 `KeywordIndex`。

桥接保留原问路权重 1、扩展路权重 0.5；分类回退与原问 overlap、精排逻辑沿用原策略，不增加模型调用。diagnostics 新增 sparse_backend，其余字段保留。数据库失败沿错误通道传播，切换 memory 需显式配置。
# 原生流式客户端与启动预热

对话通过复用连接池的 `httpx.Client` 调用 DashScope OpenAI 兼容接口，逐行解析 SSE 并立即输出 `delta.content`；启用 `stream=true`、`enable_thinking=false`，输出上限 1024 tokens。连接超时 5 秒、读取超时 60 秒，仅连接失败最多重试一次，已开始的流不重放。可通过 `RAG_CHAT_URL` 指定可信 HTTPS 端点，端点禁止用户凭据、查询参数和片段，重定向关闭。协议依据见 [DashScope 流式输出文档](https://www.alibabacloud.com/help/en/model-studio/stream)。

多轮改写使用同一客户端的非流式 `invoke()`。生成消息保留系统提示词、话题历史窗口与本轮 JSON 资料；引用跨块过滤，历史保存原始回答。正常完成后写入一对用户/助手消息并更新话题状态；异常或上游缺少 `[DONE]` 时不保存残缺对话。

Embedding 继续使用一方 `dashscope.TextEmbedding.call`，保留模型、维度及 query/document 文本类型，每批最多 10 条，不改变文本或重建现有向量。应用启动 lifespan 通过 `warm_tokenizer()` 初始化 jieba 词典，重复调用复用已加载词典。`langchain-community` 仍供已有评测脚本使用；应用生成与导入路径已移除其适配器。SDK 顶层额外导入的未使用 Assistants API 弃用提示在导入处按精确消息过滤，其他警告继续报告。

专项离线测试验证增量消费、历史完整性与配置兼容；部署后的真实 TTFT、网络与服务端生成耗时需另行测量。

