"""Anthropic Messages wire fixtures; in-memory transport and synthetic data only."""

import json
from typing import Any

import httpx


def messages_transport(
    mode: str = "success",
) -> tuple[httpx.MockTransport, list[dict[str, Any]]]:
    requests: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        count = len(requests)
        if mode == "invalid_json":
            return httpx.Response(200, text="not a JSON response")
        if (mode == "rate_limit" and count == 1) or mode == "rate_limit_always":
            return httpx.Response(
                429,
                json={
                    "type": "error",
                    "error": {"type": "rate_limit_error", "message": "synthetic limit"},
                },
                headers={"request-id": f"req_offline_{count}"},
            )
        if mode == "network" and count == 1:
            raise httpx.ConnectError("synthetic network", request=request)
        if mode == "http_error":
            return httpx.Response(
                400,
                json={
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "synthetic error"},
                },
            )
        returns = [
            block
            for message in body["messages"]
            if message["role"] == "user" and isinstance(message["content"], list)
            for block in message["content"]
            if block.get("type") == "tool_result"
        ]
        stop_reason = "end_turn"
        if not returns:
            content: list[dict[str, Any]] = [
                {"type": "thinking", "thinking": "", "signature": "sig_offline_1"},
                {
                    "type": "tool_use",
                    "id": "toolu_offline_quote",
                    "name": "quote",
                    "input": {},
                },
            ]
            stop_reason = "tool_use"
            if mode == "parallel":
                content.append(
                    {
                        "type": "tool_use",
                        "id": "toolu_offline_book",
                        "name": "price_book",
                        "input": {},
                    }
                )
            if mode == "unknown_tool":
                content[1]["name"] = "submit_order"
        else:
            result = returns[0]["content"]
            text = result if isinstance(result, str) else result[0]["text"]
            data = json.loads(text)
            evidence = data["evidence"][0]
            claim = {
                "schema_version": "1.0",
                "text": evidence["summary"],
                "evidence_ids": [evidence["evidence_id"]],
                "kind": "observation",
            }
            narrative = {
                "schema_version": "1.0",
                "bull_case": [claim],
                "bear_case": [],
                "risks": [],
                "open_questions": [],
            }
            content = [{"type": "text", "text": json.dumps(narrative)}]
            if mode == "invalid":
                content[0]["text"] = "{}"
            if mode == "refusal":
                content = []
                stop_reason = "refusal"
            if mode == "incomplete":
                stop_reason = "max_tokens"
        response: dict[str, Any] = {
            "id": f"msg_offline_{count}",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": 100,
                "output_tokens": 30,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        }
        if mode == "wrong_model":
            response["model"] = "unapproved-model"
        if mode == "missing_usage":
            response["usage"] = None
        if mode == "cache_usage":
            response["usage"]["cache_read_input_tokens"] = 7
        return httpx.Response(200, json=response, headers={"request-id": f"req_offline_{count}"})

    return httpx.MockTransport(handle), requests
