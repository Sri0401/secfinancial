"""Language models the agent can use, all behind one method: a reply that matches a JSON schema.

Set DEALLENS_LLM in the environment (see .env.example):
    ollama   an open model on this machine, free (the default)
    openai   any endpoint with the OpenAI chat API, such as an Azure OpenAI deployment
    none     no model: the tools work, asking questions does not
"""

from __future__ import annotations

import json
import os
from typing import Any, Protocol

import httpx

from deallens.evaluation.ollama import DEFAULT_URL, OllamaClient

DEFAULT_OLLAMA_MODEL = "qwen3:4b-instruct-2507-q4_K_M"


class LlmError(RuntimeError):
    pass


class ChatModel(Protocol):
    name: str

    def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any]: ...


class OllamaChat:
    def __init__(self, model: str = DEFAULT_OLLAMA_MODEL, base_url: str = DEFAULT_URL) -> None:
        self.name = model
        self._client = OllamaClient(base_url)

    def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any]:
        options = {"temperature": 0, "num_ctx": 8192}
        return self._client.chat_json(self.name, system, user, schema, options)


class OpenAiChat:
    """A model behind the OpenAI chat completions API. `base_url` ends in /v1."""

    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not base_url.startswith("https://"):
            raise LlmError("the model's URL must start with https://: it is sent an API key")
        self.name = model
        self._http = httpx.Client(
            base_url=base_url,
            # Azure OpenAI reads api-key; other providers read the bearer token.
            headers={"api-key": api_key, "Authorization": f"Bearer {api_key}"},
            timeout=120.0,
            transport=transport,
        )

    def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any]:
        body = {
            "model": self.name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "reply", "schema": schema},
            },
        }
        try:
            response = self._http.post("/chat/completions", json=body)
        except httpx.HTTPError as exc:
            raise LlmError(f"could not reach {self.name}: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise LlmError(f"{self.name} returned {response.status_code}: {response.text[:300]}")
        try:
            reply = json.loads(response.json()["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise LlmError(f"{self.name} did not reply with JSON") from exc
        if not isinstance(reply, dict):
            raise LlmError(f"{self.name} did not reply with a JSON object")
        return reply


def from_env() -> ChatModel:
    provider = os.environ.get("DEALLENS_LLM", "ollama")
    if provider == "ollama":
        return OllamaChat(os.environ.get("DEALLENS_LLM_MODEL", DEFAULT_OLLAMA_MODEL))
    if provider == "openai":
        names = ("DEALLENS_LLM_MODEL", "DEALLENS_LLM_URL", "DEALLENS_LLM_API_KEY")
        missing = [n for n in names if not os.environ.get(n)]
        if missing:
            raise LlmError(f"DEALLENS_LLM=openai also needs {', '.join(missing)}")
        model, url, key = (os.environ[n] for n in names)
        return OpenAiChat(model, url, key)
    if provider == "none":
        raise LlmError("asking questions is off: no language model is set (DEALLENS_LLM=none)")
    raise LlmError(f"unknown DEALLENS_LLM {provider!r}; use ollama, openai or none")
