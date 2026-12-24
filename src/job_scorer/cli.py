"""The command line."""

import argparse
import os
import sys
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from job_scorer import __version__, evaluation
from job_scorer.cache import Cache, default_dir
from job_scorer.claude_cli import ClaudeCli
from job_scorer.fake import FakeModel
from job_scorer.listings import INFRA_TITLES, JobApi, Listing, ListingError, from_file
from job_scorer.model import Claude, Model, ModelError
from job_scorer.prices import (
    DEFAULT_MODEL,
    PRICES,
    PRICES_CHECKED,
    PRICES_STALE_AFTER_DAYS,
    PRICES_URL,
    Budget,
    dollars,
)
from job_scorer.report import FORMATS
from job_scorer.scoring import Estimate, Result, Scorer, Settings, ranked
from job_scorer.text import clean, remove_contact_details

OK, INCOMPLETE, USAGE = 0, 1, 2
MAX_RESUME_CHARS = 40_000


class UsageError(Exception):
    pass


def _amount(text: str) -> Decimal:
    try:
        amount = Decimal(text.removeprefix("$"))
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"{text!r} is not an amount in dollars") from None
    if not amount.is_finite() or amount <= 0:
        raise argparse.ArgumentTypeError("the cap must be more than 0")
    return amount


def _positive(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number above 0")
    return int(text)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="job-scorer", description="Scores remote infrastructure job listings against your resume."
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    model = argparse.ArgumentParser(add_help=False)
    group = model.add_argument_group("model and cost")
    group.add_argument(
        "--max-cost",
        type=_amount,
        default=Decimal(1),
        metavar="USD",
        help="hard cap for this run (default: 1)",
    )
    group.add_argument(
        "--dry-run", action="store_true", help="show the estimated cost and stop, without calling the model"
    )
    group.add_argument("--yes", action="store_true", help="don't ask before spending")
    provider = group.add_mutually_exclusive_group()
    provider.add_argument(
        "--provider",
        choices=["api", "claude-cli"],
        default="api",
        help="api: the Claude API, billed per token. claude-cli: your Claude plan, through the Claude Code "
        "command that you are logged in to (default: %(default)s)",
    )
    provider.add_argument(
        "--fake",
        action="store_const",
        dest="provider",
        const="fake",
        help="use a free stand-in for the model, to try the tool",
    )
    group.add_argument("--model", choices=sorted(PRICES), default=DEFAULT_MODEL, help="default: %(default)s")
    group.add_argument(
        "--effort",
        choices=["low", "medium", "high"],
        default="medium",
        help="how much the model thinks (default: %(default)s)",
    )
    group.add_argument(
        "--max-output-tokens",
        type=_positive,
        default=6000,
        metavar="N",
        help="limit for one answer, thinking included (default: %(default)s)",
    )

    score = commands.add_parser("score", parents=[model], help="score listings against a resume")
    score.add_argument(
        "--resume", type=Path, required=True, metavar="FILE", help="your resume as text or Markdown"
    )
    source = score.add_argument_group("listings (at least one source)")
    source.add_argument(
        "--himalayas", metavar="QUERY", help='search himalayas.app, for example "site reliability engineer"'
    )
    source.add_argument("--country", help="with --himalayas: only jobs open to this country")
    source.add_argument(
        "--greenhouse",
        action="append",
        default=[],
        metavar="BOARD",
        help="a company's Greenhouse board name (repeatable)",
    )
    source.add_argument(
        "--file",
        action="append",
        default=[],
        type=Path,
        metavar="FILE",
        help="a JSON list, or one listing as text (repeatable)",
    )
    source.add_argument(
        "--title",
        default=INFRA_TITLES,
        metavar="REGEX",
        help="titles to keep from job APIs (default: infrastructure roles)",
    )
    source.add_argument(
        "--any-location",
        action="store_true",
        help="with --greenhouse: keep jobs that don't say they are remote",
    )
    source.add_argument(
        "--limit",
        type=_positive,
        default=10,
        metavar="N",
        help="listings per job API or board (default: %(default)s)",
    )
    score.add_argument(
        "--no-cache", action="store_true", help="fetch and score everything again, and store nothing"
    )
    score.add_argument("--format", choices=sorted(FORMATS), default="text")
    score.add_argument(
        "--output", type=Path, metavar="FILE", help="write the report to a file that only you can read"
    )

    evaluate = commands.add_parser("eval", parents=[model], help="check the scores for made-up listings")
    evaluate.add_argument(
        "--repeat",
        type=_positive,
        default=1,
        metavar="N",
        help="score everything N times and check how much it varies",
    )

    commands.add_parser("clear-cache", help="delete cached listings and results")
    return parser


def _read_resume(path: Path) -> str:
    if path.suffix.lower() in {".pdf", ".docx", ".doc", ".odt", ".rtf"}:
        raise UsageError("the resume must be text or Markdown. For a PDF, try: pdftotext -layout resume.pdf")
    try:
        resume = remove_contact_details(clean(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError) as error:
        raise UsageError(f"can't read the resume: {error}") from error
    if not resume:
        raise UsageError("the resume is empty")
    if len(resume) > MAX_RESUME_CHARS:
        raise UsageError(f"the resume is longer than {MAX_RESUME_CHARS:,} characters")
    return resume


def _find_listings(args: argparse.Namespace, cache: Cache) -> list[Listing]:
    if not (args.himalayas or args.greenhouse or args.file):
        raise UsageError("give at least one of --himalayas, --greenhouse and --file")
    listings = [listing for path in args.file for listing in from_file(path)]
    api = JobApi(cache)
    try:
        if args.himalayas:
            listings += api.himalayas(args.himalayas, args.country, args.title, args.limit)
        for board in args.greenhouse:
            listings += api.greenhouse(board, args.title, args.limit, args.any_location)
    finally:
        api.close()
    return list(dict.fromkeys(listings))


def _say(message: str) -> None:
    """Everything but the report goes to stderr, so that the report can be piped."""
    print(message, file=sys.stderr)


def _confirm(args: argparse.Namespace, estimate: Estimate) -> bool:
    """Shows the estimate. Returns whether to go on."""
    new = estimate.listings - estimate.cached
    plan = args.provider == "claude-cli"
    _say(
        f"{estimate.listings} listings, {estimate.cached} of them in the cache.\n"
        f"Estimated cost of the other {new} with {args.model}: about {dollars(estimate.typical)}, "
        f"at most about {dollars(estimate.worst)}.\n"
        f"Hard cap: {dollars(args.max_cost)}. "
        f"Prices as of {PRICES_CHECKED}, see {PRICES_URL}"
    )
    if plan:
        _say("With claude-cli these amounts are what the API would charge. They measure plan use, roughly.")
    if (date.today() - PRICES_CHECKED).days > PRICES_STALE_AFTER_DAYS:
        _say("These prices are old. If they went up, the cap no longer holds. Check them first.")
    if estimate.worst > args.max_cost:
        _say("The cap may stop the run before every listing is scored.")
    if args.dry_run:
        _say("Dry run: the model was not called.")
        return False
    if args.provider == "fake" or args.yes or new == 0:
        return True
    if not sys.stdin.isatty():
        raise UsageError("add --yes to go on without being asked")
    if plan:
        _say("This sends your resume and the listings to Claude and uses your plan's limits. Go on? [y/N]")
    else:
        _say(
            "This sends your resume and the listings to the Claude API. "
            f"Spend up to {dollars(args.max_cost)}? [y/N]"
        )
    if input().strip().lower() not in {"y", "yes"}:
        _say("Nothing was sent.")
        return False
    return True


def _settings(args: argparse.Namespace) -> Settings:
    return Settings(args.model, args.effort, args.max_output_tokens, args.provider)


def _model(args: argparse.Namespace) -> Model:
    if args.provider == "fake":
        return FakeModel()
    return ClaudeCli() if args.provider == "claude-cli" else Claude()


def _progress(result: Result) -> None:
    _say(f"  {result.listing.title}: {result.score.total if result.score else result.problem}")


def _score(args: argparse.Namespace) -> int:
    resume = _read_resume(args.resume)
    directory = default_dir()
    # Results of the fake model must never be taken for real ones.
    cache = Cache(directory, enabled=not args.no_cache)
    result_cache = Cache(directory, enabled=not args.no_cache and args.provider != "fake")
    listings = _find_listings(args, cache)
    if not listings:
        _say("No listings match.")
        return OK
    scorer = Scorer(resume, _settings(args), result_cache)
    if not _confirm(args, scorer.estimate(listings)):
        if args.dry_run:
            for listing in listings:
                print(
                    " | ".join(
                        [listing.title, *(x or "-" for x in (listing.company, listing.location, listing.url))]
                    )
                )
        return OK
    budget = Budget(args.max_cost)
    results = scorer.run(listings, _model(args), budget, _progress)
    report = FORMATS[args.format](ranked(results), budget.spent, budget.cap, args.provider)
    if args.output:
        _write_private(args.output, report)
        _say(f"Wrote {args.output}. Cost: {dollars(budget.spent)}.")
    else:
        print(report, end="")
    return OK if all(result.score for result in results) else INCOMPLETE


def _write_private(path: Path, content: str) -> None:
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(content)


def _eval(args: argparse.Namespace) -> int:
    resume, cases = evaluation.load()
    scorer = evaluation.make_scorer(resume, _settings(args))
    if not _confirm(args, scorer.estimate([case.listing for case in cases] * args.repeat)):
        return OK
    budget = Budget(args.max_cost)
    outcome = evaluation.evaluate(scorer, cases, _model(args), budget, args.repeat)
    for check in outcome.checks:
        print(f"{'ok  ' if check.passed else 'FAIL'}  {check.name} ({check.detail})")
    passed = sum(check.passed for check in outcome.checks)
    print(f"{passed} of {len(outcome.checks)} checks passed. Cost: {dollars(budget.spent)}.")
    if args.provider == "fake":
        print("This was the fake model, which is expected to fail some checks. It says nothing about Claude.")
        return OK if all(result.score for result in outcome.results) else INCOMPLETE
    return OK if outcome.passed else INCOMPLETE


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "score":
            return _score(args)
        if args.command == "eval":
            return _eval(args)
        Cache(default_dir()).clear()
        _say("The cache is empty.")
        return OK
    except (UsageError, ListingError, ModelError) as error:
        _say(f"job-scorer: {error}")
        return USAGE
    except KeyboardInterrupt:
        _say("Stopped. Answers received so far are in the cache.")
        return 130
