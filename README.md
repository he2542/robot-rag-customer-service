# Robot RAG Customer Service

基于 **Vue 3、FastAPI、LangChain、PostgreSQL + pgvector** 的扫地机器人知识问答示例，支持中文混合检索、来源展示和 SSE 流式回答。

用户直接提问，管理员通过命令行维护内置 TXT 资料。项目适合学习 RAG 的知识入库、检索、生成与评测流程。

## 功能

- **混合检索**：向量召回与稀疏检索 各取 10 个片段，按片段 ID 去重，经 RRF 融合后默认取前 6 条作为上下文。
- **口语术语桥接**：默认以本地词表将“回不去底座”等明确口语表达桥接至资料用词，最多补充 6 个术语；keyword/hybrid 增加权重为原问单路 0.5 的稀疏召回，保留原问向量、精排和回答。`RAG_QUERY_EXPANSION_ENABLED=0` 可关闭，无额外模型请求。已含映射中的规范词时沿用原检索。
- **可切换检索模式**：支持 `hybrid`、`vector`、`keyword`，便于比较和回归。
- **结构化元数据与 SQL 过滤**：切片保存 `doc_category`、`section_title` 和编号条目的 `item_number`；支持分类、来源文件过滤与保修政策意图预过滤，JSONB GIN 索引支持包含查询。
- **可选模型精排**：在 RRF 后使用 `qwen3-rerank` 重排候选，再默认选前 6 条；支持关闭和失败回退。精排成功且最高分低于 `RAG_RERANK_MIN_SCORE`（默认 `0.45`）时直接拒答，不调用回答模型且来源为空；设为 `0` 可关闭阈值。
- **资料版本管理**：相同版本重复导入会跳过，只检索当前文件版本，排除历史上传和旧版本。
- **流式问答与来源展示**：先返回参考片段，再流式返回回答；支持多轮会话、请求中止和异常状态。
- **多轮话题隔离**：复用查询改写调用识别话题切换，生成时隔离旧话题；内存工作记忆最多保留 512 个会话、每话题最近 6 轮，较早回答压缩，最近 2 轮保持原文。服务重启或会话状态被淘汰后回退使用最近 12 条历史消息。
- **公开部署加固与分阶段观测**：支持 `POST /api/chat` 滑动窗口限流（`429` + `Retry-After`）、基于 HttpOnly Cookie 与 `X-Session-Token` 的轻量匿名会话归属校验（越权返回 `403`），以及单行 JSON 结构化延迟遥测日志（`rewrite` / `vector` / `sparse` / `rerank` / `retrieval` / `ttft` / `total`）。
- **可复现测试与初步评测**：包含 API、检索、数据库隔离测试和固定问题集。

参考片段展示检索依据，逐句引用支持度需要独立核验。模型精排默认关闭，显式启用后会增加排序 API 用量和延迟。

## 快速开始

需要 Python 3.10+、Node.js 20+、PostgreSQL（启用 pgvector）和可用的 DashScope API Key。

### 1. 安装后端

在仓库根目录执行：

```bash
cd services/backend
python -m venv .venv
```

激活虚拟环境：Linux/macOS 使用 `source .venv/bin/activate`；Windows PowerShell 使用 `.\.venv\Scripts\Activate.ps1`。

```bash
python -m pip install -e . -c constraints.txt
```

将 `.env.example` 复制为 `.env`，配置 `DATABASE_URL` 和 `DASHSCOPE_API_KEY`。默认嵌入模型为 `text-embedding-v4`、1024 维，聊天模型为 `qwen-plus`；模型需在所用账号中可用。

### 2. 初始化并导入资料

先创建专用数据库和业务角色，由数据库管理员在目标库执行：

```sql
CREATE EXTENSION IF NOT EXISTS vector;
```

在 `services/backend` 执行：

```bash
python -m src.cli init-db
python -m src.cli import-knowledge
python -m src.cli import-knowledge --apply
```

导入命令默认只预览；`--apply` 才会调用嵌入模型并写库，产生相应 API 用量。资料默认从 `knowledge/robot/` 读取。

已有向量库升级时，在 `services/backend` 执行：

```bash
python -m src.cli init-db
python -m src.cli backfill-metadata
python -m src.cli backfill-metadata --apply
python -m src.cli backfill-metadata
```

`init-db` 幂等创建 JSONB GIN 索引；回填默认预览，`--apply` 仅批量合并当前活跃资料版本的切片元数据，保留原字段、文本、向量和资料版本标识。回填不调用外部 API，重复执行只更新发生变化的字段。输出 `scanned`、`pending`、`updated`；完成后再次预览的 `pending` 为零。部署时使用与现有向量库一致的内置 TXT 文件。

分类标识为 `troubleshooting`（故障排除）、`maintenance`（维护保养）、`buying_guide`（选购指南）、`usage`（使用问答）、`after_sales`（售后条目）及 `general`（自定义资料）。问答中的维护、故障、售后小节单独分类，保修条目也归入售后。长条目拆出的各片段继承同一标题和编号。

`POST /api/chat` 可传 `doc_categories` 和 `sources` 字符串数组，例如：

```json
{"input":"如何清理主刷？","doc_categories":["maintenance"],"sources":["维护保养.txt"]}
```

同一数组内按 OR 匹配，两个字段之间按 AND 匹配；省略或 `null` 表示不限，空数组表示零匹配。显式过滤始终限制在当前活跃语料内，结果不足时仍保留用户指定范围。

`RAG_METADATA_PREFILTER_ENABLED` 默认 `true`，设为 `false` 可关闭自动意图预过滤，显式过滤继续生效。自动规则仅覆盖独立的保修期限、范围、退换货及售后政策问句；参数、维修和复合问题继续全库召回。当预过滤结果满足候选数量、词项覆盖率（`>= 0.35`）与精排相关性（`>= 0.50`）时仅查询目标分类子集；若候选不足、覆盖率偏低或精排最高分不足，则复用本次查询向量惰性回退到全库检索。内部检索器的 `diagnostics` 按请求上下文记录预过滤、回退及原因。

### 3. 启动应用

后端，在已激活环境的 `services/backend` 终端执行：

```bash
python -m uvicorn src.main:app --host 127.0.0.1 --port 8000
```

前端，另开终端，在仓库根目录执行：

```bash
cd services/frontend
npm ci
npm run dev
```

打开 [聊天页面](http://localhost:5173) 或 [API 文档](http://127.0.0.1:8000/docs)。Vite 默认将 `/api` 代理到后端的 8000 端口。

## 项目结构

```text
services/
├── backend/
│   ├── src/          # routes / schemas / services / crud / database
│   ├── tests/        # 单元、API 与数据库集成测试
│   └── evaluation/   # 固定问题集与检索对比程序
└── frontend/
    └── src/          # views / components / api / store / assets
knowledge/robot/      # 示例 TXT 资料
docs/                 # 架构、开发、设计与评测说明
deploy/               # 部署说明与服务配置样例
runtime/              # 本地会话数据，不纳入版本控制
```

## 评测概览

在覆盖 5 份资料的 300 道自建题中，同候选加入精排后，指定证据 Hit@4 从 **63.67% 升至 86.00%（+22.33 个百分点）**；“正确且有上下文支持”的初次自动评分通过率从 **72.33% 升至 83.00%（+10.67 个百分点）**。

回答采用模型盲评，交换展示顺序后的判定一致率为 **87.00%**。分资料结果、失败案例、置信区间与复现数据见 [300 题配对评测](docs/validation/paired-300-20261111.md)。原 [24 题检索基线](docs/validation/hybrid-retrieval-20261111.md) 与 [24 题精排结果](docs/validation/rerank-20261111.md) 保留作历史回归记录。

## 文档

| 文档 | 内容 |
|---|---|
| [架构](docs/architecture.md) | 目录、调用关系与代码入口 |
| [后端开发](docs/backend.md) | 配置、管理员命令、API 与检索模式 |
| [前端开发](docs/frontend.md) | 组件、状态和 SSE |
| [测试与评测](docs/testing.md) | 测试环境、固定题集与复现方式 |
| [混合检索设计](docs/specs/hybrid-retrieval_design.md) | 分词、BM25、缓存与 RRF |
| [资料说明](knowledge/README.md) | 示例资料的来源和适用范围 |
| [部署](deploy/README.md) | 构建、运行与公开部署条件 |
| [路线图](docs/backlog.md) | 已实现能力与后续工作 |

## 适用范围

内置资料来自课程示例，非品牌官方手册，未完成专业审校。涉及参数、保修、型号及维修建议时，应核对对应品牌官方资料。风险关键词规则和提示词不能保证识别所有危险问题。

当前应用面向本地开发与受控演示，尚未实现应用级身份认证、会话归属校验和请求限速。随机会话 ID 不构成身份认证。公开部署前请阅读 [安全说明](SECURITY.md)。

贡献方式见 [CONTRIBUTING.md](CONTRIBUTING.md)，许可证见 [LICENSE](LICENSE)。


默认 `RAG_SPARSE_BACKEND=postgres` 使用中文预分词 + PostgreSQL 原生 tsvector/GIN，零新增扩展；`memory` 保留内存 BM25 用于离线与 A/B。已有数据库先在后端目录执行 `python -m src.cli init-db`，再用 `python -m src.cli backfill-sparse-index` 预览、加 `--apply` 回填；不调用 Embedding。详见 [后端说明](docs/backend.md) 与 [验证方式](docs/testing.md)。
