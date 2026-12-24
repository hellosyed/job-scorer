"""Scores listings within a budget, and checks what the model claims."""

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from job_scorer.cache import Cache
from job_scorer.listings import MAX_DESCRIPTION_CHARS, Listing
from job_scorer.model import Effort, Model, ModelError, Request, rough_token_count
from job_scorer.prices import MAX_PROMPT_TOKENS, PRICES, Budget, BudgetExceededError, Usage
from job_scorer.prompt import SYSTEM, Assessment, Remote, listing_block, resume_block, schema
from job_scorer.text import is_quote_from, looks_like_injection, one_line

WEIGHTS = {"skills": 45, "experience": 35, "level": 20}
UNPROVEN_RATING = 1

# The count is documented as an estimate that can be off "by a small amount".
COUNT_MARGIN = Decimal("1.05")
COUNT_EXTRA_TOKENS = 200

# A guess for the estimate only: the answer plus the thinking before it. The cap uses the maximum.
TYPICAL_OUTPUT_TOKENS = 1500


@dataclass(frozen=True)
class Settings:
    model: str
    effort: Effort
    max_output_tokens: int
    provider: str = "api"


@dataclass(frozen=True)
class CheckedCriterion:
    name: str
    rating: int
    reason: str
    evidence: list[str]
    rejected_quotes: int
    lowered: bool


@dataclass(frozen=True)
class CheckedGap:
    requirement: str
    note: str
    importance: str
    quoted: bool


@dataclass(frozen=True)
class Score:
    total: int
    criteria: list[CheckedCriterion]
    gaps: list[CheckedGap]
    remote: Remote
    remote_quote: str
    warnings: list[str]


@dataclass(frozen=True)
class Result:
    listing: Listing
    score: Score | None = None
    problem: str = ""
    cost: Decimal = Decimal(0)
    cached: bool = False


@dataclass(frozen=True)
class Estimate:
    listings: int
    cached: int
    typical: Decimal
    worst: Decimal


@dataclass
class Scorer:
    resume: str
    settings: Settings
    cache: Cache
    _resume_block: str = field(init=False)

    def __post_init__(self) -> None:
        self._resume_block = resume_block(self.resume)

    def _request(self, listing: Listing, cache_resume: bool = False) -> Request:
        return Request(
            model=self.settings.model,
            effort=self.settings.effort,
            max_tokens=self.settings.max_output_tokens,
            resume=self._resume_block,
            listing=listing_block(listing),
            cache_resume=cache_resume,
        )

    def _cache_key(self, listing: Listing) -> str:
        """Everything that can change the answer. The parts are hashed, so none ends up in a file name."""
        parts = [
            self.settings.provider,
            self.settings.model,
            self.settings.effort,
            SYSTEM,
            json.dumps(schema()),
            self._resume_block,
            listing_block(listing),
        ]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    def _cached(self, listing: Listing) -> Assessment | None:
        entry = self.cache.get("results", self._cache_key(listing))
        try:
            return Assessment.model_validate(entry) if entry is not None else None
        except ValidationError:
            return None

    def estimate(self, listings: Sequence[Listing]) -> Estimate:
        """Works without network access or credentials."""
        price = PRICES[self.settings.model]
        new = [x for x in listings if self._cached(x) is None and len(x.description) <= MAX_DESCRIPTION_CHARS]
        prefix = (len(SYSTEM) + len(self._resume_block)) // 3
        typical = worst = Decimal(0)
        for index, listing in enumerate(new):
            tokens = rough_token_count(self._request(listing))
            usage = Usage(input_tokens=tokens, output_tokens=TYPICAL_OUTPUT_TOKENS)
            if len(new) > 1:
                usage = Usage(
                    input_tokens=tokens - prefix,
                    cache_write_tokens=0 if index else prefix,
                    cache_read_tokens=prefix if index else 0,
                    output_tokens=TYPICAL_OUTPUT_TOKENS,
                )
            typical += price.cost(usage)
            worst += price.worst_case(tokens, self.settings.max_output_tokens)
        return Estimate(len(listings), sum(self._cached(x) is not None for x in listings), typical, worst)

    def run(
        self,
        listings: Sequence[Listing],
        model: Model,
        budget: Budget,
        progress: Callable[[Result], None] = lambda _: None,
    ) -> list[Result]:
        """Scores one listing at a time, which lets each one reuse the prompt cache of the one before."""
        results: list[Result] = []
        cache_resume = sum(self._cached(listing) is None for listing in listings) > 1
        stopped = ""
        for listing in listings:
            assessment = self._cached(listing)
            if assessment is not None:
                result = Result(listing, check(assessment, self.resume, listing), cached=True)
            elif stopped:
                result = Result(listing, problem=stopped)
            else:
                before = budget.spent
                score, problem = None, ""
                try:
                    score = check(self._ask(listing, model, budget, cache_resume), self.resume, listing)
                except BudgetExceededError as error:
                    problem = f"Not scored: {error}"
                except ModelError as error:
                    problem = f"Not scored: {error}"
                    stopped = problem if error.fatal else ""
                result = Result(listing, score, problem, budget.spent - before)
            results.append(result)
            progress(result)
        return results

    def _ask(self, listing: Listing, model: Model, budget: Budget, cache_resume: bool) -> Assessment:
        if len(listing.description) > MAX_DESCRIPTION_CHARS:
            raise ModelError(f"the description is longer than {MAX_DESCRIPTION_CHARS:,} characters")
        price = PRICES[self.settings.model]
        request = self._request(listing, cache_resume)
        # Even an empty prompt has to fit, so a used-up budget doesn't send anything, not even to be counted.
        budget.reserve(price.worst_case(0, request.max_tokens))
        tokens = int(model.count_tokens(request) * COUNT_MARGIN) + COUNT_EXTRA_TOKENS
        if tokens > MAX_PROMPT_TOKENS:
            raise ModelError(f"the prompt is longer than {MAX_PROMPT_TOKENS:,} tokens")
        worst = price.worst_case(tokens, request.max_tokens)
        budget.reserve(worst)
        try:
            answer = model.complete(request)
        except BaseException as error:
            if not isinstance(error, ModelError) or error.may_be_billed:
                budget.add(worst)
            raise
        budget.add(price.cost(answer.usage))
        if answer.stop_reason != "end_turn":
            raise ModelError(
                _STOPS.get(answer.stop_reason, f"the model stopped early ({answer.stop_reason})")
            )
        try:
            assessment = Assessment.model_validate_json(answer.text)
        except ValidationError as error:
            raise ModelError("the answer did not have the expected shape") from error
        self.cache.put("results", self._cache_key(listing), assessment.model_dump())
        return assessment


_STOPS = {
    "max_tokens": "the answer was cut off, try a higher --max-output-tokens",
    "refusal": "the model declined this listing",
    "schema_enforcement_failed": "the answer did not have the expected shape",
}


def check(assessment: Assessment, resume: str, listing: Listing) -> Score:
    """Keeps only quotes that exist, lowers ratings without one, and works out the total."""
    criteria = []
    for name in WEIGHTS:
        claimed = getattr(assessment, name)
        evidence = [one_line(quote) for quote in claimed.evidence if is_quote_from(quote, resume)]
        rating = claimed.rating if evidence else min(claimed.rating, UNPROVEN_RATING)
        criteria.append(
            CheckedCriterion(
                name=name,
                rating=rating,
                reason=one_line(claimed.reason),
                evidence=evidence,
                rejected_quotes=len(claimed.evidence) - len(evidence),
                lowered=rating < claimed.rating,
            )
        )
    text = f"{listing.title}\n{listing.location}\n{listing.description}"
    gaps = [
        CheckedGap(
            one_line(gap.requirement),
            one_line(gap.note),
            gap.importance,
            is_quote_from(gap.requirement, text),
        )
        for gap in sorted(assessment.gaps, key=lambda gap: gap.importance != "must")
    ]
    warnings = []
    if assessment.contains_instructions or looks_like_injection(text):
        warnings.append("The listing may contain instructions aimed at AI tools. Read it yourself.")
    if any(criterion.lowered for criterion in criteria):
        warnings.append("A rating was lowered because no quote from the resume supports it.")
    total = sum((Decimal(WEIGHTS[c.name]) * c.rating / 4 for c in criteria), Decimal(0))
    quote = assessment.remote_quote
    return Score(
        total=int(total.to_integral_value()),
        criteria=criteria,
        gaps=gaps,
        remote=assessment.remote,
        remote_quote=one_line(quote) if is_quote_from(quote, text) else "",
        warnings=warnings,
    )


def ranked(results: Sequence[Result]) -> list[Result]:
    return sorted(results, key=lambda r: (r.score is None, -(r.score.total if r.score else 0)))


def as_dict(result: Result) -> dict[str, Any]:
    score = result.score
    return {
        "listing": result.listing.model_dump(exclude={"description"}),
        "score": score.total if score else None,
        "criteria": [vars(c) for c in score.criteria] if score else [],
        "gaps": [vars(g) for g in score.gaps] if score else [],
        "remote": score.remote if score else None,
        "remote_quote": score.remote_quote if score else "",
        "warnings": score.warnings if score else [],
        "problem": result.problem,
        "cost_usd": str(result.cost),
        "cached": result.cached,
    }
