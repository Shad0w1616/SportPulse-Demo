import re
import unicodedata
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field


def words(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(re.findall(r"[^\W_]+", value))


def canonical_url(value: str) -> str:
    if (
        len(value) > 2000
        or not value.isascii()
        or re.search(r"[\x00-\x20\x7f\\]", value)
    ):
        raise ValueError("URL must be ASCII, escaped, and at most 2000 characters")
    parts = urlsplit(value)
    port = parts.port
    host = parts.hostname
    if (
        parts.scheme not in {"http", "https"}
        or not host
        or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+invalid", host)
        or parts.username is not None
        or parts.netloc.endswith(":")
        or port == 0
        or re.search(r"%(?![0-9a-fA-F]{2})", value)
    ):
        raise ValueError("Expected an HTTP(S) fixture URL on a .invalid host")
    default_port = 443 if parts.scheme == "https" else 80
    authority = host if port in {None, default_port} else f"{host}:{port}"
    return urlunsplit((parts.scheme, authority, parts.path or "/", parts.query, ""))


def publication_time(value: str) -> datetime:
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?"
        r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
        value,
    ):
        raise ValueError("Expected an ISO 8601 timestamp with an explicit offset")
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except OverflowError as error:
        raise ValueError("Timestamp is outside the supported UTC range") from error


class FixtureArticle(BaseModel):
    fixture_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    source_id: str = Field(pattern=r"^source:synthetic-[a-z0-9-]{1,70}$")
    headline: str = Field(max_length=500)
    context: str = Field(default="", max_length=1000)
    url: str
    published_at: str

    def normalize(self) -> "Article":
        headline = " ".join(self.headline.split())
        if "\x00" in headline or not words(headline) or len(words(headline)) > 500:
            raise ValueError(
                "Expected a nonempty normalizable headline of at most 500 characters"
            )
        return Article(
            fixture_id=self.fixture_id,
            source_id=self.source_id,
            headline=headline,
            context=self.context,
            original_url=self.url,
            canonical_url=canonical_url(self.url),
            published_at=publication_time(self.published_at),
        )


class Article(BaseModel):
    fixture_id: str
    source_id: str
    headline: str
    context: str
    original_url: str
    canonical_url: str
    published_at: datetime
