# Convert native MariaDB UUIDs before upgrading JumpServer

For [#18530](https://github.com/jumpserver/jumpserver/issues/18530), use this
one-time tool only on a dedicated JumpServer v5.0–v5.2.1 database created with
native MariaDB UUIDs. Skip PostgreSQL, MySQL and existing CHAR(32) installations.

**If an upgrade already failed, do not retry on that database.** MariaDB can
leave tables behind even when a migration was never recorded. Restore a backup
from before the upgrade to an isolated instance. Without a backup, get help
reviewing migration history and surviving tables before making changes.
The tool checks for known v5.3 changes but cannot detect every partial migration.

## Rehearse on a restored backup

Use Python 3.10+ with JumpServer's `mysqlclient` installed. Run from the
repository root. The script reads DB_HOST, DB_PORT, DB_USER, DB_PASSWORD and
DB_NAME from the environment, or prompts for the password when unset.
It does not read config.yml. For TLS, add `--ssl-ca /path/to/ca.pem`.

1. Stop all writers, including workers and scheduled jobs. Keep the source
   offline throughout conversion. The copy spans multiple statements and
   does not take a database-wide snapshot. Allow space for another database
   and temporary index builds. Use an account with full visibility and read
   access to the source and permission to create and populate a new database
   on the same server.
2. Check the restored database and review the table, UUID and foreign key counts.
   With no target this runs only SELECT statements.

   ```sh
   export DB_HOST=127.0.0.1 DB_PORT=3306 DB_USER=jms_migration
   python utils/convert_mariadb_uuid.py --source jms_restored
   ```

3. Choose a **new** database name. The tool never overwrites an existing database.

   ```sh
   python utils/convert_mariadb_uuid.py --source jms_restored --target jms_char32
   ```

   Only native UUID fields are converted to 32 hexadecimal characters.
   Text and JSON values are copied unchanged. The tool copies table definitions
   and indexes, checks row counts and UUID values, then rebuilds foreign keys
   with checks enabled. It expects standard InnoDB tables with primary keys and
   single-column foreign keys within the database. Custom objects, database
   users and grants are outside its scope.

4. Wait for **Copy complete**. On failure, keep the source, investigate and
   retry with a fresh target. Never use a partial copy or fake a migration.
   Grant the JumpServer application account access to the new database.
   Point an isolated v5.3 deployment at the copy using DB_NAME, retain the
   original SECRET_KEY and run the normal upgrade. Verify login, automation
   recipients and report subscriptions.

For cutover, repeat from a final backup taken with writes stopped. Update all
services together. Keep the previous version and original database available
until validation finishes. Switching back after accepting new writes requires
reconciling those writes.
