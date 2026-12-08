# CoreCoder 二次开发版 · 操作指南

> 本项目基于 MIT 开源的 [CoreCoder](https://github.com/he-yufeng/CoreCoder) 二次开发。在原有 Agent 主循环的基础上，扩展了代码审查模式、RAG 团队规范检索、AST 分析、Git Diff 感知、MCP 工具接入和自动化评测能力。

## 1. 功能概览

- **Agent 主循环**：用户输入 -> LLM + 工具调用 -> 执行工具 -> 继续循环，直到模型给出最终回答。
- **12 个内置工具**：文件读写、命令执行、代码检索、Git Diff、AST 分析、RAG 规范检索等。
- **代码审查模式**：`/review` 一键切换到专职代码审查提示词。
- **RAG 规范检索**：按团队规范构建向量库，审查时自动检索 `coding_rules.txt`。
- **多租户 RAG 隔离**：规范按 `department_id` 打标，向量与 BM25 检索只返回当前部门或 `ALL` 公共规范。
- **长期记忆**：跨会话记住用户偏好与关键信息，自动召回、语义去重，支持按指令遗忘。
- **无状态会话**：本地模式仅用内存 + 磁盘 session；配置 `REDIS_HOST` 后自动切换 Redis，支持高并发任务隔离。
- **MCP 扩展**：运行时通过 `/mcp` 接入外部 MCP Server。
- **自动化评测**：Pass@3 稳定性采样，自动生成 Markdown 评测报告；内置 RAG Hit@4 / MRR 检索质量评估。
- **全链路 Trace**：基于 contextvars 记录嵌套 Span，自动写入本地 `trace_log.jsonl`，终端输出总耗时、大模型调用次数和工具调用次数。

## 2. 环境要求

- Python 3.10 或更高版本
- Git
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

Agent 会在本地维护一份跨会话的长期记忆，用于记住用户偏好和关键信息：

- **自动提取与保存**：基于大模型异步提取用户的长期偏好、技术栈或工作习惯；模型判断为临时问题/闲聊时返回 `NONE`，不保存。
- **LLM 意图提取**：长期记忆保存已升级为基于大模型的异步意图提取，不再使用关键字或疑问句规则拦截，由模型自行判断是长期偏好还是临时问题/闲聊。
- **自动召回**：每次调用 LLM 前，会用 BGE-M3 向量化当前输入，从 `long_term_memory` 集合检索相关记忆；相似度大于 `0.6` 的记忆会被拼接到 System Prompt 末尾，作为历史记忆参考。
- **语义去重**：保存前先检索最相似的一条历史记忆，相似度大于 `0.9` 时跳过保存，避免重复写入。
- **评测隔离**：`run_eval.py` 启动时会把 `Config.disable_memory_write` 设为 True，评测期间不写入任何长期记忆，避免测试数据污染。
- **本地/云端双轨**：未配置 `REDIS_HOST` 时为本地模式，会话上下文只在内存，退出时 CLI 自动调用 `save_session` 落盘；配置 `REDIS_HOST` 后为云端模式，每次新增消息和上下文压缩都会写入 Redis（默认 TTL 24 小时），支持高并发任务隔离。
- **按指令遗忘**：
  - 输入 `清空记忆` 或 `忘记一切`：清空全部长期记忆。
  - 输入 `忘记我关于XXX的偏好`：先由 LLM 提炼精准删除特征，再按向量相似度（`> 0.85`）检索删除；意图过于宽泛或匹配项超过 5 条时拒绝删除。
  - 为避免误删：`代码`、`项目`、`框架`、`语言`、`开发` 等泛化关键词会被拦截，要求指定更具体的技术栈；单次匹配超过 5 条也会熔断，要求提供更精确的删除关键词。

数据说明：

- 记忆数据库与 RAG 共用目录 `corecoder/qdrant_data/`，集合名称为 `long_term_memory`，向量维度 `1024`，使用 Cosine 距离。
- 长期记忆数据位于 `corecoder/qdrant_data/collection/long_term_memory/`，已被 `.gitignore` 排除，不会上传到 GitHub。
- Embedding 使用 `BAAI/bge-m3`，API Key 复用 `.env` 中的 `OPENAI_API_KEY`。

## 11. 自动化评测

测试用例定义在 `test_cases.json`，每个用例还可以配置以下校验字段：

- `expected_tools`：期望调用到的工具，漏调会判定失败。
- `forbidden_tools`：禁止调用的工具，越权调用会判定失败。
- `expected_tool_args`：期望的具体工具参数，参数不匹配会判定失败。
- `expected_rag_ids`：期望命中的 RAG 规范 ID（如 `["16"]`），用来计算 Hit@4 / MRR；非 RAG 用例可不配置。

运行评测：

```bash
python run_eval.py
```

评测流程（Pass@K 稳定性采样）：

- 每个用例连续采样 3 次（`PASS_K = 3`），每次采样前自动 `agent.reset()`，保证样本相互独立。
- 每次 attempt 生成唯一 `uuid4` 会话 ID，并注入 Redis `SessionManager`；RAG 评测默认模拟前端租户（`EVAL_DEPARTMENT_ID="frontend"`），只允许命中 `frontend` 或 `ALL` 规范。
- 每次 attempt 同时生成独立 Trace ID，Agent / LLM / RAG / 记忆等 Span 自动落盘到 `trace_log.jsonl`。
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
│       ├── memory_tool.py       # 跨会话长期记忆
│       ├── mcp_tool.py          # MCP 客户端
│       ├── rag_tool.py          # RAG 检索工具
│       └── ...
├── run_eval.py                  # 自动化评测
├── generate_report.py           # 评测报告生成
├── test_cases.json              # 评测用例
├── test_cases/                  # 示例代码文件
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

记忆中保存的是本地 `long_term_memory` 集合。可以在对话中输入 `清空记忆` 一键重置，或输入 `忘记我关于XXX的偏好` 删除指定主题的记忆。

**评测仍能召回旧记忆**

本地 Qdrant 的 `delete_collection` 后立即重建可能残留旧 point；`clear_all_memory` 已改为额外遍历并按 point id 删除全部残留点。如果仍异常，可删除 `corecoder/qdrant_data/collection/long_term_memory/` 后重建。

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
