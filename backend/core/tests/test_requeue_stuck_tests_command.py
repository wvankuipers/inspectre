from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from django.core.management import CommandError, call_command
from django.utils import timezone

from core.models import Test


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


def _stuck(test_factory, minutes=60, **kwargs):
    test = test_factory(status=kwargs.pop("status", Test.STATUS_PROCESSING), **kwargs)
    Test.objects.filter(pk=test.pk).update(updated_at=timezone.now() - timedelta(minutes=minutes))
    return test


def _run(*args):
    out = StringIO()
    call_command("requeue_stuck_tests", *args, stdout=out)
    return out.getvalue()


@pytest.mark.django_db
class TestRequeueStuckTestsCommand:
    def test_dry_run_enqueues_nothing_and_reports_count(self, test_factory, s3, delay):
        a = _stuck(test_factory, processing_claim=5)
        b = _stuck(test_factory)

        output = _run("--dry-run")

        assert "2" in output
        assert str(a.id) in output and str(b.id) in output
        delay.assert_not_called()
        s3.head_object.assert_not_called()
        a.refresh_from_db()
        assert a.status == Test.STATUS_PROCESSING
        assert a.processing_claim == 5

    def test_limit_caps_rows_oldest_created_first(self, test_factory, s3, delay):
        tests = [_stuck(test_factory) for _ in range(3)]

        _run("--limit", "2")

        assert delay.call_count == 2
        assert [c.args[0] for c in delay.call_args_list] == [tests[0].id, tests[1].id]

    def test_older_than_respected(self, test_factory, s3, delay):
        old = _stuck(test_factory, minutes=90)
        _stuck(test_factory, minutes=10)

        _run("--older-than", "60")

        delay.assert_called_once()
        assert delay.call_args.args[0] == old.id

    def test_default_threshold_is_30_minutes(self, test_factory, s3, delay):
        _stuck(test_factory, minutes=20)
        old = _stuck(test_factory, minutes=40)

        _run()

        delay.assert_called_once()
        assert delay.call_args.args[0] == old.id

    def test_does_not_reset_attempts(self, test_factory, s3, delay):
        test = _stuck(test_factory, process_attempts=3)
        _run()
        test.refresh_from_db()
        assert test.process_attempts == 3
        assert test.processing_claim == 1

    def test_requeued_row_not_picked_up_by_immediate_second_sweep(self, test_factory, s3, delay):
        _stuck(test_factory)
        _run()
        _run()
        assert delay.call_count == 1

    def test_exit_nonzero_when_errors(self, test_factory, s3, delay):
        _stuck(test_factory)
        s3.head_object.side_effect = ClientError(
            {"Error": {"Code": "500", "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
            "HeadObject",
        )
        out = StringIO()
        with pytest.raises(CommandError):
            call_command("requeue_stuck_tests", stdout=out)
        assert "errors=1" in out.getvalue()

    def test_prints_summary(self, test_factory, s3, delay):
        _stuck(test_factory)
        output = _run()
        assert "restarted=1" in output
        assert "missing=0" in output
        assert "errors=0" in output

    @pytest.mark.parametrize(
        "args",
        [["--older-than", "0"], ["--older-than", "-5"], ["--limit", "0"], ["--limit", "-1"]],
    )
    def test_rejects_non_positive_arguments(self, args):
        with pytest.raises(CommandError):
            _run(*args)
