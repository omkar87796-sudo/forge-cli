"""LSP integration for Forge — language server diagnostics and symbols.

Spawns LSP servers (like pyright, gopls, typescript-language-server) and
queries them for diagnostics, hover info, and symbol references. Results are
injected into the agent's context when reading files.

Config:
  lsp_servers:
    python:
      command: pyright-langserver
      args: ["--stdio"]
    typescript:
      command: typescript-language-server
      args: ["--stdio"]
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Optional


class LSPError(RuntimeError):
    pass


class LSPServer:
    """A single LSP server over stdio."""

    def __init__(self, name: str, command: str, args: list[str] = None, root_path: str = None):
        self.name = name
        self.command = command
        self.args = args or []
        self.root_path = root_path or os.getcwd()
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._request_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None
        self.initialized = False
        self._diagnostics: dict[str, list] = {}

    async def connect(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            self.command, *self.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._reader_task = asyncio.create_task(self._read_loop())
        await self._request("initialize", {
            "processId": os.getpid(),
            "rootUri": f"file://{self.root_path}",
            "capabilities": {
                "textDocument": {
                    "publishDiagnostics": {"relatedInformation": True},
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                    "definition": {"linkSupport": True},
                },
                "workspace": {"workspaceFolders": True},
            },
            "workspaceFolders": [{"uri": f"file://{self.root_path}", "name": "root"}],
        })
        await self._notify("initialized", {})
        self.initialized = True

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        buf = ""
        try:
            while True:
                chunk = await self.proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", "replace")
                # Parse LSP Content-Length headers
                while "\r\n\r\n" in buf:
                    header_end = buf.index("\r\n\r\n")
                    headers = buf[:header_end]
                    content_length = 0
                    for line in headers.split("\r\n"):
                        if line.lower().startswith("content-length:"):
                            content_length = int(line.split(":", 1)[1].strip())
                    buf = buf[header_end + 4:]
                    if len(buf) >= content_length:
                        body = buf[:content_length]
                        buf = buf[content_length:]
                        try:
                            msg = json.loads(body)
                        except json.JSONDecodeError:
                            continue
                        # Handle diagnostics notification
                        if msg.get("method") == "textDocument/publishDiagnostics":
                            params = msg.get("params", {})
                            uri = params.get("uri", "")
                            self._diagnostics[uri] = params.get("diagnostics", [])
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

    async def _request(self, method: str, params: dict, timeout: float = 15.0) -> dict:
        assert self.proc and self.proc.stdin
        rid = self._next_id()
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[rid] = fut
        body = json.dumps(msg)
        self.proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n{body}".encode())
        await self.proc.stdin.drain()
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            raise LSPError(f"{self.name}: {method} timed out")

    async def _notify(self, method: str, params: dict) -> None:
        assert self.proc and self.proc.stdin
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        body = json.dumps(msg)
        self.proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n{body}".encode())
        await self.proc.stdin.drain()

    async def get_diagnostics(self, file_path: str) -> list[dict]:
        """Open a file and return its diagnostics."""
        uri = f"file://{os.path.abspath(file_path)}"
        await self._notify("textDocument/didOpen", {
            "textDocument": {
                "uri": uri,
                "languageId": self._lang_id(file_path),
                "version": 1,
                "text": Path(file_path).read_text() if Path(file_path).exists() else "",
            }
        })
        await asyncio.sleep(1.0)  # let server process
        return self._diagnostics.get(uri, [])

    async def hover(self, file_path: str, line: int, col: int) -> str:
        uri = f"file://{os.path.abspath(file_path)}"
        resp = await self._request("textDocument/hover", {
            "textDocument": {"uri": uri},
            "position": {"line": line - 1, "character": col - 1},
        })
        result = resp.get("result", {})
        contents = result.get("contents", "")
        if isinstance(contents, dict):
            return contents.get("value", "")
        if isinstance(contents, list):
            return "\n".join(c.get("value", str(c)) if isinstance(c, dict) else str(c) for c in contents)
        return str(contents) if contents else ""

    @staticmethod
    def _lang_id(path: str) -> str:
        ext = Path(path).suffix.lower()
        return {
            ".py": "python", ".ts": "typescript", ".tsx": "typescriptreact",
            ".js": "javascript", ".jsx": "javascriptreact", ".go": "go",
            ".rs": "rust", ".java": "java", ".c": "c", ".cpp": "cpp",
            ".rb": "ruby", ".php": "php", ".swift": "swift", ".kt": "kotlin",
        }.get(ext, "plaintext")

    async def disconnect(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
        if self.proc:
            try:
                await self._request("shutdown", {})
                await self._notify("exit", {})
            except Exception:
                pass
            try:
                self.proc.terminate()
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass


class LSPManager:
    """Manages multiple LSP servers."""

    def __init__(self, servers_config: dict, root_path: str = None):
        self.servers_config = servers_config or {}
        self.root_path = root_path or os.getcwd()
        self.servers: dict[str, LSPServer] = {}
        self._connected = False

    async def connect_all(self) -> dict[str, str]:
        results = {}
        for name, cfg in self.servers_config.items():
            try:
                srv = LSPServer(
                    name=name,
                    command=cfg.get("command", ""),
                    args=cfg.get("args", []),
                    root_path=self.root_path,
                )
                await srv.connect()
                self.servers[name] = srv
                results[name] = "OK"
            except Exception as e:
                results[name] = f"FAILED: {e}"
        self._connected = True
        return results

    async def disconnect_all(self) -> None:
        for srv in self.servers.values():
            await srv.disconnect()
        self.servers.clear()
        self._connected = False

    async def get_diagnostics(self, file_path: str) -> str:
        """Get diagnostics from all servers for a file. Returns formatted text."""
        all_diags = []
        for name, srv in self.servers.items():
            if not srv.initialized:
                continue
            try:
                diags = await srv.get_diagnostics(file_path)
                for d in diags:
                    sev = {1: "ERROR", 2: "WARN", 3: "INFO", 4: "HINT"}.get(d.get("severity", 1), "?")
                    msg = d.get("message", "")
                    rng = d.get("range", {}).get("start", {})
                    line = rng.get("line", 0) + 1
                    col = rng.get("character", 0) + 1
                    all_diags.append(f"  [{sev}] {Path(file_path).name}:{line}:{col} — {msg}")
            except Exception as e:
                all_diags.append(f"  [{name}] error: {e}")
        if not all_diags:
            return ""
        return "LSP diagnostics:\n" + "\n".join(all_diags)

    def list_servers(self) -> list[dict]:
        out = []
        for name, cfg in self.servers_config.items():
            srv = self.servers.get(name)
            out.append({
                "name": name,
                "command": cfg.get("command", ""),
                "status": "connected" if srv and srv.initialized else "not connected",
            })
        return out
