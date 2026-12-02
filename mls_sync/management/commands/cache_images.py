"""
mls_sync/management/commands/cache_images.py

Caches MLS images permanently using Media URLs already stored in the
Listing/Rental database records.

IMPORTANT:
This command does NOT scan the MLS Grid Property feed. The normal
incremental MLS sync is responsible for receiving Media URLs and storing
them in image_urls. This command processes a small, bounded database
backlog and copies those images into permanent storage.

Run manually:
    python manage.py cache_images
    python manage.py cache_images --mls-id ACT220365592
    python manage.py cache_images --limit 10
"""

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
import re

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from common.media_storage import media_storage_key
from listings.models import Listing
from rentals.models import Rental
from mls_sync.image_cache import cache_primary_photo, cache_listing_photos, _get_gallery_cache_path, PrimaryImageRateLimitError, PrimaryImageBatchStopError
from mls_sync.client import MLSClient, MLSClientError, MLSRateLimitError, MLSBatchStopError
from django.core.files.storage import default_storage
from mls_sync.image_cache import _get_cache_path


logger = logging.getLogger(__name__)

NOT_FOUND_FILE = Path("logs/cache_images_not_found.json")
NOT_FOUND_COOLDOWN_DAYS = 7

MAIN_IMAGE_COOLDOWN_FILE = Path("logs/cache_images_main_cooldown.json")
MAIN_IMAGE_COOLDOWN_HOURS = 12

RECOVERY_PAUSE_KEY = "__refresh_batch_pause_v1__"
RECOVERY_PAUSE_MINIMUMS = {
    403: timedelta(minutes=60),
    429: timedelta(minutes=30),
    503: timedelta(minutes=15),
}
RECOVERY_PAUSE_UNKNOWN_STATUS = timedelta(minutes=60)

DEFAULT_LIMIT = 10
MAX_GALLERY_IMAGES = 40


def _load_json_dict(path):
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        raise CommandError(f"Invalid JSON in cache file {path}.") from exc
    except UnicodeError as exc:
        raise CommandError(f"Cache file {path} is not valid UTF-8.") from exc
    except OSError as exc:
        raise CommandError(f"Unable to read cache file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise CommandError(f"Cache file {path} must contain a JSON object.")
    return data


def _save_json_dict(path, data):
    if not isinstance(data, dict):
        raise CommandError(f"Cache data for {path} must be a dictionary.")

    # Do not replace cooldown state that cannot be read and validated.
    _load_json_dict(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temporary_path = Path(f.name)
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())

        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def is_permanent_media_url(url):
    """Identify references belonging to configured public media storage."""
    return media_storage_key(url) is not None


def load_not_found_cache():
    return _load_json_dict(NOT_FOUND_FILE)


def save_not_found_cache(data):
    _save_json_dict(NOT_FOUND_FILE, data)


def load_main_image_cooldown():
    return _load_json_dict(MAIN_IMAGE_COOLDOWN_FILE)


def save_main_image_cooldown(data):
    _save_json_dict(MAIN_IMAGE_COOLDOWN_FILE, data)


def _parse_recovery_pause(pause):
    if not isinstance(pause, dict):
        raise CommandError("Shared recovery pause metadata is invalid.")

    expires_at = pause.get("expires_at")
    if not isinstance(expires_at, str):
        raise CommandError("Shared recovery pause expiration is invalid.")
    try:
        expiration = datetime.fromisoformat(expires_at)
        if expiration.tzinfo is None or expiration.utcoffset() is None:
            raise ValueError("timezone information is required")
        expiration = expiration.astimezone(timezone.utc)
    except (OverflowError, ValueError) as exc:
        raise CommandError(
            "Shared recovery pause expiration is invalid."
        ) from exc

    status_code = pause.get("status_code")
    if status_code is not None and (
        isinstance(status_code, bool) or not isinstance(status_code, int)
    ):
        raise CommandError("Shared recovery pause status is invalid.")
    source = pause.get("source")
    if not isinstance(source, str) or source not in ("mls", "primary_image"):
        raise CommandError("Shared recovery pause source is invalid.")
    return expiration


def _retry_after_expiration(retry_after, now):
    if not isinstance(retry_after, str):
        return None

    value = retry_after.strip()
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        try:
            expiration = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        try:
            if expiration.tzinfo is None:
                expiration = expiration.replace(tzinfo=timezone.utc)
            else:
                expiration = expiration.astimezone(timezone.utc)
        except (OverflowError, ValueError):
            return None
    else:
        if seconds < 0:
            return None
        try:
            expiration = now + timedelta(seconds=seconds)
        except OverflowError:
            return None

    return expiration if expiration > now else None


def _set_recovery_pause(main_cooldown, exc, now):
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, bool) or not isinstance(status_code, int):
        status_code = None

    minimum_duration = RECOVERY_PAUSE_MINIMUMS.get(
        status_code, RECOVERY_PAUSE_UNKNOWN_STATUS
    )
    minimum_expiration = now + minimum_duration
    server_expiration = _retry_after_expiration(
        getattr(exc, "retry_after", None), now
    )
    expiration = max(
        minimum_expiration,
        server_expiration or minimum_expiration,
    )

    if RECOVERY_PAUSE_KEY in main_cooldown:
        existing_pause = main_cooldown[RECOVERY_PAUSE_KEY]
        existing_expiration = _parse_recovery_pause(existing_pause)
        if existing_expiration > now:
            if existing_expiration >= expiration:
                return
            expiration = max(expiration, existing_expiration)

    source = (
        "mls"
        if isinstance(exc, (MLSRateLimitError, MLSBatchStopError))
        else "primary_image"
    )
    main_cooldown[RECOVERY_PAUSE_KEY] = {
        "expires_at": expiration.isoformat(),
        "status_code": status_code,
        "source": source,
    }


class Command(BaseCommand):
    help = (
        "Cache MLS images permanently using Media URLs already stored "
        "in Listing/Rental records"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--refresh-media",
            action="store_true",
            help="Fetch fresh primary Media for exactly one --mls-id (no bulk scan)",
        )
        parser.add_argument(
            "--refresh-gallery",
            action="store_true",
            help="Cache one record's stored gallery URLs; no MLS lookup or feed scan",
        )
        parser.add_argument(
            "--refresh-batch",
            action="store_true",
            help="Recover missing primary images in a bounded batch (max 10)",
        )
        parser.add_argument(
            "--mls-id",
            type=str,
            help="Cache images for a single record by MLS ID",
        )

        parser.add_argument(
            "--limit",
            type=int,
            default=DEFAULT_LIMIT,
            help=(
                "Max number of records to process in one run "
                f"(default: {DEFAULT_LIMIT})"
            ),
        )

        parser.add_argument(
            "--all",
            action="store_true",
            help=(
                "Allow active records even when their main image is "
                "already permanently cached"
            ),
        )

        parser.add_argument(
            "--rentals",
            action="store_true",
            help="Process Rental model instead of Listing model",
        )

    def _refresh_gallery(self, mls_id, use_rentals):
        """Cache one stored gallery, committing DB URLs only after full success."""
        Model = Rental if use_rentals else Listing
        record = Model.objects.filter(mls_id=mls_id).first()
        if record is None:
            raise CommandError(f"No {'Rental' if use_rentals else 'Listing'} record for {mls_id}")

        urls = record.image_urls or []
        if not isinstance(urls, list) or not urls or len(urls) > MAX_GALLERY_IMAGES:
            raise CommandError(f"Gallery must contain 1–{MAX_GALLERY_IMAGES} images")
        if any(not isinstance(u, str) or not u.strip() for u in urls):
            raise CommandError("Gallery contains an empty or invalid image URL")
        urls = [u.strip() for u in urls]

        # Validate every identity and signed-URL expiry before any downloads.
        # MLS Grid embeds expires= in the URL path rather than its query string.
        paths = []
        now = datetime.now(timezone.utc).timestamp()
        for url in urls:
            try:
                paths.append(_get_gallery_cache_path(mls_id, url))
            except ValueError as exc:
                raise CommandError(f"Unsafe gallery source: {exc}") from exc
            parsed = urlsplit(url)
            if parsed.hostname and parsed.hostname.lower() == "media.mlsgrid.com":
                match = re.search(r"(?:^|[&/?])expires=(\d+)(?:[&/]|$)", parsed.path)
                if not match:
                    raise CommandError("MLS Grid gallery URL has no verifiable expiration")
                if int(match.group(1)) <= now + 60:
                    raise CommandError(
                        "Stored MLS Grid gallery URL is expired or expiring; "
                        "obtain fresh media URLs before recovery"
                    )
        if len(paths) != len(set(paths)):
            raise CommandError("Gallery has duplicate photo identities")

        try:
            main, gallery = cache_listing_photos(mls_id, urls)
        except (PrimaryImageRateLimitError, PrimaryImageBatchStopError) as exc:
            raise CommandError(f"Gallery stopped by image server: {exc}") from exc
        except Exception as exc:
            raise CommandError(f"Gallery caching failed; database unchanged: {exc}") from exc

        if (len(gallery) != len(urls) or not main or main != gallery[0]
                or any(not is_permanent_media_url(u) for u in gallery)):
            raise CommandError("Incomplete gallery; database unchanged")

        # The download step can populate storage, but never partially updates DB.
        Model.objects.filter(pk=record.pk).update(
            main_image_url=main,
            image_urls=gallery,
        )
        self.stdout.write(self.style.SUCCESS(
            f"{mls_id}: cached all {len(gallery)} gallery images; "
            "status and other record fields unchanged"
        ))

    def _refresh_one(self, mls_id, use_rentals):
        """Opt-in single-ID recovery; no feed traversal or gallery mutation."""
        Model = Rental if use_rentals else Listing
        record = Model.objects.filter(mls_id=mls_id).first()
        if record is None:
            raise CommandError(f"No local record found for MLS ID {mls_id}")

        # Do not touch records whose existing permanent main photo is usable.
        existing = record.main_image_url or ""
        storage_key = media_storage_key(existing)
        if storage_key and default_storage.exists(storage_key):
            self.stdout.write(self.style.SUCCESS(
                f"{mls_id}: permanent primary image exists; skipping"
            ))
            return

        # S3 may already contain a photo even if the DB points to an expired URL.
        # Avoid an MLS request when an existing primary photo can be reused.
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            path = f"listings/{mls_id}/photo_000{ext}"
            if default_storage.exists(path):
                Model.objects.filter(pk=record.pk).update(
                    main_image_url=default_storage.url(path)
                )
                self.stdout.write(self.style.SUCCESS(
                    f"{mls_id}: reused existing primary image"
                ))
                return

        # Respect existing recovery cooldowns before contacting MLS Grid.
        now = datetime.now(timezone.utc)

        for cache, duration, label in (
            (load_main_image_cooldown(), timedelta(hours=MAIN_IMAGE_COOLDOWN_HOURS), "main-image"),
            (load_not_found_cache(), timedelta(days=NOT_FOUND_COOLDOWN_DAYS), "not-found"),
        ):
            timestamp = cache.get(mls_id)
            if not timestamp:
                continue
            try:
                recorded = datetime.fromisoformat(timestamp)
                if recorded.tzinfo is None:
                    recorded = recorded.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue

            if recorded + duration > now:
                self.stdout.write(self.style.WARNING(
                    f"{mls_id}: {label} cooldown active until "
                    f"{(recorded + duration).isoformat()}; skipping"
                ))
                return

        try:
            media = MLSClient().get_property_media(mls_id)
        except (MLSRateLimitError, MLSBatchStopError) as exc:
            cooldown = load_main_image_cooldown()
            cooldown[mls_id] = now.isoformat()
            save_main_image_cooldown(cooldown)
            raise CommandError(f"MLS recovery stopped: {exc}") from exc
        except MLSClientError as exc:
            cooldown = load_main_image_cooldown()
            cooldown[mls_id] = now.isoformat()
            save_main_image_cooldown(cooldown)
            raise CommandError(str(exc)) from exc
        urls = []
        for item in media:
            if not isinstance(item, dict):
                continue
            url = item.get("MediaURL") or item.get("MediaURLLarge") or item.get("MediaURLMedium")
            if isinstance(url, str) and url.strip():
                urls.append(url.strip())
        if not urls:
            cooldown = load_not_found_cache()
            cooldown[mls_id] = now.isoformat()
            save_not_found_cache(cooldown)
            self.stdout.write(self.style.WARNING(
                f"{mls_id}: MLS Grid returned no photo URL; unchanged"
            ))
            return

        try:
            cached_url = cache_primary_photo(mls_id, urls[0])
        except (PrimaryImageRateLimitError, PrimaryImageBatchStopError) as exc:
            cooldown = load_main_image_cooldown()
            cooldown[mls_id] = now.isoformat()
            save_main_image_cooldown(cooldown)
            raise CommandError(f"MLS image caching stopped: {exc}") from exc
        except Exception:
            cooldown = load_main_image_cooldown()
            cooldown[mls_id] = now.isoformat()
            save_main_image_cooldown(cooldown)
            raise

        if not cached_url or not is_permanent_media_url(cached_url):
            cooldown = load_main_image_cooldown()
            cooldown[mls_id] = now.isoformat()
            save_main_image_cooldown(cooldown)
            self.stdout.write(self.style.WARNING(
                f"{mls_id}: primary photo could not be cached; unchanged"
            ))
            return
        Model.objects.filter(pk=record.pk).update(main_image_url=cached_url)
        self.stdout.write(self.style.SUCCESS(
            f"{mls_id}: primary image recovered; gallery preserved"
        ))


    def _refresh_batch(self, limit, use_rentals):
        """Recover at most ten primary images without scanning the MLS feed."""
        import time

        Model = Rental if use_rentals else Listing
        model_name = "Rental" if use_rentals else "Listing"
        limit = max(0, min(limit, 10))
        recent_scan_limit = 30
        backlog_scan_limit = 110
        integrity_scan_limit = 20
        storage_check_limits = {
            "recovery_path_recent": 40,
            "recovery_path_backlog": 24,
            "integrity_url_recent": 10,
            "integrity_url_backlog": 10,
            "integrity_path_recent": 4,
            "integrity_path_backlog": 4,
        }
        scan_state_key = "__refresh_batch_scan_v1__"

        now = datetime.now(timezone.utc)
        main_cooldown = load_main_image_cooldown()
        if RECOVERY_PAUSE_KEY in main_cooldown:
            pause = main_cooldown[RECOVERY_PAUSE_KEY]
            pause_expiration = _parse_recovery_pause(pause)
            if pause_expiration > now:
                logger.warning(
                    "Primary image batch paused until %s",
                    pause_expiration.isoformat(),
                )
                return
            main_cooldown.pop(RECOVERY_PAUSE_KEY)
            save_main_image_cooldown(main_cooldown)

        not_found = load_not_found_cache()
        scan_state = main_cooldown.get(scan_state_key, {})
        if not isinstance(scan_state, dict):
            scan_state = {}

        def cooling_down(cache, mls_id, duration):
            timestamp = cache.get(mls_id)
            if not timestamp:
                return False
            try:
                failed_at = datetime.fromisoformat(timestamp)
                if failed_at.tzinfo is None:
                    failed_at = failed_at.replace(tzinfo=timezone.utc)
                return failed_at >= now - duration
            except (TypeError, ValueError):
                return False

        self.stdout.write(
            f"=== Bounded MLS Primary Image Recovery [{model_name}] ==="
        )

        # Inspect a bounded mix of recently modified and older local records.
        # Reserving backlog capacity prevents new inventory from starving
        # older records; looking at recent records prevents an old backlog
        # from hiding newly modified rentals or listings.
        qs = (
            Model.objects.filter(status="active")
            .exclude(mls_id__isnull=True)
            .exclude(mls_id="")
        )
        recent_cutoff = now - timedelta(hours=24)

        recent_qs = qs.filter(
            mls_modification_timestamp__gte=recent_cutoff
        ).order_by("-mls_modification_timestamp", "pk")
        backlog_qs = qs.filter(
            Q(mls_modification_timestamp__lt=recent_cutoff)
            | Q(mls_modification_timestamp__isnull=True)
        ).order_by("created_at", "pk")

        def scan_window(queryset, cursor_name, timestamp_field, ordering,
                        window_size, descending=False):
            cursor = scan_state.get(cursor_name)
            cursor_timestamp = None
            cursor_pk = None
            if isinstance(cursor, dict):
                try:
                    cursor_timestamp = datetime.fromisoformat(
                        cursor["timestamp"]
                    )
                    if cursor_timestamp.tzinfo is None:
                        cursor_timestamp = cursor_timestamp.replace(
                            tzinfo=timezone.utc
                        )
                    cursor_pk = Model._meta.pk.to_python(cursor["pk"])
                except (KeyError, TypeError, ValueError):
                    cursor_timestamp = None
                    cursor_pk = None

            ordered = queryset.order_by(*ordering)
            if cursor_timestamp is None or cursor_pk is None:
                return list(ordered[:window_size])

            if descending:
                after_cursor = (
                    Q(**{f"{timestamp_field}__lt": cursor_timestamp})
                    | Q(**{
                        timestamp_field: cursor_timestamp,
                        "pk__gt": cursor_pk,
                    })
                )
                before_cursor = (
                    Q(**{f"{timestamp_field}__gt": cursor_timestamp})
                    | Q(**{
                        timestamp_field: cursor_timestamp,
                        "pk__lte": cursor_pk,
                    })
                )
            else:
                after_cursor = (
                    Q(**{f"{timestamp_field}__gt": cursor_timestamp})
                    | Q(**{
                        timestamp_field: cursor_timestamp,
                        "pk__gt": cursor_pk,
                    })
                )
                before_cursor = (
                    Q(**{f"{timestamp_field}__lt": cursor_timestamp})
                    | Q(**{
                        timestamp_field: cursor_timestamp,
                        "pk__lte": cursor_pk,
                    })
                )

            rows = list(ordered.filter(after_cursor)[:window_size])
            if len(rows) < window_size:
                rows.extend(
                    ordered.filter(before_cursor)[:window_size - len(rows)]
                )
            return rows

        recent_cursor = f"{model_name.lower()}_recent"
        backlog_cursor = f"{model_name.lower()}_backlog"
        recent_integrity_cursor = (
            f"{model_name.lower()}_integrity_recent"
        )
        backlog_integrity_cursor = (
            f"{model_name.lower()}_integrity_backlog"
        )
        streams = {
            recent_cursor: {
                "rows": scan_window(
                    recent_qs,
                    recent_cursor,
                    "mls_modification_timestamp",
                    ("-mls_modification_timestamp", "pk"),
                    recent_scan_limit,
                    descending=True,
                ),
                "timestamp_field": "mls_modification_timestamp",
                "group": "recent",
                "examined": 0,
                "next_index": 0,
            },
            backlog_cursor: {
                "rows": scan_window(
                    backlog_qs,
                    backlog_cursor,
                    "created_at",
                    ("created_at", "pk"),
                    backlog_scan_limit,
                ),
                "timestamp_field": "created_at",
                "group": "backlog",
                "examined": 0,
                "next_index": 0,
            },
            recent_integrity_cursor: {
                "rows": scan_window(
                    recent_qs,
                    recent_integrity_cursor,
                    "mls_modification_timestamp",
                    ("-mls_modification_timestamp", "pk"),
                    integrity_scan_limit,
                    descending=True,
                ),
                "timestamp_field": "mls_modification_timestamp",
                "group": "recent",
                "examined": 0,
                "next_index": 0,
            },
            backlog_integrity_cursor: {
                "rows": scan_window(
                    backlog_qs,
                    backlog_integrity_cursor,
                    "created_at",
                    ("created_at", "pk"),
                    integrity_scan_limit,
                ),
                "timestamp_field": "created_at",
                "group": "backlog",
                "examined": 0,
                "next_index": 0,
            },
        }

        storage_results = {}
        storage_check_count = {
            name: 0 for name in storage_check_limits
        }
        recovery_budget_names = (
            "recovery_path_recent",
            "recovery_path_backlog",
        )
        recovery_check_limit = sum(
            storage_check_limits[name] for name in recovery_budget_names
        )
        recovery_budget_redistribution = False

        def storage_exists(key, budget_name):
            if key not in storage_results:
                budget_limit = storage_check_limits[budget_name]
                if budget_name in recovery_budget_names:
                    if recovery_budget_redistribution:
                        other_budget = next(
                            name
                            for name in recovery_budget_names
                            if name != budget_name
                        )
                        budget_limit = (
                            recovery_check_limit
                            - storage_check_count[other_budget]
                        )
                    recovery_checks = sum(
                        storage_check_count[name]
                        for name in recovery_budget_names
                    )
                    if recovery_checks >= recovery_check_limit:
                        return None
                if (
                    storage_check_count[budget_name] >= budget_limit
                ):
                    return None
                storage_check_count[budget_name] += 1
                storage_results[key] = default_storage.exists(key)
            return storage_results[key]

        def find_cached_path(record, group, source):
            budget_name = f"{source}_path_{group}"
            for ext in (".jpg", ".jpeg", ".png", ".webp"):
                path = f"listings/{record.mls_id}/photo_000{ext}"
                exists = storage_exists(path, budget_name)
                if exists is None:
                    return None, False
                if exists:
                    return path, True
            return None, True

        eligible = {
            "recent": {"recovery": [], "integrity": []},
            "backlog": {"recovery": [], "integrity": []},
        }
        candidate_keys = set()

        def consider_candidate(
            record, cursor_name, index, existing_path, source
        ):
            group = streams[cursor_name]["group"]
            if not existing_path and (
                cooling_down(
                    main_cooldown,
                    record.mls_id,
                    timedelta(hours=MAIN_IMAGE_COOLDOWN_HOURS),
                )
                or cooling_down(
                    not_found,
                    record.mls_id,
                    timedelta(days=NOT_FOUND_COOLDOWN_DAYS),
                )
            ):
                return

            key = (group, record.pk)
            if key in candidate_keys:
                return

            candidate_keys.add(key)
            eligible[group][source].append({
                "record": record,
                "existing_path": existing_path,
                "cursor_name": cursor_name,
                "index": index,
            })

        def scan_recovery_candidates(cursor_name, target_count):
            stream = streams[cursor_name]
            group = stream["group"]

            while (
                stream["next_index"] < len(stream["rows"])
                and len(eligible[group]["recovery"]) < target_count
            ):
                index = stream["next_index"]
                record = stream["rows"][index]

                # Permanent URLs are handled by the independent integrity
                # audit; nonpermanent URLs are the recovery-first candidates.
                if media_storage_key(record.main_image_url or "") is not None:
                    stream["examined"] = index + 1
                    stream["next_index"] = index + 1
                    continue

                existing_path, complete = find_cached_path(
                    record, group, "recovery"
                )
                if not complete:
                    break

                consider_candidate(
                    record, cursor_name, index, existing_path, "recovery"
                )
                stream["examined"] = index + 1
                stream["next_index"] = index + 1

        def scan_integrity_candidates(cursor_name):
            stream = streams[cursor_name]
            group = stream["group"]
            audit_budget = f"integrity_url_{group}"
            audited_urls = 0

            while (
                stream["next_index"] < len(stream["rows"])
                and not eligible[group]["integrity"]
            ):
                index = stream["next_index"]
                record = stream["rows"][index]
                storage_key = media_storage_key(
                    record.main_image_url or ""
                )
                if storage_key is None:
                    stream["examined"] = index + 1
                    stream["next_index"] = index + 1
                    continue
                if audited_urls >= storage_check_limits[audit_budget]:
                    break

                exists = storage_exists(storage_key, audit_budget)
                if exists is None:
                    break
                audited_urls += 1
                if exists:
                    stream["examined"] = index + 1
                    stream["next_index"] = index + 1
                    continue

                existing_path, complete = find_cached_path(
                    record, group, "integrity"
                )
                if not complete:
                    break

                previous_count = len(eligible[group]["integrity"])
                consider_candidate(
                    record, cursor_name, index, existing_path, "integrity"
                )
                stream["examined"] = index + 1
                stream["next_index"] = index + 1
                if len(eligible[group]["integrity"]) > previous_count:
                    break

        if limit:
            backlog_slots = max(1, (limit + 2) // 3) if limit > 1 else 0
            recent_slots = limit - backlog_slots
            quotas = {"recent": recent_slots, "backlog": backlog_slots}

            for group, cursor_name in (
                ("recent", recent_cursor),
                ("backlog", backlog_cursor),
            ):
                quota = quotas[group]
                recovery_target = max(0, quota - 1) if quota else 0
                scan_recovery_candidates(cursor_name, recovery_target)

            for group, cursor_name in (
                ("recent", recent_integrity_cursor),
                ("backlog", backlog_integrity_cursor),
            ):
                if quotas[group]:
                    scan_integrity_candidates(cursor_name)

            for group, cursor_name in (
                ("recent", recent_cursor),
                ("backlog", backlog_cursor),
            ):
                recovery_target = max(
                    0,
                    quotas[group] - len(eligible[group]["integrity"]),
                )
                scan_recovery_candidates(cursor_name, recovery_target)

            selected = []
            for group in ("recent", "backlog"):
                selected.extend(eligible[group]["integrity"])
                selected.extend(eligible[group]["recovery"])

            remaining_slots = limit - len(selected)
            recovery_budget_redistribution = True
            for group, integrity_cursor, recovery_cursor in (
                ("recent", recent_integrity_cursor, recent_cursor),
                ("backlog", backlog_integrity_cursor, backlog_cursor),
            ):
                if not remaining_slots:
                    break
                if not eligible[group]["integrity"]:
                    previous_count = len(eligible[group]["integrity"])
                    scan_integrity_candidates(integrity_cursor)
                    new_integrity = eligible[group]["integrity"][
                        previous_count:
                    ]
                    if new_integrity:
                        selected.extend(new_integrity)
                        remaining_slots -= len(new_integrity)
                if remaining_slots:
                    current_recovery = eligible[group]["recovery"]
                    previous_count = len(current_recovery)
                    recovery_target = min(
                        limit - len(eligible[group]["integrity"]),
                        previous_count + remaining_slots,
                    )
                    scan_recovery_candidates(
                        recovery_cursor, recovery_target
                    )
                    additions = current_recovery[previous_count:]
                    selected.extend(additions)
                    remaining_slots -= len(additions)
        else:
            selected = []

        self.stdout.write(
            f"Selected {len(selected)} records; maximum allowed: {limit}"
        )

        recovered = 0
        reused = 0
        failed = 0
        api_requests = 0
        client = None
        processed_candidates = set()

        for candidate in selected:
            record = candidate["record"]
            existing_path = candidate["existing_path"]
            processed_candidates.add(
                (candidate["cursor_name"], candidate["index"])
            )
            mls_id = record.mls_id

            # Reuse existing permanent storage before requesting MLS data.
            if existing_path:
                permanent_url = default_storage.url(existing_path)
                Model.objects.filter(pk=record.pk).update(
                    main_image_url=permanent_url
                )
                reused += 1
                main_cooldown.pop(mls_id, None)
                not_found.pop(mls_id, None)
                save_main_image_cooldown(main_cooldown)
                save_not_found_cache(not_found)
                continue

            if cooling_down(
                main_cooldown,
                mls_id,
                timedelta(hours=MAIN_IMAGE_COOLDOWN_HOURS),
            ):
                continue

            if cooling_down(
                not_found,
                mls_id,
                timedelta(days=NOT_FOUND_COOLDOWN_DAYS),
            ):
                continue

            targeted_lookup = False
            batch_stopped = False
            try:
                if client is None:
                    client = MLSClient()

                # Exactly one property-specific media lookup per record.
                targeted_lookup = True
                api_requests += 1
                media = client.get_property_media(mls_id)

                url = next(
                    (
                        value.strip()
                        for item in media
                        if isinstance(item, dict)
                        for value in [
                            item.get("MediaURL")
                            or item.get("MediaURLLarge")
                            or item.get("MediaURLMedium")
                        ]
                        if isinstance(value, str) and value.strip()
                    ),
                    None,
                )

                if not url:
                    failed += 1
                    main_cooldown[mls_id] = now.isoformat()
                    continue

                permanent_url = cache_primary_photo(mls_id, url)

                if permanent_url and is_permanent_media_url(permanent_url):
                    Model.objects.filter(pk=record.pk).update(
                        main_image_url=permanent_url
                    )
                    recovered += 1
                    main_cooldown.pop(mls_id, None)
                    not_found.pop(mls_id, None)
                else:
                    failed += 1
                    main_cooldown[mls_id] = now.isoformat()

            except (
                MLSRateLimitError,
                MLSBatchStopError,
                PrimaryImageRateLimitError,
                PrimaryImageBatchStopError,
            ) as exc:
                self.stderr.write(
                    self.style.ERROR(
                        f"MLS access/rate-limit error: stopping batch immediately at {mls_id}"
                    )
                )
                batch_stopped = True
                error_time = datetime.now(timezone.utc)
                main_cooldown[mls_id] = error_time.isoformat()
                _set_recovery_pause(main_cooldown, exc, error_time)
                break

            except MLSClientError as exc:
                failed += 1
                main_cooldown[mls_id] = now.isoformat()
                self.stderr.write(
                    f"{mls_id}: MLS media lookup failed: {exc}"
                )

            except Exception:
                failed += 1
                main_cooldown[mls_id] = now.isoformat()
                logger.exception(
                    "Batch primary-image recovery failed for %s", mls_id
                )

            finally:
                save_main_image_cooldown(main_cooldown)
                save_not_found_cache(not_found)
                if targeted_lookup and not batch_stopped:
                    time.sleep(2)

        all_eligible = [
            candidate
            for group_candidates in eligible.values()
            for source_candidates in group_candidates.values()
            for candidate in source_candidates
        ]
        for cursor_name, stream in streams.items():
            safe_index = stream["examined"] - 1
            for candidate in all_eligible:
                if (
                    candidate["cursor_name"] == cursor_name
                    and (
                        candidate["cursor_name"],
                        candidate["index"],
                    ) not in processed_candidates
                ):
                    safe_index = min(safe_index, candidate["index"] - 1)

            if safe_index >= 0:
                record = stream["rows"][safe_index]
                scan_state[cursor_name] = {
                    "timestamp": getattr(
                        record, stream["timestamp_field"]
                    ).isoformat(),
                    "pk": record.pk,
                }

        main_cooldown[scan_state_key] = scan_state
        save_main_image_cooldown(main_cooldown)
        self.stdout.write(
            f"Batch complete: recovered={recovered}, reused={reused}, "
            f"failed={failed}, MLS media requests={api_requests}"
        )

    def handle(self, *args, **options):
        if options.get("refresh_gallery"):
            if not options.get("mls_id"):
                raise CommandError("--refresh-gallery requires --mls-id")
            if options.get("refresh_media") or options.get("refresh_batch") or options.get("all"):
                raise CommandError("--refresh-gallery cannot be combined with other recovery modes or --all")
            return self._refresh_gallery(options["mls_id"], options.get("rentals", False))

        if options.get("refresh_batch"):
            if options.get("refresh_media"):
                raise CommandError(
                    "--refresh-batch cannot be combined with --refresh-media"
                )
            if options.get("mls_id") or options.get("all"):
                raise CommandError(
                    "--refresh-batch cannot be combined with --mls-id or --all"
                )
            limit = options.get("limit")
            if limit is None or not 1 <= limit <= 10:
                raise CommandError(
                    "--refresh-batch requires --limit between 1 and 10"
                )
            return self._refresh_batch(
                limit=limit,
                use_rentals=options.get("rentals", False),
            )

        if options.get("refresh_media"):
            single_id = options.get("mls_id")
            if not single_id:
                raise CommandError("--refresh-media requires --mls-id")
            if options.get("all"):
                raise CommandError("--refresh-media cannot be combined with --all")
            return self._refresh_one(single_id, options.get("rentals", False))

        mls_id = options.get("mls_id")
        limit = options.get("limit")
        process_all = options.get("all")
        use_rentals = options.get("rentals")

        if limit is None or limit < 1:
            raise CommandError("--limit must be at least 1.")

        Model = Rental if use_rentals else Listing
        model_name = "Rental" if use_rentals else "Listing"

        self.stdout.write(
            self.style.NOTICE(
                f"=== Col Realty Image Cacher [{model_name}] ==="
            )
        )

        self.stdout.write(
            "Source: image URLs already stored in PostgreSQL. "
            "No MLS Property-feed scan will be performed."
        )

        # -------------------------------------------------------------
        # Build candidate queryset.
        # -------------------------------------------------------------
        if mls_id:
            qs = Model.objects.filter(mls_id=mls_id)

            self.stdout.write(
                f"Targeting single {model_name}: {mls_id}"
            )

        elif process_all:
            qs = Model.objects.filter(status="active")

            self.stdout.write(
                f"Processing active {model_name} records..."
            )

        else:
            # We intentionally avoid hard-coding the S3 bucket into the
            # database query. Permanent-storage detection is performed
            # below using Django's configured storage settings.
            qs = Model.objects.filter(status="active")

            self.stdout.write(
                f"Looking for active {model_name} records "
                f"without a permanent main image..."
            )

        # Only retain records that actually need image work unless
        # --all or a specific --mls-id was requested.
        if not process_all and not mls_id:
            bucket_name = getattr(settings, "AWS_STORAGE_BUCKET_NAME", None)
            if bucket_name:
                # Avoid materializing tens of thousands of IDs in Python.
                qs = qs.exclude(main_image_url__contains=bucket_name)
            else:
                candidate_ids = [
                    record.mls_id
                    for record in qs.only("mls_id", "main_image_url").iterator(chunk_size=500)
                    if not is_permanent_media_url(record.main_image_url or "")
                ]
                qs = Model.objects.filter(mls_id__in=candidate_ids)

        total_before_cooldown = qs.count()

        self.stdout.write(
            f"Found {total_before_cooldown} "
            f"{model_name} records before cooldown filtering. "
            f"Limit: {limit}"
        )

        # -------------------------------------------------------------
        # Load no-image cooldown.
        #
        # In the old implementation this represented records not found
        # while scanning MLS. We now use it for records that currently
        # have no usable image URLs stored in PostgreSQL.
        # -------------------------------------------------------------
        not_found_cache = load_not_found_cache()

        cooldown_cutoff = (
            datetime.now(timezone.utc)
            - timedelta(days=NOT_FOUND_COOLDOWN_DAYS)
        )

        cooldown_ids = []

        for mid, timestamp in not_found_cache.items():
            try:
                failed_at = datetime.fromisoformat(timestamp)

                if failed_at >= cooldown_cutoff:
                    cooldown_ids.append(mid)

            except (TypeError, ValueError):
                continue

        # A manually requested --mls-id always bypasses cooldown.
        if cooldown_ids and not mls_id:
            qs = qs.exclude(mls_id__in=cooldown_ids)

            self.stdout.write(
                f"Skipping {len(cooldown_ids)} MLS IDs still within "
                f"{NOT_FOUND_COOLDOWN_DAYS}-day no-image cooldown."
            )

        # -------------------------------------------------------------
        # Load main-image retry cooldown.
        # -------------------------------------------------------------
        main_image_cooldown = load_main_image_cooldown()

        main_cooldown_cutoff = (
            datetime.now(timezone.utc)
            - timedelta(hours=MAIN_IMAGE_COOLDOWN_HOURS)
        )

        main_cooldown_ids = []

        for mid, timestamp in main_image_cooldown.items():
            try:
                failed_at = datetime.fromisoformat(timestamp)

                if failed_at >= main_cooldown_cutoff:
                    main_cooldown_ids.append(mid)

            except (TypeError, ValueError):
                continue

        if main_cooldown_ids and not mls_id:
            qs = qs.exclude(mls_id__in=main_cooldown_ids)

            self.stdout.write(
                f"Skipping {len(main_cooldown_ids)} MLS IDs still within "
                f"{MAIN_IMAGE_COOLDOWN_HOURS}-hour main-image cooldown."
            )

        total = qs.count()

        self.stdout.write(
            f"Eligible after cooldown: "
            f"{total} {model_name} records."
        )

        if total == 0:
            self.stdout.write(
                self.style.SUCCESS("Nothing to do!")
            )
            return

        # -------------------------------------------------------------
        # Select a strictly bounded batch.
        #
        # Listings:
        #   1. newest records from the last 24 hours
        #   2. oldest backlog records with remaining capacity
        #
        # This keeps new inventory fresh while steadily shrinking the
        # historical backlog.
        # -------------------------------------------------------------
        if not mls_id and not process_all:
            recent_cutoff = datetime.now(timezone.utc) - timedelta(hours=24)

            # Reserve backlog capacity for batches of two or more.
            backlog_slots = (
                max(1, (limit + 2) // 3)
                if limit > 1 else 0
            )
            recent_slots = limit - backlog_slots

            recent_ids = list(
                qs.filter(
                    mls_modification_timestamp__gte=recent_cutoff
                )
                .order_by("-mls_modification_timestamp", "pk")
                .values_list("mls_id", flat=True)[:recent_slots]
            )

            remaining_slots = limit - len(recent_ids)

            # Prefer genuinely older records for backlog capacity.
            backlog_ids = list(
                qs.filter(
                    Q(mls_modification_timestamp__lt=recent_cutoff)
                    | Q(mls_modification_timestamp__isnull=True)
                )
                .exclude(mls_id__in=recent_ids)
                .order_by("created_at", "pk")
                .values_list("mls_id", flat=True)[:remaining_slots]
            )

            # Fill unused capacity if either group has too few records.
            if len(recent_ids) + len(backlog_ids) < limit:
                extra_slots = limit - len(recent_ids) - len(backlog_ids)
                extra_ids = list(
                    qs.exclude(
                        mls_id__in=recent_ids + backlog_ids
                    )
                    .order_by("-mls_modification_timestamp", "pk")
                    .values_list("mls_id", flat=True)[:extra_slots]
                )
            else:
                extra_ids = []

            selected_ids = recent_ids + backlog_ids + extra_ids

            self.stdout.write(
                f"Selected {len(recent_ids)} recent, "
                f"{len(backlog_ids)} backlog, and "
                f"{len(extra_ids)} additional {model_name.lower()} records."
            )

        else:
            selected_ids = list(
                qs.order_by("created_at", "pk")
                .values_list("mls_id", flat=True)[:limit]
            )

        if not selected_ids:
            self.stdout.write(
                self.style.SUCCESS("Nothing selected.")
            )
            return

        # Fetch only the selected rows from PostgreSQL.
        records_by_id = {
            record.mls_id: record
            for record in Model.objects.filter(
                mls_id__in=selected_ids
            )
        }

        processed = 0
        success = 0
        skipped = 0
        no_stored_images = 0

        self.stdout.write(
            f"Processing {len(selected_ids)} database-selected "
            f"{model_name} records..."
        )

        # -------------------------------------------------------------
        # Cache using URLs already stored in PostgreSQL.
        #
        # There is deliberately NO MLSClient here and NO Property API
        # traversal.
        # -------------------------------------------------------------
        for listing_key in selected_ids:
            record = records_by_id.get(listing_key)

            if record is None:
                self.stdout.write(
                    self.style.WARNING(
                        f"  {listing_key}: database record disappeared; "
                        f"skipping"
                    )
                )

                skipped += 1
                processed += 1
                continue

            stored_urls = list(
                record.image_urls or []
            )

            # Keep only usable strings and preserve their MLS order.
            image_urls = [
                url.strip()
                for url in stored_urls
                if isinstance(url, str) and url.strip()
            ]

            # If image_urls is empty but main_image_url contains a
            # temporary source URL, retain it as a last-resort source.
            if (
                not image_urls
                and record.main_image_url
                and not is_permanent_media_url(
                    record.main_image_url
                )
            ):
                image_urls = [
                    record.main_image_url
                ]

            if not image_urls:
                self.stdout.write(
                    self.style.WARNING(
                        f"  {listing_key}: no image URLs stored "
                        f"in PostgreSQL; skipping"
                    )
                )

                not_found_cache[listing_key] = (
                    datetime.now(timezone.utc).isoformat()
                )

                save_not_found_cache(
                    not_found_cache
                )

                no_stored_images += 1
                skipped += 1
                processed += 1
                continue

            # Main image only. Keep gallery URLs unchanged for future work.
            source_url = image_urls[0]
            if is_permanent_media_url(source_url):
                main_url = source_url
            else:
                main_url = None

            self.stdout.write(f"  {listing_key}: caching primary image only...")

            try:
                if main_url is None:
                    main_url = cache_primary_photo(listing_key, source_url)

                if main_url and is_permanent_media_url(main_url):
                    Model.objects.filter(mls_id=listing_key).update(
                        main_image_url=main_url,
                    )
                    success += 1
                    self.stdout.write(self.style.SUCCESS(
                        f"  ✓ {listing_key}: primary image cached"
                    ))
                    if listing_key in not_found_cache:
                        not_found_cache.pop(listing_key, None)
                        save_not_found_cache(not_found_cache)
                    if listing_key in main_image_cooldown:
                        main_image_cooldown.pop(listing_key, None)
                        save_main_image_cooldown(main_image_cooldown)
                else:
                    # Never replace an existing database URL on failure.
                    main_image_cooldown[listing_key] = (
                        datetime.now(timezone.utc).isoformat()
                    )
                    save_main_image_cooldown(main_image_cooldown)
                    self.stdout.write(self.style.WARNING(
                        f"  ⚠ {listing_key}: primary image not cached"
                    ))
                    skipped += 1

            except Exception as exc:
                logger.exception(
                    "Image caching failed for %s",
                    listing_key,
                )

                self.stdout.write(
                    self.style.ERROR(
                        f"  ✗ {listing_key}: "
                        f"error — {exc}"
                    )
                )

                skipped += 1

            processed += 1

            if processed % 10 == 0:
                self.stdout.write(
                    f"  Progress: "
                    f"{processed}/{len(selected_ids)}"
                )

        # -------------------------------------------------------------
        # Summary.
        # -------------------------------------------------------------
        self.stdout.write(
            "\n" + "=" * 40
        )

        self.stdout.write(
            self.style.SUCCESS("Done!")
        )

        self.stdout.write(
            f"  Processed        : {processed}"
        )

        self.stdout.write(
            f"  Cached           : {success}"
        )

        self.stdout.write(
            f"  Skipped          : {skipped}"
        )

        self.stdout.write(
            f"  No stored images : {no_stored_images}"
        )

        self.stdout.write(
            "  MLS feed scans   : 0"
        )
