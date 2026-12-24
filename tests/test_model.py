"""The real SDK client, talking to a stand-in for the API."""

import json
from decimal import Decimal
from typing import Any

import anthropic
import httpx2
import pytest

from job_scorer.model import Claude, ModelError, Request
from job_scorer.prices import PRICES, Usage
from job_scorer.prompt import SYSTEM, Assessment
from tests.conftest import assessment

REQUEST = Request("claude-opus-5-6", "medium", 6000, "resume", "listing", cache_resume=True)


def message(text: str) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-6",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "x"},
            {"type": "text", "text": text},
        ],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 20,
            "cache_creation_input_tokens": 30,
            "cache_read_input_tokens": None,
        },
    }


class Api:
    def __init__(self, *answers: httpx2.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx2.Request] = []
        self.waits: list[float] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def claude(self) -> Claude:
        client = anthropic.Anthropic(
            api_key="not-a-key",
            max_retries=0,
            http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(self)),
        )
        return Claude(client, sleep=self.waits.append)


def error(status: int, headers: dict[str, str] | None = None) -> httpx2.Response:
    body = {"type": "error", "error": {"type": "some_error", "message": "a reason"}}
    return httpx2.Response(status, json=body, headers=headers)


def test_request_and_answer() -> None:
    text = assessment().model_dump_json()
    api = Api(httpx2.Response(200, json=message(text)))
    answer = api.claude().complete(REQUEST)
    assert Assessment.model_validate_json(answer.text) == assessment()
    assert answer.stop_reason == "end_turn"
    assert answer.usage == Usage(input_tokens=10, cache_write_tokens=30, output_tokens=20)
    assert PRICES[REQUEST.model].cost(answer.usage) == Decimal("0.00059")

    body = json.loads(api.requests[0].content)
    assert api.requests[0].url.path == "/v1/messages"
    assert (body["model"], body["max_tokens"], body["system"]) == ("claude-opus-5-6", 6000, SYSTEM)
    assert "tools" not in body
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    resume, listing = body["messages"][0]["content"]
    assert resume == {"type": "text", "text": "resume", "cache_control": {"type": "ephemeral"}}
    assert listing == {"type": "text", "text": "listing"}


def test_token_count_uses_the_same_prompt() -> None:
    api = Api(httpx2.Response(200, json={"input_tokens": 42}), httpx2.Response(200, json=message("{}")))
    claude = api.claude()
    assert claude.count_tokens(REQUEST) == 42
    claude.complete(REQUEST)
    counted, sent = (json.loads(request.content) for request in api.requests)
    assert api.requests[0].url.path == "/v1/messages/count_tokens"
    assert counted | {"max_tokens": 6000} == sent


def test_schema_uses_only_supported_keywords() -> None:
    """The API rejects these, or objects that allow other keys."""
    schema = Assessment.model_json_schema()
    text = json.dumps(schema)
    for keyword in ("minimum", "maximum", "maxItems", "oneOf", "nullable", "multipleOf"):
        assert f'"{keyword}"' not in text
    for part in [schema, *schema["$defs"].values()]:
        assert part["additionalProperties"] is False
        assert part["required"] == list(part["properties"])


@pytest.mark.parametrize("status", [429, 529])
def test_busy_api_is_tried_again(status: int) -> None:
    api = Api(error(status, {"retry-after": "7"}), error(status), httpx2.Response(200, json=message("{}")))
    api.claude().complete(REQUEST)
    assert api.waits == [7, 4]


def test_busy_api_costs_nothing_in_the_end() -> None:
    api = Api(error(529), error(529), error(529))
    with pytest.raises(ModelError, match="busy") as caught:
        api.claude().complete(REQUEST)
    assert not caught.value.may_be_billed


@pytest.mark.parametrize(
    "failure", [error(500), httpx2.ReadTimeout("slow"), httpx2.RemoteProtocolError("cut off")]
)
def test_unclear_failures_are_not_repeated_and_may_be_billed(failure: Any) -> None:
    api = Api(failure)
    with pytest.raises(ModelError) as caught:
        api.claude().complete(REQUEST)
    assert caught.value.may_be_billed
    assert len(api.requests) == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_errors_that_every_request_would_get(status: int) -> None:
    with pytest.raises(ModelError) as caught:
        Api(error(status)).claude().complete(REQUEST)
    assert caught.value.fatal
    assert not caught.value.may_be_billed


def test_failed_count_is_never_billed() -> None:
    with pytest.raises(ModelError) as caught:
        Api(error(500)).claude().count_tokens(REQUEST)
    assert not caught.value.may_be_billed


def test_missing_credentials() -> None:
    with pytest.raises(ModelError, match="ant auth login") as caught:
        Claude().count_tokens(REQUEST)
    assert caught.value.fatal
