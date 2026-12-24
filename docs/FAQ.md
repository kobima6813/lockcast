# FAQ

**Does lockcast connect to my production database?**
`lockcast profile` reads catalogs and planner statistics in a read-only session. The optional
developer `check --probe-dsn` also contacts a database and can run read-only work probes.
Agent commands use the local profile and scratch server. An operator can enable
[read-only schema verification](AGENT_GATE.md#live-schema-check) on a fixed source.
When it is disabled, an offline approval cannot rule out schema drift. The host-speed
sample on production is a CPU `SELECT`; temp-table probes run on the twin, or on production only with
`--temp-table-probes`. `check` runs on a scratch Postgres. See [../SECURITY.md](../SECURITY.md).

**Will the agent stop a deletion?**

`lockcast mcp` and `lockcast gate` return a blocking decision, with a tested staging step when
available. Enforcement depends on the caller owning the only write path. See [agent setup](AGENT_GATE.md).

**How accurate were the historical lock forecasts?**
On a preregistered test of 87 migrations from 12 open-source projects: it flagged 45 of 45 migrations that stalled for 1 s
or more and 2 of 42 safe ones. The test ran on scaled copies, not production, and the 1 s threshold is a choice. Read
[BENCHMARK.md](BENCHMARK.md) including the caveats before you rely on it.

**Why not just squawk or strong_migrations?**
They are good, free and instant, and you should keep using them. They read the SQL and flag patterns that *can* lock a
table; they cannot know that `CREATE INDEX` on a 2,000-row table is harmless and on a 20-million-row table is not.
lockcast measures it. In our test squawk and pgfence, scored as "any finding means dangerous", flagged all 87 migrations, because that is what a
rule does without sizes. (strong_migrations was not part of the test.)

**How is it different from Antifailure?**
Antifailure (open-source local engine; paid team plan) rehearses the migration on a full masked copy of production. lockcast
uses a twin of at most 2% of the size and extrapolates, so it needs no copy of your data. In our test Antifailure caught
everything but flagged one third of the safe migrations. Different trade-offs: a real copy measures directly; a twin is
smaller, cheaper, and carries a forecast range.

**How is it different from Atlas?**
Atlas is a schema-management platform with lint checks; its dataset and profiling feature (a preview for Teams and
Enterprise when we last looked) was not in our test. See [LANDSCAPE.md](LANDSCAPE.md).

**Does it work with Prisma, Drizzle, Flyway, Rails, Django?**
Anything that gives you a SQL file. Guides: [Prisma](guides/prisma.md), [Drizzle](guides/drizzle.md),
[Flyway and other SQL-file tools](guides/flyway.md), [Rails](guides/rails.md), [Django](guides/django.md). We tested
Prisma and Drizzle output; the Rails and Django guides are not yet backed by a test of that kind.

**Which Postgres versions?**
The benchmark ran on 17.12. The code is written for 13 and later.

**Will it work on a different machine than production?**
The twin's seconds are scaled to production's with a speed factor. By default lockcast compares a read-only CPU
benchmark taken when you ran `profile` with the matching probe on the twin host (the twin also times `pg_temp`
sequential-scan and update probes), and with `--probe-dsn` it measures the CPU ratio again at check time.

**What does it not do?**
It is not a guarantee. It flags table and column renames for compatibility review. It cannot check running application code or see
traffic you did not sample, and it assumes writes are not disk-bound. See the README, "What it does not do".

**What is free and what is paid?**
See [LICENSING.md](LICENSING.md). The check, the forecast and the basic reports are MIT. Team features need a license
key that is verified offline.

**Can I rerun your benchmark?**
Yes: [BENCHMARK.md](BENCHMARK.md), "Reproducing it".

**lockcast was killed (kill -9, a crashed CI runner). Are scratch databases left on my twin server?**
Possibly. Every database lockcast creates is named `lockcast_t_...` / `lockcast_w...` (the prefix is `--prefix`) and carries an
owner mark (host, pid, process start time) in its comment. The next `lockcast check` on that server drops those whose
owner is dead on the same host (and those from another host after 24 h). `lockcast cleanup --twin-dsn ...` lists them
(dry run); add `--yes` to drop. Kept twins (`--keep-twin`) and databases without a mark are only removed with `--kept` /
`--unmarked`. Nothing else on the server is touched.

**Why did a unique index on a text column come out too low?**
Known limitation. See the README ("What it does not do"). The release ships the model that passed Part D;
`--experimental-unique-order` raises such forecasts but is unvalidated and off by default.

**Does the twin role need to be a superuser?**
No. `CREATEDB` is enough. On Postgres 17 and later `CHECKPOINT` needs the `pg_checkpoint` privilege; lockcast skips the
checkpoint when the role does not have it (the flush is only to settle the disk before measuring). `profile` needs a
role that can read the catalog and `pg_stats` (`pg_monitor` is enough for that) and, for `pg_dump --schema-only`,
`USAGE` on each schema and `SELECT` on each table (`pg_read_all_data` covers this).

**Does it work on a database that is not UTF-8?**
Yes. A `SQL_ASCII` or `LATIN1` database can be profiled and checked. Identifiers in the profile are stored as text.

**Does it work through pgbouncer?**
Yes, for both session and transaction pooling, as long as the pooler can reach every database lockcast creates
(a wildcard database entry). A pooler keeps a server session after the client has closed, which used to make
`CREATE DATABASE ... TEMPLATE` fail with "template is still in use"; lockcast now disconnects those sessions on
the scratch template before cloning.

**What happens if the twin server runs out of disk, or the connection drops mid-check?**
Both are tool errors (exit 3), not "the migration would fail" (exit 2). A full disk gets a plain "free space or
lower --twin-max-size" hint; a lost connection says so and notes that `lockcast_*` scratch databases may have been
left (the next check or `lockcast cleanup` on a live DSN drops them).
