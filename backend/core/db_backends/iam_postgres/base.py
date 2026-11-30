"""Postgres DB backend that authenticates to RDS via IAM auth tokens.

A fresh 15-minute IAM auth token is generated for every new physical
connection. With CONN_MAX_AGE > 0 an established connection stays valid after
its token expires, since the token is only checked while connecting.

Connection establishment (never mid-query) is retried on psycopg
OperationalError: up to CONNECT_ATTEMPTS attempts with exponential backoff and
jitter, rebuilding the connection params (and thus the token) per attempt.
The last error is re-raised; other error types are never retried.
"""

import logging
import random
import time

import boto3
import psycopg
from django.conf import settings
from django.db.backends.postgresql.base import DatabaseWrapper as PostgresDatabaseWrapper

logger = logging.getLogger(__name__)

CONNECT_ATTEMPTS = 3
CONNECT_BACKOFF_SECONDS = 0.2


class DatabaseWrapper(PostgresDatabaseWrapper):
    def get_connection_params(self):
        params = super().get_connection_params()

        if not settings.AWS_IAM_AUTH_ENABLED:
            return params

        rds_client = boto3.client("rds", region_name=settings.AWS_REGION)
        params["password"] = rds_client.generate_db_auth_token(
            DBHostname=params["host"],
            Port=int(params["port"]),
            DBUsername=params["user"],
            Region=settings.AWS_REGION,
        )
        params["sslmode"] = "require"
        return params

    def get_new_connection(self, conn_params):
        for attempt in range(CONNECT_ATTEMPTS):
            try:
                return super().get_new_connection(conn_params)
            except psycopg.OperationalError as exc:
                if attempt == CONNECT_ATTEMPTS - 1:
                    raise
                delay = CONNECT_BACKOFF_SECONDS * 2**attempt + random.uniform(0, 0.1)
                logger.warning(
                    "DB connect attempt %d/%d failed (%s); retrying in %.2fs",
                    attempt + 1,
                    CONNECT_ATTEMPTS,
                    type(exc).__name__,
                    delay,
                )
                time.sleep(delay)
                conn_params = self.get_connection_params()
