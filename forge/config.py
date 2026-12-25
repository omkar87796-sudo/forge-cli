"""Forge configuration: ~/.config/forge/config.yaml (or $FORGE_HOME/config.yaml)."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

DEFAULTS = {
    "provider": {
        "backend": "openai_compatible",   # "openai_compatible" | "anthropic"
        "base_url": "http://localhost:11434/v1",
        "api_key": "",
        "model": "",
        "temperature": 0.2,
        "timeout": 120,
    },
    "agent": {
        "max_turns": 25,
        "max_budget_usd": 0.0,      # 0 = unlimited
        "price_in_per_1m": 0.0,     # USD per 1M input tokens (for cost display)
        "price_out_per_1m": 0.0,
        "confirm_edits": True,
        "confirm_bash": True,
        "auto_approve_reads": True,
    },
    "ui": {"theme": "forge"},
    "models": {},  # name -> {backend, base_url, model, api_key?}
    "mcp_servers": {},  # name -> {command, args, env, cwd}
    "lsp_servers": {},  # name -> {command, args}
}


def forge_home() -> Path:
    p = os.environ.get("FORGE_HOME")
    if p:
        return Path(p).expanduser()
    return Path.home() / ".config" / "forge"


def config_path() -> Path:
    return forge_home() / "config.yaml"


def load() -> dict:
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    path = config_path()
    if path.exists():
        try:
            data = yaml.safe_load(path.read_text()) or {}
            _merge(cfg, data)
        except Exception:
            pass
    # env overrides (convenient + keeps keys out of files)
    env_key = (
        os.environ.get("FORGE_API_KEY")
        or os.environ.get("OPENROUTER_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or os.environ.get("ANTHROPIC_API_KEY")
    )
    if env_key and not cfg["provider"].get("api_key"):
        cfg["provider"]["api_key"] = env_key
    if os.environ.get("FORGE_BACKEND"):
        cfg["provider"]["backend"] = os.environ["FORGE_BACKEND"]
    if os.environ.get("FORGE_BASE_URL"):
        cfg["provider"]["base_url"] = os.environ["FORGE_BASE_URL"]
    if os.environ.get("FORGE_MODEL"):
        cfg["provider"]["model"] = os.environ["FORGE_MODEL"]
    return cfg


def _merge(dst: dict, src: dict) -> None:
    for k, v in (src or {}).items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


def save(cfg: dict) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, sort_keys=False))


def ensure_defaults() -> dict:
    cfg = load()
    if not config_path().exists():
        save(cfg)
    return cfg
