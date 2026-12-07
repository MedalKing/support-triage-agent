"""The OpenAI-compatible provider (OpenAI API and Azure OpenAI), against a mocked HTTP API."""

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


def completion(content=None, tool_calls=None, finish="tool_calls", model="gpt-5-mini-2025-08-07",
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


def test_openai_request_tool_calls_usage_and_history():
    http, seen = recording(completion(content="Looking it up.", tool_calls=[call("get_order", {"order_id": "SO-5001"})]))
    p = OpenAIProvider("gpt-5-mini", openai_endpoint(api_key="sk-test"), http=http)
    p.start("sys", "ticket", TOOLS)
    turn = p.step()

    req = seen[0]
    body = json.loads(req.content)
    assert str(req.url) == "https://api.openai.com/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-test"
    assert body["model"] == "gpt-5-mini" and body["max_completion_tokens"] == 16000
    assert "reasoning_effort" not in body  # only sent when set
    assert body["messages"][:2] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "ticket"}]
    assert "strict" not in body["tools"][0]["function"] and body["tools"][1]["function"]["strict"] is True

    assert turn.text == "Looking it up."
    assert turn.tool_calls[0].id == "call_1" and turn.tool_calls[0].arguments == {"order_id": "SO-5001"}
    # Cached input is counted apart from uncached input, under the model the API reports.
    u = p.usage[0]
    assert (u.model, u.input_tokens, u.cache_read_tokens, u.output_tokens) == ("gpt-5-mini-2025-08-07", 176, 1024, 80)

    p.add_tool_results([ToolResult(turn.tool_calls[0], '{"id": "SO-5001"}')])
    assistant, tool = p.messages[-2:]
    assert assistant == {"role": "assistant", "content": "Looking it up.",
                         "tool_calls": [call("get_order", {"order_id": "SO-5001"})]}
    assert tool == {"role": "tool", "tool_call_id": "call_1", "content": '{"id": "SO-5001"}'}


def test_azure_v1_api_uses_the_api_key_header_and_the_deployment_as_model():
    http, seen = recording(completion(content="ok", finish="stop"))
    endpoint = azure_endpoint("triage-fast", endpoint="https://res.openai.azure.com/", api_key="az-key")
    p = OpenAIProvider("triage-fast", endpoint, "azure", http=http)
    p.start("sys", "ticket", TOOLS)
    p.step()
    req = seen[0]
    assert str(req.url) == "https://res.openai.azure.com/openai/v1/chat/completions"
    assert req.headers["api-key"] == "az-key" and "authorization" not in req.headers
    assert json.loads(req.content)["model"] == "triage-fast"
    assert p.name == "azure:triage-fast"


def test_azure_endpoint_given_with_the_v1_path_is_not_doubled():
    e = azure_endpoint("d", endpoint="https://res.openai.azure.com/openai/v1/", api_key="k")
    assert e.url == "https://res.openai.azure.com/openai/v1/chat/completions"


def test_azure_with_an_api_version_uses_the_deployments_path():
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
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-5-mini")
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "low")
    p = make_provider("azure")
    assert p.name == "azure:gpt-5-mini" and p.effort == "low"
    monkeypatch.setenv("OPENAI_API_KEY", "sk")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:8080/v1/")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-5")
    p = make_provider("openai")
    assert p.name == "openai:gpt-5" and p.endpoint.url == "http://localhost:8080/v1/chat/completions"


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


def test_reasoning_effort_is_sent_when_set():
    http, seen = recording(completion(content="ok", finish="stop"))
    p = OpenAIProvider("gpt-5", openai_endpoint(api_key="k"), effort="medium", http=http)
    p.start("sys", "ticket", TOOLS)
    p.step()
    assert json.loads(seen[0].content)["reasoning_effort"] == "medium"


@pytest.mark.parametrize("response, message", [
    (completion(content="...", finish="length"), "max_completion_tokens"),
    (completion(content=None, finish="content_filter"), "content filter"),
    (completion(content=None, finish="stop", refusal="I can't help with that."), "declined"),
    (httpx.Response(400, json={"error": {"message": "Unsupported parameter: 'x'", "code": "bad"}}),
     "OpenAI API error 400: Unsupported parameter"),
    (httpx.Response(200, text="not json"), "Unexpected response"),
])
def test_failures_become_provider_errors(response, message):
    http, _ = recording(response)
    p = OpenAIProvider("gpt-5", openai_endpoint(api_key="k"), http=http)
    p.start("sys", "ticket", TOOLS)
    with pytest.raises(ProviderError, match=message):
        p.step()
    assert len(p.messages) == 2  # nothing half-finished goes into the history


def test_rate_limits_are_retried(monkeypatch):
    monkeypatch.setattr(providers.time, "sleep", lambda s: None)
    http, seen = recording(httpx.Response(429, headers={"retry-after": "1"}, json={"error": {"message": "slow down"}}),
                           completion(content="ok", finish="stop"))
    p = OpenAIProvider("gpt-5", openai_endpoint(api_key="k"), http=http)
    p.start("sys", "ticket", TOOLS)
    assert p.step().text == "ok" and len(seen) == 2


def test_an_exhausted_balance_is_not_retried(monkeypatch):
    monkeypatch.setattr(providers.time, "sleep", lambda s: None)
    out = httpx.Response(429, json={"error": {"message": "You have no credits remaining.", "type": "insufficient_quota"}})
    http, seen = recording(out, completion(content="ok", finish="stop"))
    p = OpenAIProvider("gpt-5", openai_endpoint(api_key="k"), http=http)
    p.start("sys", "ticket", TOOLS)
    with pytest.raises(ProviderError, match="429: You have no credits remaining"):
        p.step()
    assert len(seen) == 1


def test_unparseable_arguments_reach_the_agent_loop_instead_of_crashing():
    bad = {"id": "call_9", "type": "function", "function": {"name": "get_order", "arguments": "{not json"}}
    http, _ = recording(completion(tool_calls=[bad]))
    p = OpenAIProvider("gpt-5", openai_endpoint(api_key="k"), http=http)
    p.start("sys", "ticket", TOOLS)
    assert p.step().tool_calls[0].arguments == {"_unparsed": "{not json"}


def test_dated_snapshots_are_priced_like_the_model():
    u = CallUsage("gpt-5-mini-2025-08-07", input_tokens=1_000_000, output_tokens=1_000_000,
                  cache_read_tokens=1_000_000)
    assert u.cost_usd() == pytest.approx(0.25 + 2.00 + 0.025)
    assert CallUsage("azure:some-unknown-model", 10, 10).cost_usd() is None


def test_auto_azure_escalates_from_the_fast_to_the_strong_deployment(monkeypatch):
    """A whole triage through the real agent loop and MCP server, with Azure mocked over HTTP.
    The fast deployment answers with medium confidence, so the strong one redoes the ticket."""
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://res.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    monkeypatch.setenv("AZURE_OPENAI_FAST_DEPLOYMENT", "fast")
    monkeypatch.setenv("AZURE_OPENAI_STRONG_DEPLOYMENT", "strong")
    steps = {"fast": 0, "strong": 0}
    models = {"fast": "gpt-5-mini-2025-08-07", "strong": "gpt-5-2025-08-07"}

    def handler(request: httpx.Request) -> httpx.Response:
        deployment = json.loads(request.content)["model"]
        steps[deployment] += 1
        if steps[deployment] == 1:
            return httpx.Response(200, json=completion(tool_calls=[call("get_order", {"order_id": "SO-5001"})],
                                                       model=models[deployment]))
        confidence = "medium" if deployment == "fast" else "high"
        return httpx.Response(200, json=completion(tool_calls=[call("submit_proposal", proposal(confidence=confidence),
                                                                    id="call_2")], model=models[deployment]))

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
