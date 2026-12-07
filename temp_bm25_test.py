"""临时 BM25 检索验证脚本，只读取本地规范、不调用外部 API。"""

import re
from pathlib import Path

import jieba
from rank_bm25 import BM25Okapi

ROOT = Path(__file__).resolve().parent
RULES_PATH = ROOT / "corecoder" / "coding_rules.txt"
# 预期的条款级命中（用于与 BM25 实际结果对照）
EXPECTED = {"eval": "16", "requests": "1", "threading": "24"}

text = RULES_PATH.read_text(encoding="utf-8")
lines = text.splitlines()
rule_pattern = re.compile(r"^\s*(\d+)\.\s")
numbered_rules = [line for line in lines if rule_pattern.match(line)]

print(f"splitlines 总行数（含标题/分组/空行）: {len(lines)}")
print(f"编号规范条数: {len(numbered_rules)}")

# 用编号规则行作为 BM25 语料单元，便于验证“条款级”命中
corpus = [line.strip() for line in lines if rule_pattern.match(line)]
tokenized_corpus = [jieba.lcut(chunk) for chunk in corpus]
bm25 = BM25Okapi(tokenized_corpus)
print(f"BM25 语料块数: {len(corpus)}")


def top_rule(query: str):
    scores = bm25.get_scores(jieba.lcut(query))
    idx = max(range(len(scores)), key=lambda i: scores[i])
    chunk = corpus[idx]
    match = rule_pattern.search(chunk)
    rule_no = match.group(1) if match else "未识别编号"
    print(f"\nQuery: {query}")
    print(f"预期命中: 第 {EXPECTED.get(query, '未知')} 条")
    print(f"Top-1 规则编号: {rule_no}, BM25 分数: {scores[idx]:.4f}")
    print(f"内容: {chunk}")


for query in ["eval", "requests", "threading"]:
    top_rule(query)
