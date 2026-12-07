"""Model providers behind one small interface, so the same agent loop runs on Claude, on
OpenAI models (the OpenAI API or Azure OpenAI) or on a local model via Ollama.

Each provider keeps the conversation in its own wire format; the agent loop only sees
`Turn`, `ToolCall` and `ToolResult`.
"""

from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Protocol

import anthropic
import httpx

from .usage import CallUsage


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    strict: bool = False


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ToolResult:
    call: ToolCall
    content: str
    is_error: bool = False


@dataclass
class Turn:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)


class ProviderError(RuntimeError):
    pass


class Provider(Protocol):
    name: str

    def start(self, system: str, user: str, tools: list[ToolSpec]) -> None: ...
    def step(self) -> Turn: ...
    def add_tool_results(self, results: list[ToolResult]) -> None: ...
    def add_user_message(self, text: str) -> None: ...


@lru_cache(maxsize=1)
def _shared_anthropic_client() -> anthropic.Anthropic:
    """One client per process. With workload identity federation the client swaps the
    single-use CI identity token for an access token once and reuses it, so a new client
    per ticket would try to swap the same token again and be refused."""
    return anthropic.Anthropic()


class ClaudeProvider:
    """Claude through the Messages API, with server-side refusal fallback enabled."""

    def __init__(self, model: str | None = None, effort: str | None = None,
                 client: anthropic.Anthropic | None = None, cache: bool | None = None) -> None:
        self.model = model or os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
        self.effort = effort or os.environ.get("CLAUDE_EFFORT", "medium")
        self.name = f"claude:{self.model}"
        self.client = client or _shared_anthropic_client()
        # Each step resends the whole conversation, so caching the prefix pays off within one
        # ticket already. CLAUDE_PROMPT_CACHE=0 turns it off, to measure the difference.
        self.cache = cache if cache is not None else os.environ.get("CLAUDE_PROMPT_CACHE", "1") != "0"
        self.usage: list[CallUsage] = []

    def start(self, system: str, user: str, tools: list[ToolSpec]) -> None:
        self.system = system
        self.tools = [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema,
             **({"strict": True} if t.strict else {})}
            for t in tools
        ]
        self.messages: list[dict[str, Any]] = [{"role": "user", "content": user}]

    def step(self) -> Turn:
        started = time.perf_counter()
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                system=self.system,
                tools=self.tools,
                messages=self.messages,
                output_config={"effort": self.effort},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                # Automatic caching: the breakpoint moves to the end of the conversation each step.
                **({"cache_control": {"type": "ephemeral"}} if self.cache else {}),
            )
        except anthropic.APIStatusError as e:
            raise ProviderError(f"Claude API error {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise ProviderError(f"Could not reach the Claude API: {e}") from e

        u = response.usage
        self.usage.append(CallUsage(
            response.model, u.input_tokens, u.output_tokens,
            u.cache_creation_input_tokens or 0, u.cache_read_input_tokens or 0,
            round(time.perf_counter() - started, 3)))
        if response.stop_reason == "refusal":
            raise ProviderError("The model declined this request.")
        if response.stop_reason == "max_tokens":
            raise ProviderError("The response hit max_tokens before finishing.")
        # Keep the full content (thinking and tool_use blocks) so the next request is valid.
        self.messages.append({"role": "assistant", "content": response.content})
        text = "".join(b.text for b in response.content if b.type == "text")
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in response.content if b.type == "tool_use"]
        return Turn(text=text, tool_calls=calls)

    def add_tool_results(self, results: list[ToolResult]) -> None:
        # All results for one turn go back in a single user message.
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r.call.id, "content": r.content, "is_error": r.is_error}
            for r in results
        ]})

    def add_user_message(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})


@lru_cache(maxsize=1)
def _shared_http_client() -> httpx.Client:
    """One connection pool per process instead of one client per ticket."""
    return httpx.Client(timeout=300)


class OllamaProvider:
    """A local model through Ollama's native chat API (http://localhost:11434/api/chat)."""

    def __init__(self, model: str | None = None, host: str | None = None,
                 http: httpx.Client | None = None) -> None:
        self.model = model or os.environ.get("OLLAMA_MODEL", "qwen3:8b")
        self.host = (host or os.environ.get("OLLAMA_HOST", "http://localhost:11434")).rstrip("/")
        self.name = f"ollama:{self.model}"
        self.http = http or _shared_http_client()
        self._next_id = 0

    def start(self, system: str, user: str, tools: list[ToolSpec]) -> None:
        self.tools = [
            {"type": "function", "function": {"name": t.name, "description": t.description,
                                              "parameters": t.input_schema}}
            for t in tools
        ]
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    def step(self) -> Turn:
        try:
            r = self.http.post(f"{self.host}/api/chat", json={
                "model": self.model, "messages": self.messages, "tools": self.tools, "stream": False,
            })
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise ProviderError(f"Ollama request failed: {e}") from e
        try:
            message = r.json()["message"]
            calls = [self._parse_call(tc) for tc in message.get("tool_calls") or []]
            text = message.get("content") or ""
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise ProviderError(f"Unexpected response from Ollama: {r.text[:200]}") from e
        self.messages.append(message)  # only a well-formed message goes into the history
        return Turn(text=text, tool_calls=calls)

    def _parse_call(self, tc: dict[str, Any]) -> ToolCall:
        fn = tc["function"]
        args = fn.get("arguments") or {}
        if isinstance(args, str):  # some models return a JSON string
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {"_unparsed": args}
        if not isinstance(args, dict):
            args = {"_unparsed": args}
        self._next_id += 1
        return ToolCall(id=f"call_{self._next_id}", name=str(fn["name"]), arguments=args)

    def add_tool_results(self, results: list[ToolResult]) -> None:
        for r in results:
            self.messages.append({"role": "tool", "tool_name": r.call.name, "content": r.content})

    def add_user_message(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})


OPENAI_BASE_URL = "https://api.openai.com/v1"
OPENAI_FAST_MODEL = "gpt-6-luna"
OPENAI_STRONG_MODEL = "gpt-6.2-sol"
RETRY_STATUS = {429, 500, 502, 503, 504}


@dataclass
class OpenAIEndpoint:
    """Where a Chat Completions request goes, and how it authenticates."""
    url: str
    headers: dict[str, str]
    params: dict[str, str] = field(default_factory=dict)
    send_model: bool = True  # Azure's deployments path names the model in the URL instead


def openai_endpoint(base_url: str | None = None, api_key: str | None = None) -> OpenAIEndpoint:
    """The OpenAI API, or any server that speaks its Chat Completions API (OPENAI_BASE_URL)."""
    base = (base_url or os.environ.get("OPENAI_BASE_URL") or OPENAI_BASE_URL).rstrip("/")
    key = api_key or os.environ.get("OPENAI_API_KEY")
    if not key:
        raise ProviderError("Set OPENAI_API_KEY to use the OpenAI provider.")
    return OpenAIEndpoint(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"})


def azure_endpoint(deployment: str, endpoint: str | None = None, api_key: str | None = None,
                   api_version: str | None = None) -> OpenAIEndpoint:
    """Azure OpenAI. Without an API version this is the v1 API ({endpoint}/openai/v1), where the
    deployment name goes in the request body like a model name. With AZURE_OPENAI_API_VERSION it
    is the older {endpoint}/openai/deployments/{deployment}?api-version=... path."""
    base = (endpoint or os.environ.get("AZURE_OPENAI_ENDPOINT") or "").rstrip("/")
    key = api_key or os.environ.get("AZURE_OPENAI_API_KEY")
    if not base or not key:
        raise ProviderError("Set AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY to use Azure OpenAI.")
    if base.endswith("/openai/v1"):  # the endpoint was given with the v1 path already
        base = base[: -len("/openai/v1")]
    version = api_version or os.environ.get("AZURE_OPENAI_API_VERSION")
    headers = {"api-key": key}
    if version:
        return OpenAIEndpoint(f"{base}/openai/deployments/{deployment}/chat/completions", headers,
                              {"api-version": version}, send_model=False)
    return OpenAIEndpoint(f"{base}/openai/v1/chat/completions", headers)


class OpenAIProvider:
    """OpenAI models through the Chat Completions API: on the OpenAI API or on Azure OpenAI.

    Both speak the same request and response format; only the URL and the auth header differ
    (see openai_endpoint and azure_endpoint). On Azure, `model` is the deployment name. Prompt
    caching is automatic on both, so there is nothing to turn on; cached input is counted.
    """

    def __init__(self, model: str, endpoint: OpenAIEndpoint, label: str = "openai",
                 effort: str | None = None, http: httpx.Client | None = None, retries: int = 2) -> None:
        self.model = model
        self.endpoint = endpoint
        self.name = f"{label}:{model}"
        # Only reasoning models take reasoning_effort, so it is sent only when set.
        self.effort = effort if effort is not None else os.environ.get("OPENAI_REASONING_EFFORT") or None
        self.http = http or _shared_http_client()
        self.retries = retries
        self.usage: list[CallUsage] = []

    def start(self, system: str, user: str, tools: list[ToolSpec]) -> None:
        # Strict mode (structured outputs) needs every property required and no extra ones,
        # which submit_proposal's hand-written schema already is. The MCP tools are not strict.
        self.tools = [
            {"type": "function", "function": {"name": t.name, "description": t.description,
                                              "parameters": t.input_schema,
                                              **({"strict": True} if t.strict else {})}}
            for t in tools
        ]
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    def _post(self, body: dict[str, Any]) -> httpx.Response:
        """POST with a couple of retries on rate limits and server errors, like the Anthropic SDK."""
        for attempt in range(self.retries + 1):
            try:
                r = self.http.post(self.endpoint.url, params=self.endpoint.params,
                                   headers=self.endpoint.headers, json=body)
            except httpx.HTTPError as e:
                if attempt < self.retries:
                    time.sleep(0.5 * 2 ** attempt)
                    continue
                raise ProviderError(f"Could not reach the OpenAI API: {e}") from e
            if r.status_code in RETRY_STATUS and attempt < self.retries and not _out_of_credit(r):
                try:
                    wait = float(r.headers.get("retry-after", ""))
                except ValueError:
                    wait = 0.5 * 2 ** attempt + random.random() / 4
                time.sleep(min(wait, 20))
                continue
            return r
        raise AssertionError("unreachable")

    def step(self) -> Turn:
        body: dict[str, Any] = {
            "messages": self.messages,
            "tools": self.tools,
            "max_completion_tokens": 16000,
            **({"model": self.model} if self.endpoint.send_model else {}),
            **({"reasoning_effort": self.effort} if self.effort else {}),
        }
        started = time.perf_counter()
        r = self._post(body)
        if r.status_code >= 400:
            raise ProviderError(f"OpenAI API error {r.status_code}: {_error_message(r)}")
        try:
            data = r.json()
            choice = data["choices"][0]
            message = choice["message"]
            finish = choice.get("finish_reason")
            calls = [self._parse_call(tc) for tc in message.get("tool_calls") or []]
            text = message.get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            raise ProviderError(f"Unexpected response from the OpenAI API: {r.text[:200]}") from e

        u = data.get("usage") or {}
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        self.usage.append(CallUsage(
            data.get("model") or self.model, (u.get("prompt_tokens") or 0) - cached,
            u.get("completion_tokens") or 0, 0, cached, round(time.perf_counter() - started, 3)))
        if message.get("refusal"):
            raise ProviderError("The model declined this request.")
        if finish == "content_filter":
            raise ProviderError("The response was stopped by the content filter.")
        if finish == "length":
            raise ProviderError("The response hit max_completion_tokens before finishing.")
        # Only the fields a request may carry back, so the next request is valid.
        self.messages.append({"role": "assistant", "content": message.get("content"),
                              **({"tool_calls": message["tool_calls"]} if message.get("tool_calls") else {})})
        return Turn(text=text, tool_calls=calls)

    @staticmethod
    def _parse_call(tc: dict[str, Any]) -> ToolCall:
        fn = tc["function"]
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {"_unparsed": fn.get("arguments")}
        if not isinstance(args, dict):
            args = {"_unparsed": args}
        return ToolCall(id=tc["id"], name=str(fn["name"]), arguments=args)

    def add_tool_results(self, results: list[ToolResult]) -> None:
        # Chat Completions has no error flag on a tool result; the text says what went wrong.
        for r in results:
            self.messages.append({"role": "tool", "tool_call_id": r.call.id, "content": r.content})

    def add_user_message(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})


def _out_of_credit(r: httpx.Response) -> bool:
    """A 429 for an exhausted balance or quota, which waiting won't fix (unlike a rate limit)."""
    try:
        return r.json()["error"].get("type") == "insufficient_quota"
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _error_message(r: httpx.Response) -> str:
    try:
        error = r.json()["error"]
        return str(error.get("message") or error)
    except (ValueError, KeyError, TypeError, AttributeError):
        return r.text[:200]


def openai_provider(model: str | None = None) -> OpenAIProvider:
    model = model or os.environ.get("OPENAI_MODEL", OPENAI_STRONG_MODEL)
    return OpenAIProvider(model, openai_endpoint(), "openai")


def azure_provider(deployment: str | None = None) -> OpenAIProvider:
    deployment = deployment or os.environ.get("AZURE_OPENAI_DEPLOYMENT")
    if not deployment:
        raise ProviderError("Set AZURE_OPENAI_DEPLOYMENT to the name of your Azure OpenAI deployment.")
    return OpenAIProvider(deployment, azure_endpoint(deployment), "azure")


PROVIDER_NAMES = ("auto", "claude", "ollama", "openai", "azure", "auto-openai", "auto-azure")


def make_provider(name: str | None = None) -> Provider:
    name = (name or os.environ.get("AGENT_PROVIDER", "claude")).lower()
    if name == "claude":
        return ClaudeProvider()
    if name == "ollama":
        return OllamaProvider()
    if name == "openai":
        return openai_provider()
    if name == "azure":
        return azure_provider()
    raise ValueError(f"unknown provider {name!r}; use one of {', '.join(PROVIDER_NAMES)}")
