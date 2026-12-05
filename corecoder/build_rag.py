import os
import re
import sys
from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams, PointStruct
from openai import OpenAI

_HERE = os.path.dirname(os.path.abspath(__file__))

load_dotenv()

# 保证 Windows 下中文/emoji 输出不因终端编码崩溃
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

client = OpenAI(
    api_key=os.getenv("OPENAI_API_KEY", ""),
    base_url="https://api.siliconflow.cn/v1"
)

# 库建在 corecoder 目录下，用相对当前文件的路径，clone 后无需修改
qdrant = QdrantClient(path=os.path.join(_HERE, "qdrant_data"))
collection_name = "coding_rules"

# 多租户打标：公共规范 ALL，前后端专属规范分开；与 rag_tool.py 保持一致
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
    return _RULE_DEPARTMENTS.get(int(match.group(1)) if match else None, "ALL")


with open(os.path.join(_HERE, "coding_rules.txt"), "r", encoding="utf-8") as f:
    lines = f.readlines()

# 按行切块并打标，空行和 Markdown 标题不进入知识库
chunks = []
for line in lines:
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    chunks.append({"text": line, "department_id": _department_for_line(line)})

if not qdrant.collection_exists(collection_name):
    qdrant.create_collection(
        collection_name=collection_name,
        vectors_config=VectorParams(size=1024, distance=Distance.COSINE)
    )
else:
    # 删除集合重建在本地模式可能残留数据，直接清空旧 point 再写入
    offset = None
    while True:
        points, next_offset = qdrant.scroll(
            collection_name=collection_name,
            limit=100,
            offset=offset,
            with_payload=False,
            with_vectors=False,
        )
        if points:
            qdrant.delete(
                collection_name=collection_name,
                points_selector=[p.id for p in points],
            )
        if next_offset is None:
            break
        offset = next_offset

points = []
for i, chunk in enumerate(chunks):
    res = client.embeddings.create(model="BAAI/bge-m3", input=chunk["text"])
    points.append(
        PointStruct(
            id=i,
            vector=res.data[0].embedding,
            payload={"text": chunk["text"], "department_id": chunk["department_id"]},
        )
    )

qdrant.upsert(collection_name=collection_name, points=points)
qdrant.close()
print(f"✅ 知识库构建完成！共 {len(chunks)} 条规范，已按部门打标。")
