"""The Claude Code provider, with a small script in place of the `claude` command."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from job_scorer import cli
from job_scorer.claude_cli import ClaudeCli
from job_scorer.model import ModelError, Request
from job_scorer.prices import Usage
from job_scorer.prompt import Assessment
from tests.conftest import assessment
from tests.test_cli import SCORE

REQUEST = Request("claude-opus-5-6", "medium", 6000, "my resume", "a listing")
PLAN = {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}
USAGE = {
    "input_tokens": 2,
    "cache_creation_input_tokens": 1000,
    "cache_read_input_tokens": 5,
    "output_tokens": 700,
    "cache_creation": {"ephemeral_1h_input_tokens": 900},
}

SCRIPT = """\
#!{python}
import json, os, pathlib, sys
here = pathlib.Path(__file__).parent
if sys.argv[1:] == ["auth", "status"]:
    print((here / "status").read_text())
    sys.exit()
call = {{"args": sys.argv[1:], "stdin": sys.stdin.read(), "env": dict(os.environ), "files": os.listdir()}}
with (here / "calls").open("a") as file:
    file.write(json.dumps(call) + "\\n")
print((here / "answer").read_text())
"""


class Command:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        script = folder / "claude"
        script.write_text(SCRIPT.format(python=sys.executable))
        script.chmod(0o755)
        self.status(PLAN)
        self.answer(structured_output=assessment().model_dump())

    def status(self, status: Any) -> None:
        (self.folder / "status").write_text(json.dumps(status))

    def answer(self, **fields: Any) -> None:
        result = {"is_error": False, "stop_reason": "tool_use", "usage": USAGE, "result": ""}
        (self.folder / "answer").write_text(json.dumps(result | fields))

    @property
    def calls(self) -> list[dict[str, Any]]:
        path = self.folder / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Command:
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    return Command(folder)


def test_answer(command: Command) -> None:
    answer = ClaudeCli().complete(REQUEST)
    assert Assessment.model_validate_json(answer.text) == assessment()
    assert answer.stop_reason == "end_turn"
    # 900 tokens were stored for an hour, which costs twice the input price.
    assert answer.usage == Usage(1802, 100, 5, 700)


def test_resume_is_not_an_argument_and_tools_are_off(command: Command) -> None:
    ClaudeCli().complete(REQUEST)
    (call,) = command.calls
    assert call["stdin"] == "my resume\n\na listing"
    assert "my resume" not in str(call["args"])
    assert call["args"][call["args"].index("--tools") + 1] == ""
    assert {"--safe-mode", "--strict-mcp-config", "--no-session-persistence"} <= set(call["args"])
    assert call["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "6000"
    assert call["files"] == []


def test_email_address_is_not_passed_on(command: Command, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_USER_EMAIL", "me@example.com")
    ClaudeCli().complete(REQUEST)
    assert "me@example.com" not in json.dumps(command.calls)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"result": None, "errors": ["Reached the", "maximum"]}, "Reached the maximum"),
        ({"result": ""}, "gave no reason"),
    ],
)
def test_errors_say_why(command: Command, fields: dict[str, Any], message: str) -> None:
    command.answer(is_error=True, **fields)
    with pytest.raises(ModelError, match=message) as error:
        ClaudeCli().complete(REQUEST)
    assert error.value.fatal


@pytest.mark.parametrize(
    ("fields", "stop"),
    [
        ({"api_error": "max_output_tokens"}, "max_tokens"),
        ({"subtype": "error_max_structured_output_retries"}, "schema_enforcement_failed"),
        ({"stop_reason": "refusal"}, "refusal"),
    ],
)
def test_one_bad_answer_does_not_stop_the_run(command: Command, fields: dict[str, Any], stop: str) -> None:
    command.answer(is_error=True, **fields)
    answer = ClaudeCli().complete(REQUEST)
    assert answer.stop_reason == stop
    assert answer.usage.output_tokens == 700  # and still counts


def test_billed_credentials_are_not_passed_on(command: Command, monkeypatch: pytest.MonkeyPatch) -> None:
    names = {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK"}
    for name in names:
        monkeypatch.setenv(name, "x")
    ClaudeCli().complete(REQUEST)
    assert not names & set(command.calls[0]["env"])


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ({"loggedIn": False}, "not logged in"),
        ("odd", "not logged in"),
        (PLAN | {"authMethod": "console"}, "would be billed"),
        (PLAN | {"subscriptionType": None}, "would be billed"),
    ],
)
def test_only_a_plan_login_is_used(command: Command, status: Any, message: str) -> None:
    command.status(status)
    with pytest.raises(ModelError, match=message):
        ClaudeCli()


def test_not_installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ModelError, match="not installed"):
        ClaudeCli()


def test_used_up_plan_stops_the_run(command: Command, capsys: pytest.CaptureFixture[str]) -> None:
    command.answer(is_error=True, result="You've hit your limit")
    assert cli.main([*SCORE, "--provider", "claude-cli", "--yes"]) == 1
    assert len(command.calls) == 1
    assert "hit your limit" in capsys.readouterr().out


@pytest.mark.parametrize(("stop", "expected"), [("refusal", "refusal"), ("x", "schema_enforcement_failed")])
def test_no_output(command: Command, stop: str, expected: str) -> None:
    command.answer(stop_reason=stop)
    assert ClaudeCli().complete(REQUEST).stop_reason == expected


def test_output_that_is_not_json(command: Command) -> None:
    (command.folder / "answer").write_text("error: unknown option")
    with pytest.raises(ModelError, match="unknown option"):
        ClaudeCli().complete(REQUEST)


def test_whole_run(command: Command, capsys: pytest.CaptureFixture[str]) -> None:
    run = [*SCORE, "--provider", "claude-cli", "--yes"]
    assert cli.main(run) == 0
    output = capsys.readouterr()
    assert "Ran on your Claude plan" in output.out
    assert "what the API would charge" in output.err
    assert len(command.calls) == 4
    assert cli.main(run) == 0
    assert len(command.calls) == 4  # cached
    assert cli.main([*SCORE, "--provider", "api"]) == 2  # but not for the API


def test_problem_before_the_run(command: Command, capsys: pytest.CaptureFixture[str]) -> None:
    command.status({"loggedIn": False})
    assert cli.main([*SCORE, "--provider", "claude-cli", "--yes"]) == 2
    assert "claude auth login" in capsys.readouterr().err
