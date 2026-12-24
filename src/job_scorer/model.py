"""The connection to Claude, behind an interface that a fake can implement."""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import anthropic

from job_scorer.prices import Usage
from job_scorer.prompt import SYSTEM, schema

Effort = Literal["low", "medium", "high"]


@dataclass(frozen=True)
class Request:
    model: str
    effort: Effort
    max_tokens: int
    resume: str
    listing: str
    # Caching the start of the prompt costs 25% extra once, so it only pays off for several listings.
    cache_resume: bool = False


@dataclass(frozen=True)
class Answer:
    text: str
    stop_reason: str
    usage: Usage


class ModelError(Exception):
    """A request failed.

    may_be_billed: it's not known whether the request cost anything, so it counts as the worst case.
    fatal: every other request would fail as well.
    """

    def __init__(self, message: str, *, may_be_billed: bool = False, fatal: bool = False) -> None:
        super().__init__(message)
        self.may_be_billed = may_be_billed
        self.fatal = fatal


class Model(Protocol):
    def count_tokens(self, request: Request) -> int: ...

    def complete(self, request: Request) -> Answer: ...


SIGN_IN = (
    "No working Claude API credentials. Run `ant auth login`, set ANTHROPIC_API_KEY, "
    "or use your Claude plan with --provider claude-cli."
)
OVERLOADED = 529
ATTEMPTS = 3


class Claude:
    def __init__(
        self, client: anthropic.Anthropic | None = None, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        # The SDK would also retry after a timeout, when the first try may have been billed already.
        # So its retries are off, and _call repeats only what was turned away before the model ran.
        self._client = client or anthropic.Anthropic(max_retries=0, timeout=180)
        self._sleep = sleep

    def _prompt(self, request: Request) -> dict[str, Any]:
        resume: dict[str, Any] = {"type": "text", "text": request.resume}
        if request.cache_resume:
            resume["cache_control"] = {"type": "ephemeral"}
        return {
            "model": request.model,
            "system": SYSTEM,
            "messages": [{"role": "user", "content": [resume, {"type": "text", "text": request.listing}]}],
            "output_config": {
                "effort": request.effort,
                "format": {"type": "json_schema", "schema": schema()},
            },
        }

    def count_tokens(self, request: Request) -> int:
        """Token counting is free."""
        try:
            count = self._call(lambda: self._client.messages.count_tokens(**self._prompt(request)))
        except ModelError as error:
            raise ModelError(str(error), fatal=error.fatal) from error
        return int(count.input_tokens)

    def complete(self, request: Request) -> Answer:
        message = self._call(
            lambda: self._client.messages.create(max_tokens=request.max_tokens, **self._prompt(request))
        )
        usage = message.usage
        return Answer(
            text="".join(block.text for block in message.content if block.type == "text"),
            stop_reason=str(message.stop_reason),
            usage=Usage(
                input_tokens=usage.input_tokens,
                cache_write_tokens=usage.cache_creation_input_tokens or 0,
                cache_read_tokens=usage.cache_read_input_tokens or 0,
                output_tokens=usage.output_tokens,
            ),
        )

    def _call(self, send: Callable[[], Any]) -> Any:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return send()
            except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as error:
                raise ModelError(f"{SIGN_IN} (status {error.status_code})", fatal=True) from error
            except (anthropic.BadRequestError, anthropic.NotFoundError) as error:
                raise ModelError(f"The API refused the request: {error.message}", fatal=True) from error
            except anthropic.APIStatusError as error:
                if error.status_code not in {429, OVERLOADED}:
                    raise ModelError(f"API error {error.status_code}", may_be_billed=True) from error
                if attempt == ATTEMPTS:
                    raise ModelError(f"The API is busy (status {error.status_code})") from error
                self._sleep(_wait(error, attempt))
            except anthropic.APIConnectionError as error:  # includes timeouts
                raise ModelError("The connection to the API failed", may_be_billed=True) from error
            except (anthropic.AnthropicError, TypeError) as error:
                # Without credentials the SDK raises one of these before it sends anything.
                if "auth" in str(error).lower() or "credential" in str(error).lower():
                    raise ModelError(SIGN_IN, fatal=True) from error
                raise
        raise AssertionError("unreachable")


def _wait(error: anthropic.APIStatusError, attempt: int) -> float:
    try:
        return min(60.0, max(0.0, float(error.response.headers["retry-after"])))
    except (KeyError, ValueError):
        return 2.0**attempt


def rough_token_count(request: Request) -> int:
    """A guess that needs no network: about three characters per token, plus the answer's schema."""
    return (len(SYSTEM) + len(request.resume) + len(request.listing) + len(str(schema()))) // 3


def words(text: str) -> set[str]:
    return set(re.findall(r"[a-z][a-z0-9+#]{2,}", text.lower()))
