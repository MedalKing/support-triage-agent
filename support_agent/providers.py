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
from typing import Any, Literal, Protocol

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
OpenAIApi = Literal["responses", "chat"]


@dataclass
class OpenAIEndpoint:
    """Where requests go, how they authenticate, and which of the two APIs they use.

    `responses` is the Responses API, which OpenAI's reasoning models need for function tools
    (with Chat Completions they only take tools with reasoning turned off). `chat` is Chat
    Completions, for Azure's older api-version path and other servers that speak only that.
    """
    base: str
    headers: dict[str, str]
    api: OpenAIApi = "responses"
    params: dict[str, str] = field(default_factory=dict)
    send_model: bool = True  # Azure's deployments path names the model in the URL instead

    @property
    def url(self) -> str:
        return f"{self.base}/{'responses' if self.api == 'responses' else 'chat/completions'}"


def _api_setting(api: str | None) -> OpenAIApi:
    value = (api or os.environ.get("OPENAI_API") or "responses").lower()
    if value not in ("responses", "chat"):
        raise ProviderError(f"OPENAI_API must be 'responses' or 'chat', not {value!r}")
    return value  # type: ignore[return-value]


def openai_endpoint(base_url: str | None = None, api_key: str | None = None,
                    api: str | None = None) -> OpenAIEndpoint:
    """The OpenAI API, or another server that speaks it (OPENAI_BASE_URL; OPENAI_API=chat for one
    that has only Chat Completions)."""
    base = (base_url or os.environ.get("OPENAI_BASE_URL") or OPENAI_BASE_URL).rstrip("/")
    key = api_key or os.environ.get("OPENAI_API_KEY")
    if not key:
        raise ProviderError("Set OPENAI_API_KEY to use the OpenAI provider.")
    return OpenAIEndpoint(base, {"Authorization": f"Bearer {key}"}, _api_setting(api))


def azure_endpoint(deployment: str, endpoint: str | None = None, api_key: str | None = None,
                   api_version: str | None = None, api: str | None = None) -> OpenAIEndpoint:
    """Azure OpenAI. Without an API version this is the v1 API ({endpoint}/openai/v1), where the
    deployment name goes in the request body like a model name. With AZURE_OPENAI_API_VERSION it
    is the older {endpoint}/openai/deployments/{deployment}?api-version=... path, which this
    client uses with Chat Completions only."""
    base = (endpoint or os.environ.get("AZURE_OPENAI_ENDPOINT") or "").rstrip("/")
    key = api_key or os.environ.get("AZURE_OPENAI_API_KEY")
    if not base or not key:
        raise ProviderError("Set AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY to use Azure OpenAI.")
    if base.endswith("/openai/v1"):  # the endpoint was given with the v1 path already
        base = base[: -len("/openai/v1")]
    version = api_version or os.environ.get("AZURE_OPENAI_API_VERSION")
    headers = {"api-key": key}
    if version:
        return OpenAIEndpoint(f"{base}/openai/deployments/{deployment}", headers, "chat",
                              {"api-version": version}, send_model=False)
    return OpenAIEndpoint(f"{base}/openai/v1", headers, _api_setting(api))


class OpenAIProvider:
    """OpenAI models on the OpenAI API or on Azure OpenAI, through the Responses API (default)
    or Chat Completions.

    Both platforms speak the same request and response format; only the URL and the auth header
    differ (see openai_endpoint and azure_endpoint). On Azure, `model` is the deployment name.
    Prompt caching is automatic on both, so there is nothing to turn on; cached input is counted.
    With the Responses API nothing is stored on the provider's side (store=false): the
    conversation, including the model's encrypted reasoning, is sent back with each request.
    """

    def __init__(self, model: str, endpoint: OpenAIEndpoint, label: str = "openai",
                 effort: str | None = None, http: httpx.Client | None = None, retries: int = 2) -> None:
        self.model = model
        self.endpoint = endpoint
        self.name = f"{label}:{model}"
        # Sent only when set: models without reasoning refuse it, the others have their own default.
        self.effort = effort if effort is not None else os.environ.get("OPENAI_REASONING_EFFORT") or None
        self.http = http or _shared_http_client()
        self.retries = retries
        self.usage: list[CallUsage] = []

    def start(self, system: str, user: str, tools: list[ToolSpec]) -> None:
        # Strict mode (structured outputs) needs every property required and no extra ones,
        # which submit_proposal's hand-written schema already is. The MCP tools are not strict;
        # the Responses API makes tools strict unless told otherwise, so it is always stated.
        if self.endpoint.api == "responses":
            self.system = system
            self.tools = [{"type": "function", "name": t.name, "description": t.description,
                           "parameters": t.input_schema, "strict": t.strict} for t in tools]
            self.items: list[dict[str, Any]] = [{"role": "user", "content": user}]
        else:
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

    def _send(self, body: dict[str, Any]) -> tuple[dict[str, Any], float]:
        started = time.perf_counter()
        r = self._post({**({"model": self.model} if self.endpoint.send_model else {}), **body})
        if r.status_code >= 400:
            raise ProviderError(f"OpenAI API error {r.status_code}: {_error_message(r)}")
        try:
            data = r.json()
            if not isinstance(data, dict):
                raise TypeError
        except (ValueError, TypeError) as e:
            raise ProviderError(f"Unexpected response from the OpenAI API: {r.text[:200]}") from e
        return data, round(time.perf_counter() - started, 3)

    def _record(self, data: dict[str, Any], prompt: int, output: int, cached: int, seconds: float) -> None:
        self.usage.append(CallUsage(data.get("model") or self.model, prompt - cached, output, 0, cached, seconds))

    def step(self) -> Turn:
        return self._step_responses() if self.endpoint.api == "responses" else self._step_chat()

    def _step_responses(self) -> Turn:
        data, seconds = self._send({
            "instructions": self.system,
            "input": self.items,
            "tools": self.tools,
            "max_output_tokens": 16000,
            "store": False,
            # Without storage, the model's reasoning comes back encrypted and is sent with the
            # next request, so it keeps its train of thought across tool calls.
            "include": ["reasoning.encrypted_content"],
            **({"reasoning": {"effort": self.effort}} if self.effort else {}),
        })
        try:
            output = data["output"]
            text, calls, refused = "", [], False
            for item in output:
                if item["type"] == "message":
                    for part in item.get("content") or []:
                        if part.get("type") == "output_text":
                            text += part.get("text") or ""
                        elif part.get("type") == "refusal":
                            refused = True
                elif item["type"] == "function_call":
                    calls.append(_tool_call(item["call_id"], item["name"], item.get("arguments")))
        except (KeyError, TypeError, AttributeError) as e:
            raise ProviderError(f"Unexpected response from the OpenAI API: {str(data)[:200]}") from e

        u = data.get("usage") or {}
        self._record(data, u.get("input_tokens") or 0, u.get("output_tokens") or 0,
                     (u.get("input_tokens_details") or {}).get("cached_tokens") or 0, seconds)
        reason = (data.get("incomplete_details") or {}).get("reason")
        if refused:
            raise ProviderError("The model declined this request.")
        if reason == "content_filter":
            raise ProviderError("The response was stopped by the content filter.")
        if data.get("status") == "incomplete":
            raise ProviderError(f"The response was incomplete ({reason or 'no reason given'}).")
        # The output items (reasoning, text, calls) go back as input, so the next request is valid.
        self.items.extend(output)
        return Turn(text=text, tool_calls=calls)

    def _step_chat(self) -> Turn:
        data, seconds = self._send({
            "messages": self.messages,
            "tools": self.tools,
            "max_completion_tokens": 16000,
            **({"reasoning_effort": self.effort} if self.effort else {}),
        })
        try:
            choice = data["choices"][0]
            message = choice["message"]
            finish = choice.get("finish_reason")
            calls = [_tool_call(tc["id"], tc["function"]["name"], tc["function"].get("arguments"))
                     for tc in message.get("tool_calls") or []]
            text = message.get("content") or ""
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise ProviderError(f"Unexpected response from the OpenAI API: {str(data)[:200]}") from e

        u = data.get("usage") or {}
        self._record(data, u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0,
                     (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0, seconds)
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

    def add_tool_results(self, results: list[ToolResult]) -> None:
        # Neither API has an error flag on a tool result; the text says what went wrong.
        for r in results:
            if self.endpoint.api == "responses":
                self.items.append({"type": "function_call_output", "call_id": r.call.id, "output": r.content})
            else:
                self.messages.append({"role": "tool", "tool_call_id": r.call.id, "content": r.content})

    def add_user_message(self, text: str) -> None:
        target = self.items if self.endpoint.api == "responses" else self.messages
        target.append({"role": "user", "content": text})


def _tool_call(call_id: str, name: str, arguments: str | None) -> ToolCall:
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        args = {"_unparsed": arguments}
    if not isinstance(args, dict):
        args = {"_unparsed": args}
    return ToolCall(id=call_id, name=str(name), arguments=args)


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
