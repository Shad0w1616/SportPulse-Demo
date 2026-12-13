"""Plain publication text and media references, admitted separately from metadata."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, ValidationError
from sqlalchemy import select

from app.models import NewsPublication, NewsPublicationContent, NewsSource
from app.news.access import NewsAudience, publication_allowed
from app.news.photos import photo_metadata
from app.news.source import CollectorError

MAX_TEXT = 65536
PREVIEW_LENGTH = 480


class MediaReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["photo", "video", "audio", "document"]
    provider_id: str = Field(min_length=1, max_length=512)
    source_url: HttpUrl
    mime_type: str | None = Field(default=None, max_length=120)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    duration_ms: int | None = Field(default=None, ge=0)


def validated_content(text, attachments):
    if (
        not isinstance(text, str)
        or (not text.strip() and not attachments)
        or "\x00" in text
        or len(text) > MAX_TEXT
    ):
        raise CollectorError("invalid_publication_text")
    try:
        media = TypeAdapter(list[MediaReference]).validate_python(list(attachments))
    except (ValidationError, TypeError):
        raise CollectorError("invalid_publication_media") from None
    if len(media) > 20 or any(
        row.source_url.scheme != "https"
        or row.source_url.username
        or row.source_url.password
        for row in media
    ):
        raise CollectorError("invalid_publication_media")
    return text, [row.model_dump(mode="json") for row in media]


def full_contents(db, ids, audience):
    # Metadata display/delivery grants do not grant access to the full text.
    if audience is not NewsAudience.MEMBER or not ids:
        return {}
    publication = NewsPublication.__table__
    content = NewsPublicationContent.__table__
    return {
        row.publication_id: dict(
            text=row.text,
            format="plain",
            attachments=photo_metadata(row.publication_id, row.attachments),
        )
        for row in db.execute(
            select(content)
            .join(publication, publication.c.id == content.c.publication_id)
            .where(
                content.c.publication_id.in_(ids),
                content.c.permission_ref == publication.c.permission_ref,
                publication_allowed(publication, audience),
            )
        )
    }


def content_previews(db, ids, audience):
    result = {}
    for identifier, value in full_contents(db, ids, audience).items():
        text = value["text"]
        preview = text[:PREVIEW_LENGTH]
        if len(text) > PREVIEW_LENGTH and " " in preview:
            preview = preview.rsplit(" ", 1)[0]
        result[identifier] = dict(
            available=True,
            preview=preview,
            has_more=len(preview) < len(text),
            format="plain",
            attachments=value["attachments"],
        )
    return result


def missing_content():
    return dict(
        available=False, preview=None, has_more=False, format="plain", attachments=[]
    )


def photo_attachment(db, publication_id, index, audience):
    if audience is not NewsAudience.MEMBER:
        return None
    publication = NewsPublication.__table__
    content = NewsPublicationContent.__table__
    source = NewsSource.__table__
    row = db.execute(
        select(content.c.attachments, content.c.permission_ref, source.c.allow_fetch)
        .join(publication, publication.c.id == content.c.publication_id)
        .join(source, source.c.id == publication.c.source_id)
        .where(
            content.c.publication_id == publication_id,
            content.c.permission_ref == publication.c.permission_ref,
            publication_allowed(publication, audience),
        )
    ).one_or_none()
    if (
        row is None
        or index >= len(row.attachments)
        or row.attachments[index].get("kind") != "photo"
    ):
        return None
    return row.attachments[index], row.permission_ref, row.allow_fetch
