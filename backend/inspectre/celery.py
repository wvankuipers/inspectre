import os

from celery import Celery, signals
from django.db import connections

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "inspectre.settings")

app = Celery("inspectre")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

HEALTH_CHECK_UID = "inspectre.close_unhealthy_connections"


def close_unhealthy_connections(**kwargs):
    """Drop reused DB connections the server has closed, before a task runs.

    Celery's Django fixup never health-checks: it either closes connections
    outright or (with CELERY_DB_REUSE_MAX) keeps them. Kept connections must be
    pinged on every task. Django's close_if_health_check_failed() is not usable
    here: it is a no-op once health_check_done is set, and only
    close_if_unusable_or_obsolete (never called by Celery) resets that flag.
    """
    for conn in connections.all(initialized_only=True):
        if conn.connection is not None and conn.health_check_enabled and not conn.is_usable():
            conn.close()


# Connected at import so it also applies to solo/threads/gevent pools, not only
# prefork children. dispatch_uid keeps repeated imports idempotent.
signals.task_prerun.connect(close_unhealthy_connections, dispatch_uid=HEALTH_CHECK_UID, weak=False)
