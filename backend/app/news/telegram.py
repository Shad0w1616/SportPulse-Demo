import json
import re
from dataclasses import dataclass, field
from functools import cache
from html.parser import HTMLParser
from importlib.resources import files
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.news.normalize import publication_time, words
from app.news.photos import photo_url
from app.news.source import (
    MAX_BODY_BYTES,
    CollectorError,
    ParsedPage,
    Publication,
    SourceConfig,
)

_DATA = files("app").joinpath("data")
TEAM_NAME_VARIANTS = {
    "ak-bars-kazan": ("Ак Барса", "Ак Барсу", "Ак Барсом", "Ак Барсе"),
}
_OTHER = frozenset(
    {
        "нхл",
        "nhl",
        "мхл",
        "вхл",
        "ahl",
        "ахл",
        "жхл",
        "футбол",
        "рпл",
        "реклама",
        "erid",
    }
)
_HOCKEY = (
    "хокке",
    "матч",
    "шайб",
    "буллит",
    "звено",
    "форвард",
    "нападающ",
    "вратар",
    "защитник",
    "плей",
    "контракт",
    "тренер",
)
_TITLE_LIMIT = 180
_PAST_KHL = re.compile(
    r"\b(?:экс|бывш\w*) (?:игрок\w*|хоккеист\w*) (?:команд?\w* )?кхл\b"
)


class Channel(BaseModel):
    handle: str = Field(pattern=r"^[a-z0-9_]{5,32}$")
    name: str
    kind: Literal["league", "club", "news", "insider"]
    teams: tuple[str, ...]
    requires_hockey_context: bool = False

    @field_validator("handle", mode="before")
    @classmethod
    def canonical_handle(cls, value):
        return value.lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def editorial_scope(self):
        if self.kind == "club" and len(self.teams) != 1:
            raise ValueError("A club channel must belong to exactly one team")
        if self.kind != "club" and self.teams:
            raise ValueError("League, news and insider channels cover the league")
        return self

    @property
    def slug(self) -> str:
        return "telegram-" + self.handle.lower().replace("_", "-")

    @property
    def url(self) -> str:
        return f"https://t.me/s/{self.handle}"


@cache
def channels() -> tuple[Channel, ...]:
    manifest = json.loads(
        _DATA.joinpath("khl-telegram.json").read_text(encoding="utf-8")
    )
    return tuple(Channel.model_validate(row) for row in manifest["channels"])


def telegram_sources() -> tuple[SourceConfig, ...]:
    return tuple(
        SourceConfig(
            slug=row.slug,
            name=row.name,
            endpoint=row.url,
            allowed_hosts={"t.me"},
            approval="LOCAL_ONLY",
            permission_ref="local-telegram-metadata",
            enabled=True,
            allow_fetch=True,
            allow_store=True,
            adapter="telegram",
            retain_text=True,
            interval_seconds=1800,
        )
        for row in channels()
    )


@cache
def _club_aliases() -> tuple[str, ...]:
    catalog = json.loads(_DATA.joinpath("khl-2026-27.json").read_text(encoding="utf-8"))
    return tuple(
        {
            words(alias)
            for club in catalog["clubs"]
            for alias in (
                club["name"],
                *club["aliases"],
                *TEAM_NAME_VARIANTS.get(club["slug"], ()),
            )
            if words(alias)
        }
    )


def _is_khl(text: str, dedicated: bool, *, strict: bool = False) -> bool:
    normalized = words(text)
    terms = normalized.split()
    explicit = bool(
        {"кхл", "фонбеткхл", "khl"} & set(_PAST_KHL.sub("", normalized).split())
    )
    if (
        strict
        and not explicit
        and not any(
            term.startswith(("хокке", "шайб", "буллит", "клюшк")) for term in terms
        )
    ):
        return False
    if {"реклама", "erid"} & set(terms):
        return False
    if not explicit and (
        _OTHER.intersection(terms) or "сборная россии" in " ".join(terms)
    ):
        return False
    if explicit or dedicated:
        return True
    normalized = " " + " ".join(terms) + " "
    return any(term.startswith(_HOCKEY) for term in terms) and any(
        f" {alias} " in normalized for alias in _club_aliases()
    )


@dataclass
class _Post:
    id: str
    date: str = ""
    parts: list[str] = field(default_factory=list)
    photos: list[str] = field(default_factory=list)


class _Preview(HTMLParser):
    def __init__(self, handle: str):
        super().__init__(convert_charrefs=True)
        self.handle = handle
        self.depth = 0
        self.text_depth = None
        self.post = None
        self.posts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div":
            if self.post is None:
                match = re.fullmatch(
                    rf"{re.escape(self.handle)}/([0-9]+)",
                    attrs.get("data-post") or "",
                    re.IGNORECASE,
                )
                if match:
                    self.post = _Post(match[1])
                    self.depth = 1
                return
            self.depth += 1
            if "tgme_widget_message_text" in (attrs.get("class") or "").split():
                self.text_depth = self.depth
        if self.post is None:
            return
        if (
            tag == "a"
            and "tgme_widget_message_photo_wrap" in (attrs.get("class") or "").split()
        ):
            match = re.search(
                r"background-image\s*:\s*url\(\s*(['\"]?)(https://[^'\"\s)]+)\1\s*\)",
                attrs.get("style") or "",
            )
            if match and len(self.post.photos) < 20:
                try:
                    url = photo_url(match[2])
                except ValueError:
                    pass
                else:
                    if url not in self.post.photos:
                        self.post.photos.append(url)
        if tag == "time" and attrs.get("datetime"):
            self.post.date = attrs["datetime"]
        if tag == "br" and self.text_depth is not None:
            self.post.parts.append("\n")

    def handle_endtag(self, tag):
        if tag != "div" or self.post is None:
            return
        if self.text_depth == self.depth:
            self.text_depth = None
        self.depth -= 1
        if self.depth == 0:
            self.posts.append(self.post)
            self.post = None

    def handle_data(self, data):
        if self.post is not None and self.text_depth is not None:
            self.post.parts.append(data)


class TelegramAdapter:
    key = "telegram-khl-v3-photos"
    accept = "text/html"

    def request_url(self, source: SourceConfig, cursor: str | None) -> str:
        return source.endpoint

    def parse(
        self, body: bytes, source: SourceConfig, cursor: str | None
    ) -> ParsedPage:
        if len(body) > MAX_BODY_BYTES:
            raise CollectorError("body_too_large")
        handle = source.endpoint.rsplit("/", 1)[-1]
        preview = _Preview(handle)
        try:
            preview.feed(body.decode("utf-8-sig"))
            preview.close()
        except UnicodeError:
            raise CollectorError("invalid_telegram_html") from None
        if not preview.posts:
            raise CollectorError("no_public_telegram_posts")
        channel = next((row for row in channels() if row.handle == handle), None)
        dedicated = (
            channel is not None
            and channel.kind in {"club", "league"}
            and not channel.requires_hockey_context
        )
        publications = []
        rejected = 0
        for post in preview.posts:
            content = "".join(post.parts)
            lines = [
                " ".join(line.split())
                for line in content.splitlines()
                if len(words(line).split()) >= 3
            ]
            title = lines[0] if lines else ""
            if not title and post.photos and dedicated:
                title = f"Фото из канала «{channel.name}»"
            if not title or not _is_khl(
                content,
                dedicated,
                strict=bool(channel and channel.requires_hockey_context),
            ):
                continue
            if len(lines) > 1 and len(words(title).split()) <= 6:
                continuation = words(lines[1]).split()
                if len(continuation) >= 5 and any(
                    token.startswith(("контракт", "подпис")) for token in continuation
                ):
                    title = f"{title.rstrip('.!?')}. {lines[1]}"
            if len(title) > _TITLE_LIMIT:
                title = title[:_TITLE_LIMIT].rsplit(" ", 1)[0] + "…"
            try:
                published = publication_time(post.date)
            except ValueError:
                rejected += 1
                continue
            url = f"https://t.me/{handle}/{post.id}"
            text = "\n".join(
                " ".join(line.split()) for line in content.splitlines()
            ).strip()
            publications.append(
                Publication(
                    post.id,
                    url,
                    url,
                    title,
                    None,
                    published,
                    text=text if source.retain_text else None,
                    attachments=tuple(
                        dict(
                            kind="photo",
                            provider_id=f"{post.id}:{index}",
                            source_url=url,
                        )
                        for index, url in enumerate(post.photos)
                    )
                    if source.retain_text
                    else (),
                )
            )
        return ParsedPage(tuple(publications), rejected)
