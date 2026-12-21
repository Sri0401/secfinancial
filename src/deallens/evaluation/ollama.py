"""A minimal client for a local Ollama server (https://ollama.com), used to run open LLMs free.

Only the two endpoints DealLens needs: listing installed models and a chat call whose reply must
match a JSON schema (Ollama's structured outputs).
"""

from __future__ import annotations

import json
from typing import Any

import httpx

DEFAULT_URL = "http://localhost:11434"


class OllamaError(RuntimeError):
    pass


class OllamaClient:
    def __init__(
        self,
        base_url: str = DEFAULT_URL,
        timeout: float = 600.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(base_url=base_url, timeout=timeout, transport=transport)

    def __enter__(self) -> OllamaClient:
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.ConnectError as exc:
            raise OllamaError(
                f"no Ollama server at {self._http.base_url}: install Ollama and start it"
            ) from exc
        if response.status_code != 200:
            raise OllamaError(f"Ollama {path} returned {response.status_code}: {response.text}")
        return response.json()

    def version(self) -> str:
        return str(self._request("GET", "/api/version")["version"])

    def require_model(self, model: str) -> None:
        installed = {m["name"] for m in self._request("GET", "/api/tags")["models"]}
        if model not in installed:
            raise OllamaError(f"model {model!r} is not installed: run `ollama pull {model}`")

    def chat_json(
        self,
        model: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One chat turn whose reply is constrained to `schema`. Returns the parsed reply."""
        body = self._request(
            "POST",
            "/api/chat",
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "format": schema,
                "stream": False,
                "options": options or {},
            },
        )
        content = body["message"]["content"]
        try:
            reply = json.loads(content)
        except json.JSONDecodeError as exc:
            raise OllamaError(f"{model} replied with invalid JSON: {content[:200]!r}") from exc
        if not isinstance(reply, dict):
            raise OllamaError(f"{model} replied with {type(reply).__name__}, not an object")
        return reply
