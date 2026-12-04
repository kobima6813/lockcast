# lockcast with Drizzle

`drizzle-kit generate` writes SQL files to your `out` folder (`drizzle/0007_name.sql`). Statements inside a file are
separated by `--> statement-breakpoint` comments. lockcast reads the file as is.

```sh
lockcast check drizzle/0007_add_orders_index.sql --profile lockcast.profile.json --twin-dsn "$TWIN_DSN"
```

## Transactions

`migrate()` from `drizzle-orm` runs **all pending migrations in one transaction**
([drizzle-orm discussion 898](https://github.com/drizzle-team/drizzle-orm/discussions/898)). A lock taken by one
statement stays held until the last pending migration has run. lockcast's default (`--tx file`) models one
transaction per file; if several migrations deploy together, check them in order with `lockcast plan`:

```sh
lockcast plan drizzle/0007_a.sql drizzle/0008_b.sql --profile lockcast.profile.json --twin-dsn "$TWIN_DSN"
```

`CREATE INDEX CONCURRENTLY` cannot run in that transaction
([drizzle-orm#860](https://github.com/drizzle-team/drizzle-orm/issues/860), still open when this was written). If lockcast
tells you to use the concurrent form, run it from a separate step that does not go through `migrate()`.

## What we tested

drizzle-kit 0.31.11 with drizzle-orm 0.45.4, the same 18 changes as in the [Prisma guide](prisma.md). Every file
parsed, including the three-statement migration with `--> statement-breakpoint` lines. Verdicts matched the measured outcome in 34 of 36 cases across Prisma and Drizzle.

## Drizzle-specific things

- `.notNull()` without a default on an existing table generates `ADD COLUMN ... NOT NULL`, which fails on a table
  with rows. lockcast says `FAILS`.
- `.unique()` generates `ALTER TABLE ... ADD CONSTRAINT ... UNIQUE (...)`, which builds an index under a lock that
  blocks writes. lockcast gives the forecast.
- `.references()` generates `ADD CONSTRAINT ... FOREIGN KEY` without `NOT VALID`, which scans the table while holding a
  lock on both tables.
