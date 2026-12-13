import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}")


def source_url(value: str, hosts: frozenset[str]) -> str:
    if (
        len(value) > 2000
        or not value.isascii()
        or re.search(r"[\x00-\x20\x7f\\]|%(?![0-9a-fA-F]{2})", value)
    ):
        raise ValueError("Invalid source URL")
    parts = urlsplit(value)
    host = parts.hostname
    if (
        parts.scheme != "https"
        or host not in hosts
        or parts.netloc.lower() not in {host, f"{host}:443"}
    ):
        raise ValueError("Expected HTTPS on an exact approved host, port 443")
    return urlunsplit(("https", host, parts.path or "/", parts.query, ""))


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")
    name: str = Field(min_length=1, max_length=200)
    approval: Literal["APPROVED", "LOCAL_ONLY", "HOLD", "REJECTED"] = "HOLD"
    adapter: Literal["rss", "telegram"] = "rss"
    permission_ref: str = Field(
        default="", max_length=200, pattern=r"^[A-Za-z0-9._:/-]*$"
    )
    enabled: bool = False
    allow_fetch: bool = False
    allow_store: bool = False
    endpoint: str
    allowed_hosts: frozenset[str] = Field(min_length=1, max_length=20)
    retain_summary: bool = False
    retain_text: bool = False
    interval_seconds: int = Field(default=900, ge=1, le=86400)
    timeout_seconds: float = Field(default=8, gt=0, le=30)
    circuit_failures: int = Field(default=3, ge=1, le=10)
    circuit_seconds: int = Field(default=1800, ge=1, le=86400)

    @model_validator(mode="after")
    def validate_source(self):
        if any(
            len(host) > 253 or not _HOST.fullmatch(host) for host in self.allowed_hosts
        ):
            raise ValueError("Allowlist requires exact lowercase DNS hostnames")
        canonical = source_url(self.endpoint, self.allowed_hosts)
        if self.endpoint != canonical or "?" in self.endpoint:
            raise ValueError("Use a canonical feed endpoint without query or fragment")
        if self.approval in {"APPROVED", "LOCAL_ONLY"} and not self.permission_ref:
            raise ValueError(
                "Enabled sources require a documented permission reference"
            )
        if self.adapter == "telegram" and not re.fullmatch(
            r"https://t\.me/s/[a-z0-9_]{5,32}", self.endpoint
        ):
            raise ValueError("Use the public Telegram channel preview")
        if "\x00" in self.name or not self.name.strip():
            raise ValueError("Expected a nonempty source name")
        return self

    def allows_fetch(self, *, allow_local: bool = False) -> bool:
        return self.enabled and self.allow_fetch and self.approval_allows(allow_local)

    def allows_store(self, *, allow_local: bool = False) -> bool:
        return self.enabled and self.allow_store and self.approval_allows(allow_local)

    def approval_allows(self, allow_local: bool) -> bool:
        return self.approval == "APPROVED" or (
            allow_local and self.approval == "LOCAL_ONLY"
        )


@dataclass(frozen=True)
class Publication:
    provider_id: str | None
    original_url: str
    canonical_url: str
    headline: str
    summary: str | None
    published_at: datetime
    timestamp_kind: Literal["published", "updated"] = "published"
    text: str | None = None
    attachments: tuple[dict, ...] = ()


@dataclass(frozen=True)
class ParsedPage:
    publications: tuple[Publication, ...]
    rejected: int = 0
    cursor: str | None = None


class NewsAdapter(Protocol):
    """A normalization contract shared by feeds and future approved API adapters."""

    key: str
    accept: str

    def parse(
        self, body: bytes, source: SourceConfig, cursor: str | None
    ) -> ParsedPage: ...

    def request_url(self, source: SourceConfig, cursor: str | None) -> str: ...


class CollectorError(Exception):
    """A fixed, safe reason code without source content or connection details."""


MAX_BODY_BYTES = 1_048_576
