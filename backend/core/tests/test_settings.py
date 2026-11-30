import runpy
from pathlib import Path

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


@pytest.mark.django_db
def test_is_secure_reflects_forwarded_proto_header(client):
    response = client.get("/api/projects/", HTTP_X_FORWARDED_PROTO="https")
    assert response.wsgi_request.is_secure() is True


@pytest.mark.django_db
def test_is_secure_false_without_forwarded_proto_header(client):
    response = client.get("/api/projects/")
    assert response.wsgi_request.is_secure() is False


def test_csrf_trusted_origins_defaults_to_empty():
    assert settings.CSRF_TRUSTED_ORIGINS == []


def test_celery_task_acks_late_default():
    """Verify CELERY_TASK_ACKS_LATE defaults to True (reliability fix from prior task)."""
    assert settings.CELERY_TASK_ACKS_LATE is True


def test_celery_worker_prefetch_multiplier_default():
    """Verify CELERY_WORKER_PREFETCH_MULTIPLIER defaults to 1 (reliability fix from prior task)."""
    assert settings.CELERY_WORKER_PREFETCH_MULTIPLIER == 1


SETTINGS_PATH = Path(settings.BASE_DIR) / "inspectre" / "settings.py"
IAM_ENV = {
    "AWS_IAM_AUTH_ENABLED": "1",
    "DATABASE_NAME": "inspectre",
    "DATABASE_USER": "inspectre",
    "DATABASE_HOST": "db.example.internal",
    "REDIS_HOST": "cache.example.internal",
    "REDIS_IAM_USERNAME": "inspectre",
    "REDIS_IAM_CACHE_NAME": "inspectre-cache",
}


def _load_settings(monkeypatch, iam=False, **env):
    """Re-evaluate settings.py under a patched environment and return its namespace."""
    monkeypatch.delenv("DB_CONN_MAX_AGE", raising=False)
    monkeypatch.delenv("AWS_IAM_AUTH_ENABLED", raising=False)
    for key, value in {**(IAM_ENV if iam else {}), **env}.items():
        monkeypatch.setenv(key, value)
    return runpy.run_path(str(SETTINGS_PATH))


@pytest.mark.parametrize("iam", [False, True])
def test_conn_max_age_defaults_to_zero(monkeypatch, iam):
    ns = _load_settings(monkeypatch, iam=iam)
    assert ns["DATABASES"]["default"]["CONN_MAX_AGE"] == 0


@pytest.mark.parametrize("iam", [False, True])
def test_conn_max_age_read_from_env(monkeypatch, iam):
    ns = _load_settings(monkeypatch, iam=iam, DB_CONN_MAX_AGE="300")
    assert ns["DATABASES"]["default"]["CONN_MAX_AGE"] == 300


@pytest.mark.parametrize("iam", [False, True])
def test_conn_health_checks_enabled(monkeypatch, iam):
    ns = _load_settings(monkeypatch, iam=iam)
    assert ns["DATABASES"]["default"]["CONN_HEALTH_CHECKS"] is True


def test_negative_conn_max_age_rejected(monkeypatch):
    with pytest.raises(ImproperlyConfigured):
        _load_settings(monkeypatch, DB_CONN_MAX_AGE="-1")


def test_celery_db_reuse_max_defaults_to_zero(monkeypatch):
    monkeypatch.delenv("CELERY_DB_REUSE_MAX", raising=False)
    assert _load_settings(monkeypatch)["CELERY_DB_REUSE_MAX"] == 0


def test_celery_db_reuse_max_read_from_env(monkeypatch):
    assert _load_settings(monkeypatch, CELERY_DB_REUSE_MAX="50")["CELERY_DB_REUSE_MAX"] == 50


def test_negative_celery_db_reuse_max_rejected(monkeypatch):
    with pytest.raises(ImproperlyConfigured):
        _load_settings(monkeypatch, CELERY_DB_REUSE_MAX="-1")


def test_non_integer_celery_db_reuse_max_rejected(monkeypatch):
    with pytest.raises(ValueError):
        _load_settings(monkeypatch, CELERY_DB_REUSE_MAX="abc")


def test_non_integer_conn_max_age_rejected(monkeypatch):
    with pytest.raises(ValueError):
        _load_settings(monkeypatch, DB_CONN_MAX_AGE="abc")
