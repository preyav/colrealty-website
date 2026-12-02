import json
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from listings.models import Listing
from rentals.models import Rental

@override_settings(
    AWS_STORAGE_BUCKET_NAME="test-colrealty-media",
    MEDIA_URL="https://test-colrealty-media.s3.amazonaws.com/media/",
)
class CacheImagesCommandTests(TestCase):
    def setUp(self):
        self.source_urls = [
            "https://media.example.test/photo1.jpg",
            "https://media.example.test/photo2.jpg",
        ]

        self.listing = Listing.objects.create(
            mls_id="TEST-CACHE-001",
            title="Cache command test",
            status="active",
            price=500000,
            main_image_url=self.source_urls[0],
            image_urls=self.source_urls,
        )

    @patch(
        "mls_sync.management.commands.cache_images."
        "cache_primary_photo"
    )
    def test_cache_images_uses_urls_stored_in_database(
        self,
        mock_cache,
    ):
        cached_urls = [
            (
                "https://test-colrealty-media.s3.amazonaws.com/media/"
                "listings/TEST-CACHE-001/photo_000.jpg"
            ),
            (
                "https://test-colrealty-media.s3.amazonaws.com/media/"
                "listings/TEST-CACHE-001/photo_001.jpg"
            ),
        ]

        mock_cache.return_value = cached_urls[0]

        call_command(
            "cache_images",
            mls_id="TEST-CACHE-001",
            limit=1,
        )

        mock_cache.assert_called_once_with(
            "TEST-CACHE-001",
            self.source_urls[0],
        )

        self.listing.refresh_from_db()

        self.assertEqual(
            self.listing.main_image_url,
            cached_urls[0],
        )
        self.assertEqual(
            self.listing.image_urls,
            self.source_urls,
        )

    @patch("mls_sync.management.commands.cache_images.MLSClient")
    @patch("mls_sync.management.commands.cache_images.cache_primary_photo")
    def test_normal_cache_does_not_contact_mls_grid(
        self, mock_cache, mock_mls_client
    ):
        mock_cache.return_value = (
            "https://test-colrealty-media.s3.amazonaws.com/media/"
            "listings/TEST-CACHE-001/photo_000.jpg"
        )

        call_command(
            "cache_images",
            mls_id="TEST-CACHE-001",
            limit=1,
        )

        mock_mls_client.assert_not_called()

    @patch(
        "mls_sync.management.commands.cache_images."
        "load_not_found_cache",
        return_value={},
    )
    @patch(
        "mls_sync.management.commands.cache_images."
        "load_main_image_cooldown",
        return_value={},
    )
    @patch(
        "mls_sync.management.commands.cache_images."
        "cache_primary_photo"
    )
    def test_cache_images_never_exceeds_limit(
        self,
        mock_cache,
        mock_main_cooldown,
        mock_not_found_cache,
    ):
        # setUp() already created one eligible listing.
        # Add 99 more so there are 100 eligible listings total.
        for i in range(2, 101):
            source_url = (
                f"https://media.example.test/"
                f"listing-{i}/photo1.jpg"
            )

            Listing.objects.create(
                mls_id=f"TEST-CACHE-{i:03d}",
                title=f"Cache test listing {i}",
                status="active",
                price=500000,
                main_image_url=source_url,
                image_urls=[source_url],
            )

        def fake_cache(mls_id, source_url):
            permanent_url = (
                "https://test-colrealty-media.s3.amazonaws.com/media/"
                f"listings/{mls_id}/photo_000.jpg"
            )

            return permanent_url

        mock_cache.side_effect = fake_cache

        call_command(
            "cache_images",
            limit=2,
        )

        self.assertEqual(
            mock_cache.call_count,
            2,
            "cache_images processed more listings than the configured limit",
        )

    @patch("mls_sync.management.commands.cache_images.load_not_found_cache", return_value={})
    @patch("mls_sync.management.commands.cache_images.load_main_image_cooldown", return_value={})
    @patch("mls_sync.management.commands.cache_images.default_storage.exists", return_value=False)
    @patch("mls_sync.management.commands.cache_images.cache_primary_photo")
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    def test_refresh_media_recovers_one_listing(self, mock_client, mock_cache, mock_exists, mock_cooldown, mock_not_found):
        permanent_url = (
            "https://test-colrealty-media.s3.amazonaws.com/media/"
            "listings/TEST-CACHE-001/photo_000.jpg"
        )
        mock_client.return_value.get_property_media.return_value = [
            {"MediaURL": "https://media.example.test/fresh.jpg"}
        ]
        mock_cache.return_value = permanent_url

        call_command("cache_images", refresh_media=True, mls_id="TEST-CACHE-001")

        mock_client.return_value.get_property_media.assert_called_once_with("TEST-CACHE-001")
        mock_cache.assert_called_once_with(
            "TEST-CACHE-001", "https://media.example.test/fresh.jpg"
        )
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.main_image_url, permanent_url)
        self.assertEqual(self.listing.image_urls, self.source_urls)

    @patch("mls_sync.management.commands.cache_images.default_storage.exists", return_value=False)
    @patch("mls_sync.management.commands.cache_images.cache_primary_photo", return_value=None)
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    def test_refresh_media_failed_download_preserves_database(self, mock_client, mock_cache, mock_exists):
        mock_client.return_value.get_property_media.return_value = [
            {"MediaURL": "https://media.example.test/fresh.jpg"}
        ]

        call_command("cache_images", refresh_media=True, mls_id="TEST-CACHE-001")

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.main_image_url, self.source_urls[0])
        self.assertEqual(self.listing.image_urls, self.source_urls)

    @patch("mls_sync.management.commands.cache_images.default_storage.url")
    @patch("mls_sync.management.commands.cache_images.default_storage.exists")
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    def test_refresh_media_reuses_existing_s3_photo(self, mock_client, mock_exists, mock_url):
        mock_exists.side_effect = lambda path: path.endswith("photo_000.jpg")
        permanent_url = (
            "https://test-colrealty-media.s3.amazonaws.com/media/"
            "listings/TEST-CACHE-001/photo_000.jpg"
        )
        mock_url.return_value = permanent_url

        call_command("cache_images", refresh_media=True, mls_id="TEST-CACHE-001")

        mock_client.assert_not_called()
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.main_image_url, permanent_url)
        self.assertEqual(self.listing.image_urls, self.source_urls)

    @patch("mls_sync.management.commands.cache_images.MLSClient")
    @patch("mls_sync.management.commands.cache_images.cache_primary_photo")
    @patch(
        "mls_sync.management.commands.cache_images.load_not_found_cache",
        return_value={},
    )
    @patch(
        "mls_sync.management.commands.cache_images.load_main_image_cooldown",
        return_value={},
    )
    def test_recent_listing_and_backlog_both_selected(
        self,
        mock_main_cooldown,
        mock_not_found,
        mock_cache,
        mock_mls_client,
    ):
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)

        # Existing setUp listing represents the older backlog.
        Listing.objects.filter(pk=self.listing.pk).update(
            mls_modification_timestamp=now - timedelta(days=10)
        )

        recent = Listing.objects.create(
            mls_id="TEST-RECENT-001",
            title="Recently modified listing",
            status="active",
            price=500000,
            main_image_url="https://media.example.test/recent.jpg",
            image_urls=["https://media.example.test/recent.jpg"],
        )

        Listing.objects.filter(pk=recent.pk).update(
            mls_modification_timestamp=now
        )

        processed_ids = []

        def fake_cache(mls_id, source_url):
            processed_ids.append(mls_id)
            return (
                "https://test-colrealty-media.s3.amazonaws.com/media/"
                f"listings/{mls_id}/photo_000.jpg"
            )

        mock_cache.side_effect = fake_cache

        call_command("cache_images", limit=2)

        self.assertEqual(
            processed_ids,
            ["TEST-RECENT-001", "TEST-CACHE-001"],
        )
        self.assertEqual(mock_cache.call_count, 2)
        mock_mls_client.assert_not_called()

    @patch("mls_sync.management.commands.cache_images.MLSClient")
    @patch("mls_sync.management.commands.cache_images.cache_primary_photo")
    @patch(
        "mls_sync.management.commands.cache_images.load_not_found_cache",
        return_value={},
    )
    @patch(
        "mls_sync.management.commands.cache_images.load_main_image_cooldown",
        return_value={},
    )
    def test_recent_rental_and_backlog_both_selected(
        self,
        mock_main_cooldown,
        mock_not_found,
        mock_cache,
        mock_mls_client,
    ):
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)

        old_rental = Rental.objects.create(
            mls_id="TEST-RENTAL-OLD",
            title="Older rental",
            status="active",
            price=2500,
            street_address="100 Test Street",
            city="Austin",
            state="TX",
            zip_code="78717",
            main_image_url="https://media.example.test/old.jpg",
            image_urls=["https://media.example.test/old.jpg"],
        )

        recent_rental = Rental.objects.create(
            mls_id="TEST-RENTAL-RECENT",
            title="Recently modified rental",
            status="active",
            price=2600,
            street_address="200 Test Street",
            city="Austin",
            state="TX",
            zip_code="78717",
            main_image_url="https://media.example.test/recent.jpg",
            image_urls=["https://media.example.test/recent.jpg"],
        )

        Rental.objects.filter(pk=old_rental.pk).update(
            mls_modification_timestamp=now - timedelta(days=10)
        )

        Rental.objects.filter(pk=recent_rental.pk).update(
            mls_modification_timestamp=now
        )

        processed_ids = []

        def fake_cache(mls_id, source_url):
            processed_ids.append(mls_id)
            return (
                "https://test-colrealty-media.s3.amazonaws.com/media/"
                f"listings/{mls_id}/photo_000.jpg"
            )

        mock_cache.side_effect = fake_cache

        call_command("cache_images", rentals=True, limit=2)

        self.assertEqual(
            processed_ids,
            ["TEST-RENTAL-RECENT", "TEST-RENTAL-OLD"],
        )
        self.assertEqual(mock_cache.call_count, 2)
        mock_mls_client.assert_not_called()


class MLSGridRateLimitTests(TestCase):
    @override_settings(
        MLS_API_BASE_URL="https://example.test",
        MLS_API_TOKEN="test-token",
        MLS_ORIGINATING_SYSTEM_NAME="actris",
    )
    @patch("mls_sync.client.requests.get")
    def test_http_429_raises_rate_limit_error(self, mock_get):
        from mls_sync.client import MLSClient, MLSRateLimitError

        mock_get.return_value.status_code = 429

        with self.assertRaises(MLSRateLimitError):
            MLSClient().get_property_media("ACT220365592")

        mock_get.assert_called_once()


    @override_settings(
        MLS_API_BASE_URL="https://example.test/v2",
        MLS_API_TOKEN="test-token",
        MLS_ORIGINATING_SYSTEM_NAME="actris",
    )
    @patch("mls_sync.client.requests.get")
    def test_single_property_lookup_uses_entity_key(self, mock_get):
        from mls_sync.client import MLSClient

        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            "ListingKey": "ACT117518432",
            "OriginatingSystemName": "actris",
            "MlgCanView": True,
            "Media": [{"MediaURL": "https://example.test/photo.jpg"}],
        }

        media = MLSClient().get_property_media("ACT117518432")

        mock_get.assert_called_once()
        args, kwargs = mock_get.call_args

        self.assertEqual(
            args[0],
            "https://example.test/v2/Property('ACT117518432')",
        )
        self.assertEqual(kwargs["params"], {"$expand": "Media"})
        self.assertEqual(
            media,
            [{"MediaURL": "https://example.test/photo.jpg"}],
        )

    @override_settings(
        MLS_API_BASE_URL="https://example.test/v2",
        MLS_API_TOKEN="test-token",
        MLS_ORIGINATING_SYSTEM_NAME="actris",
    )
    @patch("mls_sync.client.requests.get")
    def test_http_400_diagnostic_is_safe(self, mock_get):
        from mls_sync.client import MLSClient, MLSClientError

        mock_get.return_value.status_code = 400
        mock_get.return_value.json.return_value = {
            "error": {
                "message": "The $filter expression is unsupported",
                "details": "secret-server-detail",
            }
        }

        with self.assertRaises(MLSClientError) as caught:
            MLSClient().get_property_media("ACT117518432")

        message = str(caught.exception)

        self.assertIn("HTTP 400", message)
        self.assertIn("filter", message)
        self.assertIn("unsupported", message)
        self.assertNotIn("test-token", message)
        self.assertNotIn("secret-server-detail", message)

        mock_get.assert_called_once()


class BatchRecoverySafetyTests(TestCase):

    @override_settings(
        MEDIA_URL="https://test-colrealty-media.s3.amazonaws.com/media/"
    )
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    @patch("mls_sync.management.commands.cache_images.default_storage.exists")
    def test_existing_s3_primary_is_skipped(
        self, mock_exists, mock_client
    ):
        from mls_sync.management.commands.cache_images import Command

        url = (
            "https://test-colrealty-media.s3.amazonaws.com/media/"
            "listings/TEST-S3-EXISTS/photo_000.jpg"
        )
        listing = Listing.objects.create(
            mls_id="TEST-S3-EXISTS",
            title="Existing S3 primary",
            status="active",
            price=500000,
            main_image_url=url,
            image_urls=[url],
        )

        mock_exists.return_value = True

        Command()._refresh_batch(limit=1, use_rentals=False)

        listing.refresh_from_db()
        self.assertEqual(listing.main_image_url, url)
        mock_exists.assert_any_call(
            "listings/TEST-S3-EXISTS/photo_000.jpg"
        )
        mock_client.assert_not_called()

    @override_settings(
        MEDIA_URL="https://test-colrealty-media.s3.amazonaws.com/media/"
    )
    @patch("mls_sync.management.commands.cache_images.save_not_found_cache")
    @patch("mls_sync.management.commands.cache_images.save_main_image_cooldown")
    @patch(
        "mls_sync.management.commands.cache_images.load_not_found_cache",
        return_value={},
    )
    @patch(
        "mls_sync.management.commands.cache_images.load_main_image_cooldown",
        return_value={},
    )
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    @patch("mls_sync.management.commands.cache_images.default_storage.exists")
    def test_missing_s3_primary_is_eligible_for_recovery(
        self, mock_exists, mock_client, mock_main_load,
        mock_not_found_load, mock_main_save, mock_not_found_save
    ):
        from mls_sync.client import MLSRateLimitError
        from mls_sync.management.commands.cache_images import Command

        url = (
            "https://test-colrealty-media.s3.amazonaws.com/media/"
            "listings/TEST-S3-MISSING/photo_000.jpg"
        )
        listing = Listing.objects.create(
            mls_id="TEST-S3-MISSING",
            title="Missing S3 primary",
            status="active",
            price=500000,
            main_image_url=url,
            image_urls=[url],
        )

        mock_exists.return_value = False
        mock_client.return_value.get_property_media.side_effect = (
            MLSRateLimitError("HTTP 429")
        )

        Command()._refresh_batch(limit=1, use_rentals=False)

        mock_exists.assert_any_call(
            "listings/TEST-S3-MISSING/photo_000.jpg"
        )
        mock_client.return_value.get_property_media.assert_called_once_with(
            "TEST-S3-MISSING"
        )

        listing.refresh_from_db()
        self.assertEqual(listing.main_image_url, url)


    @patch("mls_sync.management.commands.cache_images.MLSClient")
    def test_refresh_batch_rejects_limit_above_ten(self, mock_client):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command("cache_images", refresh_batch=True, limit=11)

        mock_client.assert_not_called()


    @patch("mls_sync.management.commands.cache_images.save_not_found_cache")
    @patch("mls_sync.management.commands.cache_images.save_main_image_cooldown")
    @patch("mls_sync.management.commands.cache_images.load_not_found_cache", return_value={})
    @patch("mls_sync.management.commands.cache_images.load_main_image_cooldown", return_value={})
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    @patch("mls_sync.management.commands.cache_images.default_storage")
    def test_refresh_batch_reuses_existing_s3_photo(
        self, mock_storage, mock_client, mock_main_load,
        mock_not_found_load, mock_main_save, mock_not_found_save
    ):
        listing = Listing.objects.create(
            mls_id="TEST-BATCH-S3-001",
            title="Batch S3 reuse test",
            status="active",
            price=500000,
            main_image_url="https://expired.example.test/photo.jpg",
            image_urls=["https://expired.example.test/gallery.jpg"],
        )

        mock_storage.exists.return_value = True
        mock_storage.url.return_value = (
            "https://test-colrealty-media.s3.amazonaws.com/media/"
            "listings/TEST-BATCH-S3-001/photo_000.jpg"
        )

        from mls_sync.management.commands.cache_images import Command

        Command()._refresh_batch(limit=1, use_rentals=False)

        listing.refresh_from_db()

        self.assertIn("photo_000.jpg", listing.main_image_url)
        self.assertEqual(
            listing.image_urls,
            ["https://expired.example.test/gallery.jpg"],
        )
        mock_client.assert_not_called()


    @patch("time.sleep")
    @patch("mls_sync.management.commands.cache_images.save_not_found_cache")
    @patch("mls_sync.management.commands.cache_images.save_main_image_cooldown")
    @patch("mls_sync.management.commands.cache_images.load_not_found_cache", return_value={})
    @patch("mls_sync.management.commands.cache_images.load_main_image_cooldown", return_value={})
    @patch("mls_sync.management.commands.cache_images.default_storage")
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    def test_refresh_batch_stops_on_http_429(
        self, mock_client, mock_storage, mock_main_load,
        mock_not_found_load, mock_main_save, mock_not_found_save,
        mock_sleep
    ):
        from mls_sync.client import MLSRateLimitError
        from mls_sync.management.commands.cache_images import Command

        for number in (1, 2):
            Listing.objects.create(
                mls_id=f"TEST-BATCH-429-{number}",
                title=f"Rate limit test {number}",
                status="active",
                price=500000,
                main_image_url="https://expired.example.test/photo.jpg",
                image_urls=["https://expired.example.test/gallery.jpg"],
            )

        mock_storage.exists.return_value = False
        mock_client.return_value.get_property_media.side_effect = (
            MLSRateLimitError("HTTP 429")
        )

        Command()._refresh_batch(limit=2, use_rentals=False)

        self.assertEqual(
            mock_client.return_value.get_property_media.call_count,
            1,
        )
        mock_sleep.assert_not_called()

        for number in (1, 2):
            listing = Listing.objects.get(
                mls_id=f"TEST-BATCH-429-{number}"
            )
            self.assertEqual(
                listing.main_image_url,
                "https://expired.example.test/photo.jpg",
            )


    @patch("mls_sync.management.commands.cache_images.load_not_found_cache", return_value={})
    @patch("mls_sync.management.commands.cache_images.load_main_image_cooldown")
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    def test_refresh_batch_respects_main_image_cooldown(
        self, mock_client, mock_main_load, mock_not_found_load
    ):
        from datetime import datetime, timezone
        from mls_sync.management.commands.cache_images import Command

        Listing.objects.create(
            mls_id="TEST-BATCH-COOLDOWN-001",
            title="Cooldown safety test",
            status="active",
            price=500000,
            main_image_url="https://expired.example.test/photo.jpg",
            image_urls=[],
        )

        mock_main_load.return_value = {
            "TEST-BATCH-COOLDOWN-001":
                datetime.now(timezone.utc).isoformat()
        }

        Command()._refresh_batch(limit=1, use_rentals=False)

        mock_client.assert_not_called()


    @patch("mls_sync.management.commands.cache_images.save_not_found_cache")
    @patch("mls_sync.management.commands.cache_images.save_main_image_cooldown")
    @patch("mls_sync.management.commands.cache_images.load_not_found_cache", return_value={})
    @patch("mls_sync.management.commands.cache_images.load_main_image_cooldown")
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    @patch("mls_sync.management.commands.cache_images.default_storage")
    def test_refresh_batch_reuses_s3_during_cooldown(
        self, mock_storage, mock_client, mock_main_load,
        mock_not_found_load, mock_main_save, mock_not_found_save
    ):
        from datetime import datetime, timezone
        from mls_sync.management.commands.cache_images import Command

        listing = Listing.objects.create(
            mls_id="TEST-BATCH-S3-COOLDOWN",
            title="S3 reuse during cooldown",
            status="active",
            price=500000,
            main_image_url="https://expired.example.test/photo.jpg",
            image_urls=[],
        )

        mock_main_load.return_value = {
            listing.mls_id: datetime.now(timezone.utc).isoformat()
        }

        mock_storage.exists.return_value = True
        mock_storage.url.return_value = (
            "https://test-colrealty-media.s3.amazonaws.com/media/"
            "listings/TEST-BATCH-S3-COOLDOWN/photo_000.jpg"
        )

        Command()._refresh_batch(limit=1, use_rentals=False)

        listing.refresh_from_db()
        self.assertIn("photo_000.jpg", listing.main_image_url)
        mock_client.assert_not_called()


    @patch("mls_sync.management.commands.cache_images.save_not_found_cache")
    @patch("mls_sync.management.commands.cache_images.save_main_image_cooldown")
    @patch("mls_sync.management.commands.cache_images.load_not_found_cache", return_value={})
    @patch("mls_sync.management.commands.cache_images.load_main_image_cooldown", return_value={})
    @patch("mls_sync.management.commands.cache_images.default_storage")
    @patch("mls_sync.management.commands.cache_images.MLSClient")
    def test_refresh_batch_stops_on_http_403_and_503(
        self, mock_client, mock_storage, mock_main_load,
        mock_not_found_load, mock_main_save, mock_not_found_save
    ):
        from mls_sync.client import MLSBatchStopError
        from mls_sync.management.commands.cache_images import Command

        for number in (1, 2):
            Listing.objects.create(
                mls_id=f"TEST-BATCH-STOP-{number}",
                title=f"HTTP stop test {number}",
                status="active",
                price=500000,
                main_image_url="https://expired.example.test/photo.jpg",
                image_urls=[],
            )

        mock_storage.exists.return_value = False

        for status in (403, 503):
            with self.subTest(status=status):
                mock_client.reset_mock()
                mock_main_load.return_value = {}
                mock_client.return_value.get_property_media.side_effect = (
                    MLSBatchStopError(f"HTTP {status}")
                )

                Command()._refresh_batch(limit=2, use_rentals=False)

                self.assertEqual(
                    mock_client.return_value.get_property_media.call_count,
                    1,
                )

                for number in (1, 2):
                    listing = Listing.objects.get(
                        mls_id=f"TEST-BATCH-STOP-{number}"
                    )
                    self.assertEqual(
                        listing.main_image_url,
                        "https://expired.example.test/photo.jpg",
                    )

@override_settings(
    AWS_STORAGE_BUCKET_NAME="test-colrealty-media",
    MEDIA_URL="https://test-colrealty-media.s3.amazonaws.com/media/",
)
class BatchRecoveryPriorityTests(TestCase):
    """Recovery selection uses local rows and preserves MLS request limits."""

    def _create_record(self, model, mls_id, modified_at):
        fields = {
            "mls_id": mls_id,
            "title": "Recovery priority test",
            "status": "active",
            "price": 2500 if model is Rental else 500000,
            "main_image_url": "https://expired.example.test/primary.jpg",
            "image_urls": ["https://expired.example.test/gallery.jpg"],
        }
        if model is Rental:
            fields.update(
                street_address="100 Test Street",
                city="Austin",
                state="TX",
                zip_code="78717",
            )
        record = model.objects.create(**fields)
        model.objects.filter(pk=record.pk).update(
            mls_modification_timestamp=modified_at
        )
        return record

    def _run_priority_test(self, model, use_rentals):
        from datetime import datetime, timedelta, timezone
        from mls_sync.management.commands.cache_images import Command

        now = datetime.now(timezone.utc)
        prefix = "TEST-RECOVERY-RENTAL" if use_rentals else "TEST-RECOVERY-LISTING"
        # Create the old record first to catch the old created_at-only behavior.
        old = self._create_record(model, f"{prefix}-OLD", now - timedelta(days=10))
        recent = self._create_record(model, f"{prefix}-RECENT", now)
        original_gallery = list(recent.image_urls)

        with (
            patch("mls_sync.management.commands.cache_images.default_storage.exists", return_value=False),
            patch("mls_sync.management.commands.cache_images.load_main_image_cooldown", return_value={}),
            patch("mls_sync.management.commands.cache_images.load_not_found_cache", return_value={}),
            patch("mls_sync.management.commands.cache_images.save_main_image_cooldown"),
            patch("mls_sync.management.commands.cache_images.save_not_found_cache"),
            patch("mls_sync.management.commands.cache_images.MLSClient") as client,
            patch("mls_sync.management.commands.cache_images.cache_primary_photo") as cache,
            patch("time.sleep") as sleep,
        ):
            client.return_value.get_property_media.return_value = [
                {"MediaURL": "https://media.example.test/fresh.jpg"}
            ]
            cache.side_effect = lambda mls_id, url: (
                "https://test-colrealty-media.s3.amazonaws.com/media/"
                f"listings/{mls_id}/photo_000.jpg"
            )
            Command()._refresh_batch(limit=2, use_rentals=use_rentals)

            requested_ids = [
                call.args[0]
                for call in client.return_value.get_property_media.call_args_list
            ]
            self.assertEqual(requested_ids, [recent.mls_id, old.mls_id])
            self.assertEqual(client.return_value.get_property_media.call_count, 2)
            self.assertEqual(cache.call_count, 2)
            self.assertEqual(sleep.call_count, 2)

        recent.refresh_from_db()
        old.refresh_from_db()
        self.assertIn("photo_000.jpg", recent.main_image_url)
        self.assertIn("photo_000.jpg", old.main_image_url)
        self.assertEqual(recent.image_urls, original_gallery)

    def _run_candidate_starvation_test(self, model, use_rentals):
        from datetime import datetime, timedelta, timezone
        from mls_sync.management.commands.cache_images import Command

        now = datetime.now(timezone.utc)
        prefix = (
            "TEST-STARVATION-RENTAL"
            if use_rentals
            else "TEST-STARVATION-LISTING"
        )
        existing_records = []
        existing_keys = set()

        for number in range(100):
            mls_id = f"{prefix}-{number:03d}"
            record = self._create_record(
                model, mls_id, now - timedelta(days=10)
            )
            permanent_url = (
                "https://test-colrealty-media.s3.amazonaws.com/media/"
                f"listings/{mls_id}/photo_000.jpg"
            )
            gallery_urls = [f"https://gallery.example.test/{mls_id}.jpg"]
            model.objects.filter(pk=record.pk).update(
                main_image_url=permanent_url,
                image_urls=gallery_urls,
            )
            existing_records.append((record.pk, permanent_url, gallery_urls))
            existing_keys.add(f"listings/{mls_id}/photo_000.jpg")

        target_id = f"{prefix}-BACKLOG"
        target = self._create_record(
            model, target_id, now - timedelta(days=10)
        )
        original_gallery = list(target.image_urls)
        expired_url = (
            "https://media.mlsgrid.com/"
            "token=old&expires=1000000000&id=provider/"
            f"images/{target_id}/primary.jpg"
        )
        model.objects.filter(pk=target.pk).update(main_image_url=expired_url)

        fresh_url = (
            "https://media.mlsgrid.com/"
            "token=fresh&expires=4102444800&id=provider/"
            f"images/{target_id}/primary.jpg"
        )
        recovered_url = (
            "https://test-colrealty-media.s3.amazonaws.com/media/"
            f"listings/{target_id}/photo_000.jpg"
        )

        with (
            patch(
                "mls_sync.management.commands.cache_images.default_storage.exists",
                side_effect=lambda key: key in existing_keys,
            ) as storage_exists,
            patch(
                "mls_sync.management.commands.cache_images.load_main_image_cooldown",
                return_value={},
            ),
            patch(
                "mls_sync.management.commands.cache_images.load_not_found_cache",
                return_value={},
            ),
            patch("mls_sync.management.commands.cache_images.save_main_image_cooldown"),
            patch("mls_sync.management.commands.cache_images.save_not_found_cache"),
            patch("mls_sync.management.commands.cache_images.MLSClient") as client,
            patch(
                "mls_sync.management.commands.cache_images.cache_primary_photo",
                return_value=recovered_url,
            ) as cache,
            patch("time.sleep"),
        ):
            client.return_value.get_property_media.return_value = [
                {"MediaURL": fresh_url}
            ]
            Command()._refresh_batch(limit=10, use_rentals=use_rentals)

        media_lookup = client.return_value.get_property_media
        media_lookup.assert_called_once_with(target_id)
        cache.assert_called_once_with(target_id, fresh_url)
        storage_exists.assert_any_call(
            f"listings/{target_id}/photo_000.jpg"
        )

        for record_pk, permanent_url, gallery_urls in existing_records:
            record = model.objects.get(pk=record_pk)
            self.assertEqual(record.main_image_url, permanent_url)
            self.assertEqual(record.image_urls, gallery_urls)
            self.assertEqual(record.status, "active")

        target.refresh_from_db()
        self.assertEqual(target.main_image_url, recovered_url)
        self.assertEqual(target.image_urls, original_gallery)
        self.assertEqual(target.status, "active")

    def test_refresh_batch_reaches_backlog_after_permanent_images(self):
        for model, use_rentals in (
            (Listing, False),
            (Rental, True),
        ):
            with self.subTest(model=model.__name__):
                self._run_candidate_starvation_test(model, use_rentals)

    def test_refresh_batch_prioritizes_recent_and_backlog_listings(self):
        self._run_priority_test(Listing, use_rentals=False)

    def test_refresh_batch_prioritizes_recent_and_backlog_rentals(self):
        self._run_priority_test(Rental, use_rentals=True)

    def test_rental_refresh_batch_stops_on_rate_limit_before_second_request(self):
        from datetime import datetime, timedelta, timezone
        from mls_sync.client import MLSRateLimitError
        from mls_sync.management.commands.cache_images import Command

        now = datetime.now(timezone.utc)
        old = self._create_record(Rental, "TEST-RECOVERY-STOP-OLD", now - timedelta(days=10))
        recent = self._create_record(Rental, "TEST-RECOVERY-STOP-RECENT", now)

        with (
            patch("mls_sync.management.commands.cache_images.default_storage.exists", return_value=False),
            patch("mls_sync.management.commands.cache_images.load_main_image_cooldown", return_value={}),
            patch("mls_sync.management.commands.cache_images.load_not_found_cache", return_value={}),
            patch("mls_sync.management.commands.cache_images.save_main_image_cooldown"),
            patch("mls_sync.management.commands.cache_images.save_not_found_cache"),
            patch("mls_sync.management.commands.cache_images.MLSClient") as client,
            patch("mls_sync.management.commands.cache_images.cache_primary_photo") as cache,
            patch("time.sleep") as sleep,
        ):
            client.return_value.get_property_media.side_effect = MLSRateLimitError("HTTP 429")
            Command()._refresh_batch(limit=2, use_rentals=True)
            client.return_value.get_property_media.assert_called_once_with(recent.mls_id)
            cache.assert_not_called()
            sleep.assert_not_called()

        for record in (old, recent):
            record.refresh_from_db()
            self.assertEqual(record.main_image_url, "https://expired.example.test/primary.jpg")


class CacheImageJsonPersistenceRegressionTests(SimpleTestCase):
    def test_json_cache_missing_file_returns_empty_dict(self):
        from mls_sync.management.commands import cache_images

        with tempfile.TemporaryDirectory() as directory:
            not_found_path = Path(directory) / "not-found.json"
            cooldown_path = Path(directory) / "cooldown.json"
            with (
                patch.object(cache_images, "NOT_FOUND_FILE", not_found_path),
                patch.object(
                    cache_images, "MAIN_IMAGE_COOLDOWN_FILE", cooldown_path
                ),
            ):
                self.assertEqual(cache_images.load_not_found_cache(), {})
                self.assertEqual(cache_images.load_main_image_cooldown(), {})

    def test_cooldown_json_round_trip_preserves_cursor_metadata(self):
        from mls_sync.management.commands import cache_images

        not_found = {
            "TEST-NOT-FOUND": "2026-11-30T12:00:00+00:00",
        }
        cooldown = {
            "TEST-COOLDOWN": "2026-11-30T13:00:00+00:00",
            "__refresh_batch_scan_v1__": {
                "listing_backlog": {
                    "timestamp": "2026-11-29T11:00:00+00:00",
                    "pk": 17,
                },
                "rental_integrity_recent": {
                    "timestamp": "2026-11-30T10:00:00+00:00",
                    "pk": 23,
                },
            },
        }

        with tempfile.TemporaryDirectory() as directory:
            not_found_path = Path(directory) / "not-found.json"
            cooldown_path = Path(directory) / "cooldown.json"
            with (
                patch.object(cache_images, "NOT_FOUND_FILE", not_found_path),
                patch.object(
                    cache_images, "MAIN_IMAGE_COOLDOWN_FILE", cooldown_path
                ),
            ):
                cache_images.save_not_found_cache(not_found)
                cache_images.save_main_image_cooldown(cooldown)
                self.assertEqual(cache_images.load_not_found_cache(), not_found)
                self.assertEqual(
                    cache_images.load_main_image_cooldown(), cooldown
                )

    def test_json_cache_invalid_json_raises_command_error(self):
        from django.core.management.base import CommandError
        from mls_sync.management.commands import cache_images

        for filename, constant_name, loader in (
            ("not-found.json", "NOT_FOUND_FILE", cache_images.load_not_found_cache),
            (
                "cooldown.json",
                "MAIN_IMAGE_COOLDOWN_FILE",
                cache_images.load_main_image_cooldown,
            ),
        ):
            with self.subTest(filename=filename):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / filename
                    path.write_text("{invalid", encoding="utf-8")
                    with patch.object(cache_images, constant_name, path):
                        with self.assertRaises(CommandError):
                            loader()

    def test_json_cache_non_object_raises_command_error(self):
        from django.core.management.base import CommandError
        from mls_sync.management.commands import cache_images

        for filename, constant_name, loader in (
            ("not-found.json", "NOT_FOUND_FILE", cache_images.load_not_found_cache),
            (
                "cooldown.json",
                "MAIN_IMAGE_COOLDOWN_FILE",
                cache_images.load_main_image_cooldown,
            ),
        ):
            with self.subTest(filename=filename):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / filename
                    path.write_text('["not", "an", "object"]', encoding="utf-8")
                    with patch.object(cache_images, constant_name, path):
                        with self.assertRaises(CommandError):
                            loader()

    def test_corrupt_cooldown_save_does_not_overwrite_existing_file(self):
        from django.core.management.base import CommandError
        from mls_sync.management.commands import cache_images

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cooldown.json"
            original = "{truncated"
            path.write_text(original, encoding="utf-8")
            with patch.object(cache_images, "MAIN_IMAGE_COOLDOWN_FILE", path):
                with self.assertRaises(CommandError):
                    cache_images.save_main_image_cooldown(
                        {"TEST-COOLDOWN": "2026-11-30T13:00:00+00:00"}
                    )
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertEqual(list(Path(directory).glob(".*.tmp")), [])

    def test_atomic_json_replace_failure_preserves_file_and_cleans_temp(self):
        from mls_sync.management.commands import cache_images

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cooldown.json"
            original = {"TEST-COOLDOWN": "2026-11-30T13:00:00+00:00"}
            path.write_text(json.dumps(original), encoding="utf-8")
            with (
                patch.object(cache_images, "MAIN_IMAGE_COOLDOWN_FILE", path),
                patch(
                    "mls_sync.management.commands.cache_images.os.replace",
                    side_effect=OSError("simulated replace failure"),
                ),
            ):
                with self.assertRaisesRegex(OSError, "simulated replace"):
                    cache_images.save_main_image_cooldown(
                        {"TEST-COOLDOWN": "2026-12-01T13:00:00+00:00"}
                    )
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)
            self.assertEqual(list(Path(directory).glob(".*.tmp")), [])


@override_settings(
    AWS_STORAGE_BUCKET_NAME="test-colrealty-media",
    MEDIA_URL="https://test-colrealty-media.s3.amazonaws.com/media/",
)
class RefreshBatchRegressionTests(TestCase):
    @contextmanager
    def _controlled_clock(self, now):
        from datetime import datetime
        from mls_sync.management.commands import cache_images

        clock = {"now": now}

        class ControlledDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock["now"]

        with patch.object(cache_images, "datetime", ControlledDateTime):
            yield clock

    def _permanent_url(self, mls_id):
        return (
            "https://test-colrealty-media.s3.amazonaws.com/media/"
            f"listings/{mls_id}/photo_000.jpg"
        )

    def _storage_key(self, mls_id):
        return f"listings/{mls_id}/photo_000.jpg"

    def _create_record(
        self, model, mls_id, group="recent", main_image_url=None,
        modified_at=None,
    ):
        from datetime import datetime, timedelta, timezone

        if modified_at is None:
            modified_at = (
                datetime.now(timezone.utc)
                if group == "recent"
                else datetime.now(timezone.utc) - timedelta(days=2)
            )
        fields = {
            "mls_id": mls_id,
            "title": "Batch recovery regression",
            "status": "active",
            "price": 2500 if model is Rental else 500000,
            "main_image_url": main_image_url
            or f"https://expired.example.test/{mls_id}.jpg",
            "image_urls": [f"https://gallery.example.test/{mls_id}.jpg"],
        }
        if model is Rental:
            fields.update(
                street_address="100 Test Street",
                city="Austin",
                state="TX",
                zip_code="78717",
            )
        record = model.objects.create(**fields)
        model.objects.filter(pk=record.pk).update(
            mls_modification_timestamp=modified_at
        )
        return record

    @contextmanager
    def _batch_mocks(
        self, persisted=None, existing_keys=None, exists_for_key=None
    ):
        from mls_sync.management.commands import cache_images

        saved = {
            "main": deepcopy(persisted or {}),
            "not_found": {},
        }
        cached_keys = set()
        existing_keys = set(existing_keys or ())

        def exists(key):
            return (
                key in existing_keys
                or key in cached_keys
                or (exists_for_key is not None and exists_for_key(key))
            )

        def cache_photo(mls_id, source_url):
            cached_keys.add(self._storage_key(mls_id))
            return self._permanent_url(mls_id)

        def get_media(mls_id):
            return [{
                "MediaURL": f"https://media.example.test/fresh/{mls_id}.jpg"
            }]

        with (
            patch.object(cache_images.default_storage, "exists", side_effect=exists) as storage_exists,
            patch.object(
                cache_images.default_storage,
                "url",
                side_effect=lambda key: (
                    "https://test-colrealty-media.s3.amazonaws.com/media/"
                    f"{key}"
                ),
            ) as storage_url,
            patch.object(
                cache_images,
                "load_main_image_cooldown",
                side_effect=lambda: deepcopy(saved["main"]),
            ),
            patch.object(
                cache_images,
                "save_main_image_cooldown",
                side_effect=lambda data: saved.__setitem__(
                    "main", deepcopy(data)
                ),
            ),
            patch.object(
                cache_images,
                "load_not_found_cache",
                side_effect=lambda: deepcopy(saved["not_found"]),
            ),
            patch.object(
                cache_images,
                "save_not_found_cache",
                side_effect=lambda data: saved.__setitem__(
                    "not_found", deepcopy(data)
                ),
            ),
            patch.object(cache_images, "MLSClient") as client,
            patch.object(
                cache_images, "cache_primary_photo", side_effect=cache_photo
            ) as cache,
            patch("time.sleep") as sleep,
        ):
            client.return_value.get_property_media.side_effect = get_media
            yield SimpleNamespace(
                client=client,
                cache=cache,
                exists=storage_exists,
                storage_url=storage_url,
                sleep=sleep,
                saved=saved,
                cached_keys=cached_keys,
            )

    def _run_and_get_ids(self, model, use_rentals, prefix, recent, backlog):
        from mls_sync.management.commands.cache_images import Command

        recent_ids = []
        backlog_ids = []
        for number in range(recent):
            mls_id = f"{prefix}-RECENT-{number:03d}"
            recent_ids.append(mls_id)
            self._create_record(model, mls_id, group="recent")
        for number in range(backlog):
            mls_id = f"{prefix}-BACKLOG-{number:03d}"
            backlog_ids.append(mls_id)
            self._create_record(model, mls_id, group="backlog")

        with self._batch_mocks() as mocks:
            Command()._refresh_batch(limit=10, use_rentals=use_rentals)

        processed = [
            call.args[0]
            for call in mocks.client.return_value.get_property_media.call_args_list
        ]
        return recent_ids, backlog_ids, processed, mocks

    def test_batch_allocates_six_recent_and_four_backlog_candidates(self):
        for model, use_rentals in ((Listing, False), (Rental, True)):
            with self.subTest(model=model.__name__):
                prefix = f"TEST-QUOTA-{model.__name__.upper()}"
                recent_ids, backlog_ids, processed, mocks = (
                    self._run_and_get_ids(
                        model, use_rentals, prefix, recent=8, backlog=8
                    )
                )
                self.assertEqual(len(processed), 10)
                self.assertEqual(
                    sum(mls_id in recent_ids for mls_id in processed), 6
                )
                self.assertEqual(
                    sum(mls_id in backlog_ids for mls_id in processed), 4
                )
                self.assertEqual(mocks.cache.call_count, 10)

    def test_batch_redistributes_unused_recent_and_backlog_capacity(self):
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            prefix = f"TEST-REDISTRIBUTE-{model.__name__.upper()}"
            for recent_count, backlog_count, expected_recent, expected_backlog in (
                (2, 12, 2, 8),
                (12, 2, 8, 2),
            ):
                with self.subTest(
                    model=model.__name__,
                    recent=recent_count,
                    backlog=backlog_count,
                ):
                    recent_ids = {
                        f"{prefix}-R-{recent_count}-{number:03d}"
                        for number in range(recent_count)
                    }
                    backlog_ids = {
                        f"{prefix}-B-{backlog_count}-{number:03d}"
                        for number in range(backlog_count)
                    }
                    try:
                        for mls_id in recent_ids:
                            self._create_record(model, mls_id, group="recent")
                        for mls_id in backlog_ids:
                            self._create_record(model, mls_id, group="backlog")

                        with self._batch_mocks() as mocks:
                            Command()._refresh_batch(
                                limit=10, use_rentals=use_rentals
                            )

                        processed = [
                            call.args[0]
                            for call in mocks.client.return_value.get_property_media.call_args_list
                        ]
                        self.assertEqual(len(processed), 10)
                        self.assertEqual(
                            sum(mls_id in recent_ids for mls_id in processed),
                            expected_recent,
                        )
                        self.assertEqual(
                            sum(mls_id in backlog_ids for mls_id in processed),
                            expected_backlog,
                        )
                    finally:
                        model.objects.filter(
                            mls_id__in=recent_ids | backlog_ids
                        ).delete()

    def test_batch_storage_checks_stay_within_candidate_selection_budget(self):
        from datetime import datetime, timezone
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            with self.subTest(model=model.__name__):
                now = datetime.now(timezone.utc).isoformat()
                cooldown = {}
                for group, count in (("recent", 30), ("backlog", 20)):
                    for number in range(count):
                        mls_id = (
                            f"TEST-STORAGE-BUDGET-{model.__name__}-"
                            f"{group}-{number:03d}"
                        )
                        self._create_record(model, mls_id, group=group)
                        cooldown[mls_id] = now

                with self._batch_mocks(persisted=cooldown) as mocks:
                    Command()._refresh_batch(
                        limit=10, use_rentals=use_rentals
                    )

                self.assertLessEqual(mocks.exists.call_count, 92)
                self.assertEqual(mocks.exists.call_count, 64)
                self.assertEqual(
                    mocks.client.return_value.get_property_media.call_count, 0
                )

    def test_batch_query_windows_retrieve_at_most_180_records(self):
        from datetime import datetime, timedelta, timezone
        from django.db.models.query import QuerySet
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            with self.subTest(model=model.__name__):
                now = datetime.now(timezone.utc)
                existing_keys = set()
                for group, count in (("recent", 120), ("backlog", 120)):
                    for number in range(count):
                        mls_id = (
                            f"TEST-WINDOWS-{model.__name__}-"
                            f"{group}-{number:03d}"
                        )
                        timestamp = (
                            now
                            if group == "recent"
                            else now - timedelta(days=2)
                        )
                        self._create_record(
                            model,
                            mls_id,
                            group=group,
                            main_image_url=self._permanent_url(mls_id),
                            modified_at=timestamp,
                        )
                        existing_keys.add(self._storage_key(mls_id))

                retrieved = {"count": 0}
                original_iter = QuerySet.__iter__

                def tracked_iter(queryset):
                    iterator = original_iter(queryset)
                    if queryset.model is model:
                        retrieved["count"] += len(
                            queryset._result_cache or []
                        )
                    return iterator

                with (
                    patch.object(QuerySet, "__iter__", tracked_iter),
                    self._batch_mocks(existing_keys=existing_keys) as mocks,
                ):
                    Command()._refresh_batch(
                        limit=10, use_rentals=use_rentals
                    )

                self.assertLessEqual(retrieved["count"], 180)
                self.assertEqual(retrieved["count"], 180)
                self.assertEqual(mocks.exists.call_count, 20)

    def test_batch_reserves_integrity_recovery_capacity(self):
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            with self.subTest(model=model.__name__):
                prefix = f"TEST-INTEGRITY-SLOT-{model.__name__.upper()}"
                missing = self._create_record(
                    model,
                    f"{prefix}-MISSING-PERMANENT",
                    main_image_url=self._permanent_url(
                        f"{prefix}-MISSING-PERMANENT"
                    ),
                )
                recent_ids = [missing.mls_id]
                backlog_ids = []
                for group, ids in (
                    ("recent", recent_ids),
                    ("backlog", backlog_ids),
                ):
                    count = 10
                    for number in range(count):
                        mls_id = f"{prefix}-{group}-{number:03d}"
                        ids.append(mls_id)
                        self._create_record(model, mls_id, group=group)

                with self._batch_mocks() as mocks:
                    Command()._refresh_batch(
                        limit=10, use_rentals=use_rentals
                    )

                requested = [
                    call.args[0]
                    for call in mocks.client.return_value.get_property_media.call_args_list
                ]
                self.assertEqual(len(requested), 10)
                self.assertIn(missing.mls_id, requested)
                self.assertEqual(mocks.cache.call_count, 10)

    def test_backlog_integrity_audit_progresses_across_healthy_references(self):
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            with self.subTest(model=model.__name__):
                ids = [
                    f"TEST-AUDIT-PROGRESS-{model.__name__}-{number:03d}"
                    for number in range(25)
                ]
                for mls_id in ids:
                    self._create_record(
                        model,
                        mls_id,
                        group="backlog",
                        main_image_url=self._permanent_url(mls_id),
                    )
                existing_keys = {self._storage_key(mls_id) for mls_id in ids}
                state = {}
                with self._batch_mocks(
                    persisted=state, existing_keys=existing_keys
                ) as mocks:
                    Command()._refresh_batch(
                        limit=10, use_rentals=use_rentals
                    )
                    first_run = [
                        call.args[0]
                        for call in mocks.exists.call_args_list
                    ]
                    mocks.exists.reset_mock()
                    Command()._refresh_batch(
                        limit=10, use_rentals=use_rentals
                    )
                    second_run = [
                        call.args[0]
                        for call in mocks.exists.call_args_list
                    ]

                self.assertEqual(len(first_run), 10)
                self.assertEqual(len(second_run), 10)
                self.assertTrue(set(first_run).isdisjoint(second_run))
                self.assertEqual(
                    second_run[0], self._storage_key(ids[10])
                )

    def test_integrity_cursor_wraps_after_reaching_end(self):
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            with self.subTest(model=model.__name__):
                ids = [
                    f"TEST-AUDIT-WRAP-{model.__name__}-{number:03d}"
                    for number in range(25)
                ]
                for mls_id in ids:
                    self._create_record(
                        model,
                        mls_id,
                        group="backlog",
                        main_image_url=self._permanent_url(mls_id),
                    )
                existing_keys = {self._storage_key(mls_id) for mls_id in ids}
                with self._batch_mocks(
                    existing_keys=existing_keys
                ) as mocks:
                    runs = []
                    for _ in range(4):
                        mocks.exists.reset_mock()
                        Command()._refresh_batch(
                            limit=10, use_rentals=use_rentals
                        )
                        runs.append([
                            call.args[0].split("/")[1]
                            for call in mocks.exists.call_args_list
                        ])

                self.assertEqual(runs[0], ids[0:10])
                self.assertEqual(runs[1], ids[10:20])
                self.assertEqual(
                    runs[2], ids[20:25] + ids[0:5]
                )
                self.assertEqual(runs[3], ids[5:15])

    def test_model_cursor_state_is_independent_between_listing_and_rental(self):
        from mls_sync.management.commands.cache_images import Command

        listing_ids = [f"TEST-MODEL-CURSOR-L-{n:03d}" for n in range(15)]
        rental_ids = [f"TEST-MODEL-CURSOR-R-{n:03d}" for n in range(15)]
        for model, ids in ((Listing, listing_ids), (Rental, rental_ids)):
            for mls_id in ids:
                self._create_record(
                    model,
                    mls_id,
                    group="backlog",
                    main_image_url=self._permanent_url(mls_id),
                )
        existing_keys = {
            self._storage_key(mls_id)
            for mls_id in listing_ids + rental_ids
        }

        with self._batch_mocks(existing_keys=existing_keys) as mocks:
            Command()._refresh_batch(limit=10, use_rentals=False)
            listing_checks = [
                call.args[0].split("/")[1]
                for call in mocks.exists.call_args_list
            ]
            mocks.exists.reset_mock()
            Command()._refresh_batch(limit=10, use_rentals=True)
            rental_checks = [
                call.args[0].split("/")[1]
                for call in mocks.exists.call_args_list
            ]
            cursor_state = mocks.saved["main"].get(
                "__refresh_batch_scan_v1__", {}
            )

        self.assertEqual(listing_checks, listing_ids[:10])
        self.assertEqual(rental_checks, rental_ids[:10])
        self.assertIn("listing_integrity_backlog", cursor_state)
        self.assertIn("rental_integrity_backlog", cursor_state)

    def test_unprocessed_candidates_after_batch_stop_remain_reachable(self):
        from datetime import datetime, timedelta, timezone
        from mls_sync.client import MLSBatchStopError, MLSRateLimitError
        from mls_sync.management.commands import cache_images
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            for status in (403, 429, 503):
                with self.subTest(model=model.__name__, status=status):
                    prefix = f"TEST-STOP-{model.__name__}-{status}"
                    ids = [
                        f"{prefix}-{number:03d}" for number in range(3)
                    ]
                    timestamp = datetime.now(timezone.utc)
                    for mls_id in ids:
                        self._create_record(
                            model, mls_id, modified_at=timestamp
                        )

                    state = {}
                    error_time = timestamp + timedelta(minutes=7)
                    with (
                        self._controlled_clock(timestamp) as clock,
                        self._batch_mocks(persisted=state) as mocks,
                    ):
                        stop_error = (
                            MLSRateLimitError(
                                "HTTP 429", status_code=429
                            )
                            if status == 429
                            else MLSBatchStopError(
                                f"HTTP {status}", status_code=status
                            )
                        )
                        get_media = (
                            mocks.client.return_value.get_property_media
                        )
                        def stop_at_error_time(_mls_id):
                            clock["now"] = error_time
                            raise stop_error

                        get_media.side_effect = stop_at_error_time
                        Command()._refresh_batch(
                            limit=3, use_rentals=use_rentals
                        )
                        first_run_ids = [
                            call.args[0] for call in get_media.call_args_list
                        ]
                        self.assertEqual(first_run_ids, [ids[0]])
                        self.assertEqual(mocks.sleep.call_count, 0)
                        pause = mocks.saved["main"][
                            cache_images.RECOVERY_PAUSE_KEY
                        ]
                        policy = cache_images.RECOVERY_PAUSE_MINIMUMS[status]
                        self.assertEqual(
                            datetime.fromisoformat(pause["expires_at"]),
                            error_time + policy,
                        )
                        self.assertEqual(
                            mocks.saved["main"][ids[0]],
                            error_time.isoformat(),
                        )

                        protected_state = deepcopy(mocks.saved["main"])
                        clock["now"] = error_time + timedelta(minutes=1)
                        mocks.exists.reset_mock()
                        mocks.cache.reset_mock()
                        mocks.sleep.reset_mock()
                        mocks.client.reset_mock()
                        Command()._refresh_batch(
                            limit=3, use_rentals=use_rentals
                        )
                        mocks.client.assert_not_called()
                        mocks.exists.assert_not_called()
                        mocks.cache.assert_not_called()
                        mocks.sleep.assert_not_called()
                        self.assertEqual(mocks.saved["main"], protected_state)

                        clock["now"] = (
                            datetime.fromisoformat(pause["expires_at"])
                            + timedelta(seconds=1)
                        )
                        mocks.client.return_value.get_property_media.side_effect = (
                            lambda _mls_id: [{
                                "MediaURL":
                                    "https://media.example.test/fresh.jpg"
                            }]
                        )
                        Command()._refresh_batch(
                            limit=3, use_rentals=use_rentals
                        )
                        resumed_ids = [
                            call.args[0]
                            for call in mocks.client.return_value.get_property_media.call_args_list
                        ]

                    self.assertEqual(set(resumed_ids), set(ids[1:]))
                    for number, mls_id in enumerate(ids):
                        record = model.objects.get(mls_id=mls_id)
                        self.assertEqual(record.status, "active")
                        self.assertEqual(
                            record.image_urls,
                            [f"https://gallery.example.test/{mls_id}.jpg"],
                        )
                        if number:
                            self.assertIn("photo_000.jpg", record.main_image_url)
                        else:
                            self.assertEqual(
                                record.main_image_url,
                                f"https://expired.example.test/{mls_id}.jpg",
                            )
                    model.objects.filter(mls_id__in=ids).delete()

    def test_pause_policy_and_property_cooldown_use_actual_error_time(self):
        from datetime import datetime, timedelta, timezone
        from mls_sync.client import MLSBatchStopError, MLSRateLimitError
        from mls_sync.management.commands import cache_images
        from mls_sync.management.commands.cache_images import Command

        batch_start = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        cases = (
            (403, MLSBatchStopError, timedelta(minutes=60)),
            (429, MLSRateLimitError, timedelta(minutes=30)),
            (503, MLSBatchStopError, timedelta(minutes=15)),
            (None, MLSRateLimitError, timedelta(minutes=60)),
        )
        for status, error_type, minimum in cases:
            with self.subTest(status=status):
                mls_id = f"TEST-PAUSE-POLICY-{status or 'UNKNOWN'}"
                record = self._create_record(Listing, mls_id)
                error_time = batch_start + timedelta(minutes=11)
                error = (
                    error_type(f"HTTP {status}", status_code=status)
                    if status is not None
                    else error_type("legacy exception")
                )
                try:
                    with (
                        self._controlled_clock(batch_start) as clock,
                        self._batch_mocks() as mocks,
                    ):
                        def stop_at_error_time(_mls_id):
                            clock["now"] = error_time
                            raise error

                        mocks.client.return_value.get_property_media.side_effect = (
                            stop_at_error_time
                        )
                        Command()._refresh_batch(limit=1, use_rentals=False)

                        pause = mocks.saved["main"][
                            cache_images.RECOVERY_PAUSE_KEY
                        ]
                        self.assertEqual(
                            datetime.fromisoformat(pause["expires_at"]),
                            error_time + minimum,
                        )
                        self.assertEqual(
                            pause["status_code"], status
                        )
                        self.assertEqual(
                            mocks.saved["main"][mls_id],
                            error_time.isoformat(),
                        )
                        self.assertEqual(mocks.sleep.call_count, 0)
                finally:
                    Listing.objects.filter(pk=record.pk).delete()

    def test_mls_and_primary_image_errors_create_persistent_pauses(self):
        from datetime import datetime, timezone
        from mls_sync.client import MLSRateLimitError
        from mls_sync.image_cache import PrimaryImageBatchStopError
        from mls_sync.management.commands import cache_images
        from mls_sync.management.commands.cache_images import Command

        scenarios = (
            (
                "mls",
                MLSRateLimitError("HTTP 429", status_code=429),
                "mls",
                429,
            ),
            (
                "primary",
                PrimaryImageBatchStopError("HTTP 503", status_code=503),
                "primary_image",
                503,
            ),
        )
        for label, error, expected_source, status in scenarios:
            with self.subTest(source=label):
                mls_id = f"TEST-PAUSE-SOURCE-{label}"
                record = self._create_record(Listing, mls_id)
                try:
                    with self._batch_mocks() as mocks:
                        if label == "mls":
                            mocks.client.return_value.get_property_media.side_effect = (
                                error
                            )
                        else:
                            mocks.cache.side_effect = error

                        Command()._refresh_batch(limit=1, use_rentals=False)
                        pause = mocks.saved["main"][
                            cache_images.RECOVERY_PAUSE_KEY
                        ]

                    self.assertEqual(pause["source"], expected_source)
                    self.assertEqual(pause["status_code"], status)
                    self.assertGreater(
                        datetime.fromisoformat(pause["expires_at"]),
                        datetime.now(timezone.utc),
                    )
                finally:
                    Listing.objects.filter(pk=record.pk).delete()

    def test_listing_and_rental_pauses_protect_the_other_model(self):
        from datetime import datetime, timezone
        from mls_sync.client import MLSBatchStopError
        from mls_sync.management.commands import cache_images
        from mls_sync.management.commands.cache_images import Command

        for source_model, source_rentals, target_model, target_rentals in (
            (Listing, False, Rental, True),
            (Rental, True, Listing, False),
        ):
            with self.subTest(source=source_model.__name__):
                prefix = f"TEST-CROSS-MODEL-{source_model.__name__}"
                source_id = f"{prefix}-SOURCE"
                target_id = f"{prefix}-TARGET"
                source = self._create_record(source_model, source_id)
                target = self._create_record(target_model, target_id)
                initial_state = {
                    "PREEXISTING-COOLDOWN":
                        "2026-12-01T00:00:00+00:00",
                    "__refresh_batch_scan_v1__": {
                        f"{source_model.__name__.lower()}_backlog": {
                            "timestamp": "2026-11-30T00:00:00+00:00",
                            "pk": source.pk,
                        }
                    },
                }
                try:
                    with self._batch_mocks(persisted=initial_state) as mocks:
                        mocks.client.return_value.get_property_media.side_effect = (
                            MLSBatchStopError(
                                "HTTP 403", status_code=403
                            )
                        )
                        Command()._refresh_batch(
                            limit=1, use_rentals=source_rentals
                        )
                        state_after_stop = deepcopy(mocks.saved["main"])
                        self.assertIn(
                            cache_images.RECOVERY_PAUSE_KEY, state_after_stop
                        )
                        self.assertIn(source_id, state_after_stop)

                        mocks.client.reset_mock()
                        mocks.exists.reset_mock()
                        mocks.cache.reset_mock()
                        mocks.sleep.reset_mock()
                        target_manager = target_model.objects
                        with patch.object(
                            target_manager,
                            "filter",
                            wraps=target_manager.filter,
                        ) as candidate_query:
                            Command()._refresh_batch(
                                limit=1, use_rentals=target_rentals
                            )

                        candidate_query.assert_not_called()
                        mocks.client.assert_not_called()
                        mocks.exists.assert_not_called()
                        mocks.cache.assert_not_called()
                        mocks.sleep.assert_not_called()
                        self.assertEqual(mocks.saved["main"], state_after_stop)
                finally:
                    source_model.objects.filter(pk=source.pk).delete()
                    target_model.objects.filter(pk=target.pk).delete()

    def test_expired_pause_is_removed_and_recovery_resumes(self):
        from datetime import datetime, timedelta, timezone
        from mls_sync.management.commands import cache_images
        from mls_sync.management.commands.cache_images import Command

        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        mls_id = "TEST-EXPIRED-PAUSE-RESUMES"
        record = self._create_record(Listing, mls_id)
        persisted = {
            cache_images.RECOVERY_PAUSE_KEY: {
                "expires_at": (now - timedelta(seconds=1)).isoformat(),
                "status_code": 429,
                "source": "mls",
            },
            "PRESERVED-COOLDOWN": "2026-11-30T12:00:00+00:00",
            "__refresh_batch_scan_v1__": {"listing_backlog": {"pk": 9}},
        }
        try:
            with (
                self._controlled_clock(now),
                self._batch_mocks(persisted=persisted) as mocks,
            ):
                Command()._refresh_batch(limit=1, use_rentals=False)
                mocks.client.return_value.get_property_media.assert_called_once_with(
                    mls_id
                )
                self.assertNotIn(
                    cache_images.RECOVERY_PAUSE_KEY, mocks.saved["main"]
                )
                self.assertEqual(
                    mocks.saved["main"]["PRESERVED-COOLDOWN"],
                    persisted["PRESERVED-COOLDOWN"],
                )
                self.assertIn(
                    "__refresh_batch_scan_v1__",
                    mocks.saved["main"],
                )
        finally:
            Listing.objects.filter(pk=record.pk).delete()

    def test_retry_after_honors_only_later_valid_server_expiration(self):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime
        from mls_sync.client import MLSRateLimitError
        from mls_sync.management.commands import cache_images

        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        future_date = now + timedelta(hours=2)
        cases = (
            ("long seconds", "7200", now + timedelta(seconds=7200)),
            (
                "future HTTP date",
                format_datetime(future_date, usegmt=True),
                future_date,
            ),
            ("short", "60", now + timedelta(minutes=30)),
            ("zero seconds", "0", now + timedelta(minutes=30)),
            ("missing", None, now + timedelta(minutes=30)),
            ("malformed", "tomorrow-ish", now + timedelta(minutes=30)),
            ("negative", "-30", now + timedelta(minutes=30)),
            (
                "expired date",
                format_datetime(now - timedelta(seconds=1), usegmt=True),
                now + timedelta(minutes=30),
            ),
            ("overflow", "9" * 100, now + timedelta(minutes=30)),
        )
        for name, retry_after, expected in cases:
            with self.subTest(retry_after=name):
                cooldown = {}
                error = MLSRateLimitError(
                    "rate limited",
                    status_code=429,
                    retry_after=retry_after,
                )
                cache_images._set_recovery_pause(cooldown, error, now)
                self.assertEqual(
                    datetime.fromisoformat(
                        cooldown[cache_images.RECOVERY_PAUSE_KEY][
                            "expires_at"
                        ]
                    ),
                    expected,
                )

    def test_longer_existing_pause_is_never_shortened(self):
        from datetime import datetime, timedelta, timezone
        from mls_sync.client import MLSRateLimitError
        from mls_sync.management.commands import cache_images

        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        original_pause = {
            "expires_at": (now + timedelta(hours=5)).isoformat(),
            "status_code": 503,
            "source": "primary_image",
        }
        cooldown = {
            cache_images.RECOVERY_PAUSE_KEY: deepcopy(original_pause)
        }
        cache_images._set_recovery_pause(
            cooldown,
            MLSRateLimitError("HTTP 429", status_code=429),
            now,
        )
        self.assertEqual(
            cooldown[cache_images.RECOVERY_PAUSE_KEY], original_pause
        )

    def test_malformed_pause_metadata_fails_before_batch_work(self):
        from django.core.management.base import CommandError
        from mls_sync.management.commands import cache_images
        from mls_sync.management.commands.cache_images import Command

        valid = {
            "expires_at": "2026-12-03T12:00:00+00:00",
            "status_code": 403,
            "source": "mls",
        }
        cases = (
            ("null", None),
            ("non-dictionary", []),
            ("missing expiration", {"status_code": 403, "source": "mls"}),
            ("invalid expiration", {**valid, "expires_at": "not a date"}),
            (
                "naive expiration",
                {**valid, "expires_at": "2026-12-03T12:00:00"},
            ),
            (
                "overflowing expiration",
                {**valid, "expires_at": "0001-01-01T00:00:00+23:59"},
            ),
            ("invalid status", {**valid, "status_code": "403"}),
            ("invalid source", {**valid, "source": "other"}),
            ("unhashable source", {**valid, "source": ["mls"]}),
        )
        for label, pause in cases:
            with self.subTest(metadata=label):
                with self._batch_mocks(
                    persisted={cache_images.RECOVERY_PAUSE_KEY: pause}
                ) as mocks:
                    manager = Listing.objects
                    with patch.object(
                        manager, "filter", wraps=manager.filter
                    ) as candidate_query:
                        with self.assertRaises(CommandError):
                            Command()._refresh_batch(
                                limit=1, use_rentals=False
                            )

                    candidate_query.assert_not_called()
                    mocks.exists.assert_not_called()
                    mocks.client.assert_not_called()
                    mocks.cache.assert_not_called()
                    mocks.sleep.assert_not_called()

    def test_pause_persistence_failure_terminates_batch(self):
        from mls_sync.client import MLSBatchStopError
        from mls_sync.management.commands import cache_images
        from mls_sync.management.commands.cache_images import Command as CacheCommand

        mls_id = "TEST-PAUSE-PERSIST-FAILURE"
        record = self._create_record(Listing, mls_id)
        try:
            with tempfile.TemporaryDirectory() as directory:
                main_path = Path(directory) / "main-cooldown.json"
                not_found_path = Path(directory) / "not-found.json"
                main_path.write_text("{}", encoding="utf-8")
                not_found_path.write_text("{}", encoding="utf-8")
                with (
                    patch.object(
                        cache_images, "MAIN_IMAGE_COOLDOWN_FILE", main_path
                    ),
                    patch.object(
                        cache_images, "NOT_FOUND_FILE", not_found_path
                    ),
                    patch.object(
                        cache_images.default_storage,
                        "exists",
                        return_value=False,
                    ),
                    patch.object(cache_images, "MLSClient") as client,
                    patch.object(cache_images, "cache_primary_photo") as cache,
                    patch("time.sleep") as sleep,
                    patch(
                        "mls_sync.management.commands.cache_images.os.replace",
                        side_effect=OSError("simulated atomic replace failure"),
                    ),
                ):
                    client.return_value.get_property_media.side_effect = (
                        MLSBatchStopError("HTTP 403", status_code=403)
                    )
                    with self.assertRaisesRegex(
                        OSError, "simulated atomic replace failure"
                    ):
                        CacheCommand()._refresh_batch(
                            limit=1, use_rentals=False
                        )

                    client.return_value.get_property_media.assert_called_once_with(
                        mls_id
                    )
                    cache.assert_not_called()
                    sleep.assert_not_called()
                self.assertEqual(
                    json.loads(main_path.read_text(encoding="utf-8")), {}
                )
                self.assertEqual(
                    list(Path(directory).glob(".*.tmp")), []
                )
        finally:
            Listing.objects.filter(pk=record.pk).delete()

    def test_targeted_lookup_pacing_covers_normal_outcomes_and_skips(self):
        from datetime import datetime, timezone
        from mls_sync.client import MLSClientError
        from mls_sync.management.commands.cache_images import Command

        outcomes = (
            ("success", [{"MediaURL": "https://media.example.test/good.jpg"}]),
            ("empty media", []),
            ("unusable URL", [{"MediaURL": 42}]),
            ("lookup failure", MLSClientError("ordinary lookup failure")),
            ("download failure", "download-failure"),
        )
        for label, outcome in outcomes:
            with self.subTest(outcome=label):
                mls_id = f"TEST-PACING-{label.replace(' ', '-')}"
                record = self._create_record(Listing, mls_id)
                try:
                    with self._batch_mocks() as mocks:
                        if isinstance(outcome, Exception):
                            mocks.client.return_value.get_property_media.side_effect = (
                                outcome
                            )
                        elif outcome == "download-failure":
                            mocks.client.return_value.get_property_media.return_value = [
                                {
                                    "MediaURL":
                                        "https://media.example.test/good.jpg"
                                }
                            ]
                            mocks.cache.side_effect = RuntimeError(
                                "ordinary download failure"
                            )
                        else:
                            mocks.client.return_value.get_property_media.return_value = (
                                outcome
                            )

                        Command()._refresh_batch(limit=1, use_rentals=False)

                        mocks.client.return_value.get_property_media.assert_called_once_with(
                            mls_id
                        )
                        mocks.sleep.assert_called_once_with(2)
                finally:
                    Listing.objects.filter(pk=record.pk).delete()

        reuse_id = "TEST-PACING-S3-REUSE"
        reuse_record = self._create_record(Listing, reuse_id)
        try:
            with self._batch_mocks(
                existing_keys={self._storage_key(reuse_id)}
            ) as mocks:
                Command()._refresh_batch(limit=1, use_rentals=False)
                mocks.client.assert_not_called()
                mocks.cache.assert_not_called()
                mocks.sleep.assert_not_called()
        finally:
            Listing.objects.filter(pk=reuse_record.pk).delete()

        cooldown_id = "TEST-PACING-COOLDOWN"
        cooldown_record = self._create_record(Listing, cooldown_id)
        try:
            with self._batch_mocks(persisted={
                cooldown_id: datetime.now(timezone.utc).isoformat()
            }) as mocks:
                Command()._refresh_batch(limit=1, use_rentals=False)
                mocks.client.assert_not_called()
                mocks.sleep.assert_not_called()
        finally:
            Listing.objects.filter(pk=cooldown_record.pk).delete()

    def test_batch_stopping_responses_do_not_sleep_or_retry(self):
        from mls_sync.client import MLSBatchStopError
        from mls_sync.image_cache import PrimaryImageRateLimitError
        from mls_sync.management.commands.cache_images import Command

        for source, error in (
            ("MLS", MLSBatchStopError("HTTP 503", status_code=503)),
            (
                "primary image",
                PrimaryImageRateLimitError("HTTP 429", status_code=429),
            ),
        ):
            with self.subTest(source=source):
                mls_id = f"TEST-STOP-PACING-{source.replace(' ', '-')}"
                record = self._create_record(Listing, mls_id)
                try:
                    with self._batch_mocks() as mocks:
                        if source == "MLS":
                            mocks.client.return_value.get_property_media.side_effect = (
                                error
                            )
                        else:
                            mocks.cache.side_effect = error

                        Command()._refresh_batch(limit=1, use_rentals=False)

                        mocks.client.return_value.get_property_media.assert_called_once_with(
                            mls_id
                        )
                        if source == "primary image":
                            mocks.cache.assert_called_once()
                        mocks.sleep.assert_not_called()
                finally:
                    Listing.objects.filter(pk=record.pk).delete()

    def test_equal_timestamps_do_not_skip_records(self):
        from datetime import datetime, timezone
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            with self.subTest(model=model.__name__):
                timestamp = datetime.now(timezone.utc)
                ids = [
                    f"TEST-EQUAL-TIMESTAMP-{model.__name__}-{number:03d}"
                    for number in range(15)
                ]
                for mls_id in ids:
                    self._create_record(
                        model, mls_id, modified_at=timestamp
                    )

                with self._batch_mocks() as mocks:
                    Command()._refresh_batch(
                        limit=10, use_rentals=use_rentals
                    )
                    first_run = [
                        call.args[0]
                        for call in mocks.client.return_value.get_property_media.call_args_list
                    ]
                    Command()._refresh_batch(
                        limit=10, use_rentals=use_rentals
                    )
                    all_requested = [
                        call.args[0]
                        for call in mocks.client.return_value.get_property_media.call_args_list
                    ]

                self.assertEqual(first_run, ids[:10])
                self.assertEqual(set(all_requested), set(ids))
                self.assertEqual(len(all_requested), 15)

    def test_storage_budget_exhaustion_does_not_skip_unresolved_record(self):
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            with self.subTest(model=model.__name__):
                ids = [
                    f"TEST-STORAGE-EXHAUSTION-{model.__name__}-{number:03d}"
                    for number in range(20)
                ]
                for mls_id in ids:
                    self._create_record(model, mls_id)

                with self._batch_mocks() as mocks:
                    Command()._refresh_batch(
                        limit=10, use_rentals=use_rentals
                    )
                    first_run_ids = [
                        call.args[0]
                        for call in mocks.client.return_value.get_property_media.call_args_list
                    ]
                    first_check_count = mocks.exists.call_count
                    Command()._refresh_batch(
                        limit=10, use_rentals=use_rentals
                    )
                    all_requested = [
                        call.args[0]
                        for call in mocks.client.return_value.get_property_media.call_args_list
                    ]

                self.assertEqual(len(first_run_ids), 10)
                self.assertEqual(first_check_count, 40)
                self.assertIn(ids[10], all_requested)

    def test_integrity_recovery_progresses_while_recovery_backlog_is_large(self):
        from mls_sync.management.commands.cache_images import Command

        for model, use_rentals in ((Listing, False), (Rental, True)):
            with self.subTest(model=model.__name__):
                prefix = f"TEST-INTEGRITY-FAIRNESS-{model.__name__}"
                healthy_ids = [
                    f"{prefix}-HEALTHY-{number:03d}"
                    for number in range(30)
                ]
                missing_id = healthy_ids[25]
                ordinary_ids = [
                    f"{prefix}-RECOVERY-{number:03d}"
                    for number in range(60)
                ]
                for mls_id in healthy_ids:
                    self._create_record(
                        model,
                        mls_id,
                        group="backlog",
                        main_image_url=self._permanent_url(mls_id),
                    )
                for mls_id in ordinary_ids:
                    self._create_record(model, mls_id, group="backlog")

                existing_keys = {
                    self._storage_key(mls_id)
                    for mls_id in healthy_ids
                    if mls_id != missing_id
                }
                with self._batch_mocks(
                    existing_keys=existing_keys
                ) as mocks:
                    all_requested = []
                    for _ in range(3):
                        Command()._refresh_batch(
                            limit=10, use_rentals=use_rentals
                        )
                        all_requested.extend(
                            call.args[0]
                            for call in mocks.client.return_value.get_property_media.call_args_list[
                                len(all_requested):
                            ]
                        )

                self.assertIn(missing_id, all_requested)


class GalleryImageCacheTests(TestCase):
    @patch("mls_sync.image_cache.time.sleep")
    @patch("mls_sync.image_cache._download_and_store")
    def test_gallery_preserves_order_and_primary_image(
        self, mock_download, mock_sleep
    ):
        from mls_sync.image_cache import cache_listing_photos

        source_urls = [
            "https://media.example.test/front.jpg",
            "https://media.example.test/kitchen.jpg",
            "https://media.example.test/bedroom.jpg",
        ]

        def cache_image(url, path, max_attempts=5):
            return (
                "https://test-colrealty-media.s3.amazonaws.com/media/"
                + path
            )

        mock_download.side_effect = cache_image

        main, gallery = cache_listing_photos(
            "TEST-GALLERY-001",
            source_urls,
        )

        self.assertEqual(len(gallery), 3)
        self.assertEqual(main, gallery[0])

        self.assertTrue(all("/gallery/" in url for url in gallery))
        self.assertEqual(len(set(gallery)), 3)

        self.assertEqual(mock_download.call_count, 3)


    @patch("mls_sync.image_cache.time.sleep")
    @patch("mls_sync.image_cache._download_and_store")
    def test_gallery_stops_after_rate_limit(
        self, mock_download, mock_sleep
    ):
        from mls_sync.image_cache import cache_listing_photos
        from mls_sync.image_cache import PrimaryImageRateLimitError

        source_urls = [
            "https://media.example.test/front.jpg",
            "https://media.example.test/kitchen.jpg",
            "https://media.example.test/bedroom.jpg",
        ]

        mock_download.side_effect = PrimaryImageRateLimitError(
            "HTTP 429"
        )

        with self.assertRaises(PrimaryImageRateLimitError):
            cache_listing_photos(
                "TEST-GALLERY-RATE-LIMIT",
                source_urls,
            )

        # Stop after the first attempted photograph.
        self.assertEqual(mock_download.call_count, 1)

    @patch("mls_sync.image_cache.time.sleep")
    @patch("mls_sync.image_cache.requests.get")
    @patch("mls_sync.image_cache._get_cache_path")
    def test_downloader_stops_immediately_on_http_429(
        self, mock_path, mock_get, mock_sleep
    ):
        from mls_sync.image_cache import (
            _download_and_store,
            PrimaryImageRateLimitError,
        )

        mock_path.return_value = (
            "listings/TEST-GALLERY-429/photo_000.jpg"
        )

        mock_response = mock_get.return_value
        mock_response.status_code = 429
        mock_response.headers = {"Retry-After": "60"}

        with patch(
            "mls_sync.image_cache."
            "django_storage_placeholder",
            create=True,
        ):
            pass

        with patch(
            "django.core.files.storage.default_storage.exists",
            return_value=False,
        ):
            with self.assertRaises(PrimaryImageRateLimitError):
                _download_and_store(
                    "https://media.example.test/front.jpg",
                    "listings/TEST-GALLERY-429/photo_000.jpg",
                )

        mock_get.assert_called_once()
        mock_sleep.assert_not_called()

    @patch("mls_sync.image_cache.time.sleep")
    @patch("mls_sync.image_cache.requests.get")
    def test_downloader_stops_immediately_on_http_403_and_503(
        self, mock_get, mock_sleep
    ):
        from mls_sync.image_cache import (
            _download_and_store,
            PrimaryImageBatchStopError,
        )

        with patch(
            "django.core.files.storage.default_storage.exists",
            return_value=False,
        ):
            for status in (403, 503):
                with self.subTest(status=status):
                    mock_get.reset_mock()
                    mock_sleep.reset_mock()
                    mock_response = mock_get.return_value
                    mock_response.status_code = status

                    with self.assertRaises(PrimaryImageBatchStopError):
                        _download_and_store(
                            "https://media.example.test/front.jpg",
                            "listings/TEST-GALLERY-STOP/photo_000.jpg",
                        )

                    mock_get.assert_called_once()
                    mock_sleep.assert_not_called()

    @patch("mls_sync.image_cache.time.sleep")
    @patch("mls_sync.image_cache._download_and_store")
    def test_gallery_stops_after_http_403_or_503(
        self, mock_download, mock_sleep
    ):
        from mls_sync.image_cache import (
            cache_listing_photos,
            PrimaryImageBatchStopError,
        )

        urls = [
            "https://media.example.test/front.jpg",
            "https://media.example.test/kitchen.jpg",
            "https://media.example.test/bedroom.jpg",
        ]
        for status in (403, 503):
            with self.subTest(status=status):
                mock_download.reset_mock()
                mock_sleep.reset_mock()
                mock_download.side_effect = PrimaryImageBatchStopError(
                    f"HTTP {status}"
                )

                with self.assertRaises(PrimaryImageBatchStopError):
                    cache_listing_photos("TEST-GALLERY-STOP", urls)

                mock_download.assert_called_once()
                mock_sleep.assert_not_called()

    @patch("mls_sync.image_cache.requests.get")
    @patch("django.core.files.storage.default_storage")
    def test_gallery_downloader_streams_with_size_cap_and_closes(
        self, mock_storage, mock_get
    ):
        from mls_sync.image_cache import _download_and_store, PRIMARY_MAX_BYTES

        mock_storage.exists.return_value = False
        response = mock_get.return_value
        response.status_code = 200
        response.headers = {"Content-Type": "image/jpeg"}
        response.iter_content.return_value = iter([
            b"a" * (PRIMARY_MAX_BYTES - 10), b"b" * 20
        ])

        result = _download_and_store(
            "https://media.example.test/large.jpg",
            "listings/TEST-GALLERY-LARGE/photo_001.jpg",
            max_attempts=1,
        )
        self.assertIsNone(result)
        mock_storage.save.assert_not_called()
        response.close.assert_called_once()
        mock_get.assert_called_once()

    @patch("mls_sync.image_cache.requests.get")
    @patch("django.core.files.storage.default_storage")
    def test_gallery_downloader_closes_on_failed_response(
        self, mock_storage, mock_get
    ):
        from mls_sync.image_cache import (
            _download_and_store, PrimaryImageBatchStopError,
        )

        mock_storage.exists.return_value = False
        response = mock_get.return_value
        response.status_code = 503
        response.headers = {}
        with self.assertRaises(PrimaryImageBatchStopError):
            _download_and_store(
                "https://media.example.test/fail.jpg",
                "listings/TEST-GALLERY-CLOSE/photo_001.jpg",
            )
        response.close.assert_called_once()
        mock_get.assert_called_once()
        mock_storage.save.assert_not_called()

    @patch("mls_sync.image_cache.requests.get")
    @patch("django.core.files.storage.default_storage")
    def test_gallery_downloader_reuses_existing_storage_without_request(
        self, mock_storage, mock_get
    ):
        from mls_sync.image_cache import _download_and_store

        mock_storage.exists.return_value = True
        mock_storage.url.return_value = "https://cdn.example.test/photo.jpg"
        result = _download_and_store(
            "https://media.example.test/photo.jpg",
            "listings/TEST-GALLERY-REUSE/photo_001.jpg",
        )
        self.assertEqual(result, "https://cdn.example.test/photo.jpg")
        mock_get.assert_not_called()
        mock_storage.save.assert_not_called()

    @patch("mls_sync.image_cache.requests.get")
    @patch("django.core.files.storage.default_storage")
    def test_gallery_downloader_saves_valid_stream_and_closes(
        self, mock_storage, mock_get
    ):
        from mls_sync.image_cache import _download_and_store

        mock_storage.exists.return_value = False
        mock_storage.save.return_value = "listings/TEST-GALLERY-VALID/photo_001.jpg"
        mock_storage.url.return_value = "https://cdn.example.test/photo_001.jpg"
        response = mock_get.return_value
        response.status_code = 200
        response.headers = {"Content-Type": "image/jpeg", "Content-Length": "1500"}
        response.iter_content.return_value = iter([b"a" * 1500])

        result = _download_and_store(
            "https://media.example.test/photo.jpg",
            "listings/TEST-GALLERY-VALID/photo_001.jpg",
            max_attempts=1,
        )
        self.assertEqual(result, "https://cdn.example.test/photo_001.jpg")
        self.assertEqual(mock_storage.save.call_count, 1)
        self.assertEqual(mock_storage.save.call_args.args[1].read(), b"a" * 1500)
        response.close.assert_called_once()

    @patch("mls_sync.image_cache.time.sleep")
    @patch("mls_sync.image_cache._download_and_store")
    def test_gallery_reorder_reuses_same_photo_identity(self, mock_download, mock_sleep):
        from mls_sync.image_cache import cache_listing_photos

        urls = [
            "https://media.example.test/front.jpg?token=old",
            "https://media.example.test/kitchen.jpg?token=old",
        ]
        mock_download.side_effect = lambda url, path, max_attempts=5: "https://cdn.example.test/" + path
        first_main, first_gallery = cache_listing_photos("TEST-IDENTITY", urls)
        second_main, second_gallery = cache_listing_photos("TEST-IDENTITY", [
            "https://media.example.test/kitchen.jpg?token=new",
            "https://media.example.test/front.jpg?token=new",
        ])
        self.assertEqual(second_gallery, list(reversed(first_gallery)))
        self.assertEqual(second_main, first_gallery[1])
        self.assertEqual(first_main, first_gallery[0])

    @patch("mls_sync.image_cache.time.sleep")
    @patch("mls_sync.image_cache._download_and_store")
    def test_gallery_isolated_by_exact_mls_id(self, mock_download, mock_sleep):
        from mls_sync.image_cache import cache_listing_photos

        mock_download.side_effect = lambda url, path, max_attempts=5: "https://cdn.example.test/" + path
        source = ["https://media.example.test/front.jpg"]
        _, first = cache_listing_photos("ACT-RENTAL-1", source)
        _, second = cache_listing_photos("ACT-RENTAL-2", source)
        self.assertNotEqual(first, second)
        self.assertIn("/ACT-RENTAL-1/", first[0])
        self.assertIn("/ACT-RENTAL-2/", second[0])

    @patch("mls_sync.image_cache._download_and_store")
    def test_gallery_rejects_ambiguous_duplicate_source_paths(self, mock_download):
        from mls_sync.image_cache import cache_listing_photos

        with self.assertRaises(ValueError):
            cache_listing_photos("ACT-DUPLICATE", [
                "https://media.example.test/photo.jpg?token=one",
                "https://media.example.test/photo.jpg?token=two",
            ])
        mock_download.assert_not_called()

    @patch("mls_sync.image_cache.time.sleep")
    @patch("mls_sync.image_cache._download_and_store")
    def test_gallery_legacy_primary_cache_not_reused_by_position(self, mock_download, mock_sleep):
        from mls_sync.image_cache import cache_listing_photos

        mock_download.side_effect = lambda url, path, max_attempts=5: "https://cdn.example.test/" + path
        _, gallery = cache_listing_photos("ACT-LEGACY", ["https://media.example.test/front.jpg"])
        self.assertIn("/gallery/", gallery[0])
        self.assertNotIn("photo_000.jpg", gallery[0])

    @patch("mls_sync.image_cache.time.sleep")
    @patch("mls_sync.image_cache._download_and_store")
    def test_mlsgrid_token_rotation_preserves_gallery_identity(self, mock_download, mock_sleep):
        from mls_sync.image_cache import cache_listing_photos

        mock_download.side_effect = lambda url, path, max_attempts=5: "https://cdn.example.test/" + path
        def signed(token, image):
            return (f"https://media.mlsgrid.com/token={token}&expires=123&id=provider/"
                    f"images/ACT248298916/{image}.jpeg")

        _, original = cache_listing_photos("ACT248298916", [signed("old", "front"), signed("old", "kitchen")])
        _, rotated = cache_listing_photos("ACT248298916", [signed("new", "kitchen"), signed("new", "front")])
        self.assertEqual(rotated, list(reversed(original)))
        self.assertEqual(len(set(original)), 2)

    @patch("mls_sync.image_cache._download_and_store")
    def test_mlsgrid_rejects_wrong_listing_id_before_download(self, mock_download):
        from mls_sync.image_cache import cache_listing_photos

        url = ("https://media.mlsgrid.com/token=secret&expires=123&id=provider/"
               "images/ACT999999999/front.jpeg")
        with self.assertRaises(ValueError):
            cache_listing_photos("ACT248298916", [url])
        mock_download.assert_not_called()

    @patch("mls_sync.image_cache._download_and_store")
    def test_mlsgrid_rejects_duplicate_photo_after_token_rotation(self, mock_download):
        from mls_sync.image_cache import cache_listing_photos

        def signed(token):
            return (f"https://media.mlsgrid.com/token={token}&expires=123&id=provider/"
                    "images/ACT248298916/front.jpeg")
        with self.assertRaises(ValueError):
            cache_listing_photos("ACT248298916", [signed("old"), signed("new")])
        mock_download.assert_not_called()

    @patch("mls_sync.image_cache._download_and_store")
    def test_mlsgrid_rejects_missing_image_identity(self, mock_download):
        from mls_sync.image_cache import cache_listing_photos

        with self.assertRaises(ValueError):
            cache_listing_photos("ACT248298916", ["https://media.mlsgrid.com/token=secret"])
        mock_download.assert_not_called()


@override_settings(MEDIA_URL="https://test-colrealty-media.s3.amazonaws.com/media/")
class TargetedGalleryRecoveryTests(TestCase):
    """Single-record gallery recovery never scans MLS or partially updates DB."""

    def setUp(self):
        self.mls_id = "ACT248298916"
        self.urls = [
            f"https://media.mlsgrid.com/token=test&expires=4102444800&id=provider/"
            f"images/{self.mls_id}/{name}.jpeg"
            for name in ("front", "kitchen", "bedroom")
        ]
        self.rental = Rental.objects.create(
            mls_id=self.mls_id, title="Gallery test rental", status="active",
            price=2500, street_address="13108 Barrister", city="Buda",
            state="TX", zip_code="78610", main_image_url=self.urls[0],
            image_urls=self.urls,
        )

    @patch("mls_sync.management.commands.cache_images.MLSClient")
    @patch("mls_sync.management.commands.cache_images.cache_listing_photos")
    def test_single_rental_commits_complete_gallery(self, cache, client):
        cached = [
            f"https://test-colrealty-media.s3.amazonaws.com/media/"
            f"listings/{self.mls_id}/gallery/{i}.jpeg" for i in range(3)
        ]
        cache.return_value = (cached[0], cached)
        call_command("cache_images", refresh_gallery=True, rentals=True, mls_id=self.mls_id)
        cache.assert_called_once_with(self.mls_id, self.urls)
        client.assert_not_called()
        self.rental.refresh_from_db()
        self.assertEqual(self.rental.image_urls, cached)
        self.assertEqual(self.rental.main_image_url, cached[0])
        self.assertEqual(self.rental.status, "active")

    @patch("mls_sync.management.commands.cache_images.MLSClient")
    @patch("mls_sync.management.commands.cache_images.cache_listing_photos")
    def test_expired_token_aborts_before_network(self, cache, client):
        from django.core.management.base import CommandError
        self.rental.image_urls = [u.replace("4102444800", "1790967669") for u in self.urls]
        self.rental.save(update_fields=["image_urls"])
        with self.assertRaisesMessage(CommandError, "expired"):
            call_command("cache_images", refresh_gallery=True, rentals=True, mls_id=self.mls_id)
        cache.assert_not_called()
        client.assert_not_called()
        self.rental.refresh_from_db()
        self.assertEqual(self.rental.main_image_url, self.urls[0])

    @patch("mls_sync.management.commands.cache_images.cache_listing_photos")
    def test_incomplete_gallery_preserves_database(self, cache):
        from django.core.management.base import CommandError
        cache.return_value = (
            "https://test-colrealty-media.s3.amazonaws.com/media/one.jpeg",
            ["https://test-colrealty-media.s3.amazonaws.com/media/one.jpeg", self.urls[1], self.urls[2]],
        )
        with self.assertRaisesMessage(CommandError, "Incomplete gallery"):
            call_command("cache_images", refresh_gallery=True, rentals=True, mls_id=self.mls_id)
        self.rental.refresh_from_db()
        self.assertEqual(self.rental.image_urls, self.urls)
        self.assertEqual(self.rental.main_image_url, self.urls[0])

    @patch("mls_sync.management.commands.cache_images.cache_listing_photos")
    def test_wrong_mls_id_aborts_before_download(self, cache):
        from django.core.management.base import CommandError
        self.rental.image_urls = [self.urls[0].replace(self.mls_id, "ACT999999999")]
        self.rental.save(update_fields=["image_urls"])
        with self.assertRaisesMessage(CommandError, "does not match MLS ID"):
            call_command("cache_images", refresh_gallery=True, rentals=True, mls_id=self.mls_id)
        cache.assert_not_called()

    @patch("mls_sync.management.commands.cache_images.cache_listing_photos")
    def test_stop_error_preserves_database(self, cache):
        from django.core.management.base import CommandError
        from mls_sync.image_cache import PrimaryImageRateLimitError
        cache.side_effect = PrimaryImageRateLimitError("HTTP 429")
        with self.assertRaisesMessage(CommandError, "stopped"):
            call_command("cache_images", refresh_gallery=True, rentals=True, mls_id=self.mls_id)
        self.rental.refresh_from_db()
        self.assertEqual(self.rental.image_urls, self.urls)
        self.assertEqual(self.rental.main_image_url, self.urls[0])

    def test_gallery_requires_single_id(self):
        from django.core.management.base import CommandError
        with self.assertRaisesMessage(CommandError, "requires --mls-id"):
            call_command("cache_images", refresh_gallery=True, rentals=True)
