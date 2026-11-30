# AWS IAM Authentication — Infra Prerequisites

This app can authenticate to S3, RDS, and ElastiCache (Valkey) using IAM roles
instead of static credentials, enabled via `AWS_IAM_AUTH_ENABLED=1`. This is
an application-code feature only — the AWS-side identities and grants below
must be provisioned out-of-band (no Terraform/CloudFormation exists in this
repo) before enabling the flag in an environment.

## S3

- Grant the pod's IRSA role `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`
  on the target bucket (`AWS_STORAGE_BUCKET_NAME`).
- No other setup — boto3's default credential chain picks up the IRSA
  identity automatically via the `AWS_ROLE_ARN` / `AWS_WEB_IDENTITY_TOKEN_FILE`
  env vars EKS injects into the pod.

## RDS

1. Create the Postgres user and grant it the `rds_iam` role:
   ```sql
   CREATE USER iam_app_user WITH LOGIN;
   GRANT rds_iam TO iam_app_user;
   ```
2. Grant the pod's IRSA role `rds-db:connect` on the DB user's resource ARN:
   `arn:aws:rds-db:<region>:<account-id>:dbuser:<resource-id>/iam_app_user`.
3. Set `DATABASE_HOST`, `DATABASE_PORT`, `DATABASE_NAME`, `DATABASE_USER` (no
   password — the app generates a fresh 15-minute auth token per connection).
   With `DB_CONN_MAX_AGE` > 0 (e.g. `300`) connections are reused; an
   established connection stays valid past the 15-minute token lifetime, since
   the token is only checked when connecting. Connection establishment is
   retried (3 attempts, 0.2s then 0.4s backoff plus jitter, new token per attempt)
   on `psycopg.OperationalError`; queries are never retried. This retry applies
   ONLY when `AWS_IAM_AUTH_ENABLED=1`; the non-IAM branch uses the stock
   `postgresql` engine, which has no connect-time retry.

## ElastiCache (Valkey)

1. Create an ElastiCache "user" with IAM auth mode enabled and associate it
   with the target replication group. The user's `user-id` and `user-name` must
   be identical — AWS requires this for IAM-enabled users.
2. Grant the pod's IRSA role `elasticache:Connect` on that user/cache-cluster
   ARN.
3. Set `REDIS_HOST`, `REDIS_PORT`, `REDIS_IAM_USERNAME`, `REDIS_IAM_CACHE_NAME`.

`REDIS_HOST` and `REDIS_IAM_CACHE_NAME` are two different values and both are
required:

- `REDIS_HOST` is the endpoint the client connects to, e.g.
  `master.my-cache.abc123.us-east-1.cache.amazonaws.com`.
- `REDIS_IAM_CACHE_NAME` is the cache name (the replication group id) — `my-cache`
  in that example. This is what the IAM auth token is signed against.

The host is part of the SigV4 signature, so signing the endpoint instead of the
cache name produces a signature the server cannot reproduce. ElastiCache reports
that as `invalid username-password pair or user is disabled` (`WRONGPASS`) —
identical to a genuinely wrong password, and easy to mistake for an IAM policy or
user-group misconfiguration. Note this differs from RDS above, where the token is
generated from the connection hostname.

Cache names are lowercased at creation time; the app lowercases this value before
signing.

### Required ACL permissions

The ElastiCache user needs at least the permissions `+@connection +@read +@write
+@transaction +@pubsub +@scripting +time` (kombu >= 5.7 runs Lua scripts that call
`TIME`; without `+time` the Celery worker crashes with `ACL failure in script ... 'time'`)
and key/channel access `~* &*` (adjust if you use narrower patterns). The
production-style smoke test (`make smoke`) uses the full access string
`on ~* &* -@all +@connection +@read +@write +@transaction +@pubsub +@scripting +time`
for its Valkey user: the user is enabled (`on`), and `-@all` first removes every
command so only the listed categories are allowed.

## Error behavior

There is no fallback to static credentials if IAM auth fails (missing IRSA
env vars, expired role, network error, etc.) — failures propagate as normal
connection errors, exactly as a bad static password would today.
