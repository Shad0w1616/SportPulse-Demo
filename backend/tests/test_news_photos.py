import io
import os

import pytest
from app_factory import create_test_app
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import insert, update
from test_news_navigation import NOW, publication
from test_news_navigation import data as data
from test_news_navigation import database as database

from app.models import NewsPublicationContent, NewsSource
from app.news import photos
from app.news.access import NewsAudience
from app.news.content import content_previews, validated_content
from app.news.photos import PhotoCache, normalize_photo, photo_url
from app.news.source import CollectorError
from app.news.telegram import TelegramAdapter, telegram_sources
from app.news.transport import FeedResponse

URL = "https://cdn4.telesco.pe/file/example.jpg"
MEDIA = dict(kind="photo", provider_id="1:0", source_url=URL)


def image_bytes(size=(20, 10), *, format="PNG"):
    image = Image.new("RGB", size, "red")
    data = io.BytesIO()
    image.save(data, format=format)
    return data.getvalue()


def test_parser_extracts_album_photos_only_and_preserves_caption():
    source = next(s for s in telegram_sources() if s.slug == "telegram-hc-akbars")
    html = """<div data-post="hc_akbars/11">
      <img class="tgme_widget_message_user_photo" src="https://avatars.invalid/p.jpg">
      <div class="tgme_widget_message_grouped_wrap">
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/a.jpg')"></a>
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/b.jpg')"></a>
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://127.0.0.1/c.jpg')"></a>
      <a class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn4.telesco.pe/video.jpg')"></a>
      </div><div class="tgme_widget_message_text">КХЛ. Ак Барс объявил состав на матч</div>
      <time datetime="2026-11-22T09:00:00Z"></time></div>"""
    [post] = TelegramAdapter().parse(html.encode(), source, None).publications
    assert post.text == "КХЛ. Ак Барс объявил состав на матч"
    assert [item["source_url"].rsplit("/", 1)[-1] for item in post.attachments] == [
        "a.jpg",
        "b.jpg",
    ]
    assert [item["provider_id"] for item in post.attachments] == ["11:0", "11:1"]
    [photo_only] = (
        TelegramAdapter()
        .parse(
            html.replace(
                '<div class="tgme_widget_message_text">КХЛ. Ак Барс объявил состав на матч</div>',
                "",
            ).encode(),
            source,
            None,
        )
        .publications
    )
    assert photo_only.text == "" and len(photo_only.attachments) == 2
    assert "Фото из канала" in photo_only.headline
    assert validated_content("", photo_only.attachments)[1]
    [opt_out] = (
        TelegramAdapter()
        .parse(html.encode(), source.model_copy(update={"retain_text": False}), None)
        .publications
    )
    assert not opt_out.attachments and opt_out.text is None


@pytest.mark.parametrize(
    "url",
    [
        "http://cdn4.telesco.pe/x",
        "https://cdn4.telesco.pe.attacker.invalid/x",
        "https://127.0.0.1/x",
        "https://user@cdn4.telesco.pe/x",
        "https://cdn4.telesco.pe:8443/x",
        "https://cdn4.telesco.pe/x#fragment",
    ],
)
def test_only_approved_https_photo_urls(url):
    with pytest.raises(ValueError):
        photo_url(url)


def test_validate_and_resize_photo_without_metadata(monkeypatch):
    body = normalize_photo(image_bytes((1600, 900)))
    with Image.open(io.BytesIO(body)) as image:
        assert image.format == "JPEG" and image.size == (1280, 720)
        assert not image.getexif()
    for invalid in (
        b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
        b"<html>not a photo</html>",
        b"",
    ):
        with pytest.raises(CollectorError, match="invalid_photo"):
            normalize_photo(invalid)
    monkeypatch.setattr(photos, "MAX_PIXELS", 100)
    with pytest.raises(CollectorError, match="invalid_photo"):
        normalize_photo(image_bytes())


def test_fetch_rejects_redirect_and_uses_guarded_transport(monkeypatch):
    def request(source, url, headers, *, allow_local):
        assert source.allowed_hosts == {"cdn4.telesco.pe"} and allow_local
        assert headers["Accept"].startswith("image/")
        return FeedResponse(302, {"location": "https://127.0.0.1/private"})

    monkeypatch.setattr(photos, "fetch", request)
    with pytest.raises(CollectorError, match="photo_unavailable"):
        photos.download_photo(URL)


def test_disk_cache_survives_restart_and_has_bounded_eviction(tmp_path):
    body = normalize_photo(image_bytes())
    calls = []

    def download(url):
        calls.append(url)
        return body

    cache = PhotoCache(tmp_path, capacity_bytes=len(body) * 2, max_files=2)
    assert cache.get(1, MEDIA, "grant", downloader=download) == body
    restarted = PhotoCache(tmp_path, capacity_bytes=len(body) * 2, max_files=2)
    assert (
        restarted.get(1, MEDIA, "grant", allow_fetch=False, downloader=download) == body
    )
    assert len(calls) == 1
    with pytest.raises(CollectorError, match="source_disabled"):
        restarted.get(2, MEDIA, "grant", allow_fetch=False, downloader=download)
    restarted.get(2, MEDIA, "grant", downloader=download)
    restarted.get(3, MEDIA, "grant", downloader=download)
    assert len(list(tmp_path.glob("*.jpg"))) == 2
    assert sum(p.stat().st_size for p in tmp_path.glob("*.jpg")) <= len(body) * 2
    for path in tmp_path.glob("*.jpg"):
        os.utime(path, (0, 0))
    restarted.get(4, MEDIA, "grant", downloader=download)
    assert len(list(tmp_path.glob("*.jpg"))) == 1


def test_photo_endpoint_admission_applies_before_cached_bytes(
    data, tmp_path, monkeypatch
):
    identifier, source_id = publication(data, "fixture-photo")
    with data.engine.begin() as db:
        db.execute(
            update(NewsSource)
            .where(NewsSource.id == source_id)
            .values(allow_fetch=True)
        )
        db.execute(
            insert(NewsPublicationContent).values(
                publication_id=identifier,
                text="Фото с матча",
                attachments=[MEDIA],
                permission_ref="fixture-grant",
                retrieved_at=NOW,
            )
        )
        preview = content_previews(db, [identifier], NewsAudience.MEMBER)[identifier]
        assert preview["attachments"] == [
            {
                "kind": "photo",
                "url": f"/api/v1/me/news/publications/{identifier}/photos/0",
            }
        ]
        assert content_previews(db, [identifier], NewsAudience.PUBLIC) == {}
    body = normalize_photo(image_bytes())
    calls = []

    def download(url):
        calls.append(url)
        return body

    monkeypatch.setattr(photos, "download_photo", download)
    app = create_test_app()
    app.state.news_photos = PhotoCache(tmp_path)
    endpoint = f"/api/v1/me/news/publications/{identifier}/photos/0"
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get(endpoint).status_code == 401
        client.cookies.set("sp_test_session", data.tokens[0])
        response = client.get(endpoint)
        assert response.status_code == 200 and response.content == body
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert client.get(endpoint).content == body and len(calls) == 1
        assert client.get(endpoint[:-1] + "1").status_code == 404
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source_id)
                .values(allow_fetch=False)
            )
        assert client.get(endpoint).status_code == 200
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source_id)
                .values(approval="HOLD")
            )
        assert client.get(endpoint).status_code == 404 and len(calls) == 1
