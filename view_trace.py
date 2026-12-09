"""Trace 可视化：读取 trace_log.jsonl，绘制耗时条形图并推断 Span 树。"""

import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_TRACE_LOG = _ROOT / "trace_log.jsonl"

_BAR_WIDTH = 20
_COLORS = ("🟩", "🟨", "🟦", "🟪")


def _parse_dt(value):
    """解析 ISO 时间；失败时返回 None。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def _envelopes(spans):
    """给 Span 补上起止时间与时长，便于排序和包含关系推断。"""
    out = []
    for span in spans:
        start = _parse_dt(span.get("start_time"))
        end = _parse_dt(span.get("end_time"))
        try:
            duration = float(span.get("duration_ms") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        if start is None:
            start = datetime.min
        if end is None:
            end = start + timedelta(milliseconds=duration)
        out.append({
            **span,
            "_start": start,
            "_end": end,
            "_duration": duration,
        })
    return out


def _load_trace(trace_id):
    """读取 trace_log.jsonl 并筛出指定 trace_id 的 Span。"""
    if not _TRACE_LOG.exists():
        print(f"❌ 找不到 {_TRACE_LOG}，请先运行一次会触发 Trace 的任务。")
        return []
    spans = []
    with open(_TRACE_LOG, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("trace_id") == trace_id:
                spans.append(obj)
    return _envelopes(spans)


def _infer_tree(spans):
    """优先用 parent_id；缺失时按开始/结束时间包含关系推断父子层级。"""
    spans = sorted(spans, key=lambda s: (s["_start"], -s["_duration"]))
    for span in spans:
        span["_depth"] = 0
        span["_parent"] = None
        parent = None
        parent_id = span.get("parent_id")
        if parent_id:
            parent = next((x for x in spans if x.get("span_id") == parent_id), None)
        if parent is None:
            candidates = []
            for other in spans:
                if other is span:
                    continue
                if other["_start"] <= span["_start"] and other["_end"] >= span["_end"]:
                    candidates.append(other)
            if candidates:
                parent = min(candidates, key=lambda c: c["_duration"])
        if parent is not None:
            span["_parent"] = parent
            span["_depth"] = parent["_depth"] + 1

    children = {}
    roots = []
    for span in spans:
        children.setdefault(span["span_id"], [])
        if span["_parent"] is None:
            roots.append(span)
        else:
            children.setdefault(span["_parent"]["span_id"], []).append(span)

    for ids in children.values():
        ids.sort(key=lambda s: (s["_start"], -s["_duration"]))
    return roots, children


def _print_tree(roots, children):
    print("Span 树（按开始时间与包含关系推断层级）:")

    def walk(span, prefix="", is_last=True, is_root=False):
        branch = "" if is_root else ("└── " if is_last else "├── ")
        print(
            f"{prefix}{branch}{span.get('span_name', '?')} "
            f"[{span.get('status', '?')}] {span.get('duration_ms', 0):.1f}ms"
        )
        child_prefix = prefix + ("" if is_root else ("    " if is_last else "│   "))
        kids = children.get(span["span_id"], [])
        for i, kid in enumerate(kids):
            walk(kid, child_prefix, i == len(kids) - 1, False)

    for i, root in enumerate(roots):
        walk(root, "", i == len(roots) - 1, True)


def _bar_row(span, max_duration):
    """生成单行彩色耗时条形图，末尾附带时长与 Token。"""
    duration = span["_duration"]
    frac = duration / max_duration if max_duration else 0.0
    if frac <= 0:
        blocks = "⬜" * 4
    else:
        count = max(1, round(frac * _BAR_WIDTH))
        ratio = count / _BAR_WIDTH
        if ratio >= 0.75:
            color = _COLORS[0]
        elif ratio >= 0.5:
            color = _COLORS[1]
        elif ratio >= 0.25:
            color = _COLORS[2]
        else:
            color = _COLORS[3]
        blocks = color * count + "⬜" * (_BAR_WIDTH - count)
    tokens = ((span.get("metadata") or {}).get("tokens") or {}).get("total_tokens", 0)
    return f"{span.get('span_name', '?'):<18} {blocks} {duration:8.1f}ms tokens={tokens}"


def main():
    parser = argparse.ArgumentParser(description="Trace 可视化")
    parser.add_argument("trace_id")
    args = parser.parse_args()

    spans = _load_trace(args.trace_id)
    if not spans:
        print(f"❌ 未找到 Trace ID: {args.trace_id}")
        raise SystemExit(1)

    spans = sorted(spans, key=lambda s: (s["_start"], -s["_duration"]))
    max_duration = max(s["_duration"] for s in spans)

    print(f"Trace ID: {args.trace_id} | Spans: {len(spans)}")
    print("耗时条形图（按开始时间排序，颜色深浅代表相对耗时）:")
    for span in spans:
        print(_bar_row(span, max_duration))
    print()

    roots, children = _infer_tree(spans)
    _print_tree(roots, children)
    print()

    llm_count = sum(1 for s in spans if s.get("span_name") == "llm_inference")
    tool_count = sum(1 for s in spans if s.get("span_name") == "tool_execute")
    total_tokens = sum(
        ((s.get("metadata") or {}).get("tokens") or {}).get("total_tokens", 0)
        for s in spans
        if s.get("span_name") == "llm_inference"
    )
    root_duration = sum(r["_duration"] for r in roots)
    total_duration = sum(s["_duration"] for s in spans)
    avg_duration = total_duration / len(spans) if spans else 0.0

    print(
        f"统计: 总耗时(根Span口径) {root_duration:.1f}ms | "
        f"全Span耗时合计 {total_duration:.1f}ms | 平均 {avg_duration:.1f}ms"
    )
    print(f"大模型调用 {llm_count} 次 | 工具调用 {tool_count} 次 | 总 Token {total_tokens}")


if __name__ == "__main__":
    main()
