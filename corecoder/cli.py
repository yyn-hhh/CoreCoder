"""Interactive REPL - the user-facing terminal interface."""

import sys
import os
import argparse
import uuid

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from prompt_toolkit import prompt as pt_prompt
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings

from .agent import Agent
from .llm import LLM, LiteLLM
from .config import Config
from .session import save_session, load_session, list_sessions
from .session_manager import SessionManager
from .trace import set_trace_id
from . import __version__
from .tools.mcp_tool import MCPTool

console = Console()


def _parse_args():
    p = argparse.ArgumentParser(
        prog="corecoder",
        description="Minimal AI coding agent. Works with any OpenAI-compatible LLM.",
    )
    p.add_argument("-m", "--model", help="Model name (default: $CORECODER_MODEL or gpt-5.5)")
    p.add_argument("--base-url", help="API base URL (default: $OPENAI_BASE_URL)")
    p.add_argument("--api-key", help="API key (default: $OPENAI_API_KEY)")
    p.add_argument("-p", "--prompt", help="One-shot prompt (non-interactive mode)")
    p.add_argument("-r", "--resume", metavar="ID", help="Resume a saved session")
    p.add_argument("--user-id", help="User ID for memory isolation (default: OS username)")
    p.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args()


def main():
    args = _parse_args()
    config = Config.from_env()

    # CLI args override env vars
    if args.model:
        config.model = args.model
    if args.base_url:
        config.base_url = args.base_url
    if args.api_key:
        config.api_key = args.api_key

    if not config.api_key:
        console.print("[red bold]No API key found.[/]")
        console.print(
            "Set one of: OPENAI_API_KEY, DEEPSEEK_API_KEY, or CORECODER_API_KEY\n"
            "\nExamples:\n"
            "  # OpenAI\n"
            "  export OPENAI_API_KEY=sk-...\n"
            "\n"
            "  # DeepSeek\n"
            "  export OPENAI_API_KEY=sk-... OPENAI_BASE_URL=https://api.deepseek.com\n"
            "\n"
            "  # Ollama (local)\n"
            "  export OPENAI_API_KEY=ollama OPENAI_BASE_URL=http://localhost:11434/v1 CORECODER_MODEL=qwen2.5-coder\n"
        )
        sys.exit(1)

    llm_cls = LiteLLM if config.provider == "litellm" else LLM
    llm = llm_cls(
        model=config.model,
        api_key=config.api_key,
        base_url=config.base_url,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
    )
    # 无状态会话：每次启动生成唯一 session_id，上下文统一存 Redis
    user_id = (
        args.user_id
        or os.getenv("USER")
        or os.getenv("USERNAME")
        or "default_user"
    )
    session_manager = SessionManager(user_id=user_id)
    session_id = uuid.uuid4().hex
    agent = Agent(
        llm=llm,
        max_context_tokens=config.max_context_tokens,
        session_id=session_id,
        session_manager=session_manager,
        user_id=user_id,
        project_id=config.project_id,
        disable_memory_write=config.disable_memory_write,
    )

    # resume saved session
    if args.resume:
        loaded = load_session(args.resume)
        if loaded:
            agent.messages, loaded_model = loaded
            agent._save_messages()
            # restore the model from the saved session unless overridden by CLI
            if not args.model:
                agent.llm.model = loaded_model
                config.model = loaded_model
            console.print(f"[green]Resumed session: {args.resume} (model: {agent.llm.model})[/green]")
        else:
            console.print(f"[red]Session '{args.resume}' not found.[/red]")
            sys.exit(1)

    # one-shot mode
    if args.prompt:
        _run_once(agent, args.prompt)
        return

    # interactive REPL
    _repl(agent, config)


def _run_once(agent: Agent, prompt: str):
    """Non-interactive: run one prompt and exit."""
    def on_token(tok):
        print(tok, end="", flush=True)

    def on_tool(name, kwargs):
        console.print(f"\n[dim]> {name}({_brief(kwargs)})[/dim]")

    set_trace_id(uuid.uuid4().hex)
    try:
        agent.chat(prompt, on_token=on_token, on_tool=on_tool)
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/yellow]")
        sys.exit(130)
    except Exception as e:
        console.print(f"\n[red]Error: {e}[/red]")
        sys.exit(1)
    finally:
        # 一次性任务结束也属于会话结束，归并完成后释放资源
        try:
            agent.consolidate_memory()
        finally:
            try:
                agent.memory.cleanup_stale_episodic()
            finally:
                agent.close()
    print()


def _repl(agent: Agent, config: Config):
    """Interactive read-eval-print loop."""
    pending_forget_matches: list[dict] = []
    console.print(Panel(
        f"[bold]CoreCoder[/bold] v{__version__}\n"
        f"Model: [cyan]{config.model}[/cyan]"
        + (f"  Base: [dim]{config.base_url}[/dim]" if config.base_url else "")
        + "\nType [bold]/help[/bold] for commands, [bold]Ctrl+C[/bold] to cancel, [bold]quit[/bold] to exit.",
        border_style="blue",
    ))

    hist_path = os.path.expanduser("~/.corecoder_history")  # 定义历史记录文件路径
    history = FileHistory(hist_path)  # 创建历史记录对象，用户在 REPL 里能用上下箭头翻之前输入过的内容

    # Enter submits, Escape+Enter inserts a newline (for pasting code blocks etc.)
    kb = KeyBindings() 

    @kb.add("enter")
    def _submit(event):
        event.current_buffer.validate_and_handle()

    @kb.add("escape", "enter")
    def _newline(event): 
        event.current_buffer.insert_text("\n")

    while True:
        try:
            user_input = pt_prompt(
                "You > ",
                history=history,
                multiline=True,
                key_bindings=kb,
                prompt_continuation="...  ",
            ).strip()
        except (EOFError, KeyboardInterrupt):
            console.print("\nBye!")
            break

        if not user_input:
            continue

        # built-in commands
        if user_input.lower() in ("quit", "exit", "/quit", "/exit"):
            # 本地模式不依赖 Redis，退出前自动落盘到本地 session 文件
            if getattr(agent.session_manager, "is_redis_mode", False) is False:
                if agent.messages:
                    sid = save_session(agent.messages, config.model)
                    console.print(f"[green]会话已自动保存: {sid}[/green]")
            break
        if user_input == "/memory":
            summary = agent.memory.get_memory_summary(
                agent.user_id,
                agent.project_id,
            )
            console.print(summary, markup=False)
            continue
        if user_input.startswith("/forget"):
            parts = user_input.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                console.print("[yellow]用法: /forget <ID> 或 /forget all[/yellow]")
                continue

            target = parts[1].strip()
            if target.lower() == "all":
                if not pending_forget_matches:
                    console.print("[yellow]当前没有待确认删除的记忆。[/yellow]")
                    continue

                deleted_count = 0
                for memory in list(pending_forget_matches):
                    deleted, message = agent.memory.forget_memory_by_id(
                        memory["id"],
                        user_id=agent.user_id,
                        project_id=agent.project_id,
                    )
                    if deleted:
                        deleted_count += 1
                    else:
                        console.print(
                            f"[yellow]{memory['id']}: {message}[/yellow]"
                        )
                pending_forget_matches.clear()
                console.print(f"[green]已删除 {deleted_count} 条记忆。[/green]")
                continue

            deleted, message = agent.memory.forget_memory_by_id(
                target,
                user_id=agent.user_id,
                project_id=agent.project_id,
            )
            style = "green" if deleted else "yellow"
            console.print(f"[{style}]{message}[/{style}]")
            pending_forget_matches = [
                memory
                for memory in pending_forget_matches
                if memory.get("id") != target
            ]
            continue
        if user_input == "/help":
            _show_help()
            continue
        if user_input == "/reset":
            agent.reset()
            # 重置后切换新的会话 Key，彻底隔离本次会话
            agent.session_id = uuid.uuid4().hex
            console.print("[yellow]Conversation reset.[/yellow]")
            continue
        if user_input == "/tokens":
            p = agent.llm.total_prompt_tokens
            c = agent.llm.total_completion_tokens
            line = f"Tokens: [cyan]{p}[/cyan] prompt + [cyan]{c}[/cyan] completion = [bold]{p+c}[/bold] total"
            cost = agent.llm.estimated_cost
            if cost is not None:
                line += f"  (~${cost:.4f})"
            console.print(line)
            continue
        if user_input == "/model" or user_input.startswith("/model "):
            new_model = user_input[7:].strip() if user_input.startswith("/model ") else ""
            if new_model:
                agent.llm.model = new_model
                config.model = new_model
                console.print(f"Switched to [cyan]{new_model}[/cyan]")
            else:
                console.print(f"Current model: [cyan]{config.model}[/cyan]")
            continue
        if user_input == "/compact":
            from .context import estimate_tokens
            before = estimate_tokens(agent.messages)
            compressed = agent.context.maybe_compress(agent.messages, agent.llm)
            after = estimate_tokens(agent.messages)
            if compressed:
                console.print(f"[green]Compressed: {before} → {after} tokens ({len(agent.messages)} messages)[/green]")
            else:
                console.print(f"[dim]Nothing to compress ({before} tokens, {len(agent.messages)} messages)[/dim]")
            continue
        if user_input == "/save":
            sid = save_session(agent.messages, config.model)
            console.print(f"[green]Session saved: {sid}[/green]")
            console.print(f"Resume with: corecoder -r {sid}")
            continue
        if user_input == "/diff": 
            from .tools.edit import _changed_files
            if not _changed_files:
                console.print("[dim]No files modified this session.[/dim]")
            else:
                console.print(f"[bold]Files modified this session ({len(_changed_files)}):[/bold]")
                for f in sorted(_changed_files):
                    console.print(f"  [cyan]{f}[/cyan]")
            continue
        if user_input == "/sessions":
            sessions = list_sessions()
            if not sessions:
                console.print("[dim]No saved sessions.[/dim]")
            else:
                for s in sessions:
                    console.print(f"  [cyan]{s['id']}[/cyan] ({s['model']}, {s['saved_at']}) {s['preview']}")
            continue

        if user_input == "/review":
            agent.set_mode("review")
            console.print("[green]Switched to code review mode[/green]")
            continue

        if user_input == "/default":
            agent.set_mode("default")
            console.print("[green]Switched to default mode[/green]")
            continue

        # cli.py 的 _repl 函数中
        if user_input == "/mcp" or user_input.startswith("/mcp "):
            # 解析 server 命令
            parts = user_input.split(maxsplit=1)
            if len(parts) < 2:
                console.print("[yellow]用法: /mcp <server_command>[/yellow]")
                console.print("[dim]示例: /mcp npx -y @modelcontextprotocol/server-filesystem .[/dim]")
                continue

            server_cmd = parts[1].split()
            try:
                mcp = MCPTool(server_cmd)
                expanded = mcp.get_expanded_tools()
                # 动态添加到 Agent 的工具列表
                for tool in expanded:
                    agent.tools.append(tool)
                    agent._tool_by_name[tool.name] = tool
                console.print(f"[green]✅ 已加载 {len(expanded)} 个 MCP 工具[/green]")
            except Exception as e:
                console.print(f"[red]❌ 加载失败: {e}[/red]")
            continue

        if user_input == "/mcp_files":
            # 自动加载 Filesystem Server
            server_cmd = ["C:\\Program Files\\nodejs\\npx.cmd", "-y", "@modelcontextprotocol/server-filesystem", "."]
            # ... 执行加载逻辑
            continue
        
        # an unknown /command shouldn't be sent to the model as a prompt
        if user_input.startswith("/"):
            console.print(f"[yellow]Unknown command: {user_input.split()[0]} (try /help)[/yellow]")
            continue

        # 自然语言删除只做匹配预览，必须通过 /forget 二次确认
        if "忘记" in user_input and (
            "偏好" in user_input or "记忆" in user_input
        ):
            matches = agent.memory.delete_memory_by_query(
                user_input,
                user_id=agent.user_id,
                project_id=agent.project_id,
            )
            if matches:
                pending_forget_matches = matches
                console.print("找到以下匹配的记忆：")
                console.print(
                    agent.memory.format_memory_records(matches),
                    markup=False,
                )
                console.print(
                    "请使用 [bold]/forget <ID>[/bold] 确认删除，"
                    "或输入 [bold]/forget all[/bold] 全部删除。"
                )
            else:
                reason = getattr(agent.memory, "last_delete_message", "")
                console.print(
                    f"[yellow]{reason or '未找到需要删除的偏好记忆。'}[/yellow]"
                )
            continue


        # call the agent
        streamed: list[str] = []

        def on_token(tok):
            streamed.append(tok)
            print(tok, end="", flush=True)

        def on_tool(name, kwargs):
            console.print(f"\n[dim]> {name}({_brief(kwargs)})[/dim]")

        set_trace_id(uuid.uuid4().hex)
        try:
            response = agent.chat(user_input, on_token=on_token, on_tool=on_tool)
            if streamed:
                print()  # newline after streamed tokens
            else:
                # response wasn't streamed (came after tool calls)
                console.print(Markdown(response)) 
        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted.[/yellow]")
        except Exception as e:
            console.print(f"\n[red]Error: {e}[/red]")

    # quit、exit、EOF 或 Ctrl+C 都会走到这里，统一执行会话结束归并
    try:
        agent.consolidate_memory()
    finally:
        try:
            agent.memory.cleanup_stale_episodic()
        finally:
            for tool in agent.tools:   #找到所有 MCPTool 实例并关闭它们
                if isinstance(tool, MCPTool):
                    tool.close()
            agent.close()


def _show_help():
    console.print(Panel(
        "[bold]Commands:[/bold]\n"
        "  /help          Show this help\n"
        "  /reset         Clear conversation history\n"
        "  /model         Show current model\n"
        "  /model <name>  Switch model mid-conversation\n"
        "  /tokens        Show token usage\n"
        "  /compact       Compress conversation context\n"
        "  /diff          Show files modified this session\n"
        "  /save          Save session to disk\n"
        "  /sessions      List saved sessions\n"
        "  /memory        List long-term memories with IDs\n"
        "  /forget <ID>   Delete one memory by ID\n"
        "  /forget all    Delete all pending matched memories\n"
        "  quit           Exit CoreCoder\n"
        "\n"
        "[bold]Input:[/bold]\n"
        "  Enter          Submit message\n"
        "  Esc+Enter      Insert newline (for pasting code)",
        title="CoreCoder Help",
        border_style="dim",
    ))


def _brief(kwargs: dict, maxlen: int = 80) -> str:
    s = ", ".join(f"{k}={repr(v)[:40]}" for k, v in kwargs.items())
    return s[:maxlen] + ("..." if len(s) > maxlen else "")

#测试用

