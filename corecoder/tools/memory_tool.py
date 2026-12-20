"""长期记忆（Long-term Memory）工具。

基于 Qdrant + BGE-M3 实现跨会话记忆：
- save_memory: 保存用户偏好 / 关键信息
- recall_procedural / recall_memory: 按会话时机分级召回历史记忆
- clear_all_memory: 全量清空长期记忆
- get_memory_summary: 按 ID 查看当前项目可见的长期记忆
- delete_memory_by_query: 语义查找待确认记录，不直接执行删除
- forget_memory_by_id: 经归属校验后按 ID 精准删除
"""

import json
import os
import time
import uuid

from dotenv import load_dotenv
from openai import OpenAI
from qdrant_client.models import Distance, FieldCondition, Filter, MatchValue, PointStruct, VectorParams
from .qdrant_shared import close_qdrant_client, get_qdrant_client
from .memory_db import MySQLMemoryDB
from ..trace import trace_span

load_dotenv()

# 与 rag_tool.py 使用同一个 Qdrant 数据目录
_HERE = os.path.dirname(os.path.abspath(__file__))
_QDRANT_PATH = os.path.abspath(os.path.join(os.path.dirname(_HERE), "qdrant_data"))

_COLLECTION_NAME = "long_term_memory"
_EMBEDDING_MODEL = "BAAI/bge-m3"
_DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
# 情节记忆按需召回的相似度底线
_SCORE_THRESHOLD = 0.65
# 情节记忆默认保留 30 天，可通过环境变量调整
_DEFAULT_EPISODIC_TTL_DAYS = 30.0
# 召回时最多取 10 条做阈值过滤和轻微时间重排
_EPISODIC_RECALL_POOL = 10
# 时间新鲜度最多只给排序增加 0.03，避免覆盖语义相似度
_RECENCY_BOOST_MAX = 0.03
# 保存前去重阈值：与现有记忆相似度高于该值视为重复
_DEDUP_THRESHOLD = 0.9
# 低于该置信度的记忆直接丢弃，避免把模型猜测写入长期存储
_MIN_CONFIDENCE = 0.8
_VALID_MEMORY_TYPES = {"semantic", "procedural", "episodic"}


class MemoryManager:
    """跨会话长期记忆管理器。"""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        user_id: str = "default_user",
        project_id: str = "global",
    ):
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        self.base_url = base_url or os.getenv("OPENAI_BASE_URL") or _DEFAULT_BASE_URL
        self.user_id = user_id or "default_user"
        self.project_id = project_id or "global"
        self._available = False
        self.db = None
        self._db_available = False

        # MySQL 异常不能影响 Agent 启动；连不上时仅禁用结构化记忆写入
        try:
            self.db = MySQLMemoryDB()
            self._db_available = True
        except Exception as e:
            print(f"[MemoryManager] MySQL 初始化失败，结构化记忆写入已禁用: {e}")

        # 没有 API Key 时无法向量化，直接禁用，不创建本地集合
        if not self.api_key:
            return

        try:
            self.qdrant = get_qdrant_client(_QDRANT_PATH)
            self._ensure_collection()
            self._available = True
        except Exception as e:
            print(f"[MemoryManager] 初始化失败，长期记忆功能已禁用: {e}")

    def _user_filter(
        self,
        project_id: str | None = None,
        user_id: str | None = None,
        memory_type: str | None = None,
    ) -> Filter:
        """构造按用户、项目和记忆类型隔离的 Qdrant Filter。"""
        must = [
            FieldCondition(
                key="user_id",
                match=MatchValue(value=user_id or self.user_id),
            )
        ]
        if project_id:
            must.append(
                FieldCondition(
                    key="project_id",
                    match=MatchValue(value=project_id),
                )
            )
        if memory_type:
            must.append(
                FieldCondition(
                    key="memory_type",
                    match=MatchValue(value=memory_type),
                )
            )
        return Filter(must=must)

    def _ensure_collection(self):
        """确保 long_term_memory 集合存在。"""
        if not self.qdrant.collection_exists(_COLLECTION_NAME):
            self.qdrant.create_collection(
                collection_name=_COLLECTION_NAME,
                vectors_config=VectorParams(size=1024, distance=Distance.COSINE),
            )

    def _embed(self, text: str) -> list[float]:
        """用 BGE-M3 将文本向量化。"""
        if not self.api_key:
            raise RuntimeError("OPENAI_API_KEY 未配置，无法向量化")
        client = OpenAI(api_key=self.api_key, base_url=self.base_url)
        res = client.embeddings.create(model=_EMBEDDING_MODEL, input=text)
        return res.data[0].embedding

    def _search(
        self,
        query_vector: list[float],
        limit: int,
        query_filter: Filter | None = None,
    ) -> list:
        """向量检索集合，兼容新版 query_points 与旧版 search API，并支持租户过滤。"""
        try:
            kwargs = {
                "collection_name": _COLLECTION_NAME,
                "query": query_vector,
                "limit": limit,
            }
            if query_filter is not None:
                kwargs["query_filter"] = query_filter
            search_result = self.qdrant.query_points(
                **kwargs
            )
            return search_result.points
        except AttributeError:
            kwargs = {
                "collection_name": _COLLECTION_NAME,
                "query_vector": query_vector,
                "limit": limit,
            }
            if query_filter is not None:
                kwargs["query_filter"] = query_filter
            return self.qdrant.search(
                **kwargs
            )

    @staticmethod
    def _parse_json_response(
        raw: str,
        allow_list: bool = False,
    ) -> dict | list | None:
        """解析 LLM 返回的 JSON，兼容常见的 Markdown 代码块包裹。"""
        text = (raw or "").strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        try:
            parsed = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            return None
        if isinstance(parsed, dict):
            return parsed
        if allow_list and isinstance(parsed, list):
            return parsed
        return None

    @staticmethod
    def _episodic_ttl_seconds() -> float:
        """读取情节记忆保留秒数；配置非法或非正数时回退到 30 天。"""
        raw_value = os.getenv(
            "EPISODIC_MEMORY_TTL_DAYS",
            str(_DEFAULT_EPISODIC_TTL_DAYS),
        )
        try:
            ttl_days = float(raw_value)
        except (TypeError, ValueError):
            ttl_days = _DEFAULT_EPISODIC_TTL_DAYS
        if ttl_days <= 0:
            ttl_days = _DEFAULT_EPISODIC_TTL_DAYS
        return ttl_days * 24 * 60 * 60

    @classmethod
    def _episodic_rank_score(cls, hit, now: float) -> float:
        """在原始相似度上加入最多 0.03 的时间新鲜度微调。"""
        similarity = float(getattr(hit, "score", 0) or 0)
        payload = hit.payload or {}
        try:
            timestamp = float(payload.get("timestamp"))
        except (TypeError, ValueError):
            return similarity

        age_seconds = max(0.0, now - timestamp)
        freshness = max(0.0, 1.0 - age_seconds / cls._episodic_ttl_seconds())
        return similarity + _RECENCY_BOOST_MAX * freshness

    def _extract_memory(self, user_input: str, response_content: str) -> str:
        """调用 LLM 将本轮对话提取为语义、程序或情节记忆 JSON 数组。"""
        if not self.api_key:
            return "[]"

        system_prompt = (
            "你是一个长期记忆提取器。请分析【用户输入】和【AI 回复】，判断是否存在值得跨会话长期保存的信息。\n"
            "必须只返回一个严格 JSON 数组，不要输出 Markdown、解释或额外文本。格式示例如下：\n"
            "[\n"
            '  {"memory_type": "semantic", "content": "高度精炼、可独立理解的一句记忆内容", "confidence": 0.9},\n'
            '  {"memory_type": "procedural", "content": "另一条独立的长期偏好", "confidence": 0.9}\n'
            "]\n"
            "一段对话可以同时包含多条、甚至多种类型的长期记忆。请逐条提取并全部放入数组，"
            "不得只返回第一条，也不得把多条独立记忆合并成一条。\n"
            "分类约束：\n"
            "1. semantic：长期有效的客观事实与强约束。例如：项目 A 强制使用 xingyu_http。\n"
            "2. procedural：长期稳定的用户行为偏好与输出习惯。例如：报告先写高危漏洞；习惯用英文注释。\n"
            "3. episodic：历史审查事件与踩坑教训。例如：上次漏掉除零错误后被用户纠正。\n"
            "只有具备跨会话长期效用的信息才允许提取。\n"
            "如果用户表达包含“这次”、“当前”、“本次”、“暂时”、“仅限这一轮”等临时限定词，"
            "或某项内容只适用于当前任务、当前文件、当前上下文，不得提取该项。\n"
            "如果对话只是临时问题、闲聊，或没有任何值得长期保存的信息，必须返回空数组 []。\n"
            "数组中每项都必须包含 memory_type、content、confidence；content 必须是稳定事实或偏好，"
            "不得把用户的一次性提问、临时例外误写成长期记忆。"
        )
        user_content = (
            f"用户输入：\n{user_input}\n\n"
            f"AI 回复：\n{response_content or ''}"
        )
        try:
            client = OpenAI(api_key=self.api_key, base_url=self.base_url)
            resp = client.chat.completions.create(
                model=os.getenv("CORECODER_MEMORY_MODEL")
                or os.getenv("CORECODER_MODEL", "gpt-5.5"),
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                temperature=0.0,
            )
            return (resp.choices[0].message.content or "").strip()
        except Exception as e:
            print(f"[MemoryManager] 记忆提取失败: {e}")
            return "[]"

    @trace_span("memory_operation")
    def _check_memory_conflicts(
        self,
        new_contents: list[str],
        old_contents: list[dict],
    ) -> list[dict]:
        """用 LLM 批量判断新记忆与旧记忆是重复、冲突还是无关。"""
        requested_contents = [
            str(content).strip()
            for content in new_contents
            if str(content).strip()
        ]

        def fallback_results() -> list[dict]:
            return [
                {
                    "new_content": content,
                    "status": "UNRELATED",
                    "conflict_id": "",
                }
                for content in requested_contents
            ]

        if not requested_contents or not old_contents or not self.api_key:
            return fallback_results()

        old_payload = [
            {
                "id": str(item.get("id", "")),
                "content": str(item.get("content", "")),
            }
            for item in old_contents
            if item.get("id") and item.get("content")
        ]
        if not old_payload:
            return fallback_results()

        system_prompt = (
            "你是长期记忆批量冲突判定器。请比较【新记忆列表】和【旧记忆列表】，"
            "为每一条新记忆返回一个判定结果。\n"
            "必须只返回严格 JSON 数组，不要输出 Markdown、解释或额外文本，格式如下：\n"
            "[\n"
            '  {"new_content": "原文中的新记忆内容", "status": "DUPLICATE", "conflict_id": ""},\n'
            '  {"new_content": "另一条新记忆内容", "status": "CONFLICT", "conflict_id": "冲突旧ID"},\n'
            '  {"new_content": "第三条新记忆内容", "status": "UNRELATED", "conflict_id": ""}\n'
            "]\n"
            "结果数量必须与【新记忆列表】一致，new_content 必须原样引用输入的新记忆内容。\n"
            "判定规则：\n"
            "1. DUPLICATE：新旧内容表达同一事实或偏好，语义等价，无实质差异。\n"
            "2. CONFLICT：新旧内容针对同一对象或同一偏好，但结论互斥、发生变更或不能同时成立；"
            "此时 conflict_id 必须填写被替代的旧记忆 ID。\n"
            "3. UNRELATED：内容主题不同，或可以同时成立。\n"
            "只允许使用【旧记忆列表】中已有的 ID；无法确定时返回 UNRELATED，不得猜测 conflict_id。\n"
            "除 JSON 数组外不得输出任何内容。"
        )
        user_prompt = (
            "新记忆列表：\n"
            f"{json.dumps(requested_contents, ensure_ascii=False)}\n\n"
            "旧记忆列表：\n"
            f"{json.dumps(old_payload, ensure_ascii=False)}"
        )
        try:
            client = OpenAI(api_key=self.api_key, base_url=self.base_url)
            resp = client.chat.completions.create(
                model=os.getenv("CORECODER_MEMORY_MODEL")
                or os.getenv("CORECODER_MODEL", "gpt-5.5"),
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.0,
            )
            parsed = self._parse_json_response(
                resp.choices[0].message.content or "",
                allow_list=True,
            )
            if not isinstance(parsed, list):
                return fallback_results()

            valid_ids = {item["id"] for item in old_payload}
            requested_set = set(requested_contents)
            results_by_content = {}
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                new_content = str(item.get("new_content", "")).strip()
                status = str(item.get("status", "")).strip().upper()
                conflict_id = str(item.get("conflict_id", "")).strip()
                if new_content not in requested_set:
                    continue
                if status not in {"DUPLICATE", "CONFLICT", "UNRELATED"}:
                    continue
                if status == "CONFLICT" and conflict_id not in valid_ids:
                    status = "UNRELATED"
                    conflict_id = ""
                if status != "CONFLICT":
                    conflict_id = ""
                results_by_content[new_content] = {
                    "new_content": new_content,
                    "status": status,
                    "conflict_id": conflict_id,
                }

            # 缺失或无法校验的判定一律回退到 UNRELATED，避免误删旧记忆
            return [
                results_by_content.get(
                    content,
                    {
                        "new_content": content,
                        "status": "UNRELATED",
                        "conflict_id": "",
                    },
                )
                for content in requested_contents
            ]
        except Exception as e:
            print(f"[MemoryManager] 批量记忆冲突判定失败，全部按无关记忆处理: {e}")
            return fallback_results()

    def extract_and_save_memory(self, user_input: str, response_content: str) -> bool:
        """提取并批量路由保存本轮记忆；供 Agent 后台线程调用。"""
        return self.save_memory(self._extract_memory(user_input, response_content))

    @trace_span("memory_operation")
    def save_memory(self, text: str | dict | list[dict]) -> bool:
        """解析单条或批量提取结果，并逐条路由到 MySQL 或 Qdrant。"""
        if isinstance(text, dict):
            payload = text
        elif isinstance(text, list):
            payload = text
        elif isinstance(text, str):
            raw = text.strip()
            if not raw:
                return False
            try:
                payload = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                print("[MemoryManager] 记忆提取结果不是合法 JSON，已丢弃")
                return False
        else:
            return False

        # 兼容单条字典输入；批量提取的主路径是 JSON 数组
        if isinstance(payload, dict):
            memories = [payload]
        elif isinstance(payload, list):
            memories = payload
        else:
            return False

        # 空对象或空数组表示当前对话没有值得保存的长期记忆
        if not memories:
            return False

        normalized_memories = []
        for index, memory in enumerate(memories, start=1):
            if not isinstance(memory, dict) or not memory:
                print(f"[MemoryManager] 第 {index} 条记忆格式无效，已跳过")
                continue
            normalized = self._normalize_memory_payload(memory)
            if normalized is not None:
                normalized_memories.append(normalized)

        if not normalized_memories:
            return False

        # 结构化记忆按“类型 + 项目范围”分组，一次批量判定同组内所有新记忆
        structured_groups = {}
        for memory in normalized_memories:
            memory_type = memory["memory_type"]
            if memory_type not in {"semantic", "procedural"}:
                continue
            effective_project_id = (
                "global" if memory_type == "procedural" else self.project_id
            )
            group_key = (memory_type, effective_project_id)
            structured_groups.setdefault(group_key, []).append(memory)

        if structured_groups and self._db_available and self.db is not None:
            try:
                active_memories = self.db.get_active_preferences(self.user_id)
                for (memory_type, project_id), group in structured_groups.items():
                    old_contents = [
                        item
                        for item in active_memories
                        if item.get("memory_type") == memory_type
                        and (item.get("project_id") or "global") == project_id
                    ]
                    conflict_results = self._check_memory_conflicts(
                        [memory["content"] for memory in group],
                        old_contents,
                    )
                    for memory, conflict in zip(group, conflict_results):
                        memory["_conflict"] = conflict
            except Exception as e:
                # 预取旧记忆失败时让所有结构化新记忆回退为 UNRELATED
                print(f"[MemoryManager] 批量冲突预检失败，按无关记忆处理: {e}")

        saved_any = False
        for memory in normalized_memories:
            try:
                conflict = memory.pop("_conflict", None)
                if self._save_single_memory(memory, conflict=conflict):
                    saved_any = True
            except Exception as e:
                # 单条异常不能中断同一批次中的其他记忆
                print(f"[MemoryManager] 单条记忆保存失败，已跳过: {e}")
        return saved_any

    def _normalize_memory_payload(self, payload: dict) -> dict | None:
        """校验单条提取结果，返回统一结构；无效项直接丢弃。"""
        memory_type = str(payload.get("memory_type", "")).strip().lower()
        content = str(payload.get("content", "")).strip()
        try:
            confidence = float(payload.get("confidence", 0.0))
        except (TypeError, ValueError):
            print("[MemoryManager] 记忆置信度格式错误，已丢弃")
            return None

        if memory_type not in _VALID_MEMORY_TYPES or not content:
            print("[MemoryManager] 记忆类型或内容无效，已丢弃")
            return None
        if not 0.0 <= confidence <= 1.0:
            print("[MemoryManager] 记忆置信度超出 0.0-1.0 范围，已丢弃")
            return None
        if confidence < _MIN_CONFIDENCE:
            print(f"[MemoryManager] 记忆置信度不足 {_MIN_CONFIDENCE}，已丢弃")
            return None
        return {
            "memory_type": memory_type,
            "content": content,
            "confidence": confidence,
        }

    def _save_single_memory(self, payload: dict, conflict: dict | None = None) -> bool:
        """保存一条已校验记忆；结构化冲突结果由批量预检提供。"""
        memory_type = payload["memory_type"]
        content = payload["content"]
        confidence = payload["confidence"]

        # 语义/程序记忆是结构化偏好，写入 MySQL
        if memory_type in {"semantic", "procedural"}:
            if not self._db_available or self.db is None:
                print("[MemoryManager] MySQL 不可用，跳过结构化记忆保存")
                return False
            try:
                # 程序记忆跨项目复用；语义记忆绑定当前项目
                effective_project_id = (
                    "global" if memory_type == "procedural" else self.project_id
                )
                status = str((conflict or {}).get("status", "UNRELATED")).upper()

                if status == "DUPLICATE":
                    print("♻️ [结构化记忆已存在，跳过重复保存]")
                    return False
                if status == "CONFLICT":
                    conflict_id = str(conflict.get("conflict_id", "")).strip()
                    if not conflict_id or not self.db.deactivate_preference(conflict_id):
                        print("[MemoryManager] 冲突旧记忆失效失败，取消本次保存")
                        return False
                    print(f"🔄 [冲突记忆已替换]: 旧记录 {conflict_id}")

                self.db.save_preference(
                    user_id=self.user_id,
                    category=memory_type,
                    content=content,
                    memory_type=memory_type,
                    project_id=effective_project_id,
                )
                print(
                    f"🧠 [长期记忆已保存到 MySQL]: "
                    f"[{memory_type}][project={effective_project_id}] {content}"
                )
                return True
            except Exception as e:
                print(f"[MemoryManager] 保存结构化记忆失败: {e}")
                return False

        # 情节记忆保留在 Qdrant，并继续执行原有的语义去重
        if not self._available:
            print("[MemoryManager] Qdrant 不可用，跳过情节记忆保存")
            return False
        try:
            # 只需向量化一次：先用向量检索最相似的一条历史记忆
            vector = self._embed(content)
            # 去重检索只查当前用户、当前项目的情节记忆
            hits = self._search(
                vector,
                limit=1,
                query_filter=self._user_filter(self.project_id),
            )
            if hits:
                hit = hits[0]
                score = getattr(hit, "score", 0)
                duplicate = hit.payload.get("text") if hit.payload else None
                if score > _DEDUP_THRESHOLD and duplicate:
                    print(f"♻️ [记忆已存在，跳过重复保存]: {duplicate}")
                    return False

            point = PointStruct(
                id=str(uuid.uuid4()),
                vector=vector,
                payload={
                    "text": content,
                    "user_id": self.user_id,
                    "memory_type": memory_type,
                    "confidence": confidence,
                    "project_id": self.project_id,
                    "timestamp": time.time(),
                },
            )
            self.qdrant.upsert(collection_name=_COLLECTION_NAME, points=[point])
            print(
                f"🧠 [长期记忆已保存到 Qdrant]: "
                f"[{memory_type}][project={self.project_id}] {content}"
            )
            return True
        except Exception as e:
            print(f"[MemoryManager] 保存情节记忆失败: {e}")
            return False

    @trace_span("memory_operation")
    def consolidate_memory(self, user_id: str) -> bool:
        """会话结束时按记忆类型分别归并，并用全部成功的结果替换旧记录。"""
        target_user_id = (user_id or self.user_id).strip()
        if (
            not target_user_id
            or not self.api_key
            or not self._db_available
            or self.db is None
        ):
            return False

        try:
            active_memories = self.db.get_active_preferences(target_user_id)
            structured = [
                item
                for item in active_memories
                if item.get("memory_type") in {"semantic", "procedural"}
                and (
                    (
                        item.get("memory_type") == "semantic"
                        and (item.get("project_id") or "global") == self.project_id
                    )
                    or (
                        item.get("memory_type") == "procedural"
                        and (item.get("project_id") or "global") == "global"
                    )
                )
            ]
            if not structured:
                print("[MemoryManager] 没有需要归并的结构化记忆")
                return True

            semantic_list = [
                item
                for item in structured
                if item.get("memory_type") == "semantic"
            ]
            procedural_list = [
                item
                for item in structured
                if item.get("memory_type") == "procedural"
            ]

            merged_memories = []
            for memory_type, group in (
                ("semantic", semantic_list),
                ("procedural", procedural_list),
            ):
                if not group:
                    continue
                merged_group = self._merge_by_type(group, memory_type)
                if merged_group is None:
                    print(
                        f"[MemoryManager] {memory_type} 记忆归并失败，"
                        "保留全部原记忆"
                    )
                    return False
                merged_memories.extend(merged_group)

            if not merged_memories:
                print("[MemoryManager] 记忆归并结果为空，保留原记忆")
                return False

            # 先失效所有参与归并的旧记录，再批量写入精炼后的新记忆
            for old_memory in structured:
                old_id = str(old_memory.get("id", ""))
                if not old_id or not self.db.deactivate_preference(old_id):
                    raise RuntimeError(f"旧记忆失效失败: {old_id}")
            new_ids = self.db.save_preferences(target_user_id, merged_memories)
            print(
                f"🧩 [长期记忆归并完成]: {len(structured)} 条合并为 "
                f"{len(new_ids)} 条"
            )
            return True
        except Exception as e:
            print(f"[MemoryManager] 会话结束记忆归并失败: {e}")
            return False

    def _merge_by_type(
        self,
        memories: list[dict],
        memory_type: str,
    ) -> list[dict] | None:
        """仅归并一种类型的结构化记忆；失败时返回 None 以保留旧记录。"""
        if memory_type not in {"semantic", "procedural"} or not memories:
            return None

        old_payload = [
            {
                "id": str(item.get("id", "")),
                "category": str(item.get("category", "")),
                "content": str(item.get("content", "")),
                "updated_at": str(item.get("updated_at", "")),
            }
            for item in memories
        ]
        merge_focus = (
            "事实约束和客观事实"
            if memory_type == "semantic"
            else "用户行为偏好和输出习惯"
        )
        system_prompt = (
            f"你正在归并全部是 `{memory_type}` 类型的记忆，"
            f"请合并{merge_focus}，不要改变其类型，也不要生成另一类型的记忆。\n"
            "要求：\n"
            "1. 只能使用旧记忆中已有的信息，不得新增、推测或编造内容。\n"
            "2. 合并重复或高度相似的记忆，保留更精炼、稳定的表达。\n"
            "3. 同一对象出现冲突时，以 updated_at 更新的记录为准，并丢弃已被替代的旧结论。\n"
            "4. 不得保留带有“这次”、“当前”、“本次”、“暂时”等临时限定词的记忆。\n"
            "5. 每条 content 必须可独立理解，且仍属于当前指定类型。\n"
            "必须只返回严格 JSON，不要输出 Markdown 或解释：\n"
            '{"memories": [{"category": "分类", "content": "内容"}]}'
        )
        user_prompt = (
            f"待归并的记忆类型：{memory_type}\n"
            "旧记忆列表：\n"
            f"{json.dumps(old_payload, ensure_ascii=False)}"
        )

        try:
            client = OpenAI(api_key=self.api_key, base_url=self.base_url)
            resp = client.chat.completions.create(
                model=os.getenv("CORECODER_MEMORY_MODEL")
                or os.getenv("CORECODER_MODEL", "gpt-5.5"),
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.0,
            )
            parsed = self._parse_json_response(
                resp.choices[0].message.content or ""
            )
            if not parsed or not isinstance(parsed.get("memories"), list):
                print(f"[MemoryManager] {memory_type} 归并结果解析失败")
                return None

            merged = []
            seen = set()
            for item in parsed["memories"]:
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content", "")).strip()
                category = str(item.get("category") or memory_type).strip()
                if not content or content in seen:
                    continue
                seen.add(content)
                merged.append(
                    {
                        "memory_type": memory_type,
                        "category": category,
                        "content": content,
                        "project_id": (
                            "global"
                            if memory_type == "procedural"
                            else self.project_id
                        ),
                    }
                )

            if not merged:
                print(f"[MemoryManager] {memory_type} 归并结果为空")
                return None
            print(
                f"🧩 [{memory_type} 归并完成]: "
                f"{len(memories)} 条合并为 {len(merged)} 条"
            )
            return merged
        except Exception as e:
            print(f"[MemoryManager] {memory_type} 记忆归并失败: {e}")
            return None

    @trace_span("memory_operation")
    def recall_procedural(self, user_id: str) -> str:
        """会话初始阶段召回用户全部 active 程序记忆。"""
        target_user_id = (user_id or self.user_id).strip()
        if not target_user_id or not self._db_available or self.db is None:
            return ""

        try:
            active_memories = self.db.get_active_preferences(target_user_id)
            contents = [
                str(item.get("content", "")).strip()
                for item in active_memories
                if item.get("memory_type") == "procedural"
                and item.get("status", "active") == "active"
                and str(item.get("content", "")).strip()
            ]
            if not contents:
                return ""

            recalled = "\n".join(f"- {content}" for content in contents)
            print(f"💡 [会话初始程序记忆]: {len(contents)} 条")
            return recalled
        except Exception as e:
            print(f"[MemoryManager] 程序记忆召回失败: {e}")
            return ""

    @trace_span("memory_operation")
    def recall_memory(self, user_id: str, query: str, project_id: str) -> str:
        """任务执行阶段召回当前项目语义记忆和相似情节记忆。"""
        target_user_id = (user_id or self.user_id).strip()
        target_project_id = (project_id or self.project_id or "global").strip()
        if not target_user_id or not (query or "").strip():
            return ""

        sections = []

        # 语义记忆：仅当前项目或 global 的 active 记录
        if self._db_available and self.db is not None:
            try:
                active_memories = self.db.get_active_preferences(target_user_id)
                semantic_contents = [
                    str(item.get("content", "")).strip()
                    for item in active_memories
                    if item.get("memory_type") == "semantic"
                    and (item.get("project_id") or "global")
                    in {target_project_id, "global"}
                    and item.get("status", "active") == "active"
                    and str(item.get("content", "")).strip()
                ]
                if semantic_contents:
                    sections.append(
                        "## 语义记忆\n"
                        + "\n".join(
                            f"- {content}" for content in semantic_contents
                        )
                    )
            except Exception as e:
                print(f"[MemoryManager] 语义记忆召回失败: {e}")

        # 情节记忆：Qdrant Top-2，相似度必须严格大于 0.65
        if self._available and query.strip():
            try:
                query_vector = self._embed(query)
                hits = self._search(
                    query_vector,
                    limit=_EPISODIC_RECALL_POOL,
                    query_filter=self._user_filter(
                        project_id=target_project_id,
                        user_id=target_user_id,
                        memory_type="episodic",
                    ),
                )
                now = time.time()
                ranked_contents = []
                seen = set()
                for hit in hits:
                    text = str((hit.payload or {}).get("text", "")).strip()
                    similarity = float(getattr(hit, "score", 0) or 0)
                    # 阈值只使用原始相似度，时间仅用于通过阈值后的轻量重排
                    if similarity > _SCORE_THRESHOLD and text and text not in seen:
                        seen.add(text)
                        ranked_contents.append(
                            (self._episodic_rank_score(hit, now), text)
                        )

                ranked_contents.sort(key=lambda item: item[0], reverse=True)
                episodic_contents = [
                    text for _, text in ranked_contents[:2]
                ]
                if episodic_contents:
                    sections.append(
                        "## 情节记忆\n"
                        + "\n".join(
                            f"- {content}" for content in episodic_contents
                        )
                    )
            except Exception as e:
                print(f"[MemoryManager] 情节记忆召回失败: {e}")

        if not sections:
            return ""

        recalled = "\n\n".join(sections)
        print(f"💡 [任务执行相关记忆]:\n{recalled}")
        return recalled

    @staticmethod
    def _structured_memory_in_scope(
        memory: dict,
        user_id: str,
        project_id: str,
    ) -> bool:
        """判断结构化记忆是否属于当前用户和项目可见范围。"""
        if str(memory.get("user_id", "")) != user_id:
            return False
        if memory.get("status", "active") != "active":
            return False

        memory_type = memory.get("memory_type")
        memory_project_id = memory.get("project_id") or "global"
        if memory_type == "procedural":
            return memory_project_id == "global"
        if memory_type == "semantic":
            return memory_project_id in {project_id, "global"}
        return False

    def _collect_structured_memories(
        self,
        user_id: str,
        project_id: str,
    ) -> list[dict]:
        """收集当前项目可见的 active 结构化记忆。"""
        if not self._db_available or self.db is None:
            return []
        try:
            active_memories = self.db.get_active_preferences(user_id)
            return [
                {
                    "id": str(item.get("id", "")),
                    "source": "mysql",
                    "memory_type": str(item.get("memory_type", "")),
                    "project_id": str(item.get("project_id") or "global"),
                    "content": str(item.get("content", "")).strip(),
                }
                for item in active_memories
                if item.get("id")
                and item.get("content")
                and self._structured_memory_in_scope(item, user_id, project_id)
            ]
        except Exception as e:
            print(f"[MemoryManager] 查询结构化记忆失败: {e}")
            return []

    def _collect_episodic_memories(
        self,
        user_id: str,
        project_id: str,
    ) -> list[dict]:
        """分页读取当前用户、当前项目的 Qdrant 情节记忆。"""
        if not self._available:
            return []

        memories = []
        offset = None
        query_filter = self._user_filter(
            project_id=project_id,
            user_id=user_id,
            memory_type="episodic",
        )
        while True:
            try:
                try:
                    points, next_offset = self.qdrant.scroll(
                        collection_name=_COLLECTION_NAME,
                        limit=100,
                        offset=offset,
                        scroll_filter=query_filter,
                        with_payload=True,
                        with_vectors=False,
                    )
                except TypeError:
                    # 兼容不支持 scroll_filter 参数的旧版 Qdrant 客户端
                    points, next_offset = self.qdrant.scroll(
                        collection_name=_COLLECTION_NAME,
                        limit=100,
                        offset=offset,
                        with_payload=True,
                        with_vectors=False,
                    )
                    points = [
                        point
                        for point in points
                        if (point.payload or {}).get("user_id") == user_id
                        and (point.payload or {}).get("project_id") == project_id
                        and (point.payload or {}).get("memory_type") == "episodic"
                    ]

                for point in points:
                    payload = point.payload or {}
                    if (
                        payload.get("user_id") == user_id
                        and payload.get("project_id") == project_id
                        and payload.get("memory_type") == "episodic"
                        and payload.get("text")
                    ):
                        memories.append(
                            {
                                "id": str(point.id),
                                "source": "qdrant",
                                "memory_type": "episodic",
                                "project_id": project_id,
                                "content": str(payload["text"]).strip(),
                            }
                        )
                if next_offset is None:
                    break
                offset = next_offset
            except Exception as e:
                print(f"[MemoryManager] 查询情节记忆失败: {e}")
                break
        return memories

    @staticmethod
    def format_memory_records(memories: list[dict]) -> str:
        """将记忆记录格式化为带 ID 的终端列表。"""
        if not memories:
            return "暂无长期记忆。"

        structured = [
            memory for memory in memories if memory.get("source") == "mysql"
        ]
        episodic = [
            memory for memory in memories if memory.get("source") == "qdrant"
        ]
        sections = []
        if structured:
            sections.append(
                "[结构化记忆 - MySQL]\n"
                + "\n".join(
                    f"- ID: {memory['id']} | 类型: {memory['memory_type']} | "
                    f"项目: {memory['project_id']} | 内容: {memory['content']}"
                    for memory in structured
                )
            )
        if episodic:
            sections.append(
                "[情节记忆 - Qdrant]\n"
                + "\n".join(
                    f"- ID: {memory['id']} | 类型: episodic | "
                    f"项目: {memory['project_id']} | 内容: {memory['content']}"
                    for memory in episodic
                )
            )
        return "\n\n".join(sections)

    @trace_span("memory_operation")
    def get_memory_summary(self, user_id: str, project_id: str) -> str:
        """列出当前项目可见的结构化记忆和情节记忆。"""
        target_user_id = (user_id or self.user_id).strip()
        target_project_id = (project_id or self.project_id or "global").strip()
        if not target_user_id:
            return "暂无长期记忆。"
        memories = self._collect_structured_memories(
            target_user_id,
            target_project_id,
        ) + self._collect_episodic_memories(
            target_user_id,
            target_project_id,
        )
        return self.format_memory_records(memories)

    @trace_span("memory_operation")
    def cleanup_stale_episodic(self) -> int:
        """物理删除当前用户、当前项目中超过保留期的情节记忆。"""
        if not self._available:
            return 0

        cutoff = time.time() - self._episodic_ttl_seconds()
        stale_ids = set()
        skipped_missing_timestamp = 0
        offset = None
        query_filter = self._user_filter(
            project_id=self.project_id,
            user_id=self.user_id,
            memory_type="episodic",
        )

        try:
            while True:
                try:
                    points, next_offset = self.qdrant.scroll(
                        collection_name=_COLLECTION_NAME,
                        limit=100,
                        offset=offset,
                        scroll_filter=query_filter,
                        with_payload=True,
                        with_vectors=False,
                    )
                except TypeError:
                    # 兼容不支持 scroll_filter 参数的旧版 Qdrant 客户端
                    points, next_offset = self.qdrant.scroll(
                        collection_name=_COLLECTION_NAME,
                        limit=100,
                        offset=offset,
                        with_payload=True,
                        with_vectors=False,
                    )

                for point in points:
                    payload = point.payload or {}
                    if (
                        payload.get("user_id") != self.user_id
                        or payload.get("project_id") != self.project_id
                        or payload.get("memory_type") != "episodic"
                    ):
                        continue

                    try:
                        timestamp = float(payload.get("timestamp"))
                    except (TypeError, ValueError):
                        # 不删除无法判断年龄的旧数据，避免误伤历史记忆
                        skipped_missing_timestamp += 1
                        continue
                    if timestamp < cutoff:
                        stale_ids.add(str(point.id))

                if next_offset is None:
                    break
                offset = next_offset

            if stale_ids:
                self.qdrant.delete(
                    collection_name=_COLLECTION_NAME,
                    points_selector=list(stale_ids),
                )
                print(f"🗑️ [已清理过期情节记忆]: {len(stale_ids)} 条")
            elif skipped_missing_timestamp:
                print(
                    "[MemoryManager] 部分情节记忆缺少时间戳，已跳过清理: "
                    f"{skipped_missing_timestamp} 条"
                )
            return len(stale_ids)
        except Exception as e:
            print(f"[MemoryManager] 清理过期情节记忆失败: {e}")
            return 0

    def clear_all_memory(self) -> bool:
        """只清空当前 user_id 的长期记忆，不影响其他用户；返回是否执行成功。"""
        if not self._available:
            print("[MemoryManager] 长期记忆未启用，无法清空")
            return False
        try:
            # 物理隔离：不能删除整个集合，否则会清掉其他用户；
            # 遍历集合，只删除 payload.user_id 等于当前用户的 point
            offset = None
            deleted_count = 0
            while True:
                points, next_offset = self.qdrant.scroll(
                    collection_name=_COLLECTION_NAME,
                    limit=100,
                    offset=offset,
                    with_payload=True,
                    with_vectors=False,
                )
                user_point_ids = [
                    p.id
                    for p in points
                    if (p.payload or {}).get("user_id") == self.user_id
                ]
                if user_point_ids:
                    self.qdrant.delete(
                        collection_name=_COLLECTION_NAME,
                        points_selector=user_point_ids,
                    )
                    deleted_count += len(user_point_ids)
                if next_offset is None:
                    break
                offset = next_offset
            print(f"🗑️ [已清空用户 {self.user_id} 的长期记忆]")
            return True
        except Exception as e:
            print(f"[MemoryManager] 清空记忆失败: {e}")
            return False

    def _block_delete(self, message: str) -> list[dict]:
        """拒绝语义删除并记录原因，返回空匹配列表。"""
        self.last_delete_message = message
        print(f"[MemoryManager] {message}")
        return []

    def _extract_delete_feature(self, query: str) -> str:
        """调用 LLM 提炼删除目标的精准特征；过于宽泛或调用失败时返回 REJECT。"""
        system_prompt = (
            "你是一个记忆管理助手。用户想删除关于某项事务的长期记忆。"
            "请提炼出要删除的精准特征（如：前端的喜好、数据库的规范等）。"
            "如果用户意图过于宽泛（如“删掉所有”、“代码”），请直接返回 'REJECT'。"
        )
        user_prompt = f"用户删除意图：{query}"
        try:
            client = OpenAI(api_key=self.api_key, base_url=self.base_url)
            resp = client.chat.completions.create(
                model=os.getenv("CORECODER_MODEL", "gpt-5.5"),
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.0,
            )
            return (resp.choices[0].message.content or "").strip().strip("'\"")
        except Exception as e:
            print(f"[MemoryManager] 删除意图提取失败: {e}")
            return "REJECT"

    @staticmethod
    def _fallback_text_match(content: str, feature: str) -> bool:
        """LLM 匹配失败时的保守文本兜底，避免完全无法检索。"""
        content = content.lower()
        feature = feature.lower()
        if not content or not feature:
            return False
        if feature in content or content in feature:
            return True
        if len(feature) < 2:
            return False
        shingles = {feature[i : i + 2] for i in range(len(feature) - 1)}
        overlap = sum(1 for shingle in shingles if shingle in content)
        return overlap >= min(2, len(shingles))

    def _select_structured_memory_matches(
        self,
        feature: str,
        candidates: list[dict],
    ) -> list[dict]:
        """用 LLM 从 MySQL 候选中选出与删除特征相关的记忆。"""
        if not candidates:
            return []
        if not self.api_key:
            return [
                memory
                for memory in candidates
                if self._fallback_text_match(memory["content"], feature)
            ]

        system_prompt = (
            "你是长期记忆匹配器。请根据【删除特征】从【候选记忆】中选出真正相关的记录。\n"
            "只允许返回候选列表中已有的 ID，不得编造 ID。\n"
            "必须只返回严格 JSON：{\"matched_ids\": [\"候选ID\"]}。\n"
            "如果没有任何相关记录，返回 {\"matched_ids\": []}。"
        )
        candidate_payload = [
            {
                "id": memory["id"],
                "memory_type": memory["memory_type"],
                "content": memory["content"],
            }
            for memory in candidates
        ]
        try:
            client = OpenAI(api_key=self.api_key, base_url=self.base_url)
            resp = client.chat.completions.create(
                model=os.getenv("CORECODER_MEMORY_MODEL")
                or os.getenv("CORECODER_MODEL", "gpt-5.5"),
                messages=[
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": (
                            f"删除特征：{feature}\n\n候选记忆：\n"
                            f"{json.dumps(candidate_payload, ensure_ascii=False)}"
                        ),
                    },
                ],
                temperature=0.0,
            )
            parsed = self._parse_json_response(
                resp.choices[0].message.content or ""
            )
            matched_ids = parsed.get("matched_ids") if parsed else None
            if isinstance(matched_ids, list):
                matched_id_set = {str(memory_id) for memory_id in matched_ids}
                return [
                    memory
                    for memory in candidates
                    if memory["id"] in matched_id_set
                ]
        except Exception as e:
            print(f"[MemoryManager] 结构化记忆匹配失败，使用文本兜底: {e}")

        return [
            memory
            for memory in candidates
            if self._fallback_text_match(memory["content"], feature)
        ]

    @trace_span("memory_operation")
    def delete_memory_by_query(
        self,
        query: str,
        user_id: str | None = None,
        project_id: str | None = None,
        threshold: float = 0.85,
    ) -> list[dict]:
        """查找与自然语言相关的记忆；只返回待确认列表，不执行删除。"""
        self.last_delete_message = ""
        target_user_id = (user_id or self.user_id).strip()
        target_project_id = (project_id or self.project_id or "global").strip()
        query = (query or "").strip()
        if not target_user_id or not query:
            return []

        feature = self._extract_delete_feature(query)
        if not feature or "REJECT" in feature.upper():
            return self._block_delete("删除意图过于宽泛，请提供更具体的删除特征")

        matches = []

        # MySQL 结构化记忆没有向量索引，使用 LLM 在项目范围内做语义匹配
        structured_candidates = self._collect_structured_memories(
            target_user_id,
            target_project_id,
        )
        matches.extend(
            self._select_structured_memory_matches(
                feature,
                structured_candidates,
            )
        )

        # Qdrant 情节记忆继续使用向量相似度召回
        if self._available:
            try:
                query_vector = self._embed(feature)
                hits = self._search(
                    query_vector,
                    limit=50,
                    query_filter=self._user_filter(
                        project_id=target_project_id,
                        user_id=target_user_id,
                        memory_type="episodic",
                    ),
                )
                for hit in hits:
                    payload = hit.payload or {}
                    content = str(payload.get("text", "")).strip()
                    if getattr(hit, "score", 0) > threshold and content:
                        matches.append(
                            {
                                "id": str(hit.id),
                                "source": "qdrant",
                                "memory_type": "episodic",
                                "project_id": target_project_id,
                                "content": content,
                            }
                        )
            except Exception as e:
                print(f"[MemoryManager] 情节记忆语义匹配失败: {e}")

        # 两个存储层可能返回重复记录，按来源和 ID 去重
        deduplicated = []
        seen = set()
        for memory in matches:
            key = (memory.get("source"), memory.get("id"))
            if key in seen:
                continue
            seen.add(key)
            deduplicated.append(memory)

        if not deduplicated:
            self.last_delete_message = "未找到匹配的长期记忆"
            return []

        self.last_delete_message = f"找到 {len(deduplicated)} 条匹配记忆"
        print(f"[MemoryManager] {self.last_delete_message}")
        return deduplicated

    @trace_span("memory_operation")
    def forget_memory_by_id(
        self,
        memory_id: str,
        user_id: str | None = None,
        project_id: str | None = None,
    ) -> tuple[bool, str]:
        """按 ID 删除记忆，并在删除前校验用户和项目归属。"""
        target_id = (memory_id or "").strip()
        target_user_id = (user_id or self.user_id).strip()
        target_project_id = (project_id or self.project_id or "global").strip()
        if not target_id or not target_user_id:
            return False, "记忆 ID 无效"

        if self._db_available and self.db is not None:
            try:
                record = self.db.get_preference_by_id(target_id)
                if record:
                    if not self._structured_memory_in_scope(
                        record,
                        target_user_id,
                        target_project_id,
                    ):
                        return False, "未找到属于当前用户和项目的该记忆"
                    if self.db.deactivate_preference(target_id):
                        print(f"🗑️ [已失效结构化记忆]: {target_id}")
                        return True, "已删除结构化记忆"
                    return False, "结构化记忆删除失败"
            except Exception as e:
                print(f"[MemoryManager] 按 ID 查询结构化记忆失败: {e}")

        if not self._available:
            return False, "未找到该记忆，或对应存储不可用"

        try:
            points = self.qdrant.retrieve(
                collection_name=_COLLECTION_NAME,
                ids=[target_id],
                with_payload=True,
                with_vectors=False,
            )
            if not points:
                return False, "未找到该记忆 ID"
            payload = points[0].payload or {}
            if (
                payload.get("user_id") != target_user_id
                or payload.get("project_id") != target_project_id
                or payload.get("memory_type") != "episodic"
            ):
                return False, "未找到属于当前用户和项目的该记忆"

            self.qdrant.delete(
                collection_name=_COLLECTION_NAME,
                points_selector=[target_id],
            )
            print(f"🗑️ [已删除情节记忆]: {target_id}")
            return True, "已删除情节记忆"
        except Exception as e:
            print(f"[MemoryManager] 按 ID 删除情节记忆失败: {e}")
            return False, f"删除失败: {e}"

    def close(self):
        """关闭 MySQL 与共享 Qdrant 客户端，避免连接和解释器退出问题。"""
        if self.db is not None:
            try:
                self.db.close()
            except Exception as e:
                print(f"[MemoryManager] 关闭 MySQL 失败: {e}")
        try:
            close_qdrant_client()
        except Exception as e:
            print(f"[MemoryManager] 关闭失败: {e}")
