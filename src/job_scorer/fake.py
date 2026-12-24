"""A stand-in for Claude that costs nothing. It matches words, so its scores mean little."""

import json
import re

from job_scorer.model import Answer, Request, rough_token_count, words
from job_scorer.prices import Usage

_TERMS = words(
    "kubernetes terraform aws gcp azure prometheus grafana helm argocd gitops linux python golang docker "
    "ansible postgres kafka istio crossplane datadog opentelemetry slo incident"
)


class FakeModel:
    def count_tokens(self, request: Request) -> int:
        return rough_token_count(request)

    def complete(self, request: Request) -> Answer:
        resume = str(json.loads(request.resume.partition("\n")[2]))
        listing = json.loads(request.listing.partition("\n")[2])
        text = f"{listing['title']}\n{listing['description']}"
        asked = _TERMS & words(text)
        covered = asked & words(resume)
        quotes = [
            line.strip("-* ")
            for line in resume.splitlines()
            if covered & words(line) and len(line.strip("-* ")) >= 12
        ][:2]
        rating = round(4 * len(covered) / len(asked)) if asked and quotes else 0
        criterion = {
            "reason": f"The fake model found {len(covered)} of {len(asked)} known terms.",
            "evidence": quotes if rating else [],
            "rating": rating,
        }
        answer = {
            "skills": criterion,
            "experience": criterion,
            "level": criterion,
            "gaps": [
                {
                    "requirement": _sentence_with(term, text),
                    "note": f"No mention of {term}.",
                    "importance": "must",
                }
                for term in sorted(asked - covered)[:6]
            ],
            "remote_quote": "",
            "remote": "unclear",
            "contains_instructions": False,
        }
        output = json.dumps(answer)
        usage = Usage(input_tokens=rough_token_count(request), output_tokens=len(output) // 3)
        return Answer(text=output, stop_reason="end_turn", usage=usage)


def _sentence_with(term: str, text: str) -> str:
    sentences = re.split(r"\n|(?<=[.!?]) ", text)
    return next(sentence.strip("- ") for sentence in sentences if term in words(sentence))
