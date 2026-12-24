"""Claude through the user's own Claude Code CLI, which uses their Claude plan and not the API.

This starts the installed `claude` command, as the user could do in a terminal. It never reads, copies or
asks for the login.
"""

import json
import os
import shutil
import subprocess
import tempfile
from typing import Any

from job_scorer.model import Answer, ModelError, Request, rough_token_count
from job_scorer.prices import Usage
from job_scorer.prompt import SYSTEM, schema

TIMEOUT_SECONDS = 300
# With one of these set, Claude Code would use an API key or a cloud account, and bill it.
_BILLED_ELSEWHERE = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "AWS_BEARER_TOKEN_BEDROCK")
# The Claude app sets this one. Claude Code still puts the address of the login into the prompt, and has no
# setting against that, so the README says so.
_PERSONAL = ("CLAUDE_CODE_USER_EMAIL",)
# Claude Code adds some text to the prompt, and stores it for an hour at twice the input price.
_ADDED_TOKENS = 1500
_HOUR_CACHE_FACTOR = 2


class ClaudeCli:
    def __init__(self) -> None:
        path = shutil.which("claude")
        if not path:
            raise ModelError(
                "Claude Code is not installed: https://code.claude.com/docs/en/setup", fatal=True
            )
        self._path = path
        self._env = {k: v for k, v in os.environ.items() if not k.startswith(_BILLED_ELSEWHERE + _PERSONAL)}
        self._check_login()

    def _check_login(self) -> None:
        try:
            status = json.loads(self._run(["auth", "status"], "", 30).stdout)
        except ValueError:
            status = None
        if not isinstance(status, dict) or not status.get("loggedIn"):
            raise ModelError("Claude Code is not logged in. Run `claude auth login`.", fatal=True)
        if status.get("authMethod") != "claude.ai" or not status.get("subscriptionType"):
            raise ModelError(
                "Claude Code is not logged in with a Claude plan, so its use would be billed. "
                "Log in with a plan, or use --provider api.",
                fatal=True,
            )

    def _run(self, args: list[str], stdin: str, timeout: int) -> subprocess.CompletedProcess[str]:
        # An empty folder, so that no project files or instructions are picked up.
        with tempfile.TemporaryDirectory() as empty:
            try:
                return subprocess.run(  # noqa: S603
                    [self._path, *args],
                    input=stdin,
                    capture_output=True,
                    encoding="utf-8",
                    cwd=empty,
                    env=self._env,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                raise ModelError("Claude Code took too long", may_be_billed=True) from None
            except OSError as error:
                raise ModelError(f"can't start Claude Code: {error}", fatal=True) from error

    def count_tokens(self, request: Request) -> int:
        """A high guess, because the CLI can't count. The cache factor covers the dearer prompt."""
        return (rough_token_count(request) + _ADDED_TOKENS) * _HOUR_CACHE_FACTOR

    def complete(self, request: Request) -> Answer:
        self._env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(request.max_tokens)
        args = ["--print", "--output-format", "json", "--no-session-persistence"]
        # Only the prompt of this program: no tools, settings, memory, skills or MCP servers.
        args += ["--safe-mode", "--setting-sources", "", "--strict-mcp-config", "--tools", ""]
        args += ["--disable-slash-commands", "--model", request.model, "--effort", request.effort]
        args += ["--system-prompt", SYSTEM, "--json-schema", json.dumps(schema())]
        # The resume goes through stdin: other users of the machine can see arguments.
        done = self._run(args, f"{request.resume}\n\n{request.listing}", TIMEOUT_SECONDS)
        try:
            result = json.loads(done.stdout)
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise ModelError(f"Claude Code failed: {_short(done.stderr or done.stdout)}", fatal=True)
        output = result.get("structured_output")
        if result.get("stop_reason") == "refusal":
            stop = "refusal"
        elif result.get("api_error") == "max_output_tokens":
            stop = "max_tokens"
        elif result.get("subtype") == "error_max_structured_output_retries":
            stop = "schema_enforcement_failed"
        elif result.get("is_error"):
            # Such as a used-up plan limit or an expired login. The next listing would fail too.
            # When Claude Code itself gives up, the reason is in "errors" and there is no "result".
            reason = result.get("result") or " ".join(map(str, result.get("errors") or []))
            raise ModelError(f"Claude Code failed: {_short(reason)}", fatal=True)
        else:
            stop = "end_turn" if output is not None else "schema_enforcement_failed"
        # The usage covers all attempts that Claude Code made, which is right for the cost.
        return Answer(json.dumps(output), stop, _usage(result.get("usage") or {}))


def _usage(usage: dict[str, Any]) -> Usage:
    for_an_hour = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
    return Usage(
        input_tokens=(usage.get("input_tokens") or 0) + for_an_hour * _HOUR_CACHE_FACTOR,
        cache_write_tokens=(usage.get("cache_creation_input_tokens") or 0) - for_an_hour,
        cache_read_tokens=usage.get("cache_read_input_tokens") or 0,
        output_tokens=usage.get("output_tokens") or 0,
    )


def _short(message: object) -> str:
    return " ".join(str(message or "it gave no reason").split())[:300]
