from unittest.mock import MagicMock, patch

import psycopg
import pytest
from django.db.backends.postgresql.base import DatabaseWrapper as PostgresDatabaseWrapper

from core.db_backends.iam_postgres.base import DatabaseWrapper


@pytest.fixture
def wrapper():
    settings_dict = {
        "NAME": "inspectre",
        "USER": "iam_app_user",
        "HOST": "db.example.rds.amazonaws.com",
        "PORT": "5432",
        "PASSWORD": "",
        "OPTIONS": {},
        "TIME_ZONE": None,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "AUTOCOMMIT": True,
        "ATOMIC_REQUESTS": False,
    }
    return DatabaseWrapper(settings_dict, alias="default")


class TestGetConnectionParamsIamAuthEnabled:
    def test_injects_generated_token_as_password_and_forces_sslmode(self, wrapper, settings):
        settings.AWS_IAM_AUTH_ENABLED = True
        settings.AWS_REGION = "eu-west-1"

        mock_rds_client = MagicMock()
        mock_rds_client.generate_db_auth_token.return_value = "generated-iam-token"

        with patch("core.db_backends.iam_postgres.base.boto3.client", return_value=mock_rds_client) as mock_boto:
            params = wrapper.get_connection_params()

        mock_boto.assert_called_once_with("rds", region_name="eu-west-1")
        mock_rds_client.generate_db_auth_token.assert_called_once_with(
            DBHostname="db.example.rds.amazonaws.com",
            Port=5432,
            DBUsername="iam_app_user",
            Region="eu-west-1",
        )
        assert params["password"] == "generated-iam-token"
        assert params["sslmode"] == "require"


class TestGetConnectionParamsIamAuthDisabled:
    def test_uses_configured_password_unchanged(self, wrapper, settings):
        settings.AWS_IAM_AUTH_ENABLED = False
        wrapper.settings_dict["PASSWORD"] = "plain-password"

        with patch("core.db_backends.iam_postgres.base.boto3.client") as mock_boto:
            params = wrapper.get_connection_params()

        mock_boto.assert_not_called()
        assert params["password"] == "plain-password"
        assert "sslmode" not in params or params.get("sslmode") != "require"


SLEEP = "core.db_backends.iam_postgres.base.time.sleep"


class TestGetNewConnectionRetry:
    def test_retries_operational_error_then_succeeds(self, wrapper, settings):
        settings.AWS_IAM_AUTH_ENABLED = False
        conn = object()
        side_effect = [psycopg.OperationalError("a"), psycopg.OperationalError("b"), conn]
        with (
            patch.object(PostgresDatabaseWrapper, "get_new_connection", side_effect=side_effect) as parent,
            patch(SLEEP) as sleep,
        ):
            result = wrapper.get_new_connection(wrapper.get_connection_params())

        assert result is conn
        assert parent.call_count == 3
        assert sleep.call_count == 2

    def test_raises_original_error_after_exhausting_attempts(self, wrapper, settings):
        settings.AWS_IAM_AUTH_ENABLED = False
        errors = [psycopg.OperationalError(str(i)) for i in range(3)]
        with (
            patch.object(PostgresDatabaseWrapper, "get_new_connection", side_effect=errors) as parent,
            patch(SLEEP),
            pytest.raises(psycopg.OperationalError) as exc_info,
        ):
            wrapper.get_new_connection(wrapper.get_connection_params())

        assert exc_info.value is errors[-1]
        assert parent.call_count == 3

    def test_does_not_retry_non_operational_errors(self, wrapper, settings):
        settings.AWS_IAM_AUTH_ENABLED = False
        with (
            patch.object(
                PostgresDatabaseWrapper, "get_new_connection", side_effect=psycopg.ProgrammingError("x")
            ) as parent,
            patch(SLEEP) as sleep,
            pytest.raises(psycopg.ProgrammingError),
        ):
            wrapper.get_new_connection(wrapper.get_connection_params())

        assert parent.call_count == 1
        sleep.assert_not_called()

    def test_fresh_token_generated_per_attempt(self, wrapper, settings):
        settings.AWS_IAM_AUTH_ENABLED = True
        settings.AWS_REGION = "eu-west-1"
        mock_rds_client = MagicMock()
        mock_rds_client.generate_db_auth_token.side_effect = ["token-1", "token-2"]
        conn = object()
        with (
            patch("core.db_backends.iam_postgres.base.boto3.client", return_value=mock_rds_client),
            patch.object(
                PostgresDatabaseWrapper, "get_new_connection", side_effect=[psycopg.OperationalError("x"), conn]
            ) as parent,
            patch(SLEEP),
        ):
            result = wrapper.get_new_connection(wrapper.get_connection_params())

        assert result is conn
        assert mock_rds_client.generate_db_auth_token.call_count == 2
        assert [c.args[0]["password"] for c in parent.call_args_list] == ["token-1", "token-2"]

    def test_no_sleep_on_first_try_success(self, wrapper, settings):
        settings.AWS_IAM_AUTH_ENABLED = False
        conn = object()
        with (
            patch.object(PostgresDatabaseWrapper, "get_new_connection", return_value=conn) as parent,
            patch(SLEEP) as sleep,
        ):
            assert wrapper.get_new_connection(wrapper.get_connection_params()) is conn

        assert parent.call_count == 1
        sleep.assert_not_called()
