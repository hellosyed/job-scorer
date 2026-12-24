import io
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from job_scorer import cli
from job_scorer.listings import make_listing
from job_scorer.report import as_markdown
from job_scorer.scoring import Result, check
from tests.conftest import RESUME, StubModel, assessment

EXAMPLES = Path(__file__).parent.parent / "examples"
SCORE = ["score", "--resume", str(EXAMPLES / "resume.md"), "--file", str(EXAMPLES / "listings.json")]


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> StubModel:
    """Stands where the paid model would be."""
    stub = StubModel()
    monkeypatch.setattr(cli, "Claude", lambda: stub)
    return stub


def test_fake_run_from_start_to_end(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([*SCORE, "--fake"]) == 0
    output = capsys.readouterr().out
    assert output.index("Made-up Maps") < output.index("Pretend Parcels") < output.index("Fictional Fitness")
    assert '"Ran 40 Kubernetes clusters on AWS' in output
    assert "instructions aimed at AI tools" in output
    assert "Made by the fake model" in output


def test_contact_details_never_reach_the_model_or_the_output(
    model: StubModel, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert cli.main([*SCORE, "--yes"]) == 0
    assert len(model.sent) == 4
    written = "".join(path.read_text() for path in (tmp_path / "cache").rglob("*.json"))
    captured = capsys.readouterr()
    for text in (repr(model.sent), captured.out, captured.err, written):
        assert "robin@example.com" not in text
        assert "010 0199" not in text


def test_dry_run_calls_nothing(model: StubModel, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([*SCORE, "--dry-run", "--yes"]) == 0
    captured = capsys.readouterr()
    assert not model.counted
    assert "about $0." in captured.err
    assert "Hard cap: $1.0000" in captured.err
    assert "Senior iOS Engineer | Fictional Fitness" in captured.out


def test_no_spending_without_a_yes(model: StubModel, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    assert cli.main(SCORE) == 2
    monkeypatch.setattr("sys.stdin", Terminal("\n"))
    assert cli.main(SCORE) == 0
    assert not model.counted
    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    assert cli.main(SCORE) == 0
    assert len(model.sent) == 4


def test_cached_run_needs_no_yes(model: StubModel, monkeypatch: pytest.MonkeyPatch) -> None:
    cli.main([*SCORE, "--yes"])
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert cli.main(SCORE) == 0
    assert len(model.sent) == 4
    assert cli.main(["clear-cache"]) == 0
    assert cli.main(SCORE) == 2


def test_fake_results_are_not_cached(model: StubModel) -> None:
    cli.main([*SCORE, "--fake"])
    cli.main([*SCORE, "--yes"])
    assert len(model.sent) == 4


def test_cap_from_the_command_line(model: StubModel, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([*SCORE, "--yes", "--max-cost", "0.15"]) == 1
    captured = capsys.readouterr()
    assert "The cap may stop the run" in captured.err
    assert len(model.sent) == 1
    assert "Scored 1 of 4" in captured.out


def test_json_report_file(tmp_path: Path) -> None:
    path = tmp_path / "report.json"
    path.touch(mode=0o644)
    assert cli.main([*SCORE, "--fake", "--format", "json", "--output", str(path)]) == 0
    report = json.loads(path.read_text())
    assert report["provider"] == "fake"
    assert [result["score"] for result in report["results"]] == [100, 75, 25, 0]
    assert path.stat().st_mode & 0o077 == 0


def test_markdown_report_escapes_the_listing() -> None:
    listing = make_listing(
        title="SRE [x](http://e.example) <img>|", description="Go", url="https://a.example/>"
    )
    report = as_markdown(
        [Result(listing, check(assessment(), RESUME, listing)), Result(listing, problem="Not scored: down")],
        Decimal(0),
        Decimal(1),
        provider="fake",
    )
    assert r"SRE \[x\](http://e.example) \<img\>\|" in report
    assert "<https://a.example/>" in report
    assert "Not scored: down" in report


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--resume", "none.md", "--file", "x.json"], "can't read the resume"),
        (["--resume", "cv.pdf", "--file", "x.json"], "pdftotext"),
        (["--resume", str(EXAMPLES / "resume.md")], "at least one of"),
        (["--resume", str(EXAMPLES / "resume.md"), "--file", "none.json"], "can't read none.json"),
    ],
)
def test_usage_errors(args: list[str], message: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["score", *args]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("cap", ["0", "-1", "nan", "inf", "much"])
def test_bad_caps(cap: str) -> None:
    with pytest.raises(SystemExit):
        cli.main([*SCORE, f"--max-cost={cap}"])


def test_eval_command(capsys: pytest.CaptureFixture[str], model: StubModel) -> None:
    assert cli.main(["eval", "--fake"]) == 0
    assert "says nothing about Claude" in capsys.readouterr().out
    assert cli.main(["eval", "--dry-run"]) == 0
    assert not model.sent
    assert cli.main(["eval", "--yes", "--max-cost", "5"]) == 1
    assert len(model.sent) == 8


def test_missing_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([*SCORE, "--yes"]) == 1
    assert "ant auth login" in capsys.readouterr().out


def test_old_prices_give_a_warning(monkeypatch: Any, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "PRICES_STALE_AFTER_DAYS", -1)
    cli.main([*SCORE, "--dry-run"])
    assert "These prices are old" in capsys.readouterr().err
