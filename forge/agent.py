"""The agent loop: system prompt, context loading (AGENTS.md / CLAUDE.md),
@file-expansion, tool dispatch with approvals + snapshots, cost/budget tracking,
and Ctrl+C-safe cancellation (session autosaves before anything can be lost).
"""
from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path

from .anthropic import AnthropicClient
from .gitundo import Snapshotter
from .llm import LLMClient, ForgeLLMError
from .lsp import LSPManager
from .mcp import MCPManager
from .sessions import SessionStore
from .subagents import SubagentManager
from .tools import MODIFYING, READ_ONLY, TOOL_SCHEMAS, execute, is_dangerous, preview_for

BASE_SYSTEM = """You are Forge, a terminal coding agent working in the user's project directory.
You read/code/run tools to complete tasks. Be precise and minimal: prefer small correct edits.
Always run tests/builds after changes when available. Never invent file contents you haven't read.
When you finish a task, summarize exactly what changed and how you verified it.

Tool rules:
- Use edit_file for targeted changes; write_file only for new files or full rewrites.
- Use bash for running tests, git, formatters. Snapshot/undo protects the user, so bash is safe to use.
- Search before assuming; read files before editing them.
"""

PLAN_SUFFIX = """
MODE: PLAN — you are READ-ONLY right now. Do NOT edit files or run modifying commands.
Explore the code, then present a concrete plan (files, steps, risks, verification) and stop.
Tool calls that write will be rejected automatically."""


def load_project_context(cwd: str) -> str:
    parts: list[str] = []
    for name in ("AGENTS.md", "CLAUDE.md", ".forge.md"):
        p = Path(cwd) / name
        if p.exists():
            try:
                parts.append(f"## Project instructions ({name})\n{p.read_text(errors='replace')[:6000]}")
            except Exception:
                pass
    return "\n\n".join(parts)


def expand_at_refs(text: str, cwd: str) -> str:
    """Expand @path tokens in user input with file contents (like Claude Code's @refs)."""
    import re

    def repl(m):
        rel = m.group(1).strip()
        if not rel or " " in rel:
            return m.group(0)
        p = Path(cwd) / rel
        if p.is_file():
            try:
                body = p.read_text(errors="replace")[:12000]
                return f"\n--- @{rel} ---\n{body}\n--- end @{rel} ---\n"
            except Exception:
                return m.group(0)
        if p.is_dir():
            names = sorted(x.name for x in p.iterdir())[:80]
            return f"\n--- @{rel}/ (directory listing) ---\n" + "\n".join(names) + "\n--- end ---\n"
        return m.group(0)

    return re.sub(r"@([^\s]+)", repl, text)


class Cancelled(Exception):
    pass


class Agent:
    def __init__(self, config: dict, cwd: str, store, emit):
        """emit(kind, payload) lets the UI (or headless) present approvals/output.
        Kinds: 'token', 'tool_start', 'approval_needed'(->bool), 'info', 'error'.
        """
        self.cfg = config
        self.cwd = cwd
        self.store = store
        self.emit = emit
        self.snapshotter = Snapshotter(cwd)
        self.plan_mode = False
        self.cancelled = False
        self.total_in = 0
        self.total_out = 0
        self.total_cost = 0.0
        self.mcp = MCPManager(self.cfg.get("mcp_servers", {}), cwd=cwd)
        self._mcp_connected = False
        self.lsp = LSPManager(self.cfg.get("lsp_servers", {}), root_path=cwd)
        self._lsp_connected = False
        self._client: LLMClient | None = None

    # -- client -----------------------------------------------------------
    def client(self):
        p = self.cfg.get("provider", {})
        backend = p.get("backend", "openai_compatible")
        if backend == "anthropic":
            return AnthropicClient(
                api_key=p.get("api_key", ""),
                model=p.get("model", "claude-sonnet-4-20250514"),
                base_url=p.get("base_url", "https://api.anthropic.com"),
                timeout=float(p.get("timeout", 120)),
                temperature=float(p.get("temperature", 0.2)),
            )
        return LLMClient(
            base_url=p.get("base_url", ""),
            api_key=p.get("api_key", ""),
            model=p.get("model", ""),
            timeout=float(p.get("timeout", 120)),
            temperature=float(p.get("temperature", 0.2)),
        )

    def system_prompt(self) -> str:
        ctx = load_project_context(self.cwd)
        base = BASE_SYSTEM + (PLAN_SUFFIX if self.plan_mode else "")
        return base + (f"\n\n{ctx}" if ctx else "")

    def switch_model(self, name: str) -> str:
        models = self.cfg.get("models", {}) or {}
        if name in models:
            m = models[name]
            prov = self.cfg.setdefault("provider", {})
            if m.get("base_url"):
                prov["base_url"] = m["base_url"]
            if m.get("model"):
                prov["model"] = m["model"]
            if m.get("api_key"):
                prov["api_key"] = m["api_key"]
            if m.get("backend"):
                prov["backend"] = m["backend"]
            return f"Switched to model profile '{name}' ({prov.get('model')} on {prov.get('backend')})"
        prov = self.cfg.setdefault("provider", {})
        prov["model"] = name
        return f"Switched model to '{name}' on {prov.get('backend')} ({prov.get('base_url')})"

    async def _ask(self, payload: dict) -> bool:
        """Ask the UI/headless layer for approval. Supports sync bool or awaitable."""
        res = self.emit("approval_needed", payload)
        if inspect.isawaitable(res):
            res = await res
        return bool(res)

    # -- approvals ---------------------------------------------------------
    async def _approve(self, name: str, args: dict, preview: str) -> bool:
        if self.plan_mode and name in MODIFYING:
            return False
        agent_cfg = self.cfg.get("agent", {})
        if name in READ_ONLY and agent_cfg.get("auto_approve_reads", True):
            return True
        if name in ("write_file", "edit_file") and not agent_cfg.get("confirm_edits", True):
            return True
        if name == "bash":
            if is_dangerous(args.get("command", "")):
                return await self._ask({"tool": name, "args": args, "preview": preview, "dangerous": True})
            if not agent_cfg.get("confirm_bash", True):
                return True
        return await self._ask({"tool": name, "args": args, "preview": preview, "dangerous": False})

    # -- main loop -----------------------------------------------------------
    async def run_turn(self, user_text: str, on_token=None) -> str:
        self.cancelled = False
        expanded = expand_at_refs(user_text, self.cwd)
        self.store.append("user", expanded)
        agent_cfg = self.cfg.get("agent", {})
        max_turns = int(agent_cfg.get("max_turns", 25))
        max_budget = float(agent_cfg.get("max_budget_usd", 0) or 0)
        price_in = float(agent_cfg.get("price_in_per_1m", 0) or 0)
        price_out = float(agent_cfg.get("price_out_per_1m", 0) or 0)

        messages = [{"role": "system", "content": self.system_prompt()}] + list(self.store.messages)
        final_text = ""

        # Connect MCP servers lazily on first turn (if configured)
        if self.cfg.get("mcp_servers") and not self._mcp_connected:
            try:
                res = await self.mcp.connect_all()
                self._mcp_connected = True
                self.emit("info", "MCP servers: " + ", ".join(f"{k}={v}" for k, v in res.items()))
            except Exception as e:
                self.emit("error", f"MCP connect failed: {e}")

        # Connect LSP servers lazily on first turn (if configured)
        if self.cfg.get("lsp_servers") and not self._lsp_connected:
            try:
                res = await self.lsp.connect_all()
                self._lsp_connected = True
                self.emit("info", "LSP servers: " + ", ".join(f"{k}={v}" for k, v in res.items()))
            except Exception as e:
                self.emit("error", f"LSP connect failed: {e}")

        # Combine built-in tools + MCP tools
        all_tools = list(TOOL_SCHEMAS) + self.mcp.get_tool_schemas()

        for turn in range(max_turns):
            if self.cancelled:
                raise Cancelled()
            if max_budget > 0 and self.total_cost >= max_budget:
                msg = f"Budget cap ${max_budget:.2f} reached (spent ${self.total_cost:.4f}). Raise agent.max_budget_usd to continue."
                self.emit("error", msg)
                return msg

            client = self.client()
            tool_calls: list[dict] = []
            streamed = ""
            try:
                async for ev in client.chat_stream(messages, tools=all_tools):
                    if self.cancelled:
                        raise Cancelled()
                    if ev["type"] == "token":
                        streamed += ev["text"]
                        if on_token:
                            on_token(ev["text"])
                        self.emit("token", ev["text"])
                    elif ev["type"] == "tool_calls":
                        tool_calls = ev.get("calls", [])
                        if ev.get("text") and not streamed:
                            streamed = ev["text"]
                    elif ev["type"] == "done":
                        usage = ev.get("usage") or {}
                        inp = int(usage.get("prompt_tokens", 0) or 0)
                        out = int(usage.get("completion_tokens", 0) or 0)
                        self.total_in += inp
                        self.total_out += out
                        self.total_cost += (inp / 1e6) * price_in + (out / 1e6) * price_out
            except Cancelled:
                raise
            except ForgeLLMError as e:
                self.emit("error", str(e))
                raise

            assistant_msg: dict = {"role": "assistant", "content": streamed or None}
            if tool_calls:
                assistant_msg["tool_calls"] = [
                    {
                        "id": c.get("id", f"call_{i}"),
                        "type": "function",
                        "function": {"name": c.get("name", ""), "arguments": json.dumps(c.get("args", {}))},
                    }
                    for i, c in enumerate(tool_calls)
                ]
            messages.append(assistant_msg)
            self.store.append("assistant", assistant_msg["content"])
            if tool_calls:
                # store tool calls minimally for session continuity
                self.store.messages[-1] = assistant_msg
                self.store.save()
            final_text = streamed

            if not tool_calls:
                break

            for call in tool_calls:
                if self.cancelled:
                    raise Cancelled()
                name = call.get("name", "")
                args = call.get("args", {}) or {}
                preview = preview_for(self.cwd, name, args) if name in MODIFYING else ""
                self.emit("tool_start", {"tool": name, "args": args, "preview": preview})
                if self.plan_mode and name in MODIFYING:
                    result = "Rejected: PLAN mode is read-only. Present your plan instead of editing."
                else:
                    approved = await self._approve(name, args, preview)
                    if not approved:
                        result = "Rejected by user. Do not make this change; ask how to proceed or try a safer approach."
                    else:
                        # MCP tool dispatch (before built-in execute)
                        if name.startswith("mcp__"):
                            result = await self.mcp.call_tool(name, args)
                        else:
                            if name in MODIFYING:
                                self.snapshotter.snapshot()
                            result = execute(self.cwd, name, args)
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})
                self.store.messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result[:8000]})
                self.store.save()
                self.emit("tool_result", {"tool": name, "preview": preview, "result": result[:2000]})

        return final_text
