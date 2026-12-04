# Who else works on this (November 2026)

Checked on 26 November 2026. "Ran here" means the tool was run on the lockcast benchmark; everything
else is from the project's own documentation and has not been verified by running it.

## Linters: read the SQL, know nothing about the data

| Tool | What it does | Ran here |
|---|---|---|
| [squawk](https://github.com/sbdchd/squawk) 2.74 | 79 rules over the syntax tree; `--assume-in-transaction`; no table sizes | yes |
| [pgfence](https://github.com/flvmnt/pgfence) 0.8.1 | rules plus a risk level raised by table size (10 thousand, 1 million, 10 million rows); rewrite recipes as text; a trace mode that runs the migration on an empty Docker Postgres | yes (analyze; trace needs Docker) |
| [MigrationPilot](https://www.npmjs.com/package/migrationpilot) 1.6.4 | rules, `--fix` for some, `predict` that turns row count and size into a duration range, `simulate` on an in-process Postgres | yes (analyze, predict) |
| [eugene](https://github.com/kaaveland/eugene) 0.8.3 | 15 hints; `trace` runs the script in one transaction on a real Postgres and reads `pg_locks` | no |
| strong_migrations, django-migration-linter, Atlas `migrate lint` | framework-specific linters | no |

On the benchmark the three that ran get 58% to 67% of verdicts right when only their lock rules are
counted, because a rule cannot tell a 2 thousand row table from a 20 million row one, does not follow
a lock to the end of a transaction through a backfill, and cannot see DDL built at run time.

## Tools that run the migration on data

| Tool | Data it runs on | Stall length at production size | Proven rewrite | Ran here |
|---|---|---|---|---|
| [Database Lab](https://postgres.ai/docs/database-lab/db-migration-checker) migration checker | a thin clone of the full production database (needs a dedicated server with a ZFS copy) | measured directly | no | no |
| [pg-migration-check](https://github.com/Ahmedabied/pg-migration-check) 0.4 | synthetic rows at production's row counts (`--rows-from`), or a staging copy with `--rollback` | measured at full size; "read the times as a floor" | no | no |
| [pg-rehearse](https://github.com/imrkale1/pg-rehearse) | a synthetic copy at production's full size built from statistics, with replayed traffic | measured at full size, including the lock queue | yes, four rewrites re-tested under load | no |
| [Atlas](https://atlasgo.io/changelog/testing-with-data-and-profiling) datasets and profiling (preview since 11 November 2026, Teams and Enterprise) | synthetic rows or a masked snapshot | reported "at N rows" from a smaller run; the method is not published | suggestions | no |
| [pgdrift](https://github.com/paoValle/pgdrift) | a scratch table | no ("lock conflicts, not durations") | no | no |
| **lockcast** | a synthetic twin of at most 2%, at three sizes | extrapolated, with a range; verdicts checked against 87 measured cases in a preregistered test (see README) | yes: schema and data compared with the original | |

What this means for lockcast:

- **The idea is not new any more.** Running the migration on generated data and reading `pg_locks` is
  what pg-migration-check, pg-rehearse and Atlas do, and Atlas shipped "lock time at production row
  count" two weeks before this was written.
- **Where lockcast differs**, as far as the documentation of the others shows:
  1. *Size.* The full-size tools generate or clone all of production's rows for the touched tables. On
     the benchmark database that means generating all of `orders` (3.8 GB with its indexes) before a
     migration on it can start. lockcast's twins were 31 MB at the median and under 200 MB at most (2.1% of
     the database), and once a twin existed a check took 5 seconds at the median.
  2. *A published accuracy number.* None of the others states how close its figure is to what
     production does. lockcast's is in the README (a preregistered test on scaled copies, with its limits), with the cases and harness to reproduce it.
  3. *Three sizes instead of one.* Extrapolating from one run cannot tell a catalog-only change from a
     scan, or a predicate that selects a fixed number of rows from one that selects a fixed share.
  4. *Equivalence of the rewrite.* pg-rehearse re-tests its rewrite under load; lockcast additionally
     compares the schema and the data the two versions leave behind.
- **Where the others are ahead**: pg-rehearse replays production's query mix against the copy, so it
  measures the lock queue under traffic directly, where lockcast forecasts it from lock holders
  sampled in production (checked against real lock requests in three traffic patterns only, see the
  README). Database Lab runs on the real data, so nothing about the data is assumed. squawk and
  pgfence need no database at all and answer in milliseconds, in the editor.
