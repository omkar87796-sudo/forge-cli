"""Interactive program support for Forge — docked PTY pane.

Runs interactive programs (REPLs, full TUIs, `git commit`, `gh auth login`,
etc.) in a docked pane below the chat. The user can switch control between
the agent and the program with a hotkey (Ctrl+P toggles).

Uses Python's pty module to spawn a real PTY so programs that need a TTY
work correctly. Output is streamed into a RichLog; input typed while the
pane is focused goes to the program.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import pty
import select
import struct
import termios
from pathlib import Path


class PTYSession:
    """A single interactive PTY session."""

    def __init__(self, command: str, cwd: str = None, rows: int = 24, cols: int = 80):
        self.command = command
        self.cwd = cwd or os.getcwd()
        self.rows = rows
        self.cols = cols
        self.pid: int | None = None
        self.fd: int | None = None
        self._reader_task: asyncio.Task | None = None
        self.output_buffer: list[str] = []
        self.running = False
        self.exit_code: int | None = None

    async def start(self, on_output=None) -> None:
        """Spawn the program in a PTY."""
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            # Child process
            os.chdir(self.cwd)
            try:
                os.execvp("/bin/sh", ["/bin/sh", "-c", self.command])
            except Exception:
                os._exit(1)
        else:
            # Parent — set terminal size
            self._set_size(self.rows, self.cols)
            self.running = True
            self._reader_task = asyncio.create_task(self._read_loop(on_output))

    def _set_size(self, rows: int, cols: int) -> None:
        if self.fd is None:
            return
        try:
            winsize = struct.pack("HHHH", rows, cols, 0, 0)
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, winsize)
        except Exception:
            pass

    async def _read_loop(self, on_output=None) -> None:
        loop = asyncio.get_event_loop()
        try:
            while self.running:
                r, _, _ = await loop.run_in_executor(None, select.select, [self.fd], [], [], 0.1)
                if r:
                    try:
                        data = os.read(self.fd, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    text = data.decode("utf-8", "replace")
                    self.output_buffer.append(text)
                    if on_output:
                        on_output(text)
                # Check if process exited
                try:
                    wpid, status = os.waitpid(self.pid, os.WNOHANG)
                    if wpid == self.pid:
                        self.running = False
                        self.exit_code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else -1
                        break
                except ChildProcessError:
                    break
        except Exception:
            self.running = False

    def write(self, data: str) -> None:
        """Send input to the program."""
        if self.fd is not None and self.running:
            try:
                os.write(self.fd, data.encode("utf-8"))
            except OSError:
                pass

    def resize(self, rows: int, cols: int) -> None:
        self.rows = rows
        self.cols = cols
        self._set_size(rows, cols)

    async def stop(self) -> None:
        self.running = False
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
        if self.pid is not None:
            try:
                os.kill(self.pid, 9)
                os.waitpid(self.pid, 0)
            except (OSError, ChildProcessError):
                pass
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.pid = None
        self.fd = None

    def get_output(self, last_n: int = 2000) -> str:
        text = "".join(self.output_buffer)
        if len(text) > last_n:
            return text[-last_n:]
        return text
