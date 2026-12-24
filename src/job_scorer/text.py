"""Cleans text from outside: listings, the resume, and what the model writes."""

import html
import re
import unicodedata
from html.parser import HTMLParser

_BLOCKS = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "section"}
_SKIPPED = {"script", "style", "template", "noscript"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIPPED:
            self._skipping += 1
        elif tag in _BLOCKS:
            self.parts.append("\n- " if tag == "li" else "\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED:
            self._skipping = max(0, self._skipping - 1)
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)


def html_to_text(source: str) -> str:
    parser = _TextExtractor()
    parser.feed(source)
    parser.close()
    return clean("".join(parser.parts))


def clean(text: str) -> str:
    """Drops control and invisible characters, which can drive a terminal or hide text from a reader."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    text = "".join(c for c in text if c == "\n" or unicodedata.category(c) not in {"Cc", "Cf", "Co", "Cs"})
    text = re.sub(r"[^\S\n]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def one_line(text: str) -> str:
    return " ".join(clean(text).split())


def unescape(text: str) -> str:
    return html.unescape(text)


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_LINK = re.compile(
    r"(?:https?://|www\.)\S+|\b(?:linkedin\.com|github\.com|gitlab\.com|x\.com|twitter\.com)/\S+",
    re.IGNORECASE,
)
# A phone number starts with +, ( or 0, or is grouped like 555-010-0199. Year ranges are neither.
_PHONE = re.compile(r"(?<![\w.])(?:[+(]\d|0\d)[\d\s().-]{6,}\d|\b\d{3}[-. ]\d{3}[-. ]\d{4}\b")


def remove_contact_details(resume: str) -> str:
    """Takes out what a score doesn't need. Names and street addresses can't be found reliably."""
    resume = _EMAIL.sub("[email]", resume)
    resume = _LINK.sub("[link]", resume)
    return _PHONE.sub("[phone]", resume)


MIN_QUOTE_LENGTH = 8


def _comparable(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.translate(str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"'}))
    text = re.sub(r"[\u2010-\u2015]", "-", text)
    text = re.sub(r"[*_`#]", "", text)
    return " ".join(text.split())


def is_quote_from(quote: str, source: str) -> bool:
    """Whether the quote is in the source, apart from case, spacing, typography and Markdown marks."""
    wanted = _comparable(quote).strip("\"' .")
    return len(wanted) >= MIN_QUOTE_LENGTH and wanted in _comparable(source)


# Phrases that a job listing has no reason to contain. A hit is only a warning for the reader.
_INJECTION = re.compile(
    r"\b(?:ignore|disregard|forget)\b.{0,30}\b(?:previous|prior|above|earlier|all|your)\b.{0,30}"
    r"\b(?:instructions?|prompts?|rules)\b"
    r"|\b(?:give|assign|award|rate|score)\b.{0,40}\b(?:full marks|maximum|highest|top|perfect|100|4/4)\b"
    r".{0,20}\b(?:score|rating|marks?|candidate)?"
    r"|\bsystem prompt\b|\b(?:language model|ai assistant|llm)s?\b.{0,40}\b(?:must|should|please)\b",
    re.IGNORECASE | re.DOTALL,
)


def looks_like_injection(text: str) -> bool:
    return _INJECTION.search(text) is not None
