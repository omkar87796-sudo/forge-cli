"""Git-snapshot undo.

Before any file-modifying tool call (write/edit/bash), Forge snapshots the
working tree into a private git ref (`refs/forge/snapshots/<n>`). `/undo`
restores it — including files created/deleted/changed by shell commands,
which Claude Code's own /rewind does NOT cover. Requires a git repo; if the
cwd is not a repo, undo is gracefully disabled.
"""
from __future__ import annotations

import subprocess
from pathlib import Path


def _git(cwd: str, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=30)


def is_repo(cwd: str) -> bool:
    return _git(cwd, "rev-parse", "--git-dir").returncode == 0


class Snapshotter:
    def __init__(self, cwd: str):
        self.cwd = cwd
        self.enabled = is_repo(cwd)
        self._n = 0

    def snapshot(self) -> str | None:
        if not self.enabled:
            return None
        try:
            # stage everything (respecting .gitignore), then write-tree
            _git(self.cwd, "add", "-A")
            tree = _git(self.cwd, "write-tree").stdout.strip()
            if not tree:
                return None
            ref = f"refs/forge/snapshots/{self._n}"
            _git(self.cwd, "update-ref", ref, tree)
            self._n += 1
            return ref
        except Exception:
            return None

    def undo(self) -> bool:
        if not self.enabled or self._n == 0:
            return False
        ref = f"refs/forge/snapshots/{self._n - 1}"
        r = _git(self.cwd, "checkout", ref, "--", ".")
        if r.returncode == 0:
            _git(self.cwd, "read-tree", "-u", "--reset", ref)
            _git(self.cwd, "update-ref", "-d", ref)
            self._n -= 1
            return True
        return False

    def has_snapshot(self) -> bool:
        return self.enabled and self._n > 0
