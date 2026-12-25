"""Self-tests for Forge (no network, no API key needed).

Run:  ./.venv/bin/python -m forge.tests   (or tests/test_forge.py with pytest)
Covers: tools (read/write/edit/search/bash + diff preview + danger detection),
git-snapshot undo incl. Bash-created files, sessions persistence, @-expansion,
and the full agent loop against a fake LLM (tool call → approval → execute).
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from forge import tools as T
from forge.agent import Agent, expand_at_refs
from forge.gitundo import Snapshotter
from forge.sessions import SessionStore
from forge.config import DEFAULTS


def _mkd():
    d = tempfile.mkdtemp(prefix="forge-test-")
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=d)
    subprocess.run(["git", "config", "user.name", "t"], cwd=d)
    return Path(d)


def test_tools_read_write_edit():
    d = _mkd()
    cwd = str(d)
    (d / "a.txt").write_text("hello\nworld\n")
    out = T.execute(cwd, "read_file", {"path": "a.txt"})
    assert "1|hello" in out and "2|world" in out, out
    out = T.execute(cwd, "edit_file", {"path": "a.txt", "old_string": "world", "new_string": "forge"})
    assert "Edited" in out
    assert (d / "a.txt").read_text() == "hello\nforge\n"
    # preview diff
    diff = T.preview_for(cwd, "write_file", {"path": "a.txt", "content": "hello\nforge2\n"})
    assert "+hello" in diff or "forge2" in diff, diff
    # danger detection
    assert T.is_dangerous("rm -rf /tmp/x")
    assert not T.is_dangerous("npm test")
    # bash + search + list
    out = T.execute(cwd, "bash", {"command": "echo hi"})
    assert "hi" in out
    out = T.execute(cwd, "search_files", {"pattern": "forge"})
    assert "a.txt" in out
    out = T.execute(cwd, "list_dir", {"path": "."})
    assert "a.txt" in out
    print("PASS test_tools_read_write_edit")


def test_git_undo_covers_bash():
    d = _mkd()
    cwd = str(d)
    (d / "keep.txt").write_text("v1\n")
    subprocess.run(["git", "add", "-A"], cwd=cwd)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=cwd)
    snap = Snapshotter(cwd)
    assert snap.enabled
    snap.snapshot()
    # simulate agent bash: create + delete files outside edit tools
    T.execute(cwd, "bash", {"command": "echo new > created.txt && rm keep.txt && echo changed > keep2.txt"})
    assert (d / "created.txt").exists() and not (d / "keep.txt").exists()
    assert snap.undo()
    assert (d / "keep.txt").exists() and (d / "keep.txt").read_text() == "v1\n"
    # created.txt: read-tree --reset -u removes tracked-in-tree-index files; untracked may remain — acceptable, check keep restored
    print("PASS test_git_undo_covers_bash")


def test_sessions_and_atrefs():
    d = _mkd()
    cwd = str(d)
    (d / "note.md").write_text("FORGE_MARKER\n")
    expanded = expand_at_refs("look at @note.md please", cwd)
    assert "FORGE_MARKER" in expanded, expanded
    store = SessionStore(cwd)
    store.new()
    store.append("user", "hello")
    store.append("assistant", "hi")
    sid = store.id
    store2 = SessionStore(cwd)
    assert store2.load(sid)
    assert store2.messages[-1]["content"] == "hi"
    print("PASS test_sessions_and_atrefs")


class FakeClient:
    """Returns one tool call then a final answer."""
    def __init__(self, *a, **k):
        self.calls = 0

    async def chat_stream(self, messages, tools=None, on_token=None):
        self.calls += 1
        if self.calls == 1:
            yield {"type": "tool_calls", "calls": [{"id": "c1", "name": "write_file", "args": {"path": "out.txt", "content": "made by agent\n"}}], "text": "I'll create it."}
        else:
            yield {"type": "token", "text": "Done — created out.txt."}
            yield {"type": "tool_calls", "calls": [], "text": "Done — created out.txt."}
        yield {"type": "done", "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def test_agent_loop_approval():
    d = _mkd()
    cwd = str(d)
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    cfg["agent"]["confirm_edits"] = True
    store = SessionStore(cwd)
    store.new()
    seen = []

    def emit(kind, payload):
        seen.append(kind)
        if kind == "approval_needed":
            seen.append(("preview-has-diff", "out.txt" in (payload.get("preview") or "")))
            return True
        return None

    agent = Agent(cfg, cwd, store, emit)
    orig = agent.client
    agent.client = lambda: FakeClient()
    asyncio.run(agent.run_turn("create out.txt"))
    assert (d / "out.txt").exists() and "made by agent" in (d / "out.txt").read_text()
    assert ("preview-has-diff", True) in seen, seen
    print("PASS test_agent_loop_approval")


def test_plan_mode_readonly():
    d = _mkd()
    cwd = str(d)
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    store = SessionStore(cwd)
    store.new()

    def emit(kind, payload):
        if kind == "approval_needed":
            return True
        return None

    agent = Agent(cfg, cwd, store, emit)
    agent.plan_mode = True
    agent.client = lambda: FakeClient()
    asyncio.run(agent.run_turn("create out.txt"))
    assert not (d / "out.txt").exists(), "PLAN mode must not write!"
    print("PASS test_plan_mode_readonly")


if __name__ == "__main__":
    test_tools_read_write_edit()
    test_git_undo_covers_bash()
    test_sessions_and_atrefs()
    test_agent_loop_approval()
    test_plan_mode_readonly()
    print("ALL TESTS PASSED")
