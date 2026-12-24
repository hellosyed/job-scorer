import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

from job_scorer.cache import Cache
from job_scorer.listings import INFRA_TITLES, JobApi, ListingError, from_file

NOW = 1_800_000_000


def himalayas_job(number: int, **changes: Any) -> dict[str, Any]:
    return {
        "title": f"Platform Engineer {number}",
        "companyName": "Made-up Maps",
        "description": "<p>Kubernetes</p>",
        "applicationLink": f"https://himalayas.app/jobs/{number}?utm_source=api",
        "locationRestrictions": ["Germany"],
        "minSalary": 90000,
        "maxSalary": 100000,
        "currency": "EUR",
        "expiryDate": NOW + 60,
    } | changes


class Server:
    def __init__(self, *answers: Any, status: int = 200) -> None:
        self.answers = list(answers)
        self.status = status
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(self.status, json=self.answers.pop(0) if self.answers else {"jobs": []})


def api(server: Any, tmp_path: Path) -> JobApi:
    return JobApi(Cache(tmp_path / "feeds"), httpx2.MockTransport(server), now=lambda: NOW)


def test_himalayas(tmp_path: Path) -> None:
    jobs = [
        himalayas_job(1),
        himalayas_job(1),
        himalayas_job(2, expiryDate=NOW - 60),
        himalayas_job(3, title="Accountant"),
        himalayas_job(4, locationRestrictions=[]),
    ]
    server = Server({"jobs": jobs})
    found = api(server, tmp_path).himalayas("sre", "DE", INFRA_TITLES, 10)
    assert [x.title for x in found] == ["Platform Engineer 1", "Platform Engineer 4"]
    assert found[0].url == "https://himalayas.app/jobs/1?utm_source=api"
    assert found[0].location == "Remote (Germany)"
    assert found[0].salary == "90,000 to 100,000 EUR annual"
    assert found[0].source == "Himalayas"
    assert found[1].location == "Remote (worldwide)"
    assert dict(server.requests[0].url.params) == {"q": "sre", "page": "1", "country": "DE"}
    assert server.requests[0].headers["user-agent"].startswith("job-scorer/")


def test_paging_stops_at_the_limit_and_answers_are_cached(tmp_path: Path) -> None:
    server = Server({"jobs": [himalayas_job(1)]}, {"jobs": [himalayas_job(2), himalayas_job(3)]})
    client = api(server, tmp_path)
    for _ in range(2):
        assert len(client.himalayas("sre", None, ".", 2)) == 2
    assert len(server.requests) == 2


def test_paging_is_limited(tmp_path: Path) -> None:
    server = Server(*({"jobs": [himalayas_job(n, title="Accountant")]} for n in range(20)))
    assert api(server, tmp_path).himalayas("sre", None, INFRA_TITLES, 10) == []
    assert len(server.requests) == 5


def test_greenhouse(tmp_path: Path) -> None:
    def job(number: int, title: str, location: str) -> dict[str, Any]:
        return {
            "title": title,
            "location": {"name": location},
            "content": "&lt;p&gt;Terraform &amp;amp; AWS&lt;/p&gt;",
            "absolute_url": f"https://example.com/{number}",
        }

    jobs = [job(1, "SRE", "Remote, EU"), job(2, "SRE", "Berlin"), job(3, "Designer", "Remote")]
    server = Server({"jobs": jobs})
    client = api(server, tmp_path)
    found = client.greenhouse("acme", INFRA_TITLES, 10)
    assert [(x.url, x.description) for x in found] == [("https://example.com/1", "Terraform & AWS")]
    assert len(client.greenhouse("acme", INFRA_TITLES, 10, any_location=True)) == 2
    assert server.requests[0].url.path == "/v1/boards/acme/jobs"


def test_board_name_can_not_change_the_address(tmp_path: Path) -> None:
    server = Server()
    with pytest.raises(ListingError, match="not a Greenhouse board"):
        api(server, tmp_path).greenhouse("../../other", ".", 10)
    assert not server.requests


@pytest.mark.parametrize(
    ("status", "answer", "message"),
    [
        (404, {}, "no such job board"),
        (429, {}, "limiting requests"),
        (500, {}, "status 500"),
        (200, [], "no list of jobs"),
        (200, {"jobs": "none"}, "no list of jobs"),
    ],
)
def test_bad_answers(tmp_path: Path, status: int, answer: Any, message: str) -> None:
    with pytest.raises(ListingError, match=message):
        api(Server(answer, status=status), tmp_path).greenhouse("acme", ".", 10)


def test_no_connection(tmp_path: Path) -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("down", request=request)

    with pytest.raises(ListingError, match="can't reach"):
        api(fail, tmp_path).greenhouse("acme", ".", 10)


def test_bad_title_pattern(tmp_path: Path) -> None:
    with pytest.raises(ListingError, match="--title"):
        api(Server(), tmp_path).greenhouse("acme", "(", 10)


def test_json_file(tmp_path: Path) -> None:
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps([{"title": "S\x1bRE", "description": "Go", "url": "javascript:alert(1)"}]))
    (found,) = from_file(path)
    assert (found.title, found.url, found.source) == ("SRE", "", "file")


def test_text_file(tmp_path: Path) -> None:
    path = tmp_path / "job.md"
    path.write_text("# SRE at Example\n\nGo")
    (found,) = from_file(path)
    assert (found.title, found.description) == ("SRE at Example", "# SRE at Example\n\nGo")


@pytest.mark.parametrize("content", ["{", "{}", '[{"title": "no description"}]'])
def test_broken_json_file(tmp_path: Path, content: str) -> None:
    path = tmp_path / "jobs.json"
    path.write_text(content)
    with pytest.raises(ListingError):
        from_file(path)


def test_missing_and_empty_file(tmp_path: Path) -> None:
    with pytest.raises(ListingError, match="can't read"):
        from_file(tmp_path / "none.txt")
    (tmp_path / "empty.txt").write_text(" \n")
    with pytest.raises(ListingError, match="is empty"):
        from_file(tmp_path / "empty.txt")
