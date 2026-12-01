from unittest import mock

import pytest
from celery import signals
from celery.fixups.django import DjangoWorkerFixup
from django.test import override_settings

from inspectre import celery as inspectre_celery


def _reload_celery_conf():
    app = inspectre_celery.app
    app.conf.clear()
    app.config_from_object("django.conf:settings", namespace="CELERY")
    return app


@pytest.fixture
def celery_conf():
    """Hand out the real app; rebuild its conf from Django settings afterwards."""
    yield _reload_celery_conf()
    _reload_celery_conf()


def test_fixup_picks_up_celery_db_reuse_max_from_django_settings(celery_conf):
    with override_settings(CELERY_DB_REUSE_MAX=7):
        # Re-read Django settings into the celery conf, as a worker start would.
        _reload_celery_conf()
        assert DjangoWorkerFixup(celery_conf).db_reuse_max == 7


def test_fixup_db_reuse_max_defaults_to_disabled(celery_conf):
    with override_settings(CELERY_DB_REUSE_MAX=0):
        _reload_celery_conf()
        assert not DjangoWorkerFixup(celery_conf).db_reuse_max


class StubConnection:
    """Mimics the Django connection attributes the handler relies on.

    close_if_health_check_failed has Django's real semantics: it is a no-op
    once health_check_done is True, and the flag is only reset on reconnect.
    """

    def __init__(self, usable=True, connected=True):
        self.connection = object() if connected else None
        self.usable = usable
        self.health_check_enabled = True
        self.health_check_done = connected
        self.closed = 0

    def is_usable(self):
        return self.usable

    def close(self):
        self.closed += 1
        self.connection = None

    def close_if_health_check_failed(self):
        if self.connection is None or not self.health_check_enabled or self.health_check_done:
            return
        self.health_check_done = True
        if not self.is_usable():
            self.close()


def _send_prerun(conn):
    with mock.patch.object(inspectre_celery.connections, "all", return_value=[conn]):
        signals.task_prerun.send(sender=None)


def test_handler_is_connected_to_task_prerun_at_import():
    conn = StubConnection(usable=False)
    _send_prerun(conn)
    assert conn.closed == 1


def test_dead_connection_detected_on_second_consecutive_prerun():
    conn = StubConnection(usable=True)
    _send_prerun(conn)  # first task: healthy, left open
    assert conn.closed == 0
    conn.usable = False  # server drops it between tasks
    _send_prerun(conn)
    assert conn.closed == 1
    assert conn.connection is None


def test_healthy_connection_is_left_open():
    conn = StubConnection(usable=True)
    _send_prerun(conn)
    _send_prerun(conn)
    assert conn.closed == 0
    assert conn.connection is not None


def test_unconnected_connection_is_left_alone():
    conn = StubConnection(usable=False, connected=False)
    conn.is_usable = mock.Mock(side_effect=AssertionError("must not ping"))
    _send_prerun(conn)
    assert conn.closed == 0


def test_handler_only_inspects_initialized_connections():
    with mock.patch.object(inspectre_celery.connections, "all", return_value=[]) as all_:
        inspectre_celery.close_unhealthy_connections()
    all_.assert_called_once_with(initialized_only=True)


def test_handler_connected_only_once_after_reimport_style_reconnect():
    signals.task_prerun.connect(
        inspectre_celery.close_unhealthy_connections, dispatch_uid=inspectre_celery.HEALTH_CHECK_UID, weak=False
    )
    conn = StubConnection(usable=False)
    _send_prerun(conn)
    assert conn.closed == 1
