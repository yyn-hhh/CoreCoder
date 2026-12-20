# CoreCoder 二次开发版 · 操作指南

> 本项目基于 MIT 开源的 [CoreCoder](https://github.com/he-yufeng/CoreCoder) 二次开发。在原有 Agent 主循环的基础上，扩展了代码审查模式、RAG 团队规范检索、AST 分析、Git Diff 感知、MCP 工具接入和自动化评测能力。

## 1. 功能概览

- **Agent 主循环**：用户输入 -> LLM + 工具调用 -> 执行工具 -> 继续循环，直到模型给出最终回答。
- **12 个内置工具**：文件读写、命令执行、代码检索、Git Diff、AST 分析、RAG 规范检索等。
- **代码审查模式**：`/review` 一键切换到专职代码审查提示词。
- **RAG 规范检索**：按团队规范构建向量库，审查时自动检索 `coding_rules.txt`。
- **多租户 RAG 隔离**：规范按 `department_id` 打标，向量与 BM25 检索只返回当前部门或 `ALL` 公共规范。
- **分层长期记忆**：按语义记忆、程序记忆和情节记忆分类，分别存入 MySQL 与 Qdrant；支持用户/项目隔离、冲突覆盖、按时机召回、自动清理和精准遗忘。
- **无状态会话**：本地模式仅用内存 + 磁盘 session；配置 `REDIS_HOST` 后自动切换 Redis，支持高并发任务隔离。
- **MCP 扩展**：运行时通过 `/mcp` 接入外部 MCP Server。
- **自动化评测**：Pass@3 稳定性采样，自动生成 Markdown 评测报告；内置 RAG Hit@4 / MRR 检索质量评估。
- **全链路 Trace**：基于 contextvars 记录嵌套 Span，自动写入本地 `trace_log.jsonl`，终端输出总耗时、大模型调用次数和工具调用次数。

## 2. 环境要求

- Python 3.10 或更高版本
- Git
- （推荐）MySQL 5.7 / 8.0：启用 semantic / procedural 结构化长期记忆时必须可连接；数据库需预先创建
- Qdrant：通过项目依赖使用本地持久化目录，保存 episodic 情节记忆
- （可选）Redis：配置 `REDIS_HOST` 后启用云端会话上下文
- （可选）Node.js / npx：仅在使用 MCP 外部 Server 时需要

## 3. 安装

```bash
git clone https://github.com/yyn-hhh/CoreCoder.git
cd CoreCoder

# 创建并激活虚拟环境
python -m venv venv

# Windows
venv\Scripts\activate

# macOS / Linux
source venv/bin/activate

# 安装项目
pip install -e .

# 如需 LiteLLM 后端，额外安装
pip install -e ".[litellm]"
```

## 4. 配置

复制环境变量模板：

```bash
cp .env.example .env
```

然后编辑 `.env`：

```dotenv
OPENAI_API_KEY=你的APIKey
# OPENAI_BASE_URL=https://api.deepseek.com
# CORECODER_MODEL=deepseek-chat

# 结构化长期记忆（semantic / procedural）
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=root
MYSQL_PASSWORD=你的MySQL密码
MYSQL_DB=corecoder
```

常用配置项：

| 变量 | 必填 | 说明 |
|------|------|------|
| `OPENAI_API_KEY` | 是 | 主 API Key；也用于 RAG Embedding |
| `CORECODER_API_KEY` | 否 | 优先级最高，替代 `OPENAI_API_KEY` |
| `DEEPSEEK_API_KEY` | 否 | DeepSeek 单独配置时使用 |
| `OPENAI_BASE_URL` | 否 | OpenAI 兼容接口地址 |
| `CORECODER_MODEL` | 否 | 模型名，默认 `gpt-5.5` |
| `CORECODER_MAX_TOKENS` | 否 | 单次生成上限，默认 `4096` |
| `CORECODER_TEMPERATURE` | 否 | 采样温度，默认 `0` |
| `CORECODER_MAX_CONTEXT` | 否 | 上下文上限，默认 `128000` |
| `CORECODER_PROVIDER` | 否 | `openai` 或 `litellm` |
| `DISABLE_MEMORY_WRITE` | 否 | 评测或调试时禁用长期记忆写入，默认 `false`；`run_eval.py` 启动时自动开启 |
| `CORECODER_MEMORY_MODEL` | 否 | 记忆提取、冲突判定与归并使用的模型；未配置时回退到 `CORECODER_MODEL` |
| `MYSQL_HOST` | 否* | MySQL 地址，默认 `127.0.0.1`；连接失败时 Agent 仍可启动，但 semantic / procedural 记忆不可用 |
| `MYSQL_PORT` | 否 | MySQL 端口，默认 `3306` |
| `MYSQL_USER` | 否* | MySQL 用户名，默认 `root` |
| `MYSQL_PASSWORD` | 否* | MySQL 密码，默认空字符串 |
| `MYSQL_DB` | 否* | MySQL 数据库名，默认 `corecoder`；数据库需预先创建，表 `user_preferences` 会自动创建和补列 |
| `MYSQL_CHARSET` | 否 | MySQL 字符集，默认 `utf8mb4` |
| `EPISODIC_MEMORY_TTL_DAYS` | 否 | 情节记忆保留天数，默认 `30`；非正数或非法值会回退到默认值 |
| `GITHUB_REPOSITORY` | 否 | 项目隔离 ID 的优先来源；未配置时使用 Git 根目录名，失败时回退到 `global` |
| `REDIS_HOST` | 否 | Redis 地址；不配置则进入本地模式（内存 + 磁盘 session） |
| `REDIS_PORT` | 否 | Redis 端口，默认 `6379` |
| `REDIS_DB` | 否 | Redis 库号，项目建议使用非 0 库，默认 `0` |
| `REDIS_PASSWORD` | 否 | Redis 密码 |
| `REDIS_URL` | 否 | 可选完整连接地址；云端模式仍以是否存在 `REDIS_HOST` 为准，库号以 URL 中 `/n` 为准 |
| `REDIS_TTL_SECONDS` | 否 | 会话上下文 TTL，默认 `86400`（24 小时） |
| `JUDGE_API_KEY` | 是* | 评测裁判专用 Key，与主 Agent Key 隔离使用 |
| `JUDGE_BASE_URL` | 否 | 裁判 Base URL，默认 `https://api.siliconflow.cn/v1` |
| `JUDGE_MODEL` | 否 | 裁判模型，默认 `Qwen/Qwen2.5-32B-Instruct` |

API Key 读取优先级：`CORECODER_API_KEY` > `OPENAI_API_KEY` > `DEEPSEEK_API_KEY`。

**注意：`.env` 已被 `.gitignore` 排除，不要把它提交到 GitHub。**

## 5. 快速开始

启动交互式终端：

```bash
corecoder
```

一次性模式，直接执行一个任务：

```bash
corecoder -p "检查当前仓库的代码风格问题"
```

指定模型 / 接口：

```bash
corecoder -m deepseek-chat --base-url https://api.deepseek.com
```

恢复已保存的会话：

```bash
corecoder -r <session_id>
```

查看版本：

```bash
corecoder -v
```

## 6. REPL 内置命令

| 命令 | 作用 |
|------|------|
| `/help` | 查看帮助 |
| `/reset` | 清空当前对话 |
| `/model` | 显示当前模型 |
| `/model <名称>` | 会话中切换模型 |
| `/tokens` | 查看 token 用量和费用估算 |
| `/compact` | 手动压缩上下文 |
| `/diff` | 查看本次会话修改过的文件 |
| `/save` | 保存会话 |
| `/sessions` | 列出已保存的会话 |
| `/memory` | 查看当前用户和项目可见的长期记忆及其 ID |
| `/forget <ID>` | 按 ID 精准删除一条长期记忆 |
| `/forget all` | 删除最近一次自然语言遗忘检索产生的全部待确认记录 |
| `/review` | 切换到代码审查模式 |
| `/default` | 切换回默认模式 |
| `/mcp <server_command>` | 动态加载 MCP Server 工具 |
| `quit` / `exit` | 退出 |

输入技巧：

- `Enter`：提交消息
- `Esc + Enter`：换行，便于粘贴多行代码
- `Ctrl+C`：取消当前回合

## 7. 内置工具

| 工具名 | 用途 |
|--------|------|
| `bash` | 执行 shell 命令 |
| `read_file` | 读取文件 |
| `write_file` | 写入文件 |
| `edit_file` | 按唯一匹配做代码修改 |
| `glob` | 按文件名模式查找文件 |
| `grep` | 搜索文件内容 |
| `agent` | 派生子 Agent 处理子任务 |
| `fetch_url` | 抓取 URL 内容 |
| `ast_analyze` | 使用 AST 分析代码结构和依赖 |
| `git_diff` | 获取 Git 修改概览 |
| `git_diff_file` | 获取单个文件的完整 Diff |
| `search_coding_rules` | 检索团队 RAG 规范 |

## 8. 代码审查模式

在交互终端输入：

```text
/review
```

之后 Agent 会：

1. 使用 `git_diff` 获取改动文件列表；
2. 如果 Diff 被截断，使用 `git_diff_file` 查看完整内容；
3. 使用 `ast_analyze` 分析目标文件结构；
4. 读取目标文件全文；
5. 使用 `grep` 搜索 `eval`、`print`、裸异常等可疑模式；
6. 调用 `search_coding_rules` 检索团队规范；
7. 输出结构化审查报告，包括严重问题、改进建议和总结。

回到默认模式：

```text
/default
```

也可以在代码中直接切换：

```python
from corecoder.agent import Agent
agent.set_mode("review")
```

## 9. RAG 团队规范检索

规范源文件位于：

```text
corecoder/coding_rules.txt
```

仓库已携带构建好的向量库：

```text
corecoder/qdrant_data/
```

正常情况下无需重建。修改 `coding_rules.txt` 后，需要重建索引：

```bash
python -m corecoder.build_rag
```

重建时会调用 SiliconFlow 的 `BAAI/bge-m3` Embedding 模型，使用的 Key 同样是 `.env` 中的 `OPENAI_API_KEY`。如果未配置，`search_coding_rules` 会返回明确提示。

检索实现采用“混合检索”策略：Qdrant 向量召回按相似度 `>= 0.6` 过滤，BM25 按 `score > 0` 过滤；双路各取 Top-10 后使用 RRF（`k=60`）融合，最终返回 Top-4，供 Hit@4 / MRR 评估。

规范在构建写入 Qdrant 时会打上 `department_id`：公共规范为 `ALL`，专属规范标记为 `frontend` / `backend`。在线检索时，向量路使用 Qdrant Filter 强制限定 `department_id in (当前部门, "ALL")`；BM25 路先按同一白名单过滤候选，再做 Top-N 截断。因此不同部门只能命中公共规范或本部门规范，避免同名制度互相污染。

## 10. 长期记忆（Long-term Memory）

长期记忆按用途分为三类，并采用 MySQL + Qdrant 双存储：

| 记忆类型 | 保存内容 | 存储 | 项目范围 | 召回时机 |
|----------|----------|------|----------|----------|
| `semantic` | 长期事实、技术约束、项目规范 | MySQL `user_preferences` | 当前项目 | 每轮任务执行前 |
| `procedural` | 用户习惯、输出偏好、工作方式 | MySQL `user_preferences` | 固定为 `global`，跨项目复用 | Agent 初始化时固定注入 |
| `episodic` | 历史审查事件、踩坑与经验教训 | Qdrant `long_term_memory` | 当前项目 | 每轮按任务语义检索 |

### 10.1 写入与生命周期

- **异步提取**：每轮对话结束后，后台线程调用 LLM 提取记忆，不阻塞主回复。
- **批量严格分类**：LLM 必须返回记忆 JSON 数组，数组项包含 `memory_type`、`content`、`confidence`；一段话中的多条、多类型记忆会逐条独立写入。置信度低于 `0.8`、JSON 解析失败或没有长期价值的内容会被丢弃，单条失败不会中断同批次其他记忆。
- **临时信息过滤**：包含“这次”、“当前”、“本次”、“暂时”等限定词，或只适用于当前任务/文件的内容不会写入长期记忆。
- **批量冲突管理**：semantic / procedural 写入前，按“记忆类型 + 项目范围”分组，将同组全部新记忆与当前 active 旧记录一起交给 LLM 批量判定。`DUPLICATE` 跳过；`CONFLICT` 先将合法旧 ID 对应记录置为 `inactive`，再写入新记录；`UNRELATED` 直接写入。LLM 失败、JSON 解析失败、结果缺失或冲突 ID 非法时，统一按 `UNRELATED` 处理，避免误删。
- **情节去重**：episodic 写入前检索当前用户、当前项目最相似的一条情节记忆，原始相似度大于 `0.9` 时跳过写入。
- **会话结束归并**：退出前先等待后台记忆任务完成，再将当前项目可见的 semantic 与 global procedural 记忆按类型分组，分别交给 LLM 合并。semantic 归并仅处理事实约束，procedural 归并仅处理用户偏好，类型不会互相转换；两组都成功后，才统一失效旧记录并批量写入新记忆。任意一组失败都会保留全部原记录。
- **MySQL 容错**：MySQL 连接失败时会打印警告并禁用结构化记忆，但不会阻止 Agent 启动。表 `user_preferences` 会自动创建；旧表缺少 `memory_type` 或 `project_id` 时会自动补列。

### 10.2 分级召回

- **会话初始**：Agent 初始化时读取当前用户全部 active procedural 记忆，作为固定用户偏好加入 System Prompt。
- **任务执行**：每轮 `chat` 会召回当前项目或 `global` 的 active semantic 记忆，并检索当前项目最多 2 条 episodic 记忆。
- **情节阈值与时间权重**：episodic 原始相似度必须严格大于 `0.65`；通过阈值后，排序可加入最多 `0.03` 的时间新鲜度微调，时间权重不会替代相似度门槛。

### 10.3 用户与项目隔离

- 所有 MySQL 记录按 `user_id` 隔离；Qdrant 召回、删除和清理也都会强制校验 `user_id`。
- `project_id` 优先读取 `GITHUB_REPOSITORY`，其次使用 `git rev-parse --show-toplevel` 得到的目录名，都不可用时回退到 `global`。
- semantic 和 episodic 绑定当前项目；procedural 强制保存为 `global`，保证用户习惯可跨项目复用。

### 10.4 查看、删除与遗忘

- `/memory`：列出当前用户和当前项目可见的 semantic、procedural、episodic 记忆及 ID。
- `/forget <ID>`：按 ID 精准删除。MySQL 记录执行软删除（`status='inactive'`），Qdrant 情节记忆执行物理删除；删除前会校验用户和项目归属。
- 自然语言输入“忘记关于……的偏好/记忆”：先由 LLM 提炼精准删除特征，再匹配 MySQL 结构化记忆和 Qdrant 情节记忆。系统只展示候选列表，不会立即删除。
- `/forget all`：只删除最近一次自然语言遗忘检索得到的待确认候选，不会清空整个记忆库。
- 删除意图过于宽泛（如“删掉所有”、“代码”）时会被拒绝，要求提供更具体的特征。
- `清空记忆` / `忘记一切`：当前实现会清理当前用户的 Qdrant 情节记忆；MySQL 中的 semantic / procedural 记录请通过 `/memory` 和 `/forget <ID>` 管理。

### 10.5 自动遗忘

- 每条 episodic 在 Qdrant payload 中保存 `timestamp`，用于时间新鲜度重排与过期清理。
- 默认保留 30 天，可通过 `EPISODIC_MEMORY_TTL_DAYS` 调整。
- CLI 在会话结束归并完成后调用 `cleanup_stale_episodic()`，只清理当前用户、当前项目中超过保留期的 episodic 点；缺少时间戳的旧点会跳过并记录提示。

数据说明：

- episodic 与 RAG 共用 `corecoder/qdrant_data/`，集合名称为 `long_term_memory`，向量维度 `1024`，使用 Cosine 距离。
- Qdrant payload 包含 `text`、`user_id`、`memory_type`、`confidence`、`project_id`、`timestamp`。
- Embedding 使用 `BAAI/bge-m3`，API Key 复用 `.env` 中的 `OPENAI_API_KEY`。
- MySQL 表 `user_preferences` 包含 `id`、`user_id`、`category`、`content`、`memory_type`、`project_id`、`status`、`updated_at`。

## 11. 自动化评测

测试用例定义在 `test_cases.json`，每个用例还可以配置以下校验字段：

- `expected_tools`：期望调用到的工具，漏调会判定失败。
- `forbidden_tools`：禁止调用的工具，越权调用会判定失败。
- `expected_tool_args`：期望的具体工具参数，参数不匹配会判定失败。
- `expected_rag_ids`：期望命中的 RAG 规范 ID（如 `["16"]`），用来计算 Hit@4 / MRR；非 RAG 用例可不配置。
- `expected_vulnerabilities`：期望在 Agent 报告中出现的漏洞关键字，用于硬指标召回率评分。
- `history`：可选的多轮历史消息，在调用 `agent.chat()` 前注入当前会话。
- `pre_seeded_memory`：可选的结构化预置记忆，仅支持 `semantic` / `procedural`。评测会在当前 attempt 写入 `eval_frontend` 用户，并刷新 Agent 的程序记忆上下文；attempt 结束后按记录 ID 清理，避免跨轮污染。

运行评测：

```bash
python run_eval.py
```

评测流程（Pass@K 稳定性采样）：

- 每个用例连续采样 3 次（`PASS_K = 3`），每次采样前自动 `agent.reset()`，保证样本相互独立。
- 每次 attempt 生成唯一 `uuid4` 会话 ID，并注入 Redis `SessionManager`；RAG 评测默认模拟前端租户（`EVAL_DEPARTMENT_ID="frontend"`），只允许命中 `frontend` 或 `ALL` 规范。
- 每次 attempt 同时生成独立 Trace ID，Agent / LLM / RAG / 记忆等 Span 自动落盘到 `trace_log.jsonl`。
- 评测启动时禁用 Agent 的长期记忆自动写入，并清理评测用户当前的 Qdrant 情节记忆；`pre_seeded_memory` 通过评测辅助逻辑直接写入 MySQL。
- 用例 13“长期记忆动态生效测试”使用 `test_cases/test_memory.py`：写入“遇到 `print` 时应建议替换为 `xingyu_logger`”的程序记忆，再用期望漏洞关键字验证该偏好是否实际影响了报告。
- 记录每次调用的工具轨迹、工具参数、总调用步骤数、连续重复调用（冗余）、工具熔断标记以及 RAG 实际召回的规范文本。
- 每轮 attempt 按 `expected_rag_ids` 计算 Hit@4 与 MRR；三轮平均后写入 `rag_hit_rate` / `rag_mrr` / `rag_score`。
- 每轮产出报告后调用独立裁判模型评估质量，裁判 Key/URL 使用 `JUDGE_API_KEY` / `JUDGE_BASE_URL`，需在 `.env` 中配置；Git Diff 等无直接代码文件的用例跳过裁判，默认给 7 分。
- 3 次全部通过判定为 `Stable`，部分通过判定为 `Flaky`，全部失败判定为 `Failed`。
- 最终输出 3 次的平均耗时、平均 Token、RAG Hit@4 / MRR，以及汇总后的工具轨迹和 RAG 召回数量；单次采样明细保存在 `eval_results.json` 的 `attempts` 中。

评分规则（满分 100 分）：

- 工具与轨迹分（25 分）：熔断直接 0 分；工具校验失败扣 12 分；存在冗余扣 4 分；平均步骤 > 6 扣 4 分。
- 性能与成本分（15 分）：平均耗时 > 20s 扣 3 分、> 30s 扣 6 分；平均 Token > 8000 扣 3 分、> 12000 扣 6 分。
- 稳定性分（15 分）：Pass@3 全过 15 分，过 2 次 8 分，过 1 次 4 分，全挂 0 分。
- RAG 检索质量分（15 分）：Hit@4 占 10 分、MRR 占 5 分，公式为 `10 * avg_rag_hit_rate + 5 * avg_rag_mrr`；没有 `expected_rag_ids` 的用例按满分处理。
- 报告质量分（30 分）：硬指标召回 15 分 + 裁判 15 分；任一次出现幻觉则该维分清零。

生成 Markdown 报告：

```bash
python generate_report.py
```

产物文件：

- `eval_results.json`：原始评测结果，包含 `e2e_status`、`pass_count`、`pass_k`、`tool_score`、`performance_score`、`stability_score`、`rag_score`、`rag_hit_rate`、`rag_mrr`、`quality_score`、`judge_avg_raw`、`judge_reasons`、`has_hallucination`、`attempts` 等字段。
- `review_report.md`：格式化后的 Markdown 评测报告，展示综合得分、维度得分（含 RAG）、报告质量得分、裁判点评、稳定性、RAG Hit@4 / MRR、工具校验与 RAG 召回结果。

## 12. 项目结构

```text
CoreCoder/
├── corecoder/
│   ├── agent.py                 # Agent 主循环
│   ├── cli.py                   # 命令行与 REPL
│   ├── config.py                # .env 配置加载
│   ├── session_manager.py        # Redis / 本地会话管理
│   ├── trace.py                  # 全链路 Trace 与可观测性
│   ├── llm.py                   # LLM 客户端
│   ├── context.py               # 上下文压缩
│   ├── prompt.py                # 系统提示词
│   ├── build_rag.py             # RAG 索引构建
│   ├── coding_rules.txt         # 团队规范源文件
│   ├── qdrant_data/             # RAG 向量库
│   └── tools/
│       ├── ast_analyzer.py      # AST 分析
│       ├── git_diff.py          # Git Diff 概览
│       ├── git_diff_file.py     # 单文件 Diff
│       ├── memory_db.py         # MySQL 结构化长期记忆存储
│       ├── memory_tool.py       # 三类长期记忆提取、路由、召回与删除
│       ├── mcp_tool.py          # MCP 客户端
│       ├── rag_tool.py          # RAG 检索工具
│       └── ...
├── run_eval.py                  # 自动化评测
├── generate_report.py           # 评测报告生成
├── test_cases.json              # 评测用例
├── test_cases/                  # 示例代码文件（含 test_memory.py）
├── test_memory_db.py            # MySQL 存储层连接与方法验证
├── test_memory_eval.py          # 长期记忆离线专项评测
├── tests/                       # 单元测试
├── .env.example                 # 环境变量模板
└── pyproject.toml
```

## 13. 运行测试

```bash
pytest tests -q
```

编译检查：

```bash
python -m compileall -q corecoder tests
```

如果安装了 Ruff：

```bash
ruff check corecoder tests
```

验证 MySQL 长期记忆存储层（需要 MySQL 已启动，测试数据会自动清理）：

```bash
python test_memory_db.py
```

运行长期记忆专项评测（使用真实 MySQL + 本地 Qdrant，不调用外部模型 API；测试用户数据会自动清理）：

```bash
python test_memory_eval.py
```

## 14. 常见问题

**启动提示 `No API key found.`**

在 `.env` 中配置 `OPENAI_API_KEY`，或通过环境变量 / CLI 参数传入。

**RAG 提示 `OPENAI_API_KEY not set in .env`**

说明 RAG 检索时没有读取到 Key，检查 `.env` 是否位于项目根目录、变量名是否拼写正确。

**向量库损坏或检索结果异常**

删除 `corecoder/qdrant_data/` 后重新执行：

```bash
python -m corecoder.build_rag
```

**长期记忆不生效或内容混乱**

先检查 MySQL 配置和 `user_preferences` 表是否可用，再使用 `/memory` 查看当前用户和项目可见的记录。semantic / procedural 需要可用 MySQL；episodic 需要配置 `OPENAI_API_KEY` 且 Qdrant 可初始化。输入 `清空记忆` 只会清理当前用户的 Qdrant 情节记忆，结构化记忆请使用 `/forget <ID>`。

**评测仍能召回旧记忆**

`run_eval.py` 会禁用长期记忆自动写入，并在启动时清理评测用户当前的 Qdrant 情节记忆；`pre_seeded_memory` 写入的 MySQL 记录也会在每轮 attempt 结束后清理。如果仍召回旧内容，请检查 MySQL 中 `user_id='eval_frontend'` 的残留 active 记录，以及 Qdrant 中该用户的旧 point。

**本地模式与 Redis 模式怎么切换**

不配置 `REDIS_HOST` 即为本地模式，上下文只存在内存，`quit` 退出时由 CLI 自动调用 `save_session` 保存到本地文件。在 `.env` 配置 `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` / `REDIS_DB` 后切换为云端模式，每次消息与压缩都会写入 Redis，默认 TTL 24 小时。

**Redis 库号冲突**

Redis 的不同 DB 是隔离命名空间，即使 Key 相同也不会互相覆盖。本项目建议使用 `REDIS_DB=1`，不会影响 0 号库中其他项目的数据。

**虚拟机 Redis 连不上**

依次检查 `bind`、`requirepass`、虚拟机防火墙和 VMware 网络模式；NAT 模式需要在 VMware NAT Settings 对 `6379` 做端口转发；宿主机测试使用 `redis://:密码@IP:6379/1`。

**密钥安全问题**

`.env` 不要提交到 Git。如果密钥曾出现在 Git 历史中，应在对应平台吊销并重新生成。

## License

MIT License。本项目基于 [CoreCoder](https://github.com/he-yufeng/CoreCoder) 二次开发，使用和修改时请保留原作者与项目出处。
