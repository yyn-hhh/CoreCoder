import os
import re
from concurrent.futures import ThreadPoolExecutor
import jieba
from dotenv import load_dotenv
from openai import OpenAI
from rank_bm25 import BM25Okapi

from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    VectorParams,
)

from .base import Tool
from .qdrant_shared import get_qdrant_client
from ..trace import trace_span

load_dotenv()

_HERE = os.path.dirname(os.path.abspath(__file__))
# 注意：这里和 build_rag.py 保持一致，都在 corecoder 目录下
_QDRANT_PATH = os.path.abspath(os.path.join(os.path.dirname(_HERE), "qdrant_data"))

# 粗排：双路各取 Top-10 进入融合
_CANDIDATE_LIMIT = 10
# 精排：最终返回给大模型的 Top-4
_MAX_RESULTS = 4
# 向量相似度阈值底线
_SCORE_THRESHOLD = 0.6
# 公共规范标识，所有租户都能命中
_DEPARTMENT_ALL = "ALL"

# 多租户打标：与 build_rag.py 保持一致；未识别的非规则行按公共规范处理
_RULE_DEPARTMENTS = {
    1: "ALL",
    2: "backend",
    3: "backend",
    4: "ALL",
    5: "frontend",
    6: "ALL",
    7: "ALL",
    8: "ALL",
    9: "ALL",
    10: "backend",
    11: "backend",
    12: "backend",
    13: "backend",
    14: "ALL",
    15: "backend",
    16: "ALL",
    17: "ALL",
    18: "backend",
    19: "ALL",
    20: "ALL",
    21: "ALL",
    22: "ALL",
    23: "ALL",
    24: "ALL",
    25: "ALL",
}


def _department_for_line(line: str) -> str:
    """根据规则编号返回部门标签；未识别编号的非规则行默认 ALL。"""
    match = re.match(r"^\s*(\d+)\.\s", line)
    return _RULE_DEPARTMENTS.get(int(match.group(1)) if match else None, _DEPARTMENT_ALL)


class RAGSearchTool(Tool):
    name = "search_coding_rules"
    description = "当需要查阅团队代码规范、安全守则时使用此工具"
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索关键词"}
        },
        "required": ["query"]
    }

    def __init__(self, department_id: str = _DEPARTMENT_ALL):
        self.department_id = department_id if department_id else _DEPARTMENT_ALL
        # BM25 索引在初始化时构建，避免在线检索时第一次调用才分词建索引
        self.bm25 = None
        self.bm25_corpus = []
        self.bm25_items = []
        self._init_bm25_index()

    def _init_bm25_index(self):
        """读取本地规范并按行切块，用 jieba 分词后构建多租户 BM25 索引。"""
        rules_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "coding_rules.txt"
        )
        self.bm25 = None
        self.bm25_corpus = []
        self.bm25_items = []

        if not os.path.exists(rules_path):
            return
        # 先把规范中的核心专业词汇加入 jieba 自定义词典，避免分词时被切碎
        custom_words = [
            "xingyu_http", "xy_logger", "xingyu_time", "xingyu_safe_dict", "safe_get",
            "xingyu_rpc", "xingyu_exceptions", "xingyu_masking", "xingyu_cache",
            "xingyu_threading", "SafeClient", "RetryPolicy", "ThreadPoolManager",
            "XingyuBaseException", "trace_id", "user_id", "get_current_timestamp",
            "N+1", "async/await", "ast.literal_eval", "asyncio.sleep", "time.sleep",
        ]
        for word in custom_words:
            jieba.add_word(word)
        try:
            with open(rules_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            # 按行切分，过滤空行 / Markdown 标题，并记录每行的部门归属
            for line in lines:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                self.bm25_items.append({
                    "text": line,
                    "department_id": _department_for_line(line),
                })
                self.bm25_corpus.append(line)
            # 使用 jieba 分词，兼容中英文和代码符号
            tokenized_corpus = [jieba.lcut(item["text"]) for item in self.bm25_items]
            self.bm25 = BM25Okapi(tokenized_corpus)
        except Exception as e:
            print(f"[RAGSearchTool] BM25 索引构建失败: {e}")
            self.bm25 = None
            self.bm25_corpus = []
            self.bm25_items = []

    @trace_span("rag_retrieve")
    def execute(self, query: str) -> str:
        api_key = os.getenv("OPENAI_API_KEY", "")
        if not api_key:
            return "RAG search unavailable: OPENAI_API_KEY not set in .env"
        # 防呆截断：仅当 Query 过长（>30字符）时，才提取核心代码符号并截断
        if len(query) > 30:
            tokens = re.findall(r"[a-zA-Z0-9_\.]+", query)
            # 去重并保留前 5 个
            unique_tokens = list(dict.fromkeys(tokens))
            cleaned = " ".join(unique_tokens[:5])
            # 如果成功提取到英文/代码符号，则替换；如果是纯中文长句，保留原样
            if cleaned:
                query = cleaned
        client = OpenAI(api_key=api_key, base_url="https://api.siliconflow.cn/v1")
        qdrant = get_qdrant_client(_QDRANT_PATH)

        # --- 1. 双路召回准备 ---
        # A. Query 分词（供 BM25 使用）
        query_tokens = jieba.lcut(query)

        vector_hits = []
        bm25_hits = []

        # 多租户过滤：只允许当前部门或公共规范（ALL）
        department_filter = Filter(
            should=[
                FieldCondition(
                    key="department_id",
                    match=MatchValue(value=value),
                )
                for value in (self.department_id, _DEPARTMENT_ALL)
            ]
        )

        # --- 2. 并发双路召回：向量路与 BM25 路各占一个线程 ---
        def _vector_task():
            """向量路：向量化 + Qdrant 检索 + 阈值/租户过滤。"""
            try:
                res = client.embeddings.create(model="BAAI/bge-m3", input=query)
                query_vector = res.data[0].embedding
                try:
                    search_result = qdrant.query_points(
                        collection_name="coding_rules",
                        query=query_vector,
                        query_filter=department_filter,
                        limit=_CANDIDATE_LIMIT
                    )
                    hits = search_result.points
                except AttributeError:
                    hits = qdrant.search(
                        collection_name="coding_rules",
                        query_vector=query_vector,
                        query_filter=department_filter,
                        limit=_CANDIDATE_LIMIT
                    )
                return [
                    hit.payload["text"]
                    for hit in hits
                    if getattr(hit, "score", 0) >= _SCORE_THRESHOLD and hit.payload.get("text")
                ]
            except Exception as e:
                print(f"[RAGSearchTool] 向量路检索失败，不影响 BM25 路: {e}")
                return []

        def _bm25_task():
            """BM25 路：打分 + 租户白名单过滤 + Top-N 截断。"""
            try:
                if not self.bm25 or not self.bm25_items:
                    return []
                bm25_scores = self.bm25.get_scores(query_tokens)
                valid_indices = [
                    i for i, score in enumerate(bm25_scores)
                    if score > 0
                    and self.bm25_items[i]["department_id"] in (self.department_id, _DEPARTMENT_ALL)
                ]
                valid_indices.sort(key=lambda i: bm25_scores[i], reverse=True)
                return [
                    self.bm25_items[idx]["text"]
                    for idx in valid_indices[:_CANDIDATE_LIMIT]
                ]
            except Exception as e:
                print(f"[RAGSearchTool] BM25 路检索失败: {e}")
                return []

        # 主线程提交两个任务并等待两路结果，拿到后才做 RRF 融合
        with ThreadPoolExecutor(max_workers=2) as pool:
            vector_future = pool.submit(_vector_task)
            bm25_future = pool.submit(_bm25_task)
            vector_hits = vector_future.result()
            bm25_hits = bm25_future.result()

        # --- 4. 防呆拦截：双路全空 ---
        if not vector_hits and not bm25_hits:
            return "未找到相关规范。"

        # --- 5. RRF 融合排序（k=60） ---
        rrf_dict = {}
        k = 60

        # 计算向量路的 RRF 分数
        for rank, text in enumerate(vector_hits):
            rrf_dict[text] = rrf_dict.get(text, 0.0) + (1.0 / (k + rank + 1))

        # 计算 BM25 路的 RRF 分数
        for rank, text in enumerate(bm25_hits):
            rrf_dict[text] = rrf_dict.get(text, 0.0) + (1.0 / (k + rank + 1))

        # --- 6. 最终排序与截断 ---
        sorted_results = sorted(rrf_dict.items(), key=lambda item: item[1], reverse=True)
        final_top = sorted_results[:_MAX_RESULTS]

        # --- 7. 格式化输出 ---
        output_lines = []
        for text, rrf_score in final_top:
            # 为了评测时方便看，把 RRF 分数也打印出来
            output_lines.append(f"- {text} (RRF融合分: {rrf_score:.4f})")

        return "\n".join(output_lines)
