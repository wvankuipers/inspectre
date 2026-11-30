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
    pinged, as Django's request cycle does for CONN_HEALTH_CHECKS.
    """
    for conn in connections.all(initialized_only=True):
        conn.close_if_health_check_failed()


@signals.worker_process_init.connect(weak=False)
def _connect_health_check(**kwargs):
    # Connected here, not at import: receivers run in registration order and the
    # fixup registers its own task_prerun handler (which may close connections)
    # at worker_init, before the pool processes fork. Registering in the child
    # makes ours run after it.
    signals.task_prerun.connect(close_unhealthy_connections, dispatch_uid=HEALTH_CHECK_UID, weak=False)
