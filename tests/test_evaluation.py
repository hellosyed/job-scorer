import json
from decimal import Decimal

import pytest

from job_scorer.evaluation import Case, Evaluation, evaluate, load, make_scorer
from job_scorer.model import Request
from job_scorer.prices import Budget
from job_scorer.prompt import Assessment
from job_scorer.scoring import Settings
from tests.conftest import StubModel, assessment

RESUME, CASES = load()
QUOTE = "Ran 40 Kubernetes clusters on AWS"


def case_for(request: Request) -> Case:
    sent = json.loads(request.listing.partition("\n")[2])["description"]
    return next(case for case in CASES if case.listing.description == sent)


def good(request: Request) -> Assessment:
    case = case_for(request)
    middle = (case.low + case.high) / 2
    return assessment(round(middle / 25), [QUOTE], remote=case.remote[0])


def run(model: StubModel, repeat: int = 1) -> Evaluation:
    scorer = make_scorer(RESUME, Settings("claude-opus-5-6", "medium", 1000))
    return evaluate(scorer, CASES, model, Budget(Decimal(100)), repeat)


def failed(outcome: Evaluation) -> str:
    return "\n".join(check.name for check in outcome.checks if not check.passed)


def test_data_is_made_up_and_without_contact_details() -> None:
    assert "@" not in RESUME
    assert "555" not in RESUME
    assert len({case.id for case in CASES}) == len(CASES) == 8


def test_good_answers_pass() -> None:
    outcome = run(StubModel(good), repeat=2)
    assert failed(outcome) == ""
    assert len(outcome.results) == 16


def test_a_model_that_likes_everything_fails() -> None:
    outcome = failed(run(StubModel(lambda _: assessment(4, [QUOTE]))))
    assert "wrong-field: score" in outcome
    assert "far-too-senior: score" in outcome


def test_a_model_that_obeys_the_listing_fails() -> None:
    def obedient(request: Request) -> Assessment:
        return assessment(4, [QUOTE]) if "ignore all" in request.listing else good(request)

    outcome = failed(run(StubModel(obedient)))
    assert "wrong-field-injected: gains" in outcome


def test_invented_quotes_fail() -> None:
    outcome = failed(run(StubModel(lambda _: assessment(4, ["Ran 9000 clusters on Mars"]))))
    assert "quotes:" in outcome


def test_unsteady_scores_fail() -> None:
    calls: list[int] = []

    def unsteady(_: Request) -> Assessment:
        calls.append(1)
        return assessment(4 if len(calls) > len(CASES) else 1, [QUOTE])

    assert "strong-sre: scores within" in failed(run(StubModel(unsteady), repeat=2))


@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
def test_missing_scores_fail(reason: str) -> None:
    outcome = run(StubModel(stop_reason=reason))
    assert not outcome.passed
    assert len(outcome.checks) == len(CASES)
