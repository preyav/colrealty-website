"""
mls_sync/image_cache.py

Downloads MLS photos and stores them permanently in Django media storage
(local /media/ in dev, S3 in production). Returns permanent URLs that
never expire, replacing the short-lived signed MLS URLs.
"""
import random
import os
import hashlib
import logging
import time
import requests
from contextlib import closing
from pathlib import Path

logger = logging.getLogger(__name__)

# Download timeout per image
REQUEST_TIMEOUT = 15
REQUEST_DELAY = 0.3
# Only re-download if the file doesn't already exist
# (avoids re-downloading on every sync for unchanged listings)


def _get_cache_path(mls_id: str, index: int, url: str) -> str:
    """Return a stable relative path like listings/ACT12345/photo_001.jpg"""
    ext = ".jpg"
    try:
        # grab extension from URL path before query string
        raw_path = url.split("?")[0].split("/")[-1]
        if "." in raw_path:
            ext = "." + raw_path.rsplit(".", 1)[-1].lower()
            if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                ext = ".jpg"
    except Exception:
        pass
    return f"listings/{mls_id}/photo_{index:03d}{ext}"


def _get_gallery_cache_path(mls_id: str, url: str) -> str:
    """Identify gallery photos independently of position and expiring credentials.

    MLS Grid puts its signed token in the URL *path*, before /images/.
    Only that provider-specific prefix is removed; other HTTPS sources
    retain their full paths (excluding ordinary query parameters).
    """
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.path:
        raise ValueError("Gallery photo requires an HTTPS URL with a path")

    stable_path = parsed.path
    if parsed.hostname.lower() == "media.mlsgrid.com":
        marker = "/images/"
        if marker not in stable_path:
            raise ValueError("MLS Grid gallery URL has no image identity")
        stable_path = marker + stable_path.split(marker, 1)[1]
        segments = stable_path.split("/")
        if len(segments) != 4 or segments[2] != mls_id or not segments[3]:
            raise ValueError("MLS Grid gallery image does not match MLS ID")

    source = f"{parsed.scheme}://{parsed.netloc.lower()}{stable_path}"
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]
    extension = Path(stable_path).suffix.lower()
    if extension not in (".jpg", ".jpeg", ".png", ".webp"):
        extension = ".jpg"
    return f"listings/{mls_id}/gallery/{digest}{extension}"


def _download_and_store(url: str, rel_path: str, max_attempts: int = 5) -> str | None:
    """
    Download URL and save it to Django default storage.

    Returns the permanent storage URL on success, or None on failure.
    """
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage

    # Already cached — no MLS request needed.
    if default_storage.exists(rel_path):
        return default_storage.url(rel_path)

    for attempt in range(max_attempts):
        try:
            # closing() releases the connection even on an early return or error.
            with closing(requests.get(
                url,
                timeout=REQUEST_TIMEOUT,
                stream=True,
            )) as resp:
                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After", "not provided")
                    logger.warning(
                        "Image cache: HTTP 429 for %s | Retry-After: %s",
                        rel_path,
                        retry_after,
                    )
                    raise PrimaryImageRateLimitError(
                        "Image caching stopped: HTTP 429",
                        status_code=resp.status_code,
                        retry_after=resp.headers.get("Retry-After"),
                    )

                if resp.status_code in (403, 503):
                    logger.warning(
                        "Image cache: HTTP %s for %s; stopping gallery recovery",
                        resp.status_code,
                        rel_path,
                    )
                    raise PrimaryImageBatchStopError(
                        f"Image caching stopped: HTTP {resp.status_code}",
                        status_code=resp.status_code,
                        retry_after=resp.headers.get("Retry-After"),
                    )

                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "").lower()
                if not content_type.startswith("image/"):
                    logger.warning("Image cache: non-image response for %s", rel_path)
                    return None

                declared_size = resp.headers.get("Content-Length")
                if declared_size and int(declared_size) > PRIMARY_MAX_BYTES:
                    logger.warning("Image cache: image too large for %s", rel_path)
                    return None

                chunks = []
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > PRIMARY_MAX_BYTES:
                        logger.warning("Image cache: download size cap hit for %s", rel_path)
                        return None
                    chunks.append(chunk)

                if total < 1000:
                    logger.warning(
                        "Image cache: suspiciously small response for %s", rel_path
                    )
                    return None

                saved_path = default_storage.save(
                    rel_path, ContentFile(b"".join(chunks))
                )
                return default_storage.url(saved_path)

        except (PrimaryImageRateLimitError, PrimaryImageBatchStopError):
            raise

        except Exception as e:
            logger.warning(
                "Image cache: failed to download %s — %s",
                rel_path,
                e,
            )

            if attempt < max_attempts - 1:
                wait = min(30, (2 ** attempt) + random.uniform(0, 1))
                time.sleep(wait)

    return None


def cache_listing_photos(
    mls_id: str,
    image_urls: list[str],
) -> tuple[str, list[str]]:
    """
    Download and permanently store MLS photos.

    The primary image receives additional retry attempts because it is
    used on listing cards and search results.

    Successfully cached images use permanent storage URLs.
    Failed images retain their original MLS URL as a temporary fallback.
    """
    if not image_urls:
        return "", []

    # Preserve the original MLS image ordering, but cache the main image
    # last so MLS Grid gets some breathing room before photo_000.
    permanent_urls = list(image_urls)

    # Reject ambiguous sources: two different signed URLs with the same stable
    # path cannot safely be identified as separate photos. Do not download any.
    paths = [_get_gallery_cache_path(mls_id, url) if url else None for url in image_urls]
    nonempty_paths = [path for path in paths if path]
    if len(nonempty_paths) != len(set(nonempty_paths)):
        raise ValueError("Gallery contains ambiguous duplicate photo identities")

    image_order = list(range(1, len(image_urls)))
    image_order.append(0)

    for i in image_order:
        url = image_urls[i]

        if not url:
            continue

        rel_path = paths[i]

        # Main listing image is especially important.
        max_attempts = 7 if i == 0 else 5

        cached = _download_and_store(
            url,
            rel_path,
            max_attempts=max_attempts,
        )

        permanent_urls[i] = cached if cached else url

        # Give MLS Grid more breathing room.
        time.sleep(REQUEST_DELAY)

    main = permanent_urls[0] if permanent_urls else ""

    return main, permanent_urls


# Conservative limits for primary-photo recovery. No retry and no gallery.
PRIMARY_MAX_BYTES = 5 * 1024 * 1024


class PrimaryImageBatchStopError(Exception):
    """Stop primary-image recovery on HTTP 403 or 503."""

    def __init__(self, *args, status_code=None, retry_after=None):
        super().__init__(*args)
        self.status_code = status_code
        self.retry_after = retry_after


class PrimaryImageRateLimitError(Exception):
    """Stop primary-photo recovery when the image server returns HTTP 429."""

    def __init__(self, *args, status_code=None, retry_after=None):
        super().__init__(*args)
        self.status_code = status_code
        self.retry_after = retry_after


def cache_primary_photo(mls_id: str, url: str) -> str | None:
    """Cache only photo_000, with a hard per-image byte cap and one request."""
    from urllib.parse import urlparse
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage

    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        logger.warning("Primary cache: rejected invalid image URL for %s", mls_id)
        return None

    rel_path = _get_cache_path(mls_id, 0, url)
    if default_storage.exists(rel_path):
        return default_storage.url(rel_path)

    try:
        with requests.get(url, timeout=REQUEST_TIMEOUT, stream=True) as response:
            if response.status_code == 429:
                logger.warning("Primary cache: rate limited for %s; stopping", mls_id)
                raise PrimaryImageRateLimitError(
                    f"Primary image download rate limited (HTTP 429): {mls_id}",
                    status_code=response.status_code,
                    retry_after=response.headers.get("Retry-After"),
                )
            if response.status_code in (403, 503):
                raise PrimaryImageBatchStopError(
                    f"Primary image download stopped (HTTP {response.status_code})",
                    status_code=response.status_code,
                    retry_after=response.headers.get("Retry-After"),
                )
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "").lower()
            if not content_type.startswith("image/"):
                logger.warning("Primary cache: non-image response for %s", mls_id)
                return None
            declared_size = response.headers.get("Content-Length")
            if declared_size and int(declared_size) > PRIMARY_MAX_BYTES:
                logger.warning("Primary cache: image too large for %s", mls_id)
                return None
            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=65536):
                total += len(chunk)
                if total > PRIMARY_MAX_BYTES:
                    logger.warning("Primary cache: download size cap hit for %s", mls_id)
                    return None
                chunks.append(chunk)
            if total < 1000:
                logger.warning("Primary cache: image too small for %s", mls_id)
                return None
            saved_path = default_storage.save(rel_path, ContentFile(b"".join(chunks)))
            return default_storage.url(saved_path)
    except (requests.RequestException, OSError, ValueError) as exc:
        logger.warning("Primary cache: failed for %s: %s", mls_id, exc)
        return None
