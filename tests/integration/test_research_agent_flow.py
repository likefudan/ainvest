"""Real locked Anthropic SDK, mock Messages transport, no real network/key/account."""

import asyncio
import socket

import httpx
import pytest
from research_agent_fixtures import messages_transport
from research_tool_fixtures import fixtures

from ainvest.agents.research_agent import ResearchAgent, offline_messages_model
from ainvest.agents.tools import ResearchTools


def test_offline_sdk_does_not_use_ambient_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_WEBHOOK_SIGNING_KEY",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_PROFILE",
    ):
        monkeypatch.setenv(name, "synthetic-ambient-do-not-use")
    transport, requests = messages_transport()

    def inspect(request: httpx.Request) -> httpx.Response:
        assert "synthetic-ambient-do-not-use" not in str(request.headers)
        assert request.url.host == "api.anthropic.com"
        assert request.headers["x-api-key"] == "offline-placeholder-not-a-key"
        assert "authorization" not in request.headers
        return transport.handle_request(request)

    scope, sources = fixtures()
    with ResearchTools(scope, sources) as tools:
        result = asyncio.run(
            ResearchAgent(offline_messages_model(httpx.MockTransport(inspect))).run(tools)
        )
    assert result.status == "complete", result.error_code
    assert len(requests) == 2


def test_offline_custom_headers_fail_before_sdk_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Synthetic-Secret: do-not-read")
    transport, requests = messages_transport()
    scope, sources = fixtures()
    with ResearchTools(scope, sources) as tools:
        result = asyncio.run(ResearchAgent(offline_messages_model(transport)).run(tools))
    assert result.status == "error" and result.error_code == "OFFLINE_CONFIG_UNSAFE"
    assert not requests and result.record.requests == 0


def test_sdk_wire_policy_and_fresh_context(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: object, **kwargs: object) -> None:
        raise AssertionError("network forbidden")

    monkeypatch.setattr(socket, "create_connection", denied)
    transport, requests = messages_transport()
    model = offline_messages_model(transport)
    scope, sources = fixtures()
    with ResearchTools(scope, sources) as tools:
        result = asyncio.run(ResearchAgent(model).run(tools))
    assert result.status == "complete", result.error_code
    assert result.record.request_ids == ("req_offline_1", "req_offline_2")
    assert result.record.requests == 2
    assert result.record.input_tokens == 200
    assert len(requests) == 2
    # Adaptive-thinking blocks are replayed unchanged within the same run.
    replayed = requests[1]["messages"][1]["content"]
    assert {"type": "thinking", "thinking": "", "signature": "sig_offline_1"} in replayed
    for request in requests:
        assert request["model"] == "claude-opus-5-5"
        assert request["thinking"] == {"type": "adaptive"}
        assert request["output_config"]["effort"] == "medium"
        assert request["output_config"]["format"]["type"] == "json_schema"
        assert request["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": False}
        assert request["max_tokens"] == 4096
        for absent in ("temperature", "top_p", "top_k", "fallbacks", "speed", "container"):
            assert absent not in request
        assert "thread" not in request and "mcp_servers" not in request
        assert len(request["tools"]) == 9
        assert all("type" not in tool or tool["type"] == "custom" for tool in request["tools"])
        assert {tool["name"] for tool in request["tools"]} == {
            "quote",
            "price_book",
            "history",
            "indicators",
            "filings",
            "fundamentals",
            "news",
            "concentration",
            "buying_power",
        }
        assert all(tool["strict"] is True for tool in request["tools"])
        assert all(
            tool["input_schema"]["additionalProperties"] is False for tool in request["tools"]
        )
        assert "UNTRUSTED DATA" in str(request)
    other_scope = scope.model_copy(update={"run_id": "research_other_002"})
    with ResearchTools(other_scope, sources) as tools:
        assert asyncio.run(ResearchAgent(model).run(tools)).status == "complete"
    assert requests[2]["messages"] != requests[0]["messages"]
    assert len(requests[2]["messages"]) == 1


@pytest.mark.parametrize(
    "mode",
    [
        "invalid",
        "refusal",
        "incomplete",
        "wrong_model",
        "unknown_tool",
        "http_error",
        "rate_limit_always",
        "invalid_json",
    ],
)
def test_sdk_bad_responses_withhold_narrative(mode: str) -> None:
    transport, requests = messages_transport(mode)
    scope, sources = fixtures()
    with ResearchTools(scope, sources) as tools:
        result = asyncio.run(ResearchAgent(offline_messages_model(transport)).run(tools))
    assert result.status == "error"
    assert result.narrative is None and not result.evidence
    assert len(requests) <= 2
    if mode == "invalid_json":
        assert len(requests) == 1
    if mode in {"refusal", "invalid", "incomplete"}:
        assert result.record.requests == 2
        assert result.record.input_tokens == 200


@pytest.mark.parametrize("mode", ["rate_limit", "network"])
def test_sdk_only_single_transient_retry(mode: str) -> None:
    transport, requests = messages_transport(mode)
    scope, sources = fixtures()
    with ResearchTools(scope, sources) as tools:
        result = asyncio.run(ResearchAgent(offline_messages_model(transport)).run(tools))
    assert result.status != "error", result.error_code
    assert result.record.attempts == 2
    assert len(requests) == 3
    assert len(requests[1]["messages"]) == 1


def test_missing_sdk_usage_cannot_be_invented_as_zero_complete() -> None:
    transport, _ = messages_transport("missing_usage")
    scope, sources = fixtures()
    with ResearchTools(scope, sources) as tools:
        result = asyncio.run(ResearchAgent(offline_messages_model(transport)).run(tools))
    assert result.status != "complete"
    assert not result.record.usage_complete or result.status == "error"


def test_cache_tokens_count_as_billed_input() -> None:
    transport, _ = messages_transport("cache_usage")
    scope, sources = fixtures()
    with ResearchTools(scope, sources) as tools:
        result = asyncio.run(ResearchAgent(offline_messages_model(transport)).run(tools))
    assert result.status == "complete", result.error_code
    assert result.record.input_tokens == 214
    assert result.record.response_ids == ("msg_offline_1", "msg_offline_2")


def test_several_reads_in_one_turn_finish_in_two_requests() -> None:
    transport, requests = messages_transport("parallel")
    scope, sources = fixtures()
    with ResearchTools(scope, sources) as tools:
        result = asyncio.run(ResearchAgent(offline_messages_model(transport)).run(tools))
    assert result.status == "complete", result.error_code
    assert len(requests) == 2
    replies = requests[1]["messages"][2]["content"]
    assert [block["tool_use_id"] for block in replies] == [
        "toolu_offline_quote",
        "toolu_offline_book",
    ]
