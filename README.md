# lockcast

Check a Postgres migration for possible data loss and forecast how long it will hold up production.

## Data review and agent gate · 0.12.0

Use the [operator setup](docs/AGENT_GATE.md#connecting-a-client) for deployments. Every deployment decision must include a verified live schema match. See `python repro/live_matrix.py --via both --partition all` for a local trial.

[התחלה מהירה בעברית](docs/START_HERE_HE.md) · [Agent setup and limits](docs/AGENT_GATE.md)

A fast `DELETE FROM orders;` can empty a shop in milliseconds. lockcast 0.12.0 blocks it even
under a generous lock budget. It rehearses a different first step on a fresh synthetic
twin, such as adding a nullable retirement timestamp. The application still needs a
retention policy, reader changes and an approved set of keys. No rows are retired by that step.

**Upgrade note.** `check` and the GitHub Action now return exit code 1 for statements such as
`DROP TABLE`, `DROP COLUMN`, `TRUNCATE` and `DELETE` without `WHERE` that 0.11.5 reported as
safe. Existing CI jobs can start failing. Offline agent mode can still approve a stale
profile. Real third-party MCP clients, Windows and macOS have not been tested with the
new interface.

Run the comparison offline from this source tree as a non-root user with Python 3.10+
and a local PostgreSQL server installation. Put its binaries on PATH or set `PGBIN`.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[agent,test]' pyyaml
python repro/agent_demo.py
```

The scripted client makes an actual MCP call. It issues the same request with and
without the gate against disposable databases. No API key or existing DSN is needed.
`lockcast gate` also reads SQL from stdin and emits one JSON decision. Neither interface
applies SQL to production. **Keep production credentials out of the agent's reach.**
A trusted caller must require approval on its only write path.

For enforced deployment, set `LOCKCAST_SCHEMA_DSN` on the trusted checker and
run `gate` or `mcp` with `--require-schema-check`. The checker reads schema
metadata from the configured source. Without a source, decisions show the
profile time and an explicit warning, and an offline allow is possible.
Run `python repro/schema_drift.py` to see a previously allowed INSERT blocked
after a trigger appears. [Operator setup](docs/AGENT_GATE.md#live-schema-check)

Use `python repro/review_matrix.py --partition hash --via mcp` to check reads,
writes, renames and partition warnings. Choose `none`, `range`, `list` or `hash`
and `gate` or `mcp`. A rename requires human review in either agent interface.
Developer `check` warns on renames, ordinary filtered updates and recognized
initial fills when no other policy fails. `--strict-updates` restores the
conservative developer UPDATE policy. See the [decision rules](docs/AGENT_GATE.md#what-the-checks-mean).

`lockcast check` still measures lock duration and forecasts which traffic waits.
The data review is independent of these timings. Equivalent lock rewrites
and non-equivalent staging suggestions are reported separately. The historical
benchmark and example below describe the earlier lock-only behavior.

A run of an early build (0.1.0) on a 9.2 GB test database (`bench/cases/addcol_then_backfill_users_tx.sql`):

```
$ lockcast check addcol_then_backfill_users_tx.sql --profile shop.profile.json --twin-dsn "$TWIN"
lockcast 0.1.0   twin 31.2 MB = 0.3% of production (9.2 GB), measured at 3 sizes, 24 s

bench/cases/addcol_then_backfill_users_tx.sql   DANGEROUS
  reads and writes on public.users wait about 24.1 s (range 18.1 s to 32.2 s)

   # line  statement                                        on twin             production  locks
   1    1  ALTER TABLE users ADD COLUMN verified boolean       0 ms                   0 ms  ACCESS EXCLUSIVE on users
   2    2  UPDATE users SET verified = false                  1.2 s 24.1 s (18.1 s-32.2 s)  ROW EXCLUSIVE on users

  Stalls in production
    public.users             reads and writes          24.1 s  (18.1 s to 32.2 s)  statements 1-2, ACCESS EXCLUSIVE
    public.users             writes to locked rows     21.7 s  (16.3 s to 28.9 s)  statement 2, 100% of rows locked

  x line 1: public.users: reads and writes wait about 24.1 s (range 18.1 s to 32.2 s) under ACCESS EXCLUSIVE, held from statement 1 to 2. Budget 1.0 s.
  x line 2: public.users: 100% of rows (2,000,000) stay row-locked for about 21.7 s (range 16.3 s to 28.9 s); UPDATE and DELETE on those rows wait. Budget 1.0 s.
  ! line 1: no lock_timeout is set when ACCESS EXCLUSIVE is requested on public.users: if a long transaction holds the table, the migration waits and every query that conflicts queues behind it. Set lock_timeout and retry.
  ! line 1: ACCESS EXCLUSIVE on public.users is taken by statement 1 and kept until the transaction ends at statement 2: 100% of the stall is later statements. Run them in separate transactions.
  ! about 1.4 GB of WAL will be written: expect replication lag and extra checkpoints.

  Safe rewrite, proven on the twin: longest stall 24.1 s -> 1 ms; run time 24.1 s -> 26.5 s; same schema and data
      -- lockcast: no-transaction
      -- Generated by lockcast. Each statement commits on its own; run it with your migration
      -- tool's "no transaction" option. If a step fails, earlier steps stay applied.
      SET lock_timeout = '500ms';
      
      ALTER TABLE users ADD COLUMN verified boolean;
      
      -- batches of 10,000 keys, each committed: row locks last milliseconds, and no lock is held across the whole backfill
      DO $lockcast$
      DECLARE
        _lc_lo bigint;
        _lc_hi bigint;
        _lc_step bigint := 10000;
      BEGIN
        SELECT min(id), max(id) INTO _lc_lo, _lc_hi FROM users;
        WHILE _lc_lo <= _lc_hi LOOP
          UPDATE users SET verified = FALSE WHERE users.id >= _lc_lo AND users.id < _lc_lo + _lc_step;
          COMMIT;
          _lc_lo := _lc_lo + _lc_step;
        END LOOP;
      END
      $lockcast$;
  WAL written: about 1.4 GB

Result: DANGEROUS
```

Measured on the full database, reads and writes on `users` waited 17.0 s. This run's forecast is 42%
too high and its range misses the measurement. Seven checks of this file gave 19.0 s to 24.1 s: the
twin's own time for the `UPDATE` varied between 1.0 s and 1.2 s from run to run, and the
extrapolation to production's 2 million rows multiplies it by 20. The verdict, and the rewrite where
one was generated, were the same every time. On the same file squawk 2.74 reported only the missing timeouts, MigrationPilot
1.6.4 predicted "< 1s" for the `ALTER` and warned about an unbatched backfill, and pgfence 0.8.1
flagged the `UPDATE` as a policy issue. More examples, in every report format:
[`docs/examples/`](docs/examples/).

## What you get

| | |
|---|---|
| A verdict per migration file | `SAFE`, `BORDERLINE`, `UNVERIFIED`, `DANGEROUS` or `FAILS` with separate lock and data evidence |
| What waits, and for how long | per table: reads and writes, writes only, or writes to row-locked rows; the lock; the statements it spans |
| Equivalent lock rewrite when available | generated from the syntax tree, run on the twin, accepted only if schema and data match the original and the stall is inside the budget |
| Things a linter cannot see | a lock held to the end of a transaction while a backfill runs, DDL inside `DO` blocks and functions, row locks from `UPDATE`/`DELETE`, the difference between a 2 thousand row table and a 20 million row one |
| Reports | terminal, Markdown for a pull request comment and JSON (free); SARIF for code scanning and a self-contained HTML page ([Team](docs/LICENSING.md)) |

## How it works

1. **Profile** (`lockcast profile`, run where production is reachable). Catalog and statistics queries
   only, in a read-only session: table sizes, `pg_stats` per column, the settings that decide how
   DDL performs, the schema from `pg_dump --schema-only`. No row is read. Value samples that
   Postgres already keeps in `pg_stats` are dropped for text and sensitive-looking columns. The
   host-speed benchmark on production is a read-only CPU `SELECT` (`READ ONLY` transaction). It
   does not `DROP`, create temp tables, `VACUUM`, or `UPDATE`. Sequential-scan and update probes
   run later on the twin host, against `pg_temp` tables only. `--temp-table-probes` opts in to
   those `pg_temp` probes on production as well (writable session required; off by default).
   The result is one JSON file you commit or store as an artifact.
2. **Twin** (in CI, on a scratch Postgres). Every table gets its schema; only the tables the
   migration touches get rows, generated from the statistics: row count, widths, null fractions,
   distinct counts, physical ordering, foreign keys valid by construction. Bytes per row are
   calibrated against production. The default sizing target is 2% with a 2 GB budget cap.
   Small-table floors, schema overhead and near-budget rehearsals can exceed that fraction.
   Identical sizes are collapsed, leaving up to three ordinary measurement steps.
3. **Measure**. The migration runs for real on a copy of each twin. After every statement lockcast
   reads `pg_locks` for the locks it holds, the per-table tuple counters for what it read and
   wrote, and `pg_class` for what it rewrote. A second connection samples the locks while it runs.
4. **Forecast**. For each statement two straight lines are fitted across the three sizes: how many
   tuples it touches as a function of table size, and seconds as a function of tuples touched.
   Production's time is read off at production's sizes. A statement that touches no tuples is a
   catalog change and stays constant; a predicate that selects a fixed number of rows is not
   scaled up. A lock is held from the statement that takes it to the end of its transaction, so
   the stall is the sum of the forecasts in between.
5. **Data review**. The SQL tree, profile types and unexpected writes on the twin can
   block a fast statement. Each estimate describes the profiled target. A proposed first
   step changes the intended effect and needs review even after rehearsal.
6. **Lock rewrites**. Where supported, the rewrite is measured
   the same way, and its end state is compared with the original's: schema catalog by catalog,
   data by per-column digests.

## Quick start

```sh
python -m pip install -e .  # from this source tree

# once, or nightly: where production (or a replica) is reachable
lockcast profile --dsn "$PROD_DSN" -o lockcast.profile.json

# in CI: a scratch Postgres of the same major version, never production
lockcast check migrations/0042_*.sql \
    --profile lockcast.profile.json \
    --twin-dsn postgresql://postgres:twin@localhost:5432/postgres \
    --budget 1s
```

Default exits are 0 for safe, 1 for dangerous, borderline or unverified, 2 for a parse or migration failure and 3 for a tool error. The existing `check --fail-on` overrides affect exits only. The agent commands have no such override.

`lockcast modes` lists the lock modes. The check report already shows the proven rewrite; `lockcast fix FILE` writes it to a
file (Team, see [Licensing](#licensing)). `lockcast check ... --no-twin` gives a rough size-only estimate without a scratch
database: it assumes 160 MB/s, errs towards flagging, and is for a first look, not for a decision.

**Using an ORM or migration tool?** Guides: [Prisma](docs/guides/prisma.md), [Drizzle](docs/guides/drizzle.md),
[Flyway, dbmate, goose and other SQL-file tools](docs/guides/flyway.md), [Rails](docs/guides/rails.md),
[Django](docs/guides/django.md). Questions: [FAQ](docs/FAQ.md). Security and what touches your database: [SECURITY.md](SECURITY.md).

### GitHub Action

The composite action is [`action.yml`](action.yml) at the repository root:

```yaml
jobs:
  lockcast:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    services:
      postgres:
        image: postgres:16          # production's major version
        env: { POSTGRES_PASSWORD: twin }
        ports: ["5432:5432"]
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: kobima6813/lockcast@v1
        with:
          twin-dsn: postgresql://postgres:twin@localhost:5432/postgres
          budget: 1s
          fail-on: dangerous
```

`uses: kobima6813/lockcast@v1` is the pin to use. This repository does not create that tag or a GitHub release; GitHub resolves `@v1` only after a `v1` tag exists. The file it runs is the root `action.yml`.

The action installs `lockcast` from PyPI (`version` pins a release; empty installs the latest), finds the `.sql` files the pull request adds or changes, and runs `lockcast check`. The default search list is `migrations`, `prisma/migrations`, `drizzle`, `db/migrate`, `db/migration`, `db/migrations`, `supabase/migrations` and `src/main/resources/db/migration`. `paths` replaces that list and accepts globs. Only `.sql` files are checked.

The service container is the scratch twin. Omit `twin-dsn` for a rough no-twin estimate (160 MB/s, errs toward flagging). That estimate is a first look, not a measured forecast. Never pass a production DSN.

It posts one pull request comment and updates that same comment on later runs. The comment is the Markdown report: the combined verdict, which lock each statement holds, the forecast stall and its range, and the rewrite when the free check produces one. The same report is written to the job summary. `fail-on` is `dangerous` (fail the job), `fails` (fail only when the migration would error) or `never`.

`license-key` is optional. Pass it from a secret. The action masks it and does not print it. Public repositories run the free check with no key. On a private repository the action needs a Team key; without one it warns, checks nothing and exits 0. A valid key also writes SARIF. Full example: [docs/github-actions.yml](docs/github-actions.yml). This repository runs the action against [docs/examples/ci/create_index_orders.sql](docs/examples/ci/create_index_orders.sql) in [`.github/workflows/action-self-test.yml`](.github/workflows/action-self-test.yml).

### How the file is run matters

Rails, Django, Flyway, Alembic, dbmate, goose, Atlas and Prisma wrap a migration file in one
transaction, so a lock taken by the first statement is held until the last one finishes. lockcast
assumes that (`--tx file`) unless the file has its own `BEGIN`/`COMMIT`, carries a "no transaction"
marker (goose, dbmate, sql-migrate, `-- lockcast: no-transaction`), or contains a statement that
cannot run in a transaction. `--tx statement` forces one transaction per statement.

## Measured accuracy

The result below comes from a **preregistered test** ("Part D"). The cases, the scale, the definition of
"dangerous", the tool settings and the pass bars were written down and committed (`c518c77`) before any
stall was measured. The preregistration, the case manifest and the raw scores are internal research
files and are not in this repository. The numbers themselves are in [docs/BENCHMARK.md](docs/BENCHMARK.md).

**What was run.** 87 migrations from 12 open-source Rails applications (Forem, RubyGems, OpenStreetMap,
Loomio, Maybe, Consul, Open Food Network, Discourse, publishing-api, Feedbin, Mastodon, Chatwoot),
applied to PostgreSQL copies of their schemas filled with synthetic rows at **4 times** the base size
(tables of tens of thousands to several million rows), while a reader and a writer hit every touched
table. A case is "dangerous" when the measured stall was **1 second or more**: 45 were dangerous and 42
safe, and none was voided. 63 are real migrations taken from the projects' history; 24 are synthetic
patterns we built (9 dangerous, 15 safe).

lockcast saw only a statistical profile of each database and a scratch twin. Run 2026-12-03,
lockcast 0.10.6.

| Tool | Dangerous caught (of 45) | False alarms (of 42) | Balanced accuracy |
|---|---:|---:|---:|
| **lockcast 0.10.6** | **45** (95% CI for recall 92% to 100%) | **2 (4.8%**, CI 1.3% to 15.8%) | **0.976** |
| Antifailure (any lock, or write-blocking, held 1 s or more) | 45 | 14 (33%) | 0.833 |
| "Big table is dangerous" rule (3 million rows or more, blocking statement) | 43 | 11 (26%) | 0.847 |
| MigrationPilot 1.6.4 | 45 | 40 (95%) | 0.524 |
| squawk 2.74 | 45 | 42 (100%) | 0.500 |
| pgfence 0.8.1 | 45 | 42 (100%) | 0.500 |

Paired differences in balanced accuracy, with 95% intervals: lockcast over Antifailure +0.143
(0.07 to 0.22); over the size rule +0.129 (0.056 to 0.208). Both intervals exclude zero; the preregistered
claim was that lockcast would beat every competitor, and it did.

On the 63 real migrations alone lockcast made no error (36 of 36 dangerous caught, 0 of 27 safe flagged).
Its two false alarms are both synthetic patterns (`d2_ma_00_fk`, `d2_ma_07_index`).

Read the competitor rows with care. squawk, pgfence and MigrationPilot are linters: they read the SQL
and say a statement *can* lock a table, which is what they are built for. They were scored as "any
finding means dangerous", because the question here is whether a stall of a second or more will happen.
The comparison that means something is with the tools that measure or use table size
(Antifailure and the size rule).

**Limits of this result:**

- **Scaled copies, not production.** The databases were built at 4 times a base size with synthetic
  rows, and on one machine. Absolute seconds are not production numbers; the question was whether the
  verdict matched what happened on the same copy.
- **"Dangerous" means a stall of 1 second or more.** A different threshold gives a different answer.
  Near the line (measured 0.7 s to 1.4 s, 15 cases) lockcast had 1 false alarm and no miss, and the
  other tools were wrong on nearly all of them; this is where any tool is most fragile.
- **24 of the 87 cases are synthetic patterns**, not commits from the projects.
- **We built the tool and the test.** The harness, the case list and the raw results are in the
  repository so the numbers can be rerun and the cases argued with.
- **A small sample.** 87 cases: the lower end of the recall interval is 92%, not 100%.
- **lockcast was changed after an earlier test.** Part C (70 cases, same method) found that lockcast
  caught 6 of 10 dangerous migrations, because of a bug that left some twins empty. The fix (0.10.6) was
  made, and Part D used cases it had never seen. The Part A and Part C numbers are development data
  for that fix and are not independent evidence. An earlier README quoted a 98% figure from Part A;
  that figure was inflated by the same bug (22 of its 54 cases ran on empty twins) and is withdrawn.
- **Other tools were run as shipped, with the settings in `PREREG_D.md`.** Antifailure's JSON output
  could not be read in 2 of 24 Mastodon and Chatwoot cases; the scorer counted them as judged. Atlas,
  Bytebase, Landsafe, pg-rehearse, Database Lab, eugene and others were **not** in this test. See
  [docs/LANDSCAPE.md](docs/LANDSCAPE.md).
- **Hardware.** The twin and the database ran on the same machine. On different hardware set
  `--speed-factor` (production seconds per twin-host second).
- **Postgres version.** Run on one Postgres major version only (17.12).

The test measured verdicts. How close the forecast *seconds* are to the measurement was not scored
in Part D; an earlier development benchmark on a different database found the measurement inside the
stated range only in 70% to 79% of cases, so treat the ranges as somewhat too narrow.

## What the rewrites cover

| Original | Rewrite |
|---|---|
| `CREATE INDEX`, `DROP INDEX`, `REINDEX` | the `CONCURRENTLY` form |
| `ADD FOREIGN KEY`, `ADD CHECK` | `NOT VALID`, then `VALIDATE CONSTRAINT` |
| `SET NOT NULL` | a `CHECK (col IS NOT NULL)` added `NOT VALID` and validated, `SET NOT NULL`, drop the check |
| `ADD UNIQUE`, `ADD PRIMARY KEY` | `CREATE UNIQUE INDEX CONCURRENTLY`, then `USING INDEX` |
| `ADD COLUMN ... DEFAULT <volatile>` | add the column, set the default, backfill in committed batches, `NOT NULL` last |
| `UPDATE` / `DELETE` over much of a table | a loop over primary-key ranges that commits each batch |
| `REFRESH MATERIALIZED VIEW` | `CONCURRENTLY`, when the view has a unique index |
| one transaction around everything | one transaction per statement |
| a short lock that would wait behind running transactions (needs `--watch`) | the same statements under a short `lock_timeout`, run again if it times out |

Every rewrite runs under `lock_timeout` set to half the budget, and sets it back after a concurrent
index build, which has to wait for old transactions.

A type change that rewrites the table, a `GENERATED ... STORED` or identity column, `VACUUM FULL`
and `CLUSTER` have no single online form. lockcast says so and describes the expand-and-contract
route; it does not invent a rewrite it cannot prove.

## Lock queue forecast

A migration that needs a strong lock first waits for every transaction already using the table,
and every later query that conflicts queues behind it. `lockcast profile --watch 60s` samples the
lock holders in production every 0.25 s for a minute and records, per table, how long a new request
would have waited. The check adds that wait (p90) to the stall, caps it at the migration's
`lock_timeout`, and reports the chance of hitting the timeout. When the queue alone breaks the
budget, the rewrite is the same statements with `lock_timeout` at half the budget, to be run again
if it times out. Without `--watch` you get the plain warning that no `lock_timeout` is set.

Checked against real `LOCK TABLE ... IN ACCESS EXCLUSIVE MODE` requests under emulated traffic
(the traffic scripts and raw result files are not shipped in this repository):

| Traffic on the table | Sampled p90 / max | Measured p90 / max | Waits over 0.5 s, sampled / measured |
|---|---:|---:|---:|
| six threads of short transactions (0.05 to 0.6 s) | 0.63 s / 0.63 s | 0.53 s / 0.59 s (40 requests) | 12% / 12% |
| the same, plus a report holding the table 3 s of every 5, sampled during the same minutes | 2.38 s / 2.88 s | 2.44 s / 3.00 s (26 requests) | 54% / 62% |

When the sample and the requests came from different minutes, right after a server restart, the
p90 still agreed (2.38 s and 2.58 s) but the medians did not (0.9 s and 0.5 s): the forecast is only
as good as the assumption that traffic during the migration looks like the traffic sampled. Two
synthetic patterns are not production traffic.

## What it does not do

- **It is not a guarantee.** The forecast is an extrapolation with a stated range. In an earlier
  development benchmark the measured value fell inside the stated range in 70% to 79% of cases, so
  the ranges are somewhat too narrow for the 80% they are meant to cover. Part D scored verdicts, not ranges.
- **Writes are assumed not to be bound by the disk.** A statement that writes several gigabytes can
  run longer than forecast. Reads of tables that are large against the cache are costed at
  production's own observed read latency when `track_io_timing` is on there.
- **Twin rows are synthetic.** A new foreign key or unique key is assumed to hold for existing rows
  (the report says so), unless statistics contradict it. A `CHECK` on free text may fail on the twin
  though it would pass in production.
- **Known miss: a unique index on a high-cardinality text column.** In the small ORM test, `CREATE UNIQUE INDEX` on
  `users.email` (Prisma and Drizzle) measured 1.02 s and 1.04 s and was forecast at 0.51 s and 0.53 s: verdict safe, a
  false negative just above the 1 s line. Synthetic keys sort faster than real ones. A change that raises such forecasts
  exists as `--experimental-unique-order`, but it is **off by default and unvalidated** (it was not part of Part D and it
  flags some safe cases), so the release ships the model that passed Part D. Treat unique-index builds on text keys as
  "forecast may be too low by up to 2x"; keep the probe (`--probe-dsn`) and your own judgement for those.
- **Query plans can differ between the twin and production.** When the cost per row changes between
  twin sizes, the slowest is assumed and the range is wide.
- **Scope.** Developed on Postgres 16 and 17; the preregistered test ran on 17.12 only. The code is written for 13 and later (it uses
  `pg_stat_io` where it exists, 16 and later). CI runs the tests on PostgreSQL 13 through 17. SQL migration files only. Foreign keys that reference a partitioned
  table and exclusion constraints are not synthesized. Drops are flagged for potential data loss.
  Application compatibility after a rename, drop or schema change still needs external review.
  Offline agent mode can still approve a stale profile. Real third-party MCP clients, Windows and
  macOS have not been tested with the new interface.

## What is in the profile

Schema DDL; per table: row count, bytes, indexes, constraints; per column: type, null fraction,
average width, distinct count, correlation; settings; a read-only CPU host-speed sample; optionally
lock-holder samples. For numeric, date and low-cardinality columns the most common values and
histogram bounds from `pg_stats` are kept, because predicates in migrations depend on them. For
text, JSON and columns whose names look sensitive they are dropped and only their shape is kept.
`--redact all` drops every value sample; `--redact none` keeps them all. `--temp-table-probes`
adds sequential-scan and update timings from `pg_temp` tables; without it those fields are absent
and the forecast uses its built-in fallbacks (the twin still measures them on the scratch host).

## Configuration

`.lockcast.toml` in the repository root:

```toml
profile = "lockcast.profile.json"
budget = "1s"            # longest acceptable stall per table
read_budget = "500ms"    # optional, for stalls that block reads
tx = "auto"              # auto | file | statement
twin_fraction = 0.02    # default; raise only if you need a larger twin
twin_max_size = "2GB"
# speed_factor = 1.0    # omit to use the measured production/twin speed ratio

[tables."public.audit_log"]
budget = "30s"
```

## Development

```sh
pip install -e '.[test,agent]'
pytest -q                                   # unit tests, no database needed
LOCKCAST_TEST_DSN=postgresql://postgres:twin@localhost:5432/postgres pytest -q   # plus end-to-end
```

## Licensing

The core (profile, check, gate, MCP adapter, verdict and forecast, text, JSON and Markdown reports, the Action on public repositories) is MIT and free,
with no limits. A few extras (`fix` as a file, `plan`, `profile --watch`, SARIF and HTML reports, the Action on private
repositories) are a paid Team tier with an offline-checked key. Details and honest limits: [docs/LICENSING.md](docs/LICENSING.md).
The Team license is in [LICENSE-COMMERCIAL.md](LICENSE-COMMERCIAL.md) and covers the code in
[`src/lockcast/team/`](src/lockcast/team/). The rest of the code in this repository is under the MIT [LICENSE](LICENSE).
Releases up to and including 0.11.0 were published entirely under MIT and stay MIT as released.

Seller: **Yackov Mozgori**.

### Pricing

| Plan | Price |
|---|---|
| [Team](https://buy.polar.sh/polar_cl_cK78iJBERk4ALvF8oOCGW3s8GCEKYfxzfQ05b2p2u0a) | $149 / month |
| [Founders](https://buy.polar.sh/polar_cl_NY7gv8X9htKYHXmiNbZGSm0xcDzY0s3B5vN053VL5bK) (early adopters; price locked while subscribed) | $99 / month |
| Audit | $299, one-time — contact k2nmozgori@gmail.com |

Payments are processed by Polar (merchant of record). A license key is delivered on purchase.

Contact: [GitHub Issues](https://github.com/kobima6813/lockcast/issues) and [GitHub Discussions](https://github.com/kobima6813/lockcast/discussions). For the audit, write to k2nmozgori@gmail.com.

[Changelog](CHANGELOG.md) · [Benchmark](docs/BENCHMARK.md) · [Landscape](docs/LANDSCAPE.md)
