"""Listings from public job APIs that allow it, and from local files."""

import json
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2
from pydantic import BaseModel, ConfigDict, ValidationError

from job_scorer import __version__
from job_scorer.cache import Cache
from job_scorer.text import clean, html_to_text, one_line, unescape

HIMALAYAS_URL = "https://himalayas.app/jobs/api/search"
GREENHOUSE_URL = "https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
FEED_CACHE_SECONDS = 3600
MAX_PAGES = 5
MAX_RESPONSE_BYTES = 30_000_000
# Longer descriptions aren't cut, because a cut could hide a requirement. They are reported instead.
MAX_DESCRIPTION_CHARS = 40_000

INFRA_TITLES = (
    r"\b(sre|site reliability|reliability engineer|devops|devsecops|platform engineer\w*|infrastructure|"
    r"cloud (?:\w+ )?(?:engineer|architect)|kubernetes|production engineer|systems? engineer|observability)\b"
)


class ListingError(Exception):
    """Listings could not be read."""


class Listing(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    title: str
    description: str
    company: str = ""
    location: str = ""
    url: str = ""
    salary: str = ""
    source: str = "file"


def make_listing(**fields: str) -> Listing:
    """Every listing passes through here, so that none reaches the terminal or the model uncleaned."""
    description = clean(fields.pop("description"))
    values = {name: one_line(value) for name, value in fields.items()}
    if urlsplit(values.get("url", "")).scheme not in {"http", "https"}:
        values["url"] = ""
    return Listing(description=description, **values)


def from_file(path: Path) -> list[Listing]:
    """Reads a JSON list of listings, or one listing from a text or Markdown file."""
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ListingError(f"can't read {path}: {error}") from error
    if path.suffix.lower() != ".json":
        text = clean(content)
        if not text:
            raise ListingError(f"{path} is empty")
        return [make_listing(title=text.splitlines()[0].lstrip("# "), description=text)]
    try:
        entries = json.loads(content)
        if not isinstance(entries, list):
            raise ListingError(f"{path} must hold a JSON list of listings")
        found = [Listing.model_validate(entry) for entry in entries]
    except (json.JSONDecodeError, ValidationError) as error:
        raise ListingError(f"{path} is not a valid listings file: {error}") from error
    return [make_listing(**listing.model_dump()) for listing in found]


class JobApi:
    def __init__(
        self,
        cache: Cache,
        transport: httpx2.BaseTransport | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._cache = cache
        self._now = now
        self._http = httpx2.Client(
            transport=transport,
            timeout=30,
            headers={"User-Agent": f"job-scorer/{__version__}", "Accept": "application/json"},
        )

    def close(self) -> None:
        self._http.close()

    def _get(self, url: str, params: dict[str, str]) -> dict[str, Any]:
        full_url = str(httpx2.URL(url, params=params))
        cached = self._cache.get("feeds", full_url, max_age=FEED_CACHE_SECONDS)
        if isinstance(cached, dict):
            return cached
        host = urlsplit(url).hostname
        try:
            with self._http.stream("GET", full_url) as response:
                if response.status_code == 404:
                    raise ListingError(f"{host} has no such job board")
                if response.status_code == 429:
                    raise ListingError(f"{host} is limiting requests, try again later")
                if response.status_code != 200:
                    raise ListingError(f"{host} answered with status {response.status_code}")
                body = b""
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ListingError(f"the answer from {host} is too large")
            data = json.loads(body)
        except httpx2.HTTPError as error:
            raise ListingError(f"can't reach {host}: {type(error).__name__}") from error
        except ValueError as error:
            raise ListingError(f"{host} did not answer with JSON") from error
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            raise ListingError(f"the answer from {host} has no list of jobs")
        self._cache.put("feeds", full_url, data)
        return data

    def himalayas(self, query: str, country: str | None, title: str, limit: int) -> list[Listing]:
        """Searches Himalayas, where every job is remote. Its API terms are linked in the README."""
        return _select(self._himalayas_jobs(query, country), title, limit)

    def _himalayas_jobs(self, query: str, country: str | None) -> Iterator[Listing]:
        for page in range(1, MAX_PAGES + 1):
            params = {"q": query, "page": str(page)}
            if country:
                params["country"] = country
            jobs = self._get(HIMALAYAS_URL, params)["jobs"]
            if not jobs:
                return
            for job in jobs:
                if (job.get("expiryDate") or self._now()) < self._now():
                    continue
                countries = ", ".join(job.get("locationRestrictions") or []) or "worldwide"
                yield make_listing(
                    title=str(job.get("title") or ""),
                    company=str(job.get("companyName") or ""),
                    location=f"Remote ({countries})",
                    # The terms ask for this link, unchanged.
                    url=str(job.get("applicationLink") or ""),
                    salary=_salary(job),
                    source="Himalayas",
                    description=html_to_text(str(job.get("description") or "")),
                )

    def greenhouse(self, board: str, title: str, limit: int, any_location: bool = False) -> list[Listing]:
        """Reads the public job board of one company that uses Greenhouse."""
        if not re.fullmatch(r"[A-Za-z0-9_-]+", board):
            raise ListingError(f"{board!r} is not a Greenhouse board name")
        return _select(self._greenhouse_jobs(board, any_location), title, limit)

    def _greenhouse_jobs(self, board: str, any_location: bool) -> Iterator[Listing]:
        for job in self._get(GREENHOUSE_URL.format(board=board), {"content": "true"})["jobs"]:
            name = str(job.get("title") or "")
            location = str((job.get("location") or {}).get("name") or "")
            if not any_location and "remote" not in f"{name} {location}".lower():
                continue
            yield make_listing(
                title=name,
                company=str(job.get("company_name") or board),
                location=location,
                url=str(job.get("absolute_url") or ""),
                source="Greenhouse",
                description=html_to_text(unescape(str(job.get("content") or ""))),
            )


def _select(listings: Iterator[Listing], title: str, limit: int) -> list[Listing]:
    try:
        wanted = re.compile(title, re.IGNORECASE)
    except re.error as error:
        raise ListingError(f"--title is not a valid pattern: {error}") from error
    selected: list[Listing] = []
    seen: set[str] = set()
    if limit < 1:
        return selected
    for listing in listings:
        if listing.url in seen or not listing.description or not wanted.search(listing.title):
            continue
        seen.add(listing.url)
        selected.append(listing)
        if len(selected) == limit:
            break
    return selected


def _salary(job: dict[str, Any]) -> str:
    low, high = job.get("minSalary"), job.get("maxSalary")
    if not low and not high:
        return ""
    amounts = " to ".join(f"{amount:,}" for amount in (low, high) if amount)
    return f"{amounts} {job.get('currency') or ''} {job.get('salaryPeriod') or 'annual'}"
