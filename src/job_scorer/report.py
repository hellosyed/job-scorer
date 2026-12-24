"""Results as text for the terminal, Markdown or JSON."""

import json
import re
import textwrap
from collections.abc import Sequence
from decimal import Decimal

from job_scorer.prices import dollars
from job_scorer.scoring import WEIGHTS, Result, as_dict

NOTES = {
    "api": "",
    "claude-cli": "Ran on your Claude plan through Claude Code. The cost is what the API would have charged.",
    "fake": "Made by the fake model, which only matches words. No money was spent, and costs are simulated.",
}
_REMOTE = {
    "remote": "remote",
    "restricted": "remote, with limits on place or time zone",
    "not_remote": "not remote",
    "unclear": "remote work unclear",
}


def _heading(result: Result) -> str:
    listing = result.listing
    return f"{listing.title}, {listing.company}" if listing.company else listing.title


def _facts(result: Result) -> str:
    listing = result.listing
    remote = _REMOTE[result.score.remote] if result.score else ""
    source = f"source: {listing.source}"
    return " | ".join(part for part in (listing.location, remote, listing.salary, source) if part)


def as_text(results: Sequence[Result], spent: Decimal, cap: Decimal, provider: str) -> str:
    lines: list[str] = []

    def add(text: str, indent: int = 6) -> None:
        pad = " " * indent
        lines.extend(
            textwrap.wrap(
                text, 100, initial_indent=pad, subsequent_indent=pad + "  ", break_long_words=False,
                break_on_hyphens=False,
            )
        )  # fmt: skip

    for result in results:
        score = result.score
        lines.append(f"{score.total if score else '--':>4}  {_heading(result)}")
        add(_facts(result))
        if result.listing.url:
            lines.append(f"      {result.listing.url}")
        if not score:
            add(result.problem)
            lines.append("")
            continue
        for warning in score.warnings:
            add(f"! {warning}")
        for criterion in score.criteria:
            add(f"{criterion.name} {criterion.rating}/4: {criterion.reason}")
            for quote in criterion.evidence:
                add(f'"{quote}"', 10)
            if criterion.rejected_quotes:
                add(f"({criterion.rejected_quotes} quote(s) dropped: not in the resume)", 10)
        for gap in score.gaps:
            mark = "" if gap.quoted else " [not a quote]"
            add(f"gap ({gap.importance}): {gap.requirement.rstrip('.')}{mark}. {gap.note}")
        lines.append("")
    lines.append(_footer(results, spent, cap))
    if NOTES[provider]:
        lines.append(NOTES[provider])
    return "\n".join(lines) + "\n"


def _footer(results: Sequence[Result], spent: Decimal, cap: Decimal) -> str:
    scored = sum(result.score is not None for result in results)
    cached = sum(result.cached for result in results)
    return (
        f"Scored {scored} of {len(results)} listings, {cached} from the cache. "
        f"Cost: {dollars(spent)} of the {dollars(cap)} cap."
    )


def _escape(text: str) -> str:
    """Listing text must not turn into links, images or HTML in the report."""
    return re.sub(r"([\\`*_{}\[\]<>|#!~])", r"\\\1", text)


def as_markdown(results: Sequence[Result], spent: Decimal, cap: Decimal, provider: str) -> str:
    lines = ["# Job scores", ""]
    if NOTES[provider]:
        lines += [f"**{NOTES[provider]}**", ""]
    lines += [_footer(results, spent, cap), "", "| Score | Listing | Remote |", "| ---: | --- | --- |"]
    for result in results:
        score = result.score
        remote = _REMOTE[score.remote] if score else ""
        lines.append(f"| {score.total if score else '-'} | {_escape(_heading(result))} | {remote} |")
    for result in results:
        lines += ["", f"## {_escape(_heading(result))}", "", _escape(_facts(result))]
        if result.listing.url:
            lines += ["", f"<{re.sub(r'[<> ]', '', result.listing.url)}>"]
        score = result.score
        if not score:
            lines += ["", _escape(result.problem)]
            continue
        lines += ["", *(f"> {_escape(warning)}" for warning in score.warnings)]
        for criterion in score.criteria:
            share = WEIGHTS[criterion.name]
            lines.append(
                f"- **{criterion.name}, {criterion.rating}/4 ({share}%):** {_escape(criterion.reason)}"
            )
            lines += [f'  - "{_escape(quote)}"' for quote in criterion.evidence]
        lines += [
            f"- **gap ({gap.importance}):** {_escape(gap.requirement.rstrip('.'))}. {_escape(gap.note)}"
            for gap in score.gaps
        ]
    return "\n".join(lines) + "\n"


def as_json(results: Sequence[Result], spent: Decimal, cap: Decimal, provider: str) -> str:
    report = {
        "provider": provider,
        "cost_usd": str(spent),
        "cap_usd": str(cap),
        "results": [as_dict(result) for result in results],
    }
    return json.dumps(report, indent=2, ensure_ascii=False) + "\n"


FORMATS = {"text": as_text, "markdown": as_markdown, "json": as_json}
