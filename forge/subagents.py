"""Subagents / parallel work for Forge.

Spawns independent `forge run` processes in isolated git worktrees so they
can work in parallel without colliding. Results are collected by polling
process output files.

Usage in TUI:
  /swarm "Fix auth bug" "Write tests" "Update docs"  — runs 3 parallel tasks
  /swarm status — shows progress of running subagents
  /swarm collect — gathers results
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
import uuid
from pathlib import Path


class SubagentManager:
    def __init__(self, cwd: str, forge_bin: str = "forge"):
        self.cwd = cwd
        self.forge_bin = forge_bin
        self.tasks: dict[str, dict] = {}  # id -> {prompt, workdir, proc, log, status}

    def _worktree(self, name: str) -> str:
        """Create a git worktree for isolation. Falls back to a temp dir."""
        try:
            wt = os.path.join(self.cwd, ".forge-worktrees", name)
            os.makedirs(os.path.dirname(wt), exist_ok=True)
            subprocess.run(
                ["git", "-C", self.cwd, "worktree", "add", "-b", f"forge-{name}", wt],
                capture_output=True, timeout=30, check=True,
            )
            return wt
        except Exception:
            return tempfile.mkdtemp(prefix=f"forge-sub-{name}-")

    async def spawn(self, prompt: str, name: str = None, yes: bool = True) -> str:
        """Spawn a subagent. Returns task id."""
        tid = name or str(uuid.uuid4())[:6]
        workdir = self._worktree(tid)
        log_path = os.path.join(workdir, ".forge-subagent.log")
        # Run forge headless in the worktree
        cmd = [self.forge_bin, "run", prompt, "--yes"]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=workdir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "FORGE_HOME": os.environ.get("FORGE_HOME", str(Path.home() / ".config" / "forge"))},
        )
        self.tasks[tid] = {
            "id": tid,
            "prompt": prompt,
            "workdir": workdir,
            "proc": proc,
            "log": log_path,
            "status": "running",
            "output": "",
        }
        # Read output in background
        asyncio.create_task(self._read_output(tid, proc, log_path))
        return tid

    async def _read_output(self, tid: str, proc, log_path: str):
        assert proc.stdout
        chunks = []
        try:
            async for line in proc.stdout:
                text = line.decode("utf-8", "replace")
                chunks.append(text)
                self.tasks[tid]["output"] = "".join(chunks)
            await proc.wait()
            self.tasks[tid]["status"] = "done" if proc.returncode == 0 else f"exit {proc.returncode}"
            self.tasks[tid]["output"] = "".join(chunks)
        except Exception as e:
            self.tasks[tid]["status"] = f"error: {e}"

    async def spawn_many(self, prompts: list[str]) -> list[str]:
        """Spawn multiple subagents in parallel."""
        ids = []
        for i, p in enumerate(prompts):
            tid = await self.spawn(p, name=f"task-{i+1}")
            ids.append(tid)
        return ids

    def status(self, tid: str = None) -> str:
        if tid:
            t = self.tasks.get(tid)
            if not t:
                return f"No task {tid}"
            out = f"[{t['id']}] {t['status']} — {t['prompt'][:60]}"
            if t["output"]:
                out += f"\n  output: {t['output'][-500:]}"
            return out
        if not self.tasks:
            return "No subagents running."
        lines = []
        for tid, t in self.tasks.items():
            lines.append(f"  [{tid}] {t['status']} — {t['prompt'][:50]}")
        return "\n".join(lines)

    async def collect(self, tid: str = None) -> str:
        """Wait for one or all subagents to finish and return results."""
        if tid:
            t = self.tasks.get(tid)
            if not t:
                return f"No task {tid}"
            if t["status"] == "running":
                await t["proc"].wait()
                t["status"] = "done" if t["proc"].returncode == 0 else f"exit {t['proc'].returncode}"
            return f"=== {tid}: {t['prompt']} ===\n{t['output']}\n"
        results = []
        for tid, t in self.tasks.items():
            if t["status"] == "running":
                await t["proc"].wait()
                t["status"] = "done" if t["proc"].returncode == 0 else f"exit {t['proc'].returncode}"
            results.append(f"=== {tid}: {t['prompt']} ===\n{t['output']}\n")
        return "\n".join(results)

    def cleanup(self) -> None:
        for tid, t in self.tasks.items():
            wt = t["workdir"]
            try:
                subprocess.run(
                    ["git", "-C", self.cwd, "worktree", "remove", wt, "--force"],
                    capture_output=True, timeout=30,
                )
            except Exception:
                pass
        self.tasks.clear()
