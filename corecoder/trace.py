"""轻量级全链路 Trace 与可观测性，不依赖第三方框架。"""

import functools
import inspect
import json
import os
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

_current_trace_id: ContextVar[str] = ContextVar("current_trace_id", default="")
_current_span_stack: ContextVar[list | None] = ContextVar(
    "current_span_stack", default=None
)

_SPANS: list[dict] = []
_SPANS_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()

# trace 日志放在项目根目录，便于统一查看；已被 .gitignore 排除
_TRACE_LOG_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "trace_log.jsonl")
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def set_trace_id(trace_id: str):
    """切换当前线程/上下文的 Trace ID。"""
    _current_trace_id.set(trace_id or "")


def get_trace_id() -> str:
    return _current_trace_id.get() or ""


def _span_stack() -> list:
    stack = _current_span_stack.get()
    if stack is None:
        stack = []
        _current_span_stack.set(stack)
    return stack


def _summarize(value, max_len: int = 300) -> str:
    """把任意入参/出参转成可落盘的短文本，避免日志爆炸。"""
    try:
        text = repr(value)
    except Exception:
        try:
            text = str(value)
        except Exception:
            text = "<unprintable>"
    if len(text) > max_len:
        text = text[:max_len] + "..."
    return text


def _summarize_input(args: tuple, kwargs: dict) -> dict:
    """记录输入参数，跳过 self/cls，避免把实例或密钥写进日志。"""
    return {
        "args": [_summarize(arg) for arg in args],
        "kwargs": {key: _summarize(value) for key, value in kwargs.items()},
    }


def begin_span(span_name: str, metadata: dict | None = None) -> dict:
    """开启一个 Span，压入当前线程的 span 栈。"""
    trace_id = get_trace_id() or f"auto-{uuid.uuid4().hex}"
    span = {
        "span_id": uuid.uuid4().hex,
        "trace_id": trace_id,
        "span_name": span_name,
        "start_time": _now_iso(),
        "end_time": None,
        "duration_ms": None,
        "status": "running",
        "metadata": metadata or {},
    }
    _span_stack().append(span["span_id"])
    return span


def end_span(
    span: dict,
    status: str = "success",
    output=None,
    error: str | None = None,
) -> dict:
    """结束 Span，计算耗时，写入内存与 trace_log.jsonl。"""
    end_time = _now_iso()
    start_ns = time.time_ns()
    # 用当前系统时间计算耗时，避免依赖 ISO 字符串解析
    started_at = 0.0
    try:
        # 为了简单，begin 时额外记录 float 秒；这里兼容旧记录
        started_at = float(span.get("_started_at_ns", start_ns))
    except (TypeError, ValueError):
        started_at = start_ns
    duration_ms = round((start_ns - started_at) / 1_000_000, 3)

    span.update({
        "end_time": end_time,
        "duration_ms": duration_ms,
        "status": status,
    })
    if error is not None:
        span["metadata"]["error"] = error
    if output is not None:
        span["metadata"]["result"] = _summarize(output)

    stack = _span_stack()
    if stack and stack[-1] == span["span_id"]:
        stack.pop()

    record = dict(span)
    with _SPANS_LOCK:
        _SPANS.append(record)
        if len(_SPANS) > 10_000:
            _SPANS.pop(0)
    _append_jsonl(record)
    return span


def _append_jsonl(record: dict):
    line = json.dumps(record, ensure_ascii=False)
    with _WRITE_LOCK:
        try:
            with open(_TRACE_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:
            print(f"[Trace] 写入 trace_log.jsonl 失败: {e}")


def _extract_tokens(output) -> dict | None:
    prompt = getattr(output, "prompt_tokens", None)
    completion = getattr(output, "completion_tokens", None)
    if prompt is None and completion is None:
        return None
    prompt = int(prompt or 0)
    completion = int(completion or 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _print_trace_summary(trace_id: str):
    spans = [s for s in _SPANS if s.get("trace_id") == trace_id]
    agent_spans = [s for s in spans if s.get("span_name") == "agent_chat"]
    total_ms = 0.0
    if agent_spans:
        total_ms = float(agent_spans[-1].get("duration_ms") or 0.0)
    llm_count = sum(1 for s in spans if s.get("span_name") == "llm_inference")
    tool_count = sum(1 for s in spans if s.get("span_name") == "tool_execute")
    print(
        f"[Trace] ID: {trace_id} | 总耗时: {total_ms / 1000:.1f}s | "
        f"大模型调用: {llm_count}次 | 工具调用: {tool_count}次"
    )


def trace_span(span_name: str):
    """Span 装饰器：自动记录开始/结束、耗时、参数、结果与异常。"""
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            trace_id = get_trace_id() or f"auto-{uuid.uuid4().hex}"
            # 只有最外层 agent_chat 才打印终端汇总，子 Agent / 嵌套调用不重复打印
            is_outer = not _current_span_stack.get()

            try:
                sig = inspect.signature(fn)
                first_param = next(iter(sig.parameters)) if sig.parameters else ""
                exposed_args = args[1:] if first_param in ("self", "cls") and args else args
            except (ValueError, TypeError):
                exposed_args = args

            input_meta = {
                "input": _summarize_input(exposed_args, kwargs),
            }
            span = begin_span(span_name, metadata=input_meta)
            # begin_span 内部会把时间转 ISO，这里额外存 ns 便于精确耗时
            span["_started_at_ns"] = time.time_ns()
            try:
                result = fn(*args, **kwargs)
                tokens = _extract_tokens(result)
                if tokens is not None:
                    span["metadata"]["tokens"] = tokens
                end_span(span, status="success", output=result)
                if span_name == "agent_chat" and is_outer:
                    _print_trace_summary(trace_id)
                return result
            except Exception as exc:
                end_span(span, status="error", error=str(exc))
                raise
        return wrapper
    return decorator
