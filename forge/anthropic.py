"""Anthropic-native client for Forge.

Talks to api.anthropic.com directly (no OpenRouter/LiteLLM needed) using the
Messages API. Different from OpenAI-compatible providers:

- Auth: `x-api-key` header (not Bearer)
- System prompt is a separate `system` field, not inside messages
- Tool schema uses `input_schema` instead of `parameters`
- Streaming is Anthropic's own SSE event format
"""
from __future__ import annotations

import json
from typing import AsyncIterator, Optional

import httpx


class AnthropicError(RuntimeError):
    pass


class AnthropicClient:
    def __init__(
        self,
        api_key: str = "",
        model: str = "claude-sonnet-4-20250514",
        base_url: str = "https://api.anthropic.com",
        timeout: float = 120.0,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ):
        self.api_key = api_key or ""
        self.model = model
        self.base_url = (base_url or "https://api.anthropic.com").rstrip("/")
        self.timeout = timeout
        self.temperature = temperature
        self.max_tokens = max_tokens

    def _headers(self) -> dict:
        return {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _convert_messages(messages: list[dict]) -> tuple[Optional[str], list[dict]]:
        """Split out the system message and convert roles to Anthropic format."""
        system = None
        out: list[dict] = []
        for m in messages:
            role = m.get("role", "")
            content = m.get("content", "")
            if role == "system":
                system = content if system is None else system + "\n" + content
            elif role == "assistant":
                # Could contain tool_calls — Anthropic stores those as content blocks
                # For simplicity we keep text-only; tool_calls are rebuilt from stream
                out.append({"role": "assistant", "content": content or ""})
            else:
                out.append({"role": "user", "content": content or ""})
        return system, out

    @staticmethod
    def _convert_tools(tools: Optional[list[dict]]) -> Optional[list[dict]]:
        if not tools:
            return None
        out = []
        for t in tools:
            fn = t.get("function", t)
            out.append(
                {
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
                }
            )
        return out

    async def list_models(self) -> list[str]:
        # Anthropic doesn't have a public /models list; return known defaults
        return [
            "claude-sonnet-4-20250514",
            "claude-opus-4-20250514",
            "claude-3-7-sonnet-20250219",
            "claude-3-5-sonnet-20241022",
            "claude-3-5-haiku-20241022",
        ]

    async def chat_stream(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        on_token=None,
    ) -> AsyncIterator[dict]:
        system, msgs = self._convert_messages(messages)
        anthropic_tools = self._convert_tools(tools)

        payload: dict = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": msgs,
            "stream": True,
            "temperature": self.temperature,
        }
        if system:
            payload["system"] = system
        if anthropic_tools:
            payload["tools"] = anthropic_tools
            payload["tool_choice"] = {"type": "auto"}

        tool_acc: dict[int, dict] = {}
        text_parts: list[str] = []
        usage: dict = {}

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, connect=10)) as c:
                async with c.stream(
                    "POST", f"{self.base_url}/v1/messages", headers=self._headers(), json=payload
                ) as resp:
                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode("utf-8", "replace")[:2000]
                        raise AnthropicError(
                            f"Anthropic error {resp.status_code}: {body}"
                        )
                    async for line in resp.aiter_lines():
                        line = line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        try:
                            event = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        etype = event.get("type", "")

                        if etype == "message_delta":
                            if event.get("usage"):
                                usage = event["usage"]

                        elif etype == "content_block_delta":
                            delta = event.get("delta", {})
                            if delta.get("type") == "text_delta":
                                text = delta.get("text", "")
                                if text:
                                    text_parts.append(text)
                                    if on_token:
                                        on_token(text)
                                    yield {"type": "token", "text": text}
                            elif delta.get("type") == "input_json_delta":
                                idx = event.get("index", 0)
                                cur = tool_acc.setdefault(
                                    idx, {"type": "tool_use", "id": "", "name": "", "input": {}}
                                )
                                raw = delta.get("partial_json", "")
                                cur_input = cur.get("input", {})
                                if isinstance(cur_input, str):
                                    try:
                                        cur_input = json.loads(cur_input) if cur_input.strip() else {}
                                    except json.JSONDecodeError:
                                        cur_input = {"_raw": cur_input}
                                cur_input = {**cur_input}  # copy
                                # partial_json is a string fragment; append-naively
                                cur["input"] = cur_input
                                cur["_partial"] = (cur.get("_partial") or "") + raw

                        elif etype == "content_block_start":
                            block = event.get("content_block", {})
                            if block.get("type") == "tool_use":
                                idx = event.get("index", 0)
                                tool_acc[idx] = {
                                    "type": "tool_use",
                                    "id": block.get("id", ""),
                                    "name": block.get("name", ""),
                                    "input": {},
                                    "_partial": "",
                                }

        except AnthropicError:
            raise
        except httpx.ConnectError as e:
            raise AnthropicError(
                f"Cannot connect to Anthropic at {self.base_url}. Check your internet and API key. Detail: {e}"
            ) from e
        except httpx.TimeoutException as e:
            raise AnthropicError(f"Anthropic request timed out after {self.timeout}s. Detail: {e}") from e

        calls = []
        for idx in sorted(tool_acc):
            tc = tool_acc[idx]
            raw_in = tc.get("input", {})
            if isinstance(raw_in, str):
                try:
                    args = json.loads(raw_in) if raw_in.strip() else {}
                except json.JSONDecodeError:
                    args = {"_raw": raw_in}
            else:
                args = raw_in or {}
            # try parsing any leftover partial json
            partial = tc.get("_partial", "")
            if partial:
                try:
                    args = json.loads(partial)
                except json.JSONDecodeError:
                    pass
            calls.append(
                {
                    "id": tc.get("id") or f"call_{idx}",
                    "name": tc.get("name", ""),
                    "args": args,
                }
            )
        yield {"type": "tool_calls", "calls": calls, "text": "".join(text_parts)}
        yield {"type": "done", "usage": usage}
