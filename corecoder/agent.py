"""Core agent loop.

This is the heart of CoreCoder.  The pattern is simple:

    user message -> LLM (with tools) -> tool calls? -> execute -> loop
                                      -> text reply? -> return to user

It keeps looping until the LLM responds with plain text (no tool calls),
which means it's done working and ready to report back.
"""

import concurrent.futures
import inspect
import threading
from .llm import LLM
from .tools import ALL_TOOLS
from .tools.base import Tool
from .tools.agent import AgentTool
from .tools.memory_tool import MemoryManager
from .tools.rag_tool import RAGSearchTool
from .prompt import system_prompt
from .trace import trace_span
from .context import ContextManager
from .config import Config
from rich.console import Console

console = Console()

class Agent:
    def __init__(
        self,
        llm: LLM,
        tools: list[Tool] | None = None,
        max_context_tokens: int = 128_000,
        max_rounds: int = 50,
        disable_memory_write: bool = False,
        department_id: str = "ALL",
        session_id: str | None = None,
        session_manager=None,
        user_id: str = "default_user",
        project_id: str | None = None,
    ):
        self.llm = llm
        self.session_id = session_id
        self.session_manager = session_manager
        self.context = ContextManager(max_tokens=max_context_tokens)
        self.max_rounds = max_rounds
        self.disable_memory_write = disable_memory_write
        self.department_id = department_id if department_id else "ALL"
        self.user_id = user_id if user_id else "default_user"
        self.project_id = (project_id or Config.get_project_id() or "global").strip()
        self._memory_threads: list[threading.Thread] = []
        self._memory_threads_lock = threading.Lock()
        self.pending_forget_matches: list[dict] = []
        # RAG 工具按租户实例化，避免共享 ALL_TOOLS 中的全局实例导致部门串数据
        resolved_tools = list(tools if tools is not None else ALL_TOOLS)
        self.tools = []
        for tool in resolved_tools:
            if isinstance(tool, RAGSearchTool):
                tool = RAGSearchTool(department_id=self.department_id)
            self.tools.append(tool)
        self._tool_by_name = {t.name: t for t in self.tools}
        self._system = system_prompt(self.tools)
        self._system_override = None

        # 从 LLM 客户端中提取 API Key / Base URL，用于长期记忆的 BGE-M3 向量化
        llm_api_key = getattr(llm, "api_key", None) or getattr(
            getattr(llm, "client", None), "api_key", None
        )
        llm_base_url = getattr(llm, "base_url", None) or getattr(
            getattr(llm, "client", None), "base_url", None
        )
        self.memory = MemoryManager(
            api_key=llm_api_key,
            base_url=llm_base_url,
            user_id=self.user_id,
            project_id=self.project_id,
        )
        # 会话初始只加载一次程序记忆，作为稳定的用户偏好上下文
        self.user_preferences_context = self.memory.recall_procedural(self.user_id)

        # wire up sub-agent capability
        for t in self.tools:
            if isinstance(t, AgentTool):
                t._parent_agent = self


    def set_mode(self, mode: str):
        """切换 Agent 模式"""
        from .prompt import code_review_prompt
        
        if mode == "review":
            self._system_override = code_review_prompt(self.tools)
            print(f"[Mode] Switched to: review")
        elif mode == "default":
            self._system_override = None
            print(f"[Mode] Switched to: default")
        else:
            print(f"[Mode] Unknown mode: {mode}")

    def _full_messages(self, memory: str = "") -> list[dict]:
        system = self._system_override if self._system_override else self._system
        if self.user_preferences_context:
            system = (
                f"{system}\n\n"
                "# 用户长期偏好（固定）:\n"
                f"{self.user_preferences_context}"
            )
        if memory:
            system = f"{system}\n\n# 本轮相关长期记忆（重要参考）:\n{memory}"
        return [{"role": "system", "content": system}] + self.messages

    def _tool_schemas(self) -> list[dict]:
        return [t.schema() for t in self.tools]

    @property
    def messages(self) -> list:
        """惰性读取会话上下文；未加载时返回空列表，不依赖构造期内存初始化。"""
        return getattr(self, "_messages", [])

    @messages.setter
    def messages(self, value):
        self._messages = value

    def _load_messages(self) -> list:
        """本地模式仅用内存；云端模式按 session_id 从 Redis 加载历史上下文。"""
        if not getattr(self.session_manager, "is_redis_mode", False):
            # 本地模式：保留已注入/已产生的内存上下文，便于多轮对话与 history 预置
            return list(getattr(self, "_messages", []))
        if self.session_id and self.session_manager is not None:
            return self.session_manager.load_messages(self.session_id)
        return []

    def _save_messages(self):
        """云端模式高频保存到 Redis；本地模式 no-op，退出时由 cli 调用 save_session 落盘。"""
        if not getattr(self.session_manager, "is_redis_mode", False):
            return
        if self.session_id and self.session_manager is not None:
            self.session_manager.save_messages(self.session_id, self.messages)

    @trace_span("agent_chat")
    def chat(
        self,
        user_input: str,
        on_token=None,
        on_tool=None,
        on_tool_result=None,
    ) -> str:
        """Process one user message. May involve multiple LLM/tool rounds."""
        # 记忆管理指令在最前面拦截，不进入普通对话，也不触发 LLM 或偏好保存
        if "清空记忆" in user_input or "忘记一切" in user_input:
            cleared = self.memory.clear_all_memory()
            return "长期记忆已全部清空。" if cleared else "长期记忆未启用或清空失败，请检查日志。"

        # 更宽泛的删除意图判断：包含“忘记”且涉及“偏好/记忆”时，
        # 先检索匹配项并等待用户用 /forget 明确确认，绝不在这里直接删除
        if "忘记" in user_input and ("偏好" in user_input or "记忆" in user_input):
            matches = self.memory.delete_memory_by_query(
                user_input,
                user_id=self.user_id,
                project_id=self.project_id,
            )
            if matches:
                self.pending_forget_matches = matches
                summary = self.memory.format_memory_records(matches)
                return (
                    f"找到以下匹配的记忆：\n{summary}\n\n"
                    "请使用 `/forget <ID>` 确认删除，"
                    "或输入 `/forget all` 全部删除。"
                )
            reason = getattr(self.memory, "last_delete_message", "")
            return reason or "未找到需要删除的偏好记忆。"

        # 无状态会话：开始处理前先从 Redis 加载本任务的上下文
        self.messages = self._load_messages()
        self.messages.append({"role": "user", "content": user_input})
        self._save_messages()
        self.context.maybe_compress(self.messages, self.llm)
        self._save_messages()

        # 调用 LLM 前召回相关长期记忆，拼接到 System Prompt 末尾
        recalled_memory = self.memory.recall_memory(
            user_id=self.user_id,
            query=user_input,
            project_id=self.project_id,
        )

        for _ in range(self.max_rounds):
            resp = self.llm.chat(
                messages=self._full_messages(memory=recalled_memory),
                tools=self._tool_schemas(),
                on_token=on_token,
            )

            # print(f"[DEBUG] resp.content: {repr(resp.content)}")
            # print(f"[DEBUG] resp.tool_calls: {resp.tool_calls}")

            # no tool calls -> LLM is done, return text
            if not resp.tool_calls:
                self.messages.append(resp.message)
                self._save_messages()
                self._maybe_save_memory(user_input, resp.content)
                return resp.content

            # tool calls -> execute (parallel when multiple, like Claude Code's
            # StreamingToolExecutor which runs independent tools concurrently)
            self.messages.append(resp.message)
            self._save_messages()

            try:
                if len(resp.tool_calls) == 1:
                    tc = resp.tool_calls[0]
                    if on_tool:
                        on_tool(tc.name, tc.arguments)
                    result = self._exec_tool(tc)
                    if on_tool_result:
                        on_tool_result(tc.name, tc.arguments, result)
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result,
                    })
                else:
                    # parallel execution for multiple tool calls
                    results = self._exec_tools_parallel(resp.tool_calls, on_tool)
                    for tc, result in zip(resp.tool_calls, results):
                        if on_tool_result:
                            on_tool_result(tc.name, tc.arguments, result)
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": result,
                        })
                self._save_messages()
            except KeyboardInterrupt:
                # Ctrl+C mid-execution would leave the assistant tool_calls
                # message without replies, poisoning the next request; backfill
                self._answer_pending_tool_calls(resp.tool_calls)
                self._save_messages()
                raise

            # compress if tool outputs are big
            self.context.maybe_compress(self.messages, self.llm)
            self._save_messages()

        return "(reached maximum tool-call rounds)"

    def _maybe_save_memory(self, user_input: str, response_content: str):
        """评测等场景禁用记忆写入时直接跳过，避免污染长期记忆库。"""
        if getattr(self, "disable_memory_write", False):
            return
        self._extract_and_save_memory(user_input, response_content)

    def _extract_and_save_memory(self, user_input: str, response_content: str):
        """后台异步批量提取隐式记忆，不阻塞主流程；由 MemoryManager 逐条分类路由。"""
        def _worker():
            try:
                if getattr(self, "disable_memory_write", False):
                    return
                if not getattr(self.memory, "api_key", ""):
                    return
                self.memory.extract_and_save_memory(user_input, response_content)
            except Exception as e:
                print(f"[Agent] 提取/保存长期记忆失败: {e}")

        thread = threading.Thread(target=_worker, daemon=True)
        with self._memory_threads_lock:
            self._memory_threads.append(thread)
        thread.start()

    def _wait_for_memory_tasks(self, timeout: float = 30.0) -> bool:
        """等待后台记忆写入结束；全部完成返回 True，超时返回 False。"""
        with self._memory_threads_lock:
            threads = list(self._memory_threads)

        completed = True
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=timeout)
                if thread.is_alive():
                    print("[Agent] 后台记忆写入尚未完成，已超时跳过等待")
                    completed = False
                    break

        with self._memory_threads_lock:
            self._memory_threads = [t for t in self._memory_threads if t.is_alive()]
        return completed

    def consolidate_memory(self) -> bool:
        """会话结束时等待记忆落盘，再按记忆类型分别执行 LLM 归并。"""
        if getattr(self, "disable_memory_write", False):
            return False
        if not self._wait_for_memory_tasks():
            return False
        return self.memory.consolidate_memory(self.user_id)

    @trace_span("tool_execute")
    def _exec_tool(self, tc) -> str:
        """Execute a single tool call, returning the result string."""
        tool = self._tool_by_name.get(tc.name)
        if tool is None:
            return f"Error: unknown tool '{tc.name}'"

        if tc.name in ("edit_file", "write_file"):
            console.print(f"\n[yellow]即将修改文件: {tc.arguments.get('file_path')}[/yellow]")
            confirm = input("确认修改？(y/n): ").strip().lower()
            if confirm != "y":
                return "用户取消修改"
        # validate arguments first so a TypeError raised *inside* the tool isn't
        # mislabelled as a bad-arguments error from the caller
        try:
            inspect.signature(tool.execute).bind(**tc.arguments)
        except TypeError as e:
            return f"Error: bad arguments for {tc.name}: {e}"
        try:
            return tool.execute(**tc.arguments)
            # result = tool.execute(**tc.arguments)
            # print(f"[DEBUG] Tool result: {repr(result[:200])}")  # 加这行
            # return result
        except Exception as e:
            #print(f"[DEBUG] Tool error: {e}")
            return f"Error executing {tc.name}: {e}"

    def _exec_tools_parallel(self, tool_calls, on_tool=None) -> list[str]:
        """Run multiple tool calls concurrently using threads.

        This is inspired by Claude Code's StreamingToolExecutor which starts
        executing tools while the model is still generating.  We simplify to:
        when the model returns N tool calls at once, run them in parallel.
        """
        for tc in tool_calls:
            if on_tool:
                on_tool(tc.name, tc.arguments)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(self._exec_tool, tc) for tc in tool_calls]
            return [f.result() for f in futures]

    def _answer_pending_tool_calls(self, tool_calls):
        """Backfill a tool reply for every call that didn't get one.

        OpenAI-compatible APIs reject a request where an assistant message has
        tool_calls without a matching tool reply for each id, so this keeps the
        history valid when execution is interrupted partway through.
        """
        answered = {m.get("tool_call_id") for m in self.messages if m.get("role") == "tool"}
        for tc in tool_calls:
            if tc.id not in answered:
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": "[interrupted]",
                })

    def reset(self):
        """清空当前会话上下文（Redis 中同步清空）。"""
        self.messages = []
        self._save_messages()

    def close(self):
        """关闭 Agent 持有的资源。"""
        self._wait_for_memory_tasks(timeout=10.0)
        try:
            self.memory.close()
        except Exception as e:
            print(f"[Agent] 关闭长期记忆失败: {e}")
        if getattr(self, "session_manager", None) is not None:
            try:
                self.session_manager.close()
            except Exception as e:
                print(f"[Agent] 关闭会话存储失败: {e}")

    # test: 测试 PR 审查功能
