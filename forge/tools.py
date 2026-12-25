"""Agent tools + schemas sent to the model (OpenAI function-calling format).

Every modifying call goes through the snapshotter first, and (unless disabled)
the UI asks for confirmation with a unified-diff preview — the per-edit
approval OpenCode lacks.
"""
from __future__ import annotations

import difflib
import os
import re
import subprocess
from pathlib import Path

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file. Returns lines with numbers (truncated if huge).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "default": 1},
                    "limit": {"type": "integer", "default": 400},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file with given content.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact old_string with new_string in a file (must match exactly once unless replace_all).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean", "default": False},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a shell command in the project dir. Returns stdout/stderr (truncated). Use for tests, git, builds.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "integer", "default": 120},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Search file contents (regex) or list files by glob.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "target": {"type": "string", "enum": ["content", "files"], "default": "content"},
                    "path": {"type": "string", "default": "."},
                    "file_glob": {"type": "string"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List directory contents (names only).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "default": "."}},
                "required": [],
            },
        },
    },
]

READ_ONLY = {"read_file", "search_files", "list_dir"}
MODIFYING = {"write_file", "edit_file", "bash"}

DANGEROUS = re.compile(
    r"(rm\s+-rf|rm\s+--no-preserve-root|mkfs|dd\s+if=|:\(\)\s*\{|chmod\s+777|chown\s+-R|>\s*/dev/sd|sudo\s|git\s+push\s+--force|git\s+reset\s+--hard|DROP\s+(TABLE|DATABASE))",
    re.IGNORECASE,
)


def is_dangerous(command: str) -> bool:
    return bool(DANGEROUS.search(command or ""))


def _resolve(cwd: str, path: str) -> Path:
    p = Path(path).expanduser()
    return p if p.is_absolute() else Path(cwd) / p


def unified_diff(cwd: str, path: str, new_content: str) -> str:
    p = _resolve(cwd, path)
    old = p.read_text(errors="replace") if p.exists() else ""
    diff = difflib.unified_diff(
        old.splitlines(keepends=True),
        new_content.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
    )
    return "".join(diff)


def preview_for(cwd: str, name: str, args: dict) -> str:
    """Human-readable preview shown before approval."""
    if name == "write_file":
        return unified_diff(cwd, args.get("path", ""), args.get("content", "")) or "(new file)"
    if name == "edit_file":
        p = _resolve(cwd, args.get("path", ""))
        if p.exists():
            old = p.read_text(errors="replace")
            new = old.replace(args.get("old_string", ""), args.get("new_string", ""), -1 if args.get("replace_all") else 1)
            return unified_diff(cwd, args.get("path", ""), new)
        return "(file not found)"
    if name == "bash":
        warn = " ⚠ DESTRUCTIVE-looking command" if is_dangerous(args.get("command", "")) else ""
        return f"$ {args.get('command','')}{warn}"
    return ""


def execute(cwd: str, name: str, args: dict, timeout_default: int = 120) -> str:
    try:
        if name == "read_file":
            p = _resolve(cwd, args["path"])
            if not p.exists():
                return f"Error: file not found: {args['path']}"
            lines = p.read_text(errors="replace").splitlines()
            off = int(args.get("offset", 1)) - 1
            lim = int(args.get("limit", 400))
            chunk = lines[off : off + lim]
            out = "\n".join(f"{off + i + 1}|{ln}" for i, ln in enumerate(chunk))
            if off + lim < len(lines):
                out += f"\n[...truncated, {len(lines) - off - lim} more lines; use offset={off + lim + 1}]"
            return out or "(empty file)"

        if name == "write_file":
            p = _resolve(cwd, args["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args.get("content", ""))
            return f"Wrote {p} ({len(args.get('content',''))} chars)"

        if name == "edit_file":
            p = _resolve(cwd, args["path"])
            if not p.exists():
                return f"Error: file not found: {args['path']}"
            text = p.read_text(errors="replace")
            old, new = args.get("old_string", ""), args.get("new_string", "")
            n = text.count(old)
            if n == 0:
                return "Error: old_string not found in file."
            if n > 1 and not args.get("replace_all"):
                return f"Error: old_string occurs {n} times; add context or set replace_all."
            p.write_text(text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1))
            return f"Edited {p}"

        if name == "bash":
            timeout = int(args.get("timeout", timeout_default))
            r = subprocess.run(
                args.get("command", ""), shell=True, cwd=cwd,
                capture_output=True, text=True, timeout=timeout,
            )
            out = (r.stdout or "") + (("\nSTDERR:\n" + r.stderr) if r.stderr else "")
            if len(out) > 8000:
                out = out[:4000] + "\n[...truncated...]\n" + out[-4000:]
            return f"(exit {r.returncode})\n{out or '(no output)'}"

        if name == "search_files":
            pattern = args.get("pattern", "")
            target = args.get("target", "content")
            base = _resolve(cwd, args.get("path", "."))
            if target == "files":
                import fnmatch
                hits = []
                for root, dirs, files in os.walk(base):
                    dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__", ".venv")]
                    for f in files:
                        if fnmatch.fnmatch(f, pattern):
                            hits.append(str(Path(root) / f))
                    if len(hits) > 200:
                        break
                return "\n".join(hits) or "(no matches)"
            rx = re.compile(pattern)
            hits = []
            for root, dirs, files in os.walk(base):
                dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__", ".venv")]
                for f in files:
                    fp = Path(root) / f
                    if args.get("file_glob") and not fp.name.endswith(args["file_glob"].lstrip("*")):
                        continue
                    try:
                        for i, ln in enumerate(fp.read_text(errors="ignore").splitlines(), 1):
                            if rx.search(ln):
                                hits.append(f"{fp.relative_to(Path(cwd)) if fp.is_relative_to(Path(cwd)) else fp}:{i}:{ln.strip()[:160]}")
                                if len(hits) > 200:
                                    break
                    except Exception:
                        continue
                if len(hits) > 200:
                    break
            return "\n".join(hits) or "(no matches)"

        if name == "list_dir":
            p = _resolve(cwd, args.get("path", "."))
            if not p.is_dir():
                return f"Error: not a directory: {args.get('path','.')}"
            names = sorted(os.listdir(p))
            return "\n".join(names) or "(empty)"

        return f"Error: unknown tool {name}"
    except subprocess.TimeoutExpired:
        return f"Error: command timed out after {args.get('timeout', timeout_default)}s"
    except Exception as e:  # noqa: BLE001 - surface to model instead of crashing
        return f"Error: {type(e).__name__}: {e}"
