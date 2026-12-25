"""MCP (Model Context Protocol) client for Forge.

Supports stdio transport (spawn a subprocess, talk JSON-RPC 2.0 over
stdin/stdout). Tools from connected servers are exposed to the model with
names `mcp__<server>__<tool>` so they never collide with built-ins.

Usage in config.yaml:

  mcp_servers:
    filesystem:
      command: npx
      args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
    github:
      command: npx
      args: ["-y", "@modelcontextprotocol/server-github"]
      env:
        GITHUB_PERSONAL_ACCESS_TOKEN: "ghp_..."
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Optional


class MCPError(RuntimeError):
    pass


class MCPServer:
    """A single connected MCP server over stdio."""

    def __init__(self, name: str, command: str, args: list[str] = None, env: dict = None, cwd: str = None):
        self.name = name
        self.command = command
        self.args = args or []
        self.env = env or {}
        self.cwd = cwd
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.tools: list[dict] = []
        self._request_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None
        self.initialized = False

    async def connect(self) -> None:
        """Spawn the process and initialize the MCP session."""
        env = dict(os.environ)
        env.update(self.env)
        self.proc = await asyncio.create_subprocess_exec(
            self.command, *self.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=self.cwd,
        )
        self._reader_task = asyncio.create_task(self._read_loop())
        # Initialize
        resp = await self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "clientInfo": {"name": "forge", "version": "1.0.0"},
        })
        if "error" in resp:
            raise MCPError(f"{self.name}: init failed: {resp['error']}")
        # Send initialized notification
        await self._notify("notifications/initialized", {})
        # List tools
        tools_resp = await self._request("tools/list", {})
        self.tools = tools_resp.get("result", {}).get("tools", [])
        self.initialized = True

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                line = line.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rid = msg.get("id")
                if rid is not None and rid in self._pending:
                    fut = self._pending.pop(rid)
                    if not fut.done():
                        fut.set_result(msg)
        except Exception:
            pass

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    async def _request(self, method: str, params: dict, timeout: float = 30.0) -> dict:
        assert self.proc and self.proc.stdin
        rid = self._next_id()
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[rid] = fut
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self.proc.stdin.drain()
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            raise MCPError(f"{self.name}: request {method} timed out")

    async def _notify(self, method: str, params: dict) -> None:
        assert self.proc and self.proc.stdin
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self.proc.stdin.drain()

    async def call_tool(self, tool_name: str, arguments: dict) -> str:
        """Call a tool on this server. Returns text content."""
        resp = await self._request("tools/call", {"name": tool_name, "arguments": arguments or {}})
        if "error" in resp:
            return f"MCP error: {resp['error']}"
        result = resp.get("result", {})
        content = result.get("content", [])
        parts = []
        for c in content:
            if c.get("type") == "text":
                parts.append(c.get("text", ""))
            elif c.get("type") == "image":
                parts.append(f"[image: {c.get('mimeType', '')}]")
            elif c.get("type") == "resource":
                parts.append(f"[resource: {c.get('uri', '')}]")
        return "\n".join(parts) or json.dumps(result)

    async def disconnect(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
        if self.proc:
            try:
                self.proc.terminate()
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass


class MCPManager:
    """Manages multiple MCP servers and exposes their tools."""

    def __init__(self, servers_config: dict, cwd: str = None):
        self.servers_config = servers_config or {}
        self.cwd = cwd
        self.servers: dict[str, MCPServer] = {}
        self._connected = False

    async def connect_all(self) -> dict[str, str]:
        """Connect to all configured servers. Returns {name: status}."""
        results = {}
        for name, cfg in self.servers_config.items():
            try:
                srv = MCPServer(
                    name=name,
                    command=cfg.get("command", ""),
                    args=cfg.get("args", []),
                    env=cfg.get("env", {}),
                    cwd=self.cwd,
                )
                await srv.connect()
                self.servers[name] = srv
                results[name] = f"OK ({len(srv.tools)} tools)"
            except Exception as e:
                results[name] = f"FAILED: {e}"
        self._connected = True
        return results

    async def disconnect_all(self) -> None:
        for srv in self.servers.values():
            await srv.disconnect()
        self.servers.clear()
        self._connected = False

    def get_tool_schemas(self) -> list[dict]:
        """Return OpenAI-format tool schemas for all MCP tools."""
        schemas = []
        for name, srv in self.servers.items():
            for tool in srv.tools:
                schemas.append({
                    "type": "function",
                    "function": {
                        "name": f"mcp__{name}__{tool['name']}",
                        "description": f"[MCP:{name}] {tool.get('description', '')}",
                        "parameters": tool.get("inputSchema", {"type": "object", "properties": {}}),
                    },
                })
        return schemas

    def parse_tool_name(self, name: str) -> tuple[str, str] | None:
        """If name is mcp__<server>__<tool>, return (server, tool). Else None."""
        if not name.startswith("mcp__"):
            return None
        parts = name[5:].split("__", 1)
        if len(parts) != 2:
            return None
        return parts[0], parts[1]

    async def call_tool(self, name: str, arguments: dict) -> str:
        parsed = self.parse_tool_name(name)
        if not parsed:
            return f"Error: not an MCP tool: {name}"
        server_name, tool_name = parsed
        srv = self.servers.get(server_name)
        if not srv:
            return f"Error: MCP server '{server_name}' not connected"
        return await srv.call_tool(tool_name, arguments)

    def list_servers(self) -> list[dict]:
        out = []
        for name, cfg in self.servers_config.items():
            srv = self.servers.get(name)
            out.append({
                "name": name,
                "command": cfg.get("command", ""),
                "status": "connected" if srv and srv.initialized else "not connected",
                "tools": len(srv.tools) if srv else 0,
            })
        return out
