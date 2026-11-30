from unittest import mock

import pytest
from celery import signals
from celery.fixups.django import DjangoWorkerFixup
from django.test import override_settings

from inspectre import celery as inspectre_celery


def test_fixup_picks_up_celery_db_reuse_max_from_django_settings():
    app = inspectre_celery.app
    with override_settings(CELERY_DB_REUSE_MAX=7):
        # Re-read Django settings into the celery conf, as a worker start would.
        app.conf.clear()
        app.config_from_object("django.conf:settings", namespace="CELERY")
        fixup = DjangoWorkerFixup(app)
        assert fixup.db_reuse_max == 7


def test_fixup_db_reuse_max_defaults_to_disabled():
    app = inspectre_celery.app
    app.conf.clear()
    app.config_from_object("django.conf:settings", namespace="CELERY")
    assert not DjangoWorkerFixup(app).db_reuse_max


@pytest.fixture
def clean_prerun():
    yield
    signals.task_prerun.disconnect(dispatch_uid=inspectre_celery.HEALTH_CHECK_UID)


def test_health_check_handler_connected_on_worker_process_init(clean_prerun):
    signals.task_prerun.disconnect(dispatch_uid=inspectre_celery.HEALTH_CHECK_UID)
    signals.worker_process_init.send(sender=None)
    receivers = [r for r in signals.task_prerun.receivers if inspectre_celery.HEALTH_CHECK_UID in str(r[0])]
    assert len(receivers) == 1


def test_health_check_handler_checks_each_initialized_connection(clean_prerun):
    conn = mock.Mock()
    with mock.patch.object(inspectre_celery.connections, "all", return_value=[conn]) as all_:
        inspectre_celery.close_unhealthy_connections()
    all_.assert_called_once_with(initialized_only=True)
    conn.close_if_health_check_failed.assert_called_once_with()
