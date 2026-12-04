# lockcast with Flyway (and other SQL-file tools)

Flyway, dbmate, goose, golang-migrate, sqitch, node-pg-migrate and Supabase migrations all keep migrations as SQL files,
which is exactly what lockcast reads.

```sh
lockcast check db/migration/V42__add_index.sql --profile lockcast.profile.json --twin-dsn "$TWIN_DSN"
```

## Transactions

- **Flyway** runs each migration in its own transaction, unless Flyway detects a statement that cannot run in one, or
  you set `executeInTransaction=false` in the script's `.conf` file
  ([Flyway docs](https://documentation.red-gate.com/flyway/flyway-concepts/migrations/migration-transaction-handling)).
  lockcast assumes one transaction per file (`--tx file`). For a script you run non-transactionally add the marker
  line `-- lockcast: no-transaction` at the top, or check with `--tx statement`.
- **goose, dbmate, sql-migrate**: the `-- +goose NO TRANSACTION`, `-- migrate:up transaction:false` and
  `-- +migrate Up notransaction` markers are understood automatically (list: `_NO_TX_MARKERS` in
  `src/lockcast/sqlsplit.py`).
- **golang-migrate, sqitch and others**: if you control transactions yourself with `BEGIN`/`COMMIT`, lockcast follows
  them.

## Flyway and `CREATE INDEX CONCURRENTLY`

Besides `executeInTransaction=false`, Flyway's default PostgreSQL transactional advisory lock can block a concurrent
index build; the documented setting is `flyway.postgresql.transactional.lock=false`
([docs](https://documentation.red-gate.com/flyway/reference/configuration/flyway-namespace/flyway-postgresql-namespace/flyway-postgresql-transactional-lock-setting)).
lockcast's rewrite for an index uses the concurrent form and marks the file as non-transactional; apply both settings.

## Repeatable and versioned migrations

Check versioned files (`V*.sql`) and repeatable files (`R*.sql`) the same way. `lockcast plan` takes files in the
order they will run on the same twin.
