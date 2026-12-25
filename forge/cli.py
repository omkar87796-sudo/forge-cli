"""Forge CLI entry point.

Usage:
  forge                      # open the TUI in the current folder
  forge "fix the tests"      # open TUI with an initial prompt (queued as first turn)
  forge run "task"           # headless one-shot (scripts/CI); auto-approves per config
  forge --continue           # reopen last session for this folder
  forge doctor               # check provider reachability + list models
  forge models               # list models from the configured provider
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

from . import __version__
from .agent import Agent, Cancelled
from .config import ensure_defaults, forge_home
from .llm import LLMClient, ForgeLLMError
from .sessions import SessionStore


def _print_emit_factory(yes: bool = False):
    def emit(kind: str, payload):
        if kind == "token":
            print(payload, end="", flush=True)
            return None
        if kind == "tool_start":
            args = payload.get("args", {})
            dest = args.get("path") or args.get("command") or ""
            print(f"\n[tool] {payload.get('tool')}: {dest}", flush=True)
            return None
        if kind == "tool_result":
            return None
        if kind == "error":
            print(f"\n[error] {payload}", file=sys.stderr, flush=True)
            return None
        if kind == "approval_needed":
            if yes:
                return True
            # headless interactive approval
            info = payload
            print(f"\n--- approval: {info.get('tool')} ---")
            if info.get("preview"):
                print(info["preview"][:2000])
            try:
                ans = input("Allow? [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return False
            return ans in ("y", "yes")
        if kind == "info":
            print(payload)
            return None
        return None

    return emit


async def _run_headless(config: dict, cwd: str, prompt: str, yes: bool, continue_last: bool) -> int:
    store = SessionStore(cwd)
    if continue_last:
        store.latest()
    else:
        store.new()
    agent = Agent(config, cwd, store, _print_emit_factory(yes=yes))
    # stdin pipe support: if stdin is not a tty and prompt came from args, ignore stdin
    try:
        text = await agent.run_turn(prompt)
        print("\n--- done ---")
        print(f"tokens in={agent.total_in} out={agent.total_out} est=${agent.total_cost:.4f}")
        return 0
    except Cancelled:
        print("\n[cancelled — session saved]", file=sys.stderr)
        return 130
    except ForgeLLMError as e:
        print(f"\n[error] {e}", file=sys.stderr)
        return 2


async def _doctor(config: dict) -> int:
    p = config.get("provider", {})
    base = p.get("base_url", "")
    model = p.get("model", "")
    key = (p.get("api_key") or "")[:4]
    print(f"Forge {__version__}")
    print(f"Config: {forge_home() / 'config.yaml'}")
    print(f"Provider base_url: {base}")
    print(f"Model: {model or '(unset — run `forge models` after setting)'}")
    print(f"API key: {'set (' + key + '…)' if p.get('api_key') else 'not set (fine for local Ollama/LM Studio)'}")
    client = LLMClient(base, p.get("api_key", ""), model, timeout=float(p.get("timeout", 120)))
    try:
        models = await client.list_models()
        print(f"Reachable ✓ — {len(models)} model(s) listed:")
        for m in models[:30]:
            print(f"  - {m}")
        if model and model not in models:
            print(f"⚠ configured model '{model}' not in list above — check the exact id.")
        return 0
    except Exception as e:  # noqa: BLE001
        print(f"✗ Cannot reach provider: {e}")
        print("Fix: start Ollama (`ollama serve`, pull a model) or set provider.base_url/api_key in config.yaml.")
        return 1


async def _models(config: dict) -> int:
    p = config.get("provider", {})
    client = LLMClient(p.get("base_url", ""), p.get("api_key", ""), p.get("model", ""))
    try:
        for m in await client.list_models():
            print(m)
        return 0
    except Exception as e:  # noqa: BLE001
        print(f"Cannot list models: {e}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    cfg = ensure_defaults()
    cwd = os.getcwd()
    # `forge run ...` / `forge doctor` / `forge models` are matched manually
    # BEFORE argparse sees them, so free-form prompts ("fix the tests") work.
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("--version", "-V", "version"):
        print(f"Forge {__version__}")
        return 0
    if argv and argv[0] in ("--help", "-h", "help"):
        print(__doc__)
        return 0
    # strip --yes / -c flags anywhere before the subcommand word
    yes = "--yes" in argv
    cont = ("-c" in argv) or ("--continue" in argv)
    argv = [a for a in argv if a not in ("--yes", "-c", "--continue")]
    if argv and argv[0] in ("run", "doctor", "models"):
        cmd_word = argv[0]
        rest = argv[1:]
        if cmd_word == "doctor":
            return asyncio.run(_doctor(cfg))
        if cmd_word == "models":
            return asyncio.run(_models(cfg))
        prompt = " ".join(rest).strip()
        if not prompt:
            print('Usage: forge run "your task"', file=sys.stderr)
            return 2
        return asyncio.run(_run_headless(cfg, cwd, prompt, yes=yes, continue_last=cont))

    # bare prompt -> TUI
    from .tui import run_tui

    run_tui(cfg, cwd, continue_last=cont)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
