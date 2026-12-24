"""Runs the evaluation through a logged-in Claude Code CLI, so it uses a Claude plan and no API key.

It tests the prompt and the checks. It doesn't test the API client, and Claude Code adds text of its own to
the prompt, so the token counts and costs are not those of a real run.

    uv run scripts/eval_with_claude_code.py --repeat 2
"""

import argparse
import json
import subprocess
import sys
import tempfile
from decimal import Decimal
from typing import Any

from job_scorer.evaluation import evaluate, load, make_scorer
from job_scorer.model import Answer, ModelError, Request, rough_token_count
from job_scorer.prices import DEFAULT_MODEL, PRICES, Budget, Usage
from job_scorer.prompt import SYSTEM, schema
from job_scorer.scoring import Settings


class ClaudeCode:
    def __init__(self) -> None:
        self.answers: list[dict[str, Any]] = []

    def count_tokens(self, request: Request) -> int:
        return rough_token_count(request)

    def complete(self, request: Request) -> Answer:
        command = ["claude", "--print", "--output-format", "json", "--no-session-persistence"]
        # No tools, settings, MCP servers or memory: only the prompt of this project.
        command += ["--safe-mode", "--strict-mcp-config", "--tools", "", "--disable-slash-commands"]
        command += ["--model", request.model, "--effort", request.effort]
        command += ["--system-prompt", SYSTEM, "--json-schema", json.dumps(schema())]
        with tempfile.TemporaryDirectory() as empty:
            done = subprocess.run(
                command,
                input=f"{request.resume}\n\n{request.listing}",
                capture_output=True,
                text=True,
                cwd=empty,
                timeout=300,
            )
        try:
            result = json.loads(done.stdout)
        except ValueError:
            raise ModelError(f"claude failed: {(done.stderr or done.stdout)[:300]}", fatal=True) from None
        self.answers.append(result)
        if result.get("is_error") or "structured_output" not in result:
            raise ModelError(f"claude failed: {str(result.get('result'))[:300]}", fatal=True)
        usage = result["usage"]
        return Answer(
            text=json.dumps(result["structured_output"]),
            stop_reason="end_turn",
            usage=Usage(
                input_tokens=usage["input_tokens"],
                cache_write_tokens=usage.get("cache_creation_input_tokens") or 0,
                cache_read_tokens=usage.get("cache_read_input_tokens") or 0,
                output_tokens=usage["output_tokens"],
            ),
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--model", choices=sorted(PRICES), default=DEFAULT_MODEL)
    parser.add_argument("--effort", choices=["low", "medium", "high"], default="medium")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--only", action="append", metavar="CASE", help="run only this case (repeatable)")
    parser.add_argument("--save", help="write the raw answers to this file")
    args = parser.parse_args()

    resume, cases = load()
    cases = [case for case in cases if not args.only or case.id in args.only]
    model = ClaudeCode()
    scorer = make_scorer(resume, Settings(args.model, args.effort, 6000))
    outcome = evaluate(scorer, cases, model, Budget(Decimal(20)), args.repeat)
    for check in outcome.checks:
        print(f"{'ok  ' if check.passed else 'FAIL'}  {check.name} ({check.detail})")
    print(f"{sum(check.passed for check in outcome.checks)} of {len(outcome.checks)} checks passed.")
    if args.save:
        with open(args.save, "w", encoding="utf-8") as file:
            json.dump(model.answers, file, indent=2)
    return 0 if outcome.passed else 1


if __name__ == "__main__":
    sys.exit(main())
