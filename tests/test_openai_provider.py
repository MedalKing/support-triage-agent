"""The OpenAI-compatible provider (OpenAI API and Azure OpenAI), against a mocked HTTP API.

The Responses API is the default; Chat Completions is kept for Azure's api-version path and for
servers that only speak that.
"""

import json

import anyio
import httpx
import pytest

from support_agent import providers
from support_agent.agent import load_tickets
from support_agent.erp import ERP
from support_agent.escalation import auto_label, run_triage
from support_agent.providers import (OpenAIProvider, ProviderError, ToolResult, ToolSpec, azure_endpoint,
                                     make_provider, openai_endpoint)
from support_agent.usage import CallUsage

from test_agent import proposal

TOOLS = [ToolSpec("get_order", "Get an order", {"type": "object", "properties": {"order_id": {"type": "string"}}}),
         ToolSpec("submit_proposal", "Submit", {"type": "object", "properties": {}}, strict=True)]
TICKETS = {t["id"]: t for t in load_tickets()}
REASONING = {"id": "rs_1", "type": "reasoning", "summary": [], "encrypted_content": "gAAAA..."}


# --- Responses API -------------------------------------------------------------------------

def fn_call(name, args, call_id="call_1"):
    return {"id": f"fc_{call_id}", "type": "function_call", "call_id": call_id, "name": name,
            "arguments": json.dumps(args), "status": "completed"}


def text(t):
    return {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": t, "annotations": []}]}


def response(*output, model="gpt-6-luna", status="completed", incomplete=None,
             prompt=1200, cached=1024, out_tokens=80):
    return {"object": "response", "model": model, "status": status, "incomplete_details": incomplete,
            "output": list(output),
            "usage": {"input_tokens": prompt, "output_tokens": out_tokens,
                      "input_tokens_details": {"cached_tokens": cached}}}


# --- Chat Completions ----------------------------------------------------------------------

def completion(content=None, tool_calls=None, finish="tool_calls", model="gpt-4.1-mini-2025-04-14",
               prompt=1200, cached=1024, completion_tokens=80, **message):
    return {"model": model,
            "choices": [{"finish_reason": finish,
                         "message": {"role": "assistant", "content": content, "refusal": None,
                                     **({"tool_calls": tool_calls} if tool_calls else {}), **message}}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion_tokens,
                      "prompt_tokens_details": {"cached_tokens": cached}}}


def call(name, args, id="call_1"):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def recording(*responses):
    """An HTTP client that answers with the given responses in turn and keeps the requests."""
    seen, queue = [], list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        r = queue.pop(0)
        return r if isinstance(r, httpx.Response) else httpx.Response(200, json=r)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def test_responses_request_tool_calls_usage_and_history():
    http, seen = recording(response(REASONING, text("Looking it up."), fn_call("get_order", {"order_id": "SO-5001"})))
    p = OpenAIProvider("gpt-6-luna", openai_endpoint(api_key="sk-test"), http=http)
    p.start("sys", "ticket", TOOLS)
    turn = p.step()

    req = seen[0]
    body = json.loads(req.content)
    assert str(req.url) == "https://api.openai.com/v1/responses"
    assert req.headers["authorization"] == "Bearer sk-test"
    assert body["model"] == "gpt-6-luna" and body["instructions"] == "sys"
    assert body["input"] == [{"role": "user", "content": "ticket"}]
    # Nothing is kept at OpenAI; the reasoning comes back encrypted for the next request.
    assert body["store"] is False and body["include"] == ["reasoning.encrypted_content"]
    assert "reasoning" not in body  # the model's own default effort unless OPENAI_REASONING_EFFORT is set
    # The Responses API makes tools strict by default, so the MCP tools say they are not.
    assert body["tools"][0] == {"type": "function", "name": "get_order", "description": "Get an order",
                                "parameters": TOOLS[0].input_schema, "strict": False}
    assert body["tools"][1]["strict"] is True

    assert turn.text == "Looking it up."
    assert turn.tool_calls[0].id == "call_1" and turn.tool_calls[0].arguments == {"order_id": "SO-5001"}
    u = p.usage[0]
    assert (u.model, u.input_tokens, u.cache_read_tokens, u.output_tokens) == ("gpt-6-luna", 176, 1024, 80)

    # The whole output, reasoning included, goes back as input, followed by the tool's result.
    p.add_tool_results([ToolResult(turn.tool_calls[0], '{"id": "SO-5001"}')])
    assert p.items[1:4] == [REASONING, text("Looking it up."), fn_call("get_order", {"order_id": "SO-5001"})]
    assert p.items[-1] == {"type": "function_call_output", "call_id": "call_1", "output": '{"id": "SO-5001"}'}
    p.add_user_message("Please finish.")
    assert p.items[-1] == {"role": "user", "content": "Please finish."}


def test_chat_completions_request_tool_calls_usage_and_history():
    http, seen = recording(completion(content="Looking it up.", tool_calls=[call("get_order", {"order_id": "SO-5001"})]))
    p = OpenAIProvider("gpt-4.1-mini", openai_endpoint(api_key="sk-test", api="chat"), http=http)
    p.start("sys", "ticket", TOOLS)
    turn = p.step()

    req = seen[0]
    body = json.loads(req.content)
    assert str(req.url) == "https://api.openai.com/v1/chat/completions"
    assert body["model"] == "gpt-4.1-mini" and body["max_completion_tokens"] == 16000
    assert body["messages"][:2] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "ticket"}]
    assert "strict" not in body["tools"][0]["function"] and body["tools"][1]["function"]["strict"] is True
    assert turn.tool_calls[0].id == "call_1" and turn.tool_calls[0].arguments == {"order_id": "SO-5001"}
    u = p.usage[0]
    assert (u.model, u.input_tokens, u.cache_read_tokens) == ("gpt-4.1-mini-2025-04-14", 176, 1024)

    p.add_tool_results([ToolResult(turn.tool_calls[0], '{"id": "SO-5001"}')])
    assert p.messages[-2] == {"role": "assistant", "content": "Looking it up.",
                              "tool_calls": [call("get_order", {"order_id": "SO-5001"})]}
    assert p.messages[-1] == {"role": "tool", "tool_call_id": "call_1", "content": '{"id": "SO-5001"}'}


def test_azure_v1_api_uses_the_api_key_header_and_the_deployment_as_model():
    http, seen = recording(response(text("ok")))
    endpoint = azure_endpoint("triage-fast", endpoint="https://res.openai.azure.com/", api_key="az-key")
    p = OpenAIProvider("triage-fast", endpoint, "azure", http=http)
    p.start("sys", "ticket", TOOLS)
    p.step()
    req = seen[0]
    assert str(req.url) == "https://res.openai.azure.com/openai/v1/responses"
    assert req.headers["api-key"] == "az-key" and "authorization" not in req.headers
    assert json.loads(req.content)["model"] == "triage-fast"
    assert p.name == "azure:triage-fast"


def test_azure_endpoint_given_with_the_v1_path_is_not_doubled():
    e = azure_endpoint("d", endpoint="https://res.openai.azure.com/openai/v1/", api_key="k")
    assert e.url == "https://res.openai.azure.com/openai/v1/responses"


def test_azure_with_an_api_version_uses_chat_completions_on_the_deployments_path():
    http, seen = recording(completion(content="ok", finish="stop"))
    endpoint = azure_endpoint("triage-fast", endpoint="https://res.openai.azure.com", api_key="k",
                              api_version="2024-10-21")
    p = OpenAIProvider("triage-fast", endpoint, "azure", http=http)
    p.start("sys", "ticket", TOOLS)
    p.step()
    assert str(seen[0].url) == ("https://res.openai.azure.com/openai/deployments/triage-fast/chat/completions"
                                "?api-version=2024-10-21")
    assert "model" not in json.loads(seen[0].content)


def test_configuration_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://res.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1-mini")
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "low")
    p = make_provider("azure")
    assert p.name == "azure:gpt-4.1-mini" and p.effort == "low" and p.endpoint.api == "responses"
    monkeypatch.setenv("OPENAI_API_KEY", "sk")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:8080/v1/")
    monkeypatch.setenv("OPENAI_MODEL", "my-model")
    monkeypatch.setenv("OPENAI_API", "chat")
    p = make_provider("openai")
    assert p.name == "openai:my-model" and p.endpoint.url == "http://localhost:8080/v1/chat/completions"
    monkeypatch.setenv("OPENAI_API", "completions")
    with pytest.raises(ProviderError, match="OPENAI_API"):
        make_provider("openai")


def test_missing_settings_give_a_clear_error(monkeypatch):
    for var in ("OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_DEPLOYMENT",
                "AZURE_OPENAI_FAST_DEPLOYMENT", "AZURE_OPENAI_STRONG_DEPLOYMENT"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ProviderError, match="OPENAI_API_KEY"):
        make_provider("openai")
    with pytest.raises(ProviderError, match="AZURE_OPENAI_DEPLOYMENT"):
        make_provider("azure")
    with pytest.raises(ProviderError, match="AZURE_OPENAI_FAST_DEPLOYMENT"):
        auto_label("auto-azure")


@pytest.mark.parametrize("api, field, expected", [
    ("responses", "reasoning", {"effort": "medium"}),
    ("chat", "reasoning_effort", "medium"),
])
def test_reasoning_effort_is_sent_when_set(api, field, expected):
    reply = response(text("ok")) if api == "responses" else completion(content="ok", finish="stop")
    http, seen = recording(reply)
    p = OpenAIProvider("gpt-6.2-sol", openai_endpoint(api_key="k", api=api), effort="medium", http=http)
    p.start("sys", "ticket", TOOLS)
    p.step()
    assert json.loads(seen[0].content)[field] == expected


@pytest.mark.parametrize("api, reply, message", [
    ("responses", response(text("..."), status="incomplete", incomplete={"reason": "max_output_tokens"}),
     "incomplete \\(max_output_tokens\\)"),
    ("responses", response(status="incomplete", incomplete={"reason": "content_filter"}), "content filter"),
    ("responses", response({"id": "msg_1", "type": "message", "role": "assistant",
                            "content": [{"type": "refusal", "refusal": "I can't help with that."}]}), "declined"),
    ("responses", {"object": "response"}, "Unexpected response"),
    ("chat", completion(content="...", finish="length"), "max_completion_tokens"),
    ("chat", completion(content=None, finish="content_filter"), "content filter"),
    ("chat", completion(content=None, finish="stop", refusal="I can't help with that."), "declined"),
    ("chat", httpx.Response(200, text="not json"), "Unexpected response"),
    ("responses", httpx.Response(400, json={"error": {"message": "Unsupported parameter: 'x'", "code": "bad"}}),
     "OpenAI API error 400: Unsupported parameter"),
])
def test_failures_become_provider_errors(api, reply, message):
    http, _ = recording(reply)
    p = OpenAIProvider("gpt-6-luna", openai_endpoint(api_key="k", api=api), http=http)
    p.start("sys", "ticket", TOOLS)
    with pytest.raises(ProviderError, match=message):
        p.step()
    # Nothing half-finished goes into the history.
    assert len(p.items if api == "responses" else p.messages) == (1 if api == "responses" else 2)


def test_rate_limits_are_retried(monkeypatch):
    monkeypatch.setattr(providers.time, "sleep", lambda s: None)
    http, seen = recording(httpx.Response(429, headers={"retry-after": "1"}, json={"error": {"message": "slow down"}}),
                           response(text("ok")))
    p = OpenAIProvider("gpt-6-luna", openai_endpoint(api_key="k"), http=http)
    p.start("sys", "ticket", TOOLS)
    assert p.step().text == "ok" and len(seen) == 2


def test_an_exhausted_balance_is_not_retried(monkeypatch):
    monkeypatch.setattr(providers.time, "sleep", lambda s: None)
    out = httpx.Response(429, json={"error": {"message": "You have no credits remaining.", "type": "insufficient_quota"}})
    http, seen = recording(out, response(text("ok")))
    p = OpenAIProvider("gpt-6-luna", openai_endpoint(api_key="k"), http=http)
    p.start("sys", "ticket", TOOLS)
    with pytest.raises(ProviderError, match="429: You have no credits remaining"):
        p.step()
    assert len(seen) == 1


@pytest.mark.parametrize("api", ["responses", "chat"])
def test_unparseable_arguments_reach_the_agent_loop_instead_of_crashing(api):
    if api == "responses":
        reply = response({"type": "function_call", "call_id": "call_9", "name": "get_order", "arguments": "{not json"})
    else:
        reply = completion(tool_calls=[{"id": "call_9", "type": "function",
                                        "function": {"name": "get_order", "arguments": "{not json"}}])
    http, _ = recording(reply)
    p = OpenAIProvider("gpt-6-luna", openai_endpoint(api_key="k", api=api), http=http)
    p.start("sys", "ticket", TOOLS)
    assert p.step().tool_calls[0].arguments == {"_unparsed": "{not json"}


def test_dated_snapshots_are_priced_like_the_model():
    u = CallUsage("gpt-4.1-mini-2025-04-14", input_tokens=1_000_000, output_tokens=1_000_000,
                  cache_read_tokens=1_000_000)
    assert u.cost_usd() == pytest.approx(0.40 + 1.60 + 0.10)
    assert CallUsage("gpt-6-luna", 1_000_000, 0).cost_usd() == pytest.approx(0.10)
    assert CallUsage("azure:some-unknown-model", 10, 10).cost_usd() is None


def test_auto_azure_escalates_from_the_fast_to_the_strong_deployment(monkeypatch):
    """A whole triage through the real agent loop and MCP server, with Azure mocked over HTTP.
    The fast deployment answers with medium confidence, so the strong one redoes the ticket."""
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://res.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    monkeypatch.setenv("AZURE_OPENAI_FAST_DEPLOYMENT", "fast")
    monkeypatch.setenv("AZURE_OPENAI_STRONG_DEPLOYMENT", "strong")
    steps = {"fast": 0, "strong": 0}
    models = {"fast": "gpt-6-luna", "strong": "gpt-6.2-sol"}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        deployment = body["model"]
        steps[deployment] += 1
        if steps[deployment] == 1:
            return httpx.Response(200, json=response(REASONING, fn_call("get_order", {"order_id": "SO-5001"}),
                                                     model=models[deployment]))
        # The second request carries the reasoning and the tool's result back.
        assert body["input"][1] == REASONING and body["input"][-1]["type"] == "function_call_output"
        confidence = "medium" if deployment == "fast" else "high"
        return httpx.Response(200, json=response(fn_call("submit_proposal", proposal(confidence=confidence), "call_2"),
                                                 model=models[deployment]))

    http = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(providers, "_shared_http_client", lambda: http)
    result = anyio.run(lambda: run_triage(TICKETS["T-1001"], ERP(), "auto-azure"))

    assert result.proposal.confidence == "high" and result.provider == "azure:strong"
    assert result.escalation == {"from": "azure:fast", "to": "azure:strong",
                                 "reasons": ["the model's confidence was medium"]}
    assert steps == {"fast": 2, "strong": 2}
    # Both attempts count for the cost, each at its own model's price.
    assert [u["model"] for u in result.usage] == [models["fast"]] * 2 + [models["strong"]] * 2
    assert all(CallUsage(**u).cost_usd() for u in result.usage)
    assert auto_label("auto-azure") == "auto-azure:fast->strong"
