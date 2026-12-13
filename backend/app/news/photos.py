"""Telegram photos: constrained fetching, image validation and a bounded disk cache."""

import hashlib
import io
import os
import re
import tempfile
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import time
from urllib.parse import urlsplit

from PIL import Image, ImageOps, UnidentifiedImageError

from app.news.source import CollectorError, SourceConfig, source_url
from app.news.transport import fetch

_CDN = re.compile(r"cdn[1-9][0-9]{0,2}\.telesco\.pe")
_CACHE_FILE = re.compile(r"[a-f0-9]{64}\.jpg")
_DOWNLOADS = BoundedSemaphore(2)
MAX_PIXELS = 8_000_000


def photo_url(value: str) -> str:
    host = urlsplit(value).hostname or ""
    if not _CDN.fullmatch(host) or urlsplit(value).fragment:
        raise ValueError("Unapproved photo URL")
    return source_url(value, frozenset({host}))


def photo_metadata(publication_id, attachments):
    result = []
    for index, item in enumerate(attachments[:20]):
        if item.get("kind") != "photo":
            continue
        try:
            photo_url(item["source_url"])
        except (ValueError, KeyError, TypeError):
            continue
        result.append(
            dict(
                kind="photo",
                url=f"/api/v1/me/news/publications/{publication_id}/photos/{index}",
            )
        )
    return result


def normalize_photo(body: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(body), formats=["JPEG", "PNG", "WEBP"]) as image:
            if (
                image.width * image.height > MAX_PIXELS
                or getattr(image, "n_frames", 1) != 1
            ):
                raise ValueError("Unsupported photo dimensions or animation")
            image.load()
            oriented = ImageOps.exif_transpose(image)
            if "A" in oriented.getbands() or "transparency" in oriented.info:
                rgba = oriented.convert("RGBA")
                flattened = Image.new("RGB", rgba.size, "white")
                flattened.paste(rgba, mask=rgba.getchannel("A"))
            else:
                flattened = oriented.convert("RGB")
            flattened.thumbnail((1280, 1280))
            output = io.BytesIO()
            flattened.save(output, format="JPEG", quality=85)
            result = output.getvalue()
            if len(result) > 2 * 1024 * 1024:
                raise ValueError("Encoded photo too large")
            return result
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise CollectorError("invalid_photo") from None


def download_photo(url: str) -> bytes:
    url = photo_url(url)
    host = urlsplit(url).hostname
    source = SourceConfig(
        slug="telegram-photo",
        name="Telegram photo",
        endpoint=f"https://{host}/",
        allowed_hosts={host},
        approval="LOCAL_ONLY",
        permission_ref="local-telegram-metadata",
        enabled=True,
        allow_fetch=True,
        allow_store=True,
        timeout_seconds=8,
    )
    # The shared transport pins a public DNS address, verifies TLS, rejects
    # redirects/compression and limits the response to 1 MiB and eight seconds.
    response = fetch(
        source, url, {"Accept": "image/jpeg,image/png,image/webp"}, allow_local=True
    )
    if response.status != 200:
        raise CollectorError("photo_unavailable")
    return normalize_photo(response.body)


class PhotoCache:
    def __init__(
        self,
        directory: Path,
        *,
        capacity_bytes=512 * 1024 * 1024,
        ttl_seconds=7 * 86400,
        max_files=2000,
    ):
        self.directory = directory
        self.capacity = capacity_bytes
        self.ttl = ttl_seconds
        self.max_files = max_files
        self.lock = Lock()

    def _prune(self, incoming):
        for path in self.directory.glob(".photo-*.tmp"):
            if (
                path.is_file()
                and not path.is_symlink()
                and time() - path.stat().st_mtime > 3600
            ):
                path.unlink()
        rows = []
        for path in self.directory.glob("*.jpg"):
            if not _CACHE_FILE.fullmatch(path.name) or path.is_symlink():
                continue
            stat = path.stat()
            if time() - stat.st_mtime > self.ttl:
                path.unlink()
            else:
                rows.append((stat.st_mtime, stat.st_size, path))
        total = sum(row[1] for row in rows)
        count = len(rows)
        for _, size, path in sorted(rows):
            if total + incoming <= self.capacity and count < self.max_files:
                break
            path.unlink()
            total -= size
            count -= 1

    def get(
        self,
        publication_id,
        attachment,
        permission_ref,
        *,
        allow_fetch=True,
        downloader=None,
    ):
        url = photo_url(attachment["source_url"])
        key = hashlib.sha256(
            f"{publication_id}/{permission_ref}/{attachment['provider_id']}/{url}".encode()
        ).hexdigest()
        target = self.directory / (key + ".jpg")
        with self.lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            if (
                target.is_file()
                and not target.is_symlink()
                and time() - target.stat().st_mtime <= self.ttl
            ):
                body = target.read_bytes()
                os.utime(target, None)
                return body
        if not allow_fetch:
            raise CollectorError("source_disabled")
        if not _DOWNLOADS.acquire(timeout=10):
            raise CollectorError("photo_busy")
        try:
            body = (downloader or download_photo)(url)
        finally:
            _DOWNLOADS.release()
        if len(body) > self.capacity:
            raise CollectorError("photo_cache_full")
        with self.lock:
            self._prune(len(body))
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=self.directory, prefix=".photo-", suffix=".tmp", delete=False
                ) as output:
                    temporary = Path(output.name)
                    output.write(body)
                os.chmod(temporary, 0o660)
                os.replace(temporary, target)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return body
