# Restricted PostgreSQL startup check — 2026-12-03

## Setup

- Disposable PostgreSQL 18.6 on `127.0.0.1:55432` (embedded binaries, fresh data directory).
- Applied `supabase/migrations/202611130001_vtn_backend.sql` as the owner.
- Applied `supabase/roles/vtn_runtime.sql` as the owner; the runtime login is
  `vtn_runtime` (`LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`).
- Runtime environment: `VTN_ENV=staging`, `VTN_DATABASE_REQUIRED=1`,
  `DATABASE_URL=postgresql://vtn_runtime:***@127.0.0.1:55432/postgres`.

## Before the fix

`VTN_ENV=staging VTN_POSTGRES_BOOTSTRAP=1` made startup run `CREATE TABLE` in
`public` as the restricted role:

```
storage_ready= False
reason= permission denied for schema public
LINE 2: CREATE TABLE IF NOT EXISTS records (
```

## After the fix

- Staging now defaults to `VTN_POSTGRES_BOOTSTRAP=0`; startup only verifies that
  the migrated tables are readable:
  `storage_ready= True`, no DDL executed.
- Explicitly setting `VTN_POSTGRES_BOOTSTRAP=1` in staging fails closed with:
  `VTN_POSTGRES_BOOTSTRAP must be 0 in staging; apply migrations as the owner`.
- Local SQLite development keeps the previous bootstrap default and still
  reports `storage_ready= True`.
