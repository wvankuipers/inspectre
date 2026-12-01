from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from django.conf import settings as django_settings
from django.utils import timezone

from core.models import Test
from core.services.queue_recovery import RequeueResult, find_stuck_tests, requeue_tests
from core.services.s3 import staging_key_for_test


def _client_error(status: int) -> ClientError:
    return ClientError(
        {"Error": {"Code": str(status), "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "HeadObject",
    )


@pytest.fixture
def s3():
    with patch("core.services.queue_recovery.get_s3_client") as mock_get_client:
        client = MagicMock()
        mock_get_client.return_value = client
        yield client


@pytest.fixture
def delay():
    with patch("core.services.queue_recovery.process_test.delay") as mock_delay:
        yield mock_delay


def _age(test, minutes):
    Test.objects.filter(pk=test.pk).update(updated_at=timezone.now() - timedelta(minutes=minutes))


@pytest.mark.django_db
class TestRequeueTests:
    def test_requeues_with_claim_bump_and_enqueue(self, test_factory, s3, delay):
        test = test_factory(status=Test.STATUS_PROCESSING, processing_claim=3)
        key = staging_key_for_test(test.id)

        result = requeue_tests([test], reset_attempts=False)

        assert result == RequeueResult(restarted=1, missing=0, errors=0)
        s3.head_object.assert_called_once_with(Bucket=django_settings.AWS_STORAGE_BUCKET_NAME, Key=key)
        delay.assert_called_once_with(test.id, key, 4)
        test.refresh_from_db()
        assert test.status == Test.STATUS_PENDING
        assert test.processing_claim == 4

    def test_requeue_refreshes_updated_at(self, test_factory, s3, delay):
        """QuerySet.update() skips auto_now; without an explicit bump the row
        would look stuck again on the very next sweep."""
        test = test_factory(status=Test.STATUS_PROCESSING)
        _age(test, 120)

        requeue_tests([test], reset_attempts=False)

        test.refresh_from_db()
        assert test.updated_at > timezone.now() - timedelta(minutes=1)

    def test_reset_attempts_true_zeroes_counter(self, test_factory, s3, delay):
        test = test_factory(status=Test.STATUS_PROCESSING, process_attempts=4)
        requeue_tests([test], reset_attempts=True)
        test.refresh_from_db()
        assert test.process_attempts == 0

    def test_reset_attempts_false_preserves_counter(self, test_factory, s3, delay):
        test = test_factory(status=Test.STATUS_PROCESSING, process_attempts=4)
        requeue_tests([test], reset_attempts=False)
        test.refresh_from_db()
        assert test.process_attempts == 4

    def test_missing_staged_file_counted_and_skipped(self, test_factory, s3, delay):
        test = test_factory(status=Test.STATUS_PROCESSING, processing_claim=2)
        s3.head_object.side_effect = _client_error(404)

        result = requeue_tests([test], reset_attempts=False)

        assert result == RequeueResult(restarted=0, missing=1, errors=0)
        delay.assert_not_called()
        test.refresh_from_db()
        assert test.status == Test.STATUS_PROCESSING
        assert test.processing_claim == 2

    def test_missing_staged_file_is_touched_and_warned(self, test_factory, s3, delay, caplog):
        test = test_factory(status=Test.STATUS_PROCESSING, processing_claim=2, process_attempts=1)
        _age(test, 120)
        s3.head_object.side_effect = _client_error(404)

        with caplog.at_level("WARNING", logger="core.services.queue_recovery"):
            requeue_tests([test], reset_attempts=False)

        test.refresh_from_db()
        assert test.status == Test.STATUS_PROCESSING
        assert test.processing_claim == 2
        assert test.process_attempts == 1
        assert test.updated_at > timezone.now() - timedelta(minutes=1)
        assert any(str(test.id) in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)

    def test_botocore_error_does_not_abort_batch(self, test_factory, s3, delay):
        first = test_factory(status=Test.STATUS_PROCESSING)
        second = test_factory(status=Test.STATUS_PROCESSING)
        s3.head_object.side_effect = [EndpointConnectionError(endpoint_url="http://s3"), None]

        result = requeue_tests([first, second], reset_attempts=False)

        assert result == RequeueResult(restarted=1, missing=0, errors=1)
        delay.assert_called_once_with(second.id, staging_key_for_test(second.id), 1)

    def test_non_404_s3_error_does_not_abort_batch(self, test_factory, s3, delay, caplog):
        first = test_factory(status=Test.STATUS_PROCESSING)
        second = test_factory(status=Test.STATUS_PROCESSING)
        s3.head_object.side_effect = [_client_error(500), None]

        with caplog.at_level("WARNING", logger="core.services.queue_recovery"):
            result = requeue_tests([first, second], reset_attempts=False)

        assert result == RequeueResult(restarted=1, missing=0, errors=1)
        delay.assert_called_once_with(second.id, staging_key_for_test(second.id), 1)
        first.refresh_from_db()
        assert first.status == Test.STATUS_PROCESSING
        assert any(str(first.id) in r.getMessage() for r in caplog.records)

    def test_row_finished_after_selection_is_not_requeued(self, test_factory, s3, delay):
        """Race: the sweep loaded the row as processing, then the task finished
        (DONE) before the UPDATE. The status guard must leave it untouched."""
        test = test_factory(status=Test.STATUS_PROCESSING, processing_claim=2)
        Test.objects.filter(pk=test.pk).update(status=Test.STATUS_DONE)

        result = requeue_tests([test], reset_attempts=False)

        assert result == RequeueResult(restarted=0, missing=0, errors=0)
        delay.assert_not_called()
        test.refresh_from_db()
        assert test.status == Test.STATUS_DONE
        assert test.processing_claim == 2

    def test_double_run_bumps_claim_twice(self, test_factory, s3, delay):
        test = test_factory(status=Test.STATUS_PROCESSING, processing_claim=0)
        key = staging_key_for_test(test.id)

        requeue_tests([test], reset_attempts=False)
        Test.objects.filter(pk=test.pk).update(status=Test.STATUS_PROCESSING)
        requeue_tests([test], reset_attempts=False)

        assert [c.args for c in delay.call_args_list] == [(test.id, key, 1), (test.id, key, 2)]
        test.refresh_from_db()
        assert test.processing_claim == 2

    def _loaded_stale(self, test_factory, **kwargs):
        test = test_factory(status=Test.STATUS_PENDING, processing_claim=3, **kwargs)
        _age(test, 120)
        test.refresh_from_db()  # instance now carries the values observed at selection
        return test

    @staticmethod
    def _simulate_worker_pickup(test):
        Test.objects.filter(pk=test.pk).update(status=Test.STATUS_PROCESSING, updated_at=timezone.now())

    def test_require_unchanged_skips_row_picked_up_after_selection(self, test_factory, s3, delay):
        test = self._loaded_stale(test_factory)
        self._simulate_worker_pickup(test)

        result = requeue_tests([test], reset_attempts=False, require_unchanged=True)

        assert result == RequeueResult(restarted=0, missing=0, errors=0)
        delay.assert_not_called()
        test.refresh_from_db()
        assert test.processing_claim == 3
        assert test.status == Test.STATUS_PROCESSING

    def test_require_unchanged_skips_row_whose_claim_was_bumped_after_selection(self, test_factory, s3, delay):
        test = self._loaded_stale(test_factory)
        Test.objects.filter(pk=test.pk).update(processing_claim=4)

        result = requeue_tests([test], reset_attempts=False, require_unchanged=True)

        assert result == RequeueResult(restarted=0, missing=0, errors=0)
        delay.assert_not_called()
        test.refresh_from_db()
        assert test.processing_claim == 4

    def test_default_still_requeues_row_picked_up_after_selection(self, test_factory, s3, delay):
        """Admin explicit restart: operator-chosen rows are restarted regardless of staleness."""
        test = self._loaded_stale(test_factory)
        key = staging_key_for_test(test.id)
        self._simulate_worker_pickup(test)

        result = requeue_tests([test], reset_attempts=True)

        assert result == RequeueResult(restarted=1, missing=0, errors=0)
        delay.assert_called_once_with(test.id, key, 4)
        test.refresh_from_db()
        assert test.processing_claim == 4
        assert test.status == Test.STATUS_PENDING

    def test_require_unchanged_requeues_untouched_row(self, test_factory, s3, delay):
        test = self._loaded_stale(test_factory)
        key = staging_key_for_test(test.id)

        result = requeue_tests([test], reset_attempts=False, require_unchanged=True)

        assert result == RequeueResult(restarted=1, missing=0, errors=0)
        delay.assert_called_once_with(test.id, key, 4)
        test.refresh_from_db()
        assert test.processing_claim == 4


@pytest.mark.django_db
class TestFindStuckTests:
    def test_filters_status_and_age(self, test_factory):
        old_pending = test_factory(status=Test.STATUS_PENDING)
        old_processing = test_factory(status=Test.STATUS_PROCESSING)
        old_done = test_factory(status=Test.STATUS_DONE)
        old_failed = test_factory(status=Test.STATUS_FAILED)
        fresh = test_factory(status=Test.STATUS_PENDING)
        for t in (old_pending, old_processing, old_done, old_failed):
            _age(t, 60)
        _age(fresh, 5)

        found = list(find_stuck_tests(30))

        assert found == [old_pending, old_processing]

    def test_orders_by_least_recently_touched_not_created_at(self, test_factory):
        """Touched orphans (early created_at, recent updated_at) must not jump ahead of untouched rows."""
        now = timezone.now()
        orphan_a = test_factory(status=Test.STATUS_PENDING)
        orphan_b = test_factory(status=Test.STATUS_PENDING)
        real = test_factory(status=Test.STATUS_PENDING)
        Test.objects.filter(pk=orphan_a.pk).update(
            created_at=now - timedelta(days=3), updated_at=now - timedelta(minutes=31)
        )
        Test.objects.filter(pk=orphan_b.pk).update(
            created_at=now - timedelta(days=3), updated_at=now - timedelta(minutes=32)
        )
        Test.objects.filter(pk=real.pk).update(created_at=now - timedelta(hours=1), updated_at=now - timedelta(hours=1))

        found = list(find_stuck_tests(30))

        assert found == [real, orphan_b, orphan_a]
        assert list(find_stuck_tests(30)[:1]) == [real]

    def test_ties_on_updated_at_break_by_id(self, test_factory):
        a = test_factory(status=Test.STATUS_PENDING)
        b = test_factory(status=Test.STATUS_PENDING)
        stamp = timezone.now() - timedelta(minutes=60)
        Test.objects.filter(pk__in=[a.pk, b.pk]).update(updated_at=stamp)
        Test.objects.filter(pk=a.pk).update(created_at=timezone.now())
        Test.objects.filter(pk=b.pk).update(created_at=timezone.now() - timedelta(hours=1))

        assert list(find_stuck_tests(30)) == sorted([a, b], key=lambda t: t.id)
