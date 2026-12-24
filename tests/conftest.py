import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from job_scorer.listings import Listing, make_listing
from job_scorer.model import Answer, Request
from job_scorer.prices import Usage
from job_scorer.prompt import Assessment

RESUME = """\
# Robin Example
- Ran 40 Kubernetes clusters on AWS for 300 business customers
- Wrote Terraform modules that 12 product teams use
"""
QUOTE = "Ran 40 Kubernetes clusters on AWS"


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No test can reach the network, real credentials or the real cache."""

    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("a test tried to use the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def listing(title: str = "SRE", description: str = "You need Kubernetes on AWS.", **fields: str) -> Listing:
    return make_listing(title=title, description=description, **fields)


def assessment(rating: int = 4, evidence: list[str] | None = None, **changes: Any) -> Assessment:
    criterion = {
        "reason": "Because.",
        "evidence": [QUOTE] if evidence is None else evidence,
        "rating": rating,
    }
    fields = {
        "skills": criterion,
        "experience": criterion,
        "level": criterion,
        "gaps": [],
        "remote_quote": "",
        "remote": "unclear",
        "contains_instructions": False,
    }
    return Assessment.model_validate(fields | changes)


class StubModel:
    """Gives the answer that a function works out, and records every request."""

    def __init__(
        self,
        answer: Callable[[Request], Assessment | str | Exception] | None = None,
        usage: Usage | None = None,
        tokens: int = 1000,
        stop_reason: str = "end_turn",
    ) -> None:
        self.answer = answer or (lambda _: assessment())
        self.usage = usage or Usage(input_tokens=1000, output_tokens=1000)
        self.tokens = tokens
        self.stop_reason = stop_reason
        self.counted: list[Request] = []
        self.sent: list[Request] = []

    def count_tokens(self, request: Request) -> int:
        self.counted.append(request)
        return self.tokens

    def complete(self, request: Request) -> Answer:
        self.sent.append(request)
        answer = self.answer(request)
        if isinstance(answer, Exception):
            raise answer
        text = answer if isinstance(answer, str) else answer.model_dump_json()
        return Answer(text, self.stop_reason, self.usage)
