# Dameng DM8 system database

JumpServer supports Dameng DM8 as its **system database** for Linux xpack
installations. This is separate from connecting to managed Dameng assets.

## Requirements

- `DB_ENGINE=dameng`, typically `DB_PORT=5236`.
- Linux xpack runtime with the pinned `dmPython==2.6.1` and
  `dmDjango==3.0.10` drivers.
- Install and migrate as the schema owner. `DB_DAMENG_SCHEMA` selects the
  runtime schema for DML; it is not a cross-owner migration grant.
- The migration owner needs `CREATE TRIGGER` and `CREATE INDEX` for the
  supported generated-field and nullable composite-key emulation.
- The DBA must set `ENABLE_BLOB_CMP_FLAG=1` on the DM8 instance before
  production use. JumpServer reads but never changes this instance-wide
  setting. It is required for full-row `DISTINCT` on TEXT/JSON and for
  grouping by TEXT.
- The runtime account needs `SELECT` on `SYS.V$DM_INI` when TLS validation is
  enabled.

## TLS

`DB_USE_SSL=true` requires an absolute `DB_DAMENG_SSL_PATH`; optionally set
`DB_DAMENG_SSL_PASSWORD` through the encrypted configuration mechanism. TLS
configuration is checked after login by reading `ENABLE_ENCRYPT` from
`SYS.V$DM_INI`. This is not hostname/SAN verification and does not prevent a
pre-authentication downgrade; enforce encrypted listeners on the server side.
Mode `5` and encrypted private-key handshakes are not supported.

## Migrations and startup

Run database checks before starting services:

```bash
python apps/manage.py check --database default
python apps/manage.py migrate --noinput
```

`jms start web/all` runs the database check and migrations through `prepare()`.
`jms start/restart task` and `jms start/restart ai` run
`check --database default` before starting. `jms upgrade_db` also runs the
database check before collecting static files and applying migrations.

The check verifies the CLOB `DISTINCT` capability and reports `dameng.E001`
when it fails. It does not change DM8 parameters.

Run migrations without concurrent writers. Rebuilding function indexes is
required for some schema changes and is not atomic.

## Schema compatibility and upgrade limits

- The Dameng schema editor emulates the nullable stored generated field used
  by `ops.0012_chen_favorite` with a physical column and a
  `BEFORE INSERT OR UPDATE` trigger. General generated-column lifecycle
  support is not provided: adding a stored generated field to an existing
  table is rejected, and renaming a generated column or one of its
  dependencies raises `NotSupportedError`.
- Nullable composite unique keys use a primary-key discriminator for
  NULL-containing rows, preserving duplicate-NULL semantics while still
  rejecting fully populated duplicates.
- Ordinary non-null unique constraints are dropped by constraint name.
  Dameng function indexes are resolved from the owner-local
  `USER_INDEXES`/`USER_IND_COLUMNS` catalogs before `DROP INDEX`, including
  after table renames and across separate schema-editor instances.
- Preview databases that already applied an older plain-column version of
  `ops.0012_chen_favorite` need separate schema reconciliation. Running
  `migrate` will not replay an already-applied migration.
- `SKIP LOCKED` is supported for simple single-table ordered first-row/PK
  projection and `exists()` paths. Unsupported sliced combinations such as
  offsets, limits greater than one, joined ordering, `DISTINCT` or
  `select_related` raise `NotSupportedError` instead of silently underfilling.
- Complex `HAVING`, mixed aggregate expressions and arbitrary JSON grouping
  are not guaranteed.

## Operational notes

- Rebuilds of function-index-backed unique constraints may fail if another
  session holds conflicting data; run schema upgrades in a maintenance window.
- The current driver timeout behavior and TLS limitations are documented in
  the PR and in `config_example.yml`; size timeouts according to the DM8
  deployment before enabling them.
- Official EE image publishing still requires the repository's DockerHub
  credentials. Fork pull requests cannot provide those secrets; maintainers
  should run the official image pipeline before release.
