# How lockcast works, and why

## The question

"Will this migration make production wait, and for how long?" has three parts that need
different kinds of evidence.

| Part | Depends on | How lockcast gets it |
|---|---|---|
| Which lock, on which table | the statement and the Postgres version | run the statement on a real Postgres, read `pg_locks` |
| How long the lock is held | the size of the data and where the transaction ends | run it at three sizes, extrapolate; follow the transaction |
| How long it waits to get the lock | who else is using the table | sample lock holders in production (`profile --watch`) |

A rule list answers the first part from memory and cannot answer the other two.

## Measuring, not inferring

For every statement the runner records, on the twin:

- **locks**: `pg_locks` for its own backend at the end of the statement (exact, while the transaction
  is open), and samples from a second connection every 2 ms while it runs (for statements that cannot
  run in a transaction, such as `CREATE INDEX CONCURRENTLY`, and to know for what share of the
  statement a lock was held);
- **work**: per table, tuples read (sequential, by index, and index-only), inserted, updated,
  deleted, and blocks read, from the statistics counters, flushed plus pending;
- **rewrites**: `relfilenode` before and after;
- **WAL**: the insert position before and after;
- **transactions**: how many transaction ids the statement used, which is how a loop that commits
  per batch is told apart from one statement that locks every row.

Three details that came out of testing against a full-size database:

1. A lock on an **index** matters. The planner opens every index of a table with the table's lock
   mode, so `ACCESS EXCLUSIVE` on one index (plain `REINDEX`) stalls every query on the table, reads
   included. Probing with `LOCK TABLE ... NOWAIT` misses this; planning a real statement does not.
2. A lock on a relation the migration **created** in the same transaction stalls nobody: no other
   session can see the relation yet. Counting it reports a new index as blocking reads.
3. `EXCLUSIVE` on a **materialized view** (taken by `REFRESH ... CONCURRENTLY`) keeps out writers, and
   a materialized view has none.

## The twin

Only tables the migration touches get rows. Which tables those are is found by a dry run on a
seed twin (every table, 200 rows): any table whose relations were locked or whose counters moved.
Their foreign-key parents get a few rows so the keys can be valid.

Rows are SQL expressions of the row number, so they are deterministic and a child can compute the
key of parent row *j* without a lookup. From the profile they reproduce:

- row count (scaled), null fraction, distinct count, average width;
- **physical order** (`pg_stats.correlation`): an index on a column stored in key order sorts much
  faster than one on scattered values;
- value ranges: unique integer and timestamp keys are spread evenly over production's key range,
  so `WHERE id > 15000000` selects the same share of the twin as of production, and
  `WHERE id <= 2000` selects proportionally fewer rows on a smaller twin, which the extrapolation
  then scales back to 2000;
- **bytes per row**: after a pilot load the width of text, JSON and bytea columns is adjusted until
  heap plus TOAST bytes per row match production;
- foreign keys, spread over the parent's whole key range (pointing only at the first parents lets a
  merge join stop early on the twin, and Postgres then picks a plan production would not).

Keys the migration is about to declare (a new foreign key, a new unique key) are satisfied by the
generated rows, because statistics cannot show relationships between tables and the statement would
otherwise fail on the twin for a reason unrelated to production. The report says so. Where
statistics do contradict the migration (duplicates in a column about to become unique, child values
outside the parent's key range) that is reported instead.

After loading, the twin is vacuumed and frozen, so timings are not distorted by first-read hint-bit
writes that production's old rows no longer need.

**Size.** One fraction F is chosen so the twin stays inside the budget (2% of production since v10, previously 5%; at least
64 MB, at most 2 GB); tables up to 50 thousand rows are kept whole. The twin is built at F, F/2
and F/4.

## The forecast

For a statement, across the three sizes:

1. **Work.** For each table, touched tuples are fitted as a line in that table's row count and read
   off at production's row count. A full scan grows with the table; a lookup of a fixed number of
   rows does not.
2. **Time.** Seconds are fitted as a non-negative line in total touched tuples and read off at
   production's work.
3. A statement that touches no tuples at any size is forecast as constant. This is what keeps
   `ADD COLUMN` on a 20 million row table at 2 ms however noisy three millisecond-scale timings are.
4. If one line does not describe the three sizes (Postgres switched plan between them), each size is
   scaled up on its own, the slowest is assumed and the range covers all three.
5. Reads of tables that are large against the cache are costed at production's own average read
   latency (`pg_stat_io`, bulk reads) instead of the twin's warm-cache latency, when production has
   `track_io_timing` on.

Session settings on the twin are production's (`maintenance_work_mem`, `work_mem`, parallel
maintenance workers), and the size at which Postgres starts parallel workers is scaled with the
data so the twin starts them when production would.

**Stalls.** Within a transaction, a lock taken by statement *k* is held until the transaction ends,
so its stall is the forecast of statement *k* (the share of it the lock was observed held) plus all
later statements. Row locks from `UPDATE` and `DELETE` count as a stall once at least 10% of a
table's rows are locked.

**Range.** The 80% range combines the spread of repeated runs with a term that grows with the
logarithm of the extrapolation distance. On the benchmark the measured value was inside the range
in about 70% of cases, so it is too narrow by some margin.

## What was learned from the benchmark

- **Table size decides almost everything.** The same `SET NOT NULL` took 43 ms on 200 thousand rows,
  1.4 s on 6 million and 4.4 s on 20 million. Most of squawk's and MigrationPilot's wrong verdicts
  (20 of 30 and 23 of 35) are false alarms: a statement that can be dangerous, on a table where it
  finished in under a second.
- **Cache state matters, and the measurement itself is noisy.** The first ground-truth run, without
  warming the cache, gave stalls up to 2.1 times longer than the warmed run (`update_slice_orders`),
  though the median ratio over the 33 dangerous cases was 1.0. For the 22 cases near the line that were run
  three times, the measured stall varied by 19% at the median and by up to 73%. No forecast can be more exact than
  the thing it forecasts is repeatable.
- **Extrapolation from a few percent is close to linear**, with errors in both directions on the
  largest cases. Of the 11 cases with a stall of 10 seconds or more, the largest under-forecasts were
  index builds and table rewrites (up to 1.6 times longer than forecast), the largest over-forecasts
  two backfills (forecast up to 1.3 times too long).
- **Statements that run a query** (foreign key validation, `UPDATE ... WHERE`, `REFRESH`) can get a
  different plan on the twin. This caused the benchmark's largest errors and one missed case before
  the foreign-key spread was fixed.

## Not done

- Forecasting write-bound time (disk and WAL throughput at production scale).
- Replaying production's query mix against the twin; the lock queue is forecast from lock holders
  sampled in production instead (`profile --watch`), which assumes the traffic during the migration
  looks like the traffic that was sampled.
- Adapters that extract SQL from ORM migration files (run `sqlmigrate`, `--sql` or the equivalent and
  pass the result).
- Hash-partitioned tables are loaded through their parent; foreign keys referencing partitioned
  tables and exclusion constraints are not synthesized.
