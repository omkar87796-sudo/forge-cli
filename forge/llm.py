"""OpenAI-compatible chat client (SSE streaming). Works with Ollama, LM Studio,
llama.cpp, OpenRouter, OpenAI, DeepSeek, Groq, Together, and any /v1 endpoint.
"""
from __future__ import annotations

import json
from typing import AsyncIterator, Optional

import httpx


class ForgeLLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, base_url: str, api_key: str = "", model: str = "", timeout: float = 120.0, temperature: float = 0.2):
        self.base_url = (base_url or "http://localhost:11434/v1").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.timeout = timeout
        self.temperature = temperature

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    async def list_models(self) -> list[str]:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(f"{self.base_url}/models", headers=self._headers())
            r.raise_for_status()
            data = r.json()
        return [m.get("id", "") for m in data.get("data", []) if m.get("id")]

    async def chat_stream(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        on_token=None,
    ) -> AsyncIterator[dict]:
        """Yield events: {"type":"token","text":s} | {"type":"tool_calls","calls":[...]} | {"type":"done","usage":{...}}"""
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "temperature": self.temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        tool_acc: dict[int, dict] = {}
        usage: dict = {}
        text_parts: list[str] = []

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, connect=10)) as c:
                async with c.stream("POST", f"{self.base_url}/chat/completions", headers=self._headers(), json=payload) as resp:
                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode("utf-8", "replace")[:2000]
                        raise ForgeLLMError(f"Provider error {resp.status_code} at {self.base_url}: {body}")
                    async for line in resp.aiter_lines():
                        line = line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        for choice in chunk.get("choices", []) or []:
                            delta = choice.get("delta") or {}
                            content = delta.get("content")
                            if content:
                                text_parts.append(content)
                                if on_token:
                                    on_token(content)
                                yield {"type": "token", "text": content}
                            for tc in delta.get("tool_calls") or []:
                                idx = tc.get("index", 0)
                                cur = tool_acc.setdefault(idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                                if tc.get("id"):
                                    cur["id"] = tc["id"]
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    cur["function"]["name"] += fn["name"]
                                if fn.get("arguments"):
                                    cur["function"]["arguments"] += fn["arguments"]
        except ForgeLLMError:
            raise
        except httpx.ConnectError as e:
            raise ForgeLLMError(
                f"Cannot connect to {self.base_url}. Is your provider running? "
                f"(Ollama: `ollama serve`, LM Studio: start its local server, llama.cpp: --api-key off + port.) Detail: {e}"
            ) from e
        except httpx.TimeoutException as e:
            raise ForgeLLMError(f"Request timed out after {self.timeout}s talking to {self.base_url}. Detail: {e}") from e

        calls = []
        for idx in sorted(tool_acc):
            tc = tool_acc[idx]
            args_raw = tc["function"].get("arguments") or "{}"
            try:
                args = json.loads(args_raw) if args_raw.strip() else {}
            except json.JSONDecodeError:
                args = {"_raw": args_raw}
            calls.append({"id": tc.get("id") or f"call_{idx}", "name": tc["function"].get("name", ""), "args": args})
        yield {"type": "tool_calls", "calls": calls, "text": "".join(text_parts)}
        yield {"type": "done", "usage": usage}
