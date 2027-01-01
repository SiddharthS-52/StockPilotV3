# Runbook: backups and restore

Status: tooling and tests done (plan step 2.8). The schedule, the destination and the alarm are set up with the
staging environment (step 2.9), because they need the hosting account.

## What protects the data, in layers

| Layer | What it covers | Owner |
|---|---|---|
| 1. The provider's point-in-time recovery | Any moment in the last N days (pick a plan with at least 7) | Hosting provider; turn it on when the database is created |
| 2. Logical backup (`scripts/backup_db.py backup`) | A portable, provider-independent copy of every tenant, daily | This repository |
| 3. Restore drill (`scripts/backup_db.py drill`) | Proof that layer 2 restores and works | This repository; weekly, and after every migration |
| 4. Uploaded originals (object storage) | Daily files, invoices, the V2 file of a migration | The storage provider: turn on versioning and a retention period |

The database refers to the originals by key (`import_batches.file_key`, `invoices.file_key`); the drill checks that
every referenced file exists in storage (`--storage-dir`, or the cloud adapter when it exists).

## Targets (pilot)

* Recovery point objective: **24 hours** for the logical backup, minutes with point-in-time recovery.
* Recovery time objective: **4 hours** to a working system on a new database.
* Retention: 30 daily dumps, 12 monthly. Dumps hold personal data (names, emails): keep them in an **encrypted**,
  access-controlled bucket, never in the repository.

## One-time setup (a database administrator)

1. Create the three application roles and the database as usual (`provision_roles`, `create_database`).
2. Create the backup role: `provision.provision_backup_role(admin, password)`. It is read-only and exempt from row-level security.
   It is needed because row-level security is forced on every tenant table: anyone else's dump would be refused,
   by design, rather than silently incomplete. If the provider does not allow `BYPASSRLS`, use its superuser-equivalent
   role for backups only and keep that credential out of the application.
3. Store `BACKUP_DATABASE_URL` (backup role) and, for drills, `RESTORE_ADMIN_URL` (a role that can create databases) as secrets.
4. The job that runs the dump needs `pg_dump` and `pg_restore` at least as new as the server (not available inside
   Vercel functions: run it from a scheduled CI job or a small always-on host).
   **Use the client tools of the server's major version.** A newer `pg_dump` writes SQL an older server cannot read (CI hit
   this: a version 17+ dump contains `SET transaction_timeout`, which a 16 server rejects). `create_backup` refuses a client
   that is newer than the server. Restoring an OLDER dump onto a NEWER server is fine.

## Taking a backup

```
python scripts/backup_db.py backup --out backups/YYYY-MM-DD.dump
```
Writes the dump and `<dump>.manifest.json` (row counts, content checksums and the structure, taken from the same
snapshot as the dump, so they agree even while the system is busy). Upload both.

## The drill (weekly, after migrations, and before trusting a new provider)

```
python scripts/backup_db.py drill --workdir backups --storage-dir <originals>
```
Backs up, restores into a scratch database, and checks: schema version, every table's rows and content, the structure
(columns, constraints, indexes, row-level security, policies, triggers, functions, privileges), that the app role sees
only its own tenant, that history is still append-only, that id sequences are ahead of the data, and that the
referenced originals exist. Exit status 1 and the list of problems if anything differs. A drill that has not passed
recently means there is no backup, whatever the schedule says.

## Restoring for real

1. Stop writes: put the API in maintenance (or revoke the app role's login) so nothing lands on the old database.
2. Create the roles on the new server (`provision_roles`); they must exist before the restore.
3. `python scripts/backup_db.py verify backups/X.dump` (size, SHA-256, readable).
4. `python scripts/backup_db.py restore backups/X.dump --as stockpilot` (never over an existing database).
5. Run the reconciliation against the new database (`reconcile` and `smoke_checks` in `app.persistence.backup`; `drill --keep` does both).
6. Point `DATABASE_URL` / `WORKER_DATABASE_URL` at it, start the API and the worker.
7. Re-run anything that arrived after the backup: uploaded files that are in storage but not in the database show up as
   originals without an import batch; re-upload them (imports are idempotent, so doing it twice is harmless).
8. Write down what happened and how long it took; compare with the targets above.

## What the tests prove (and do not)

Proven on every build: a real V2 store migrated into PostgreSQL, backed up, restored into a clean database, gives the
V3 engine the same analysis as V2's own engine; the restored database accepts new imports and jobs; a damaged dump is
refused before anything is restored; a restore that lost a row, changed a value, dropped a policy or revoked a privilege
is reported by name.

Not proven by tests: restoring on a different PostgreSQL major version, very large databases (time), and the
provider's own point-in-time recovery. Try those once on staging and record the numbers here.
