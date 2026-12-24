"""Token prices, and the budget that no run may exceed."""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_UP, Decimal

PRICES_CHECKED = date(2026, 12, 24)
PRICES_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICES_STALE_AFTER_DAYS = 90

# Above this size Claude Haiku 5.5 costs more per token. No request here needs to be so large,
# so larger ones are refused for every model.
MAX_PROMPT_TOKENS = 100_000

_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens."""

    input: Decimal
    cache_write: Decimal
    cache_read: Decimal
    output: Decimal

    def cost(self, usage: Usage) -> Decimal:
        return (
            self.input * usage.input_tokens
            + self.cache_write * usage.cache_write_tokens
            + self.cache_read * usage.cache_read_tokens
            + self.output * usage.output_tokens
        ) / _MILLION

    def worst_case(self, prompt_tokens: int, max_output_tokens: int) -> Decimal:
        """The most one request can cost: the whole prompt at the dearest rate, and all the output."""
        return self.cost(Usage(cache_write_tokens=prompt_tokens, output_tokens=max_output_tokens))


def _price(input_: str, cache_write: str, cache_read: str, output: str) -> Price:
    return Price(Decimal(input_), Decimal(cache_write), Decimal(cache_read), Decimal(output))


# Only models with a known price can be used, because the cap can't be enforced for others.
PRICES = {
    "claude-opus-5-6": _price("4", "5", "0.20", "20"),
    "claude-sonnet-5-6": _price("2", "2.50", "0.10", "10"),
    "claude-haiku-5-5": _price("0.10", "0.125", "0.01", "0.50"),
}
DEFAULT_MODEL = "claude-opus-5-6"


class BudgetExceededError(Exception):
    """The next request could take the run over its cap."""


class Budget:
    """Reserves the worst case before each request, so that spending can't pass the cap."""

    def __init__(self, cap: Decimal) -> None:
        self.cap = cap
        self.spent = Decimal(0)

    def reserve(self, worst_case: Decimal) -> None:
        if self.spent + worst_case > self.cap:
            raise BudgetExceededError(
                f"the next request could cost up to {dollars(worst_case)}, and "
                f"{dollars(self.spent)} of the {dollars(self.cap)} cap is used"
            )

    def add(self, cost: Decimal) -> None:
        self.spent += cost


def dollars(amount: Decimal) -> str:
    """Rounds up, so that a cost never looks smaller than it is."""
    return f"${amount.quantize(Decimal('0.0001'), rounding=ROUND_UP)}"
