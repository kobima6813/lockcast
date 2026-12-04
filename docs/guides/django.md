# lockcast with Django

Django can print the SQL of a migration:

```sh
python manage.py sqlmigrate myapp 0042 > /tmp/0042.sql
lockcast check /tmp/0042.sql --profile lockcast.profile.json --twin-dsn "$TWIN_DSN"
```

On PostgreSQL, `sqlmigrate` prints the statements wrapped in `BEGIN;` and `COMMIT;` for an atomic migration, which
lockcast reads as one transaction. For a non-atomic migration (`atomic = False`) there is no wrapper and the
statements run on their own: use `--tx statement`.

In CI, generate the SQL for the migrations a pull request adds, write the files to a folder, and give that folder to
lockcast (`paths:` in the Action).

## Django-specific things

- `AddField` with a default: lockcast measures the statements Django prints rather than assuming what they cost.
- `AddIndex` and `AlterField` that changes a type generate `CREATE INDEX` / `ALTER COLUMN ... TYPE`. For indexes Django
  provides `AddIndexConcurrently` in `django.contrib.postgres.operations`; run those migrations with `atomic = False`.
- `AddConstraint` with a `CheckConstraint` or `UniqueConstraint` is a table scan or index build under a lock; lockcast
  forecasts it.

> These Django notes describe how the tools behave; we have not yet run lockcast on a Django project. Treat the guide
> as a starting point and tell us what breaks.
