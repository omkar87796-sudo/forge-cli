<div align="center">
  <img src="logo.svg" alt="Forge logo" width="200"/>
</div>

# Forge — your personal terminal coding agent

**Forge** is a fast, model-agnostic AI coding agent for the terminal, built in Python + Textual.
It works with **any OpenAI-compatible provider** — Ollama, LM Studio, llama.cpp, OpenRouter,
OpenAI, DeepSeek, Groq — no subscription lock-in. Bring your own key or run local models free.

Built after benchmarking Claude Code, OpenCode, Crush, and Hermes Agent — keeping their best
ideas and fixing the gaps users complain about most.

## Why Forge (vs. the others)

|  | Claude Code | OpenCode | Crush | Hermes | **Forge** |
|---|---|---|---|---|---|
| Models | Claude only | Any | Any | Any | **Any (OpenAI-compatible)** |
| License/cost | Proprietary, $20–200/mo | MIT, free | FSL (not MIT today) | MIT, free | **MIT-style, free tool; pay only your provider** |
| Session on Ctrl+C | resumes ok | **can lose session** | ok | ok | **Never loses it — autosaves every turn** |
| Undo after Bash edits | **doesn't cover Bash files** | partial | partial | partial | **Git snapshot before every change, incl. Bash-made files** |
| Per-edit diff approval | yes | **no equivalent** | yes | yes | **Yes, with unified diff modal** |
| Plan mode | yes | yes | no (users ask) | yes | **Yes (Ctrl+T / `/plan`)** |
| Switch model mid-session | Claude-only | yes | yes | yes | **Yes, context kept** |
| `@file` context expansion | yes | yes | yes | yes | **Yes** |
| Headless run mode | `-p` | `run` | limited | `chat -q` | **`forge run`** |

## Install & run

```bash
cd /home/omkar/777/forge
./venv/bin/python -m pip install -e .   # or just use the venv python directly
```

The project already has a venv at `.venv/` with textual/httpx/pyyaml. Easiest launch:

```bash
cd /home/omkar/777/forge
./.venv/bin/python -m forge            # TUI in current folder
./.venv/bin/python -m forge doctor     # check provider + list models
./.venv/bin/python -m forge run "fix the failing tests" --yes
```

Or install the `forge` command globally:

```bash
./.venv/bin/pip install -e .
forge                                  # now available everywhere
```

## Configure your model

Config lives at `~/.config/forge/config.yaml` (created on first run). Examples:

**Local Ollama (free):**
```yaml
provider:
  base_url: http://localhost:11434/v1
  model: llama3.1:8b        # whatever you pulled: `ollama pull llama3.1:8b`
  api_key: ""
```

**OpenRouter (many models, pay-per-token):**
```yaml
provider:
  base_url: https://openrouter.ai/api/v1
  model: anthropic/claude-sonnet-4
  api_key: sk-or-...
```

**LM Studio:** `base_url: http://localhost:1234/v1`, model = the loaded model id.
**llama.cpp server:** `base_url: http://localhost:8080/v1`.

Env vars override config: `FORGE_BASE_URL`, `FORGE_MODEL`, `FORGE_API_KEY`
(also reads `OPENROUTER_API_KEY` / `OPENAI_API_KEY`).

Named model profiles + mid-session switching:

```yaml
models:
  fast:
    base_url: http://localhost:11434/v1
    model: qwen2.5-coder:7b
  deep:
    base_url: https://openrouter.ai/api/v1
    model: anthropic/claude-sonnet-4
    api_key: sk-or-...
```
In the TUI: `/model fast` — context is preserved.

Safety/cost knobs (`agent:` section): `confirm_edits`, `confirm_bash`,
`auto_approve_reads`, `max_turns`, `max_budget_usd`, `price_in_per_1m`,
`price_out_per_1m` (USD per 1M tokens, for cost display).

## TUI usage

- Type a task and press Enter. `@path` in your message expands file/dir contents.
- **Ctrl+T** — toggle Plan mode (read-only; agent proposes a plan, no edits).
- **Ctrl+C** — cancel the current turn. The session is already saved; just keep typing.
- **Ctrl+L** — clear the view.
- Approval modal shows a **unified diff** before any edit — `a`/`Allow` or `d`/`Deny`.
- Slash commands: `/help` `/model` `/plan` `/build` `/undo` `/sessions` `/resume <id>` `/cost` `/clear` `/quit`
- Project memory: put rules in `AGENTS.md` (or `CLAUDE.md` / `.forge.md`) in your project root — Forge loads them every turn.

## Headless mode (scripts / CI)

```bash
forge run "add retry logic to src/api.py and update tests"        # interactive approvals
forge run "fix CI" --yes                                           # auto-approve everything
cat error.log | forge run "explain this error"                    # (stdin piping: coming with v1.1)
```

## Design notes

- `forge/llm.py` — streaming OpenAI-compatible client (SSE), tolerant of providers that
  send partial tool-call fragments.
- `forge/agent.py` — tool loop, approvals, snapshots, budget checks, plan mode.
- `forge/tools.py` — read/write/edit/bash/search/list with diff previews + danger detection.
- `forge/gitundo.py` — private-ref git snapshots; `/undo` restores even Bash-created files.
- `forge/sessions.py` — SQLite sessions, autosaved every turn (`~/.config/forge/sessions.db`).
- `forge/tui.py` — Textual app: header/chat/input/status + approval modal.

## Known v1 limits (roadmap)

- Desktop app — Forge is CLI/TUI only for now
- Undo needs a git repo in the cwd (Forge tells you if it's off)
- Model picker lists `/v1/models`; Anthropic-native API speaks a different protocol — use an OpenAI-compatible gateway (OpenRouter, LiteLLM) for Claude models

Already built: OpenAI-compatible + native Anthropic backends, MCP servers (stdio), subagents (`/swarm`), LSP integration, PTY interactive sessions, git-snapshot undo, per-edit diff approval, plan mode, persistent SQLite sessions, headless `run` mode.
