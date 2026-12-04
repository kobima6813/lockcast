# lockcast with Prisma

Prisma Migrate writes plain SQL: `prisma/migrations/<timestamp>_<name>/migration.sql`. lockcast reads that file.

```sh
lockcast check prisma/migrations/20261203120000_add_orders_index/migration.sql \
    --profile lockcast.profile.json --twin-dsn "$TWIN_DSN" --budget 1s
```

In CI, point the Action or the CLI at the files a pull request adds:
`paths: prisma/migrations` (see [../github-actions.yml](../github-actions.yml)).

## One thing to get right: transactions

lockcast has to know whether the statements of a file run in one transaction (a lock taken by the first statement is
then held until the last one finishes) or each on its own.

- **Prisma 7.4 and later** send the statements of a `migration.sql` one at a time, each in autocommit, **when the whole
  file parses**. If any statement cannot be parsed, Prisma sends the whole file as one string, which Postgres runs as a
  single implicit transaction. (Reported in
  [prisma/orm#30640](https://github.com/prisma/orm/issues/30640); the behaviour is not documented as a guarantee.)
- Earlier versions behaved differently for multi-statement files
  ([prisma/orm#22922](https://github.com/prisma/orm/issues/22922)).

So do not leave it to chance:

- Put an explicit `BEGIN;` and `COMMIT;` in the file when you want it atomic. lockcast sees them and models one
  transaction.
- Or run `lockcast check --tx statement` when your Prisma version commits each statement.
- lockcast's default for a file without `BEGIN` is `--tx file` (one transaction), which is the cautious choice: it can
  over-estimate a multi-statement file, never under-estimate it.

Single-statement migrations (most of them) are the same either way.

## What we tested

Prisma 7.10.1 `prisma migrate diff --from-schema ... --to-schema ... --script` for 18 typical changes on a database
with `users` (2M rows), `orders` (4M) and `coupons` (20k): `CREATE INDEX`, composite index, foreign key, `ADD COLUMN
... DEFAULT`, `SET NOT NULL`, `int` to `BigInt`, `VARCHAR` widening, unique index, and a three-statement migration.
Every file parsed and got a verdict; verdicts matched the measured outcome in 34 of 36 cases.

## Prisma-specific things lockcast tells you

- `@updatedAt` or a required field without a default generates `ADD COLUMN ... NOT NULL` with no default. On a table
  that has rows Postgres rejects it; lockcast reports `FAILS` with that error before you deploy.
- `@default(now())` becomes `DEFAULT CURRENT_TIMESTAMP`. Since PostgreSQL 11 this is a catalog-only change: lockcast
  says `SAFE` where a linter that only looks at the keywords would not.
- `CREATE INDEX` and `CREATE UNIQUE INDEX` from `@@index` and `@unique` take a lock that blocks writes while the index
  is built. Prisma 7.4 and later can run `CREATE INDEX CONCURRENTLY` when it is the only statement in the file;
  `lockcast fix` (Team) prints that form.
