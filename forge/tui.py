"""Forge TUI — polished layout with RichLog, approval modal, slash commands."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Header, Input, Label, RichLog, Static

from .agent import Agent, Cancelled
from .config import load as load_config, save as save_config
from .sessions import SessionStore
from .subagents import SubagentManager


class ApprovalScreen(ModalScreen[bool]):
    def __init__(self, info: dict):
        super().__init__()
        self.info = info
        self._future: asyncio.Future[bool] | None = None

    BINDINGS = [
        Binding("a", "allow", "Allow", show=False),
        Binding("d", "deny", "Deny", show=False),
        Binding("escape", "deny", "Deny", show=False),
    ]

    def compose(self) -> ComposeResult:
        tool = self.info.get("tool", "?")
        dangerous = self.info.get("dangerous")
        preview = (self.info.get("preview") or json.dumps(self.info.get("args", {}), indent=1))[:4000]
        title = f"  Allow: {tool}" + ("  ⚠ looks destructive" if dangerous else "")
        yield Vertical(
            Label(title, classes="approval-title"),
            Static(preview, classes="approval-preview"),
            Horizontal(
                Button("  Allow (a)", variant="success", id="allow"),
                Button("  Deny (d)", variant="error", id="deny"),
                classes="approval-buttons",
            ),
            classes="approval-box",
        )

    def on_mount(self) -> None:
        self.query_one("#allow", Button).focus()

    def action_allow(self) -> None:
        self.dismiss(True)
        if self._future and not self._future.done():
            self._future.set_result(True)

    def action_deny(self) -> None:
        self.dismiss(False)
        if self._future and not self._future.done():
            self._future.set_result(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "allow":
            self.action_allow()
        else:
            self.action_deny()

    async def wait_decision(self) -> bool:
        self._future = asyncio.get_running_loop().create_future()
        return await self._future


class ForgeApp(App):
    TITLE = "Forge"
    CSS = """
    Screen { background: #0d1117; color: #c9d1d9; }
    #header { height: 1; background: #161b22; color: #58a6ff; padding: 0 2; }
    #chat { height: 1fr; border: round #21262d; margin: 0 1; padding: 0 1; }
    #input-row { height: 3; margin: 0 1; }
    #prompt { width: 1fr; background: #161b22; border: round #30363d; color: #c9d1d9; }
    #prompt:focus { border: round #58a6ff; }
    #status { height: 1; background: #161b22; color: #8b949e; padding: 0 2; }
    .approval-box { align: center middle; width: 92%; max-width: 120; height: auto; max-height: 85%;
                    background: #161b22; border: thick #30363d; padding: 1 2; }
    .approval-title { text-style: bold; color: #d29922; margin-bottom: 1; }
    .approval-preview { height: auto; max-height: 35; overflow-y: auto; margin-bottom: 1; color: #8b949e;
                        background: #0d1117; border: round #21262d; padding: 0 1; }
    .approval-buttons { height: auto; align: center middle; }
    .approval-buttons Button { margin: 0 1; }
    """

    BINDINGS = [
        Binding("ctrl+c", "cancel_turn", "Cancel", show=True),
        Binding("ctrl+t", "toggle_plan", "Plan", show=True),
        Binding("ctrl+l", "clear_chat", "Clear", show=True),
        Binding("ctrl+k", "command_palette", "Commands", show=True),
    ]

    def __init__(self, config: dict, cwd: str, continue_last: bool = False):
        super().__init__()
        self.cfg = config
        self.cwd = cwd
        self.store = SessionStore(cwd)
        if continue_last and self.store.latest():
            pass
        else:
            if not continue_last:
                self.store.new()
        self.agent = Agent(config, cwd, self.store, self._emit)
        self.agent.subagents = SubagentManager(cwd, forge_bin=self._forge_bin())
        self._busy = False
        self._current: asyncio.Task | None = None
        self._approval_screen: ApprovalScreen | None = None

    def _forge_bin(self) -> str:
        import shutil
        return shutil.which("forge") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", ".venv", "bin", "python"
        ) + " -m forge"

    def _emit(self, kind: str, payload):
        chat = self.query_one("#chat", RichLog)
        if kind == "token":
            chat.write(payload, end="")
            return None
        if kind == "tool_start":
            tool = payload.get("tool", "")
            args = payload.get("args", {})
            dest = args.get("path") or args.get("command") or args.get("pattern") or ""
            chat.write(f"\n  ⚙ {tool}: {str(dest)[:120]}")
            return None
        if kind == "tool_result":
            return None
        if kind == "error":
            chat.write(f"\n  ✗ {payload}")
            return None
        if kind == "approval_needed":
            return self._request_approval(payload)
        if kind == "info":
            chat.write(f"\n  ℹ {payload}")
            return None
        return None

    async def _request_approval(self, payload: dict) -> bool:
        screen = ApprovalScreen(payload)
        self._approval_screen = screen
        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        screen._future = fut

        async def _bridge():
            try:
                val = await self.push_screen_wait(screen)
            except Exception:
                val = False
            if not fut.done():
                fut.set_result(bool(val))

        task = asyncio.create_task(_bridge())
        try:
            return await fut
        finally:
            task.cancel()

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield RichLog(id="chat", wrap=True, highlight=False)
        yield Horizontal(Input(placeholder="Describe the task…  (@file · /help · Ctrl+K commands)", id="prompt"))
        yield Static("", id="status")
        yield Footer()

    def on_mount(self) -> None:
        self._refresh_status()
        chat = self.query_one("#chat", RichLog)
        chat.write("  Forge ready. Type a task, or /help. Ctrl+C cancels a turn (session always saved).")
        if self.agent.snapshotter.enabled:
            chat.write("  Git undo: ON — snapshots before every change. /undo to revert.")
        else:
            chat.write("  Git undo: OFF (not a git repo).")
        self.query_one("#prompt", Input).focus()

    def _refresh_status(self) -> None:
        prov = self.cfg.get("provider", {})
        st = self.query_one("#status", Static)
        mode = "PLAN" if self.agent.plan_mode else "BUILD"
        backend = prov.get("backend", "openai_compatible")
        mcp_count = len(self.agent.mcp.servers)
        mcp_info = f" · {mcp_count} MCP" if mcp_count else ""
        st.update(
            f"  {self.cwd}  ·  {backend}/{prov.get('model') or '(unset)'}  ·  session={self.store.id}  ·  {mode}"
            f"  ·  tokens in={self.agent.total_in} out={self.agent.total_out}  ·  ${self.agent.total_cost:.4f}{mcp_info}"
        )

    def action_cancel_turn(self) -> None:
        if self._busy and self.agent:
            self.agent.cancelled = True
            self.query_one("#chat", RichLog).write("\n  [cancelling turn…]")

    def action_toggle_plan(self) -> None:
        self.agent.plan_mode = not self.agent.plan_mode
        self.query_one("#chat", RichLog).write(
            f"\n  [mode: {'PLAN (read-only)' if self.agent.plan_mode else 'BUILD'}]"
        )
        self._refresh_status()

    def action_clear_chat(self) -> None:
        self.query_one("#chat", RichLog).clear()

    def action_command_palette(self) -> None:
        chat = self.query_one("#chat", RichLog)
        chat.write(
            "\n  Commands: /help · /model · /plan · /build · /undo · /sessions · "
            "/resume <id> · /cost · /clear · /swarm · /mcp · /quit\n"
            "  Keys: Ctrl+T plan/build · Ctrl+C cancel turn · Ctrl+L clear · Ctrl+K commands"
        )

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._busy:
            return
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return
        if text.startswith("/"):
            parts = text.split(None, 1)
            cmd = parts[0].lower()
            arg = parts[1] if len(parts) > 1 else ""
            if cmd == "/swarm":
                if arg in ("status", "collect", "cleanup"):
                    if arg == "status":
                        self.query_one("#chat", RichLog).write(self.agent.subagents.status())
                    elif arg == "collect":
                        result = await self.agent.subagents.collect()
                        self.query_one("#chat", RichLog).write(result[:5000])
                    else:
                        self.agent.subagents.cleanup()
                        self.query_one("#chat", RichLog).write("Cleaned up all subagent worktrees.")
                elif arg:
                    prompts = [p.strip() for p in arg.split("|") if p.strip()]
                    if not prompts:
                        prompts = [arg.strip()]
                    ids = await self.agent.subagents.spawn_many(prompts)
                    self.query_one("#chat", RichLog).write(
                        f"Spawned {len(ids)} subagents: {', '.join(ids)}. Use /swarm status or /swarm collect."
                    )
                else:
                    self.query_one("#chat", RichLog).write(
                        "Usage: /swarm \"task1\" | \"task2\" | \"task3\"  (separate with |)"
                    )
                return
            if cmd == "/mcp":
                chat = self.query_one("#chat", RichLog)
                if arg == "list" or not arg:
                    for s in self.agent.mcp.list_servers():
                        chat.write(f"  {s['name']}: {s['status']} ({s['tools']} tools)")
                elif arg == "connect":
                    res = await self.agent.mcp.connect_all()
                    chat.write("MCP: " + ", ".join(f"{k}={v}" for k, v in res.items()))
                elif arg == "disconnect":
                    await self.agent.mcp.disconnect_all()
                    chat.write("MCP: disconnected all servers")
                else:
                    chat.write("Usage: /mcp [list|connect|disconnect]")
                return
            await self._handle_command(text)
            return
        chat = self.query_one("#chat", RichLog)
        chat.write(f"\n  You: {text}")
        self._busy = True
        self.query_one("#prompt", Input).disabled = True
        try:
            await self.agent.run_turn(text)
        except Cancelled:
            chat.write("\n  [turn cancelled — everything so far is saved; type to continue]")
        except Exception as e:
            chat.write(f"\n  [error] {type(e).__name__}: {e}")
        finally:
            self._busy = False
            self.query_one("#prompt", Input).disabled = False
            self.query_one("#prompt", Input).focus()
            self._refresh_status()

    async def _handle_command(self, text: str) -> None:
        chat = self.query_one("#chat", RichLog)
        parts = text.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else ""
        if cmd == "/help":
            chat.write(
                "  Commands:\n"
                "    /help · /model [name|list] · /plan · /build · /undo · /sessions\n"
                "    /resume <id> · /cost · /clear · /swarm \"t1\"|\"t2\" · /mcp · /quit\n"
                "  Keys: Ctrl+T plan/build · Ctrl+C cancel turn · Ctrl+L clear · Ctrl+K commands\n"
                "  @path expands files/dirs into your message."
            )
        elif cmd == "/plan":
            self.agent.plan_mode = True
            chat.write("  [PLAN mode: read-only]")
        elif cmd == "/build":
            self.agent.plan_mode = False
            chat.write("  [BUILD mode]")
        elif cmd == "/model":
            if arg == "list" or not arg:
                chat.write(
                    json.dumps(self.cfg.get("models", {}), indent=1) +
                    f"\n  current: backend={self.cfg['provider'].get('backend')} model={self.cfg['provider'].get('model')}"
                )
            else:
                msg = self.agent.switch_model(arg.strip())
                save_config(self.cfg)
                chat.write(f"  {msg}")
        elif cmd == "/undo":
            ok = self.agent.snapshotter.undo()
            chat.write("  Undid last change." if ok else "  Nothing to undo (no snapshot or not a git repo).")
        elif cmd == "/sessions":
            rows = self.store.list_recent(10)
            chat.write("\n".join(f"  {r['id']}  {r['title']}  ({r['cwd']})" for r in rows) or "  (none)")
        elif cmd == "/resume" and arg:
            if self.store.load(arg.strip()):
                chat.write(f"  Resumed session {arg.strip()} ({len(self.store.messages)} messages).")
            else:
                chat.write(f"  No session {arg}")
        elif cmd == "/cost":
            chat.write(
                f"  tokens in={self.agent.total_in} out={self.agent.total_out} · "
                f"est. ${self.agent.total_cost:.4f} (set agent.price_in_per_1m for estimates)."
            )
        elif cmd == "/clear":
            self.action_clear_chat()
        elif cmd in ("/quit", "/exit"):
            self.exit()
        else:
            chat.write(f"  Unknown command {cmd}. Try /help.")
        self._refresh_status()


def run_tui(config: dict, cwd: str, continue_last: bool = False) -> None:
    app = ForgeApp(config, cwd, continue_last=continue_last)
    app.run()
