"""Recovery of tests stranded in `pending`/`processing` (e.g. after a worker
crash or a DB connection burst). Shared by the admin "Restart processing"
action and the `requeue_stuck_tests` management command.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.db.models import F, QuerySet
from django.utils import timezone

from core.models import Test
from core.services.s3 import get_s3_client, staging_key_for_test
from core.tasks import process_test

logger = logging.getLogger(__name__)


@dataclass
class RequeueResult:
    restarted: int = 0
    missing: int = 0
    errors: int = 0


def find_stuck_tests(older_than_minutes: int) -> QuerySet[Test]:
    """Pending/processing tests not touched for `older_than_minutes`, least recently touched first.

    Ordered by `updated_at` (not `created_at`): orphan rows whose staged upload is missing are
    touched on each sweep, so they sort behind rows that were never retried instead of
    re-entering at the front of the queue and starving real stuck tests of `--limit` slots.
    """
    cutoff = timezone.now() - timedelta(minutes=older_than_minutes)
    return Test.objects.filter(
        status__in=[Test.STATUS_PENDING, Test.STATUS_PROCESSING],
        updated_at__lt=cutoff,
    ).order_by("updated_at", "id")


def requeue_tests(tests: Iterable[Test], *, reset_attempts: bool, require_unchanged: bool = False) -> RequeueResult:
    """Re-enqueue `process_test` for each test whose staged upload is still in S3.

    Safe because `process_test` only deletes the staged upload once the
    pipeline has finished AND its processing claim is revalidated as still
    current. Each requeue is a NEW logical attempt: the claim bump fences off
    any stale/superseded delivery. `updated_at` is refreshed explicitly
    (`update()` skips `auto_now`) so the row doesn't look stuck again on the
    next sweep. A per-row S3 error is counted and logged, never aborts the batch.

    `require_unchanged` (the sweep) makes the UPDATE optimistic: it only matches if `updated_at` and
    `processing_claim` still equal the values observed when the instance was loaded, so a row a
    worker picked up (refreshing `updated_at`) or another writer bumped after selection is skipped
    instead of superseding a live run. The admin's explicit restart leaves it off.
    """
    result = RequeueResult()
    s3_client = get_s3_client()
    for test in tests:
        staging_key = staging_key_for_test(test.id)
        try:
            s3_client.head_object(Bucket=settings.AWS_STORAGE_BUCKET_NAME, Key=staging_key)
        except (ClientError, BotoCoreError) as exc:
            if isinstance(exc, ClientError) and exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                result.missing += 1
                logger.warning(
                    "Staged upload missing for test %s; re-run it from CI or discard it in the admin",
                    test.id,
                )
                # Touch the row so it leaves selection for one --older-than interval and
                # sorts behind never-retried rows (updated_at order);
                # otherwise orphans would starve real stuck tests of --limit slots.
                Test.objects.filter(pk=test.id, status__in=[Test.STATUS_PENDING, Test.STATUS_PROCESSING]).update(
                    updated_at=timezone.now()
                )
            else:
                result.errors += 1
                logger.warning("Could not check staged upload for test %s: %s", test.id, type(exc).__name__)
            continue

        updates = {
            "status": Test.STATUS_PENDING,
            "processing_claim": F("processing_claim") + 1,
            "updated_at": timezone.now(),
        }
        if reset_attempts:
            updates["process_attempts"] = 0
        # Status guard: the row may have finished (DONE/FAILED) since it was selected;
        # resurrecting it would enqueue a delivery whose staged file is about to vanish.
        guarded = Test.objects.filter(pk=test.id, status__in=[Test.STATUS_PENDING, Test.STATUS_PROCESSING])
        if require_unchanged:
            guarded = guarded.filter(updated_at=test.updated_at, processing_claim=test.processing_claim)
        updated = guarded.update(**updates)
        if not updated:
            logger.debug("Test %s changed since selection or left pending/processing; skipping", test.id)
            continue
        # May observe another writer's later bump; benign: process_test's advisory lock and
        # terminal-status skip absorb duplicate deliveries.
        test.refresh_from_db(fields=["processing_claim"])
        process_test.delay(test.id, staging_key, test.processing_claim)
        result.restarted += 1
    return result
