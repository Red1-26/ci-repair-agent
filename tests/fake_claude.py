"""A stand-in for the Messages API: it replays responses in the API's format and keeps the requests.

The agent's real client talks to it through a mock transport, so the SDK parses each response
exactly as it would parse the API's. A response is a dict shaped like the API's JSON (``reply``
builds one); an int answers with that HTTP error status instead.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from typing import Any

import anthropic
import httpx2
from pydantic import SecretStr

from ci_agent.agent import API_URL, make_client

KEY = "sk-ant-fake-claude-test-key"
_ids = itertools.count(1)


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def thinking(signature: str = "c2lnbmF0dXJl") -> dict[str, Any]:
    """A thinking block as Claude Haiku 5.5 returns it by default: no text, only a signature."""
    return {"type": "thinking", "thinking": "", "signature": signature}


def tool_use(name: str, arguments: dict[str, Any], *, id: str | None = None) -> dict[str, Any]:
    return {
        "type": "tool_use",
        "id": id or f"toolu_{next(_ids):04d}",
        "name": name,
        "input": arguments,
    }


def usage(
    input_tokens: int = 1_000,
    output_tokens: int = 200,
    *,
    cache_read: int = 0,
    cache_write_5m: int = 0,
) -> dict[str, Any]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write_5m,
        "cache_creation": {
            "ephemeral_5m_input_tokens": cache_write_5m,
            "ephemeral_1h_input_tokens": 0,
        },
    }


def reply(
    *content: dict[str, Any],
    stop_reason: str = "tool_use",
    tokens: dict[str, Any] | None = None,
    stop_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A response of the Messages API, as JSON."""
    return {
        "id": f"msg_{next(_ids):04d}",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": list(content),
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "stop_details": stop_details,
        "usage": tokens or usage(),
    }


@dataclass
class FakeClaude:
    """Answers each request with the next of ``responses`` and keeps every request's JSON body."""

    responses: list[dict[str, Any] | int]
    requests: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    headers: list[httpx2.Headers] = field(default_factory=list[httpx2.Headers])

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        assert f"{request.url.scheme}://{request.url.host}" == API_URL
        assert request.url.path == "/v1/messages", request.url
        self.requests.append(json.loads(request.content))
        self.headers.append(request.headers)
        assert self.responses, "the agent called Claude once more than the test expected"
        answer = self.responses.pop(0)
        if isinstance(answer, int):
            error = {"type": "api_error", "message": f"replayed error {answer}"}
            return httpx2.Response(answer, json={"type": "error", "error": error})
        return httpx2.Response(200, json=answer)

    def client(self) -> anthropic.Anthropic:
        """The agent's own client, built as in production, with this fake behind it."""
        return make_client(
            SecretStr(KEY), transport=httpx2.MockTransport(self.handle), max_retries=0
        )
