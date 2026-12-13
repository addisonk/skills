# Postgres, Supabase & pgTAP Playbook

Load when CI boots a local or disposable PostgreSQL / Supabase database or runs pgTAP / SQL authorization tests.

## 1. Tune Disposable CI Postgres

For ephemeral CI databases created per run (never production), disable crash-durability overhead at cluster startup:

```sh
-c fsync=off \
-c synchronous_commit=off \
-c full_page_writes=off \
-c autovacuum=off \
-c shared_buffers=256MB \
-c max_wal_size=1GB \
-c checkpoint_timeout=30min \
-c max_connections=300
```

## 2. Build Templates Once, Clone in Parallel

- Load base schema / baseline SQL once into a template database; if you also need a migrated template, clone it from the baseline template rather than re-running the baseline SQL twice.
- Give each parallel test worker its own database cloned via `CREATE DATABASE <worker_db> TEMPLATE <template_db>`.
- Wrap only the `CREATE DATABASE ... TEMPLATE` statement in a session-level `pg_advisory_lock(hashtext($1))` / `pg_advisory_unlock(hashtext($1))` so concurrent workers never hit `ERROR: source database is being accessed by other users` while their actual tests run in full parallel.

## 3. Replay Database-Level Settings on Every Clone

`CREATE DATABASE ... TEMPLATE` does not copy `ALTER DATABASE` settings stored in `pg_db_role_setting`. Immediately after cloning each worker database, read `pg_db_role_setting` for the template database (where `setrole = 0`) and replay each `ALTER DATABASE <worker_db> SET <name> = <value>` (especially `search_path` for extensions installed in `extensions`).

## 4. Check Database-Name Guards & Isolation

- Search SQL test fixtures for hardcoded database-name assertions (`current_database() = '<ci_db>'`) and widen them only to the worker-clone pattern (e.g., `^<ci_db>(?:_pgtap_[0-9]+)?$`).
- Keep non-database unit tests in a separate job that skips Postgres setup entirely.
- Verify parallel DB suites across 3 consecutive runs locally to confirm zero cross-test races or flakes.
