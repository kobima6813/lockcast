# Security

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private vulnerability reporting on
https://github.com/kobima6813/lockcast (Security → Report a vulnerability), with a description and, if you can, a
minimal reproduction. Other questions: GitHub Issues and Discussions. No personal email. You will get an answer
within a few working days. We will credit you if you want.

## What lockcast touches, and what it never does

**`lockcast profile`** connects to production or a replica. It runs catalog and statistics queries only, in a
read-only session (`default_transaction_read_only = on`): table sizes, `pg_stats` per column, settings, extensions,
enums, and the schema from `pg_dump --schema-only`. The host-speed benchmark is a CPU `SELECT` in a `READ ONLY`
transaction. By default it does **not** run `DROP`, `CREATE TEMP TABLE`, `VACUUM`, or `UPDATE`. It reads **no table
rows**. Value samples that Postgres already keeps in `pg_stats` (most
common values, histogram bounds) are kept for numeric, date, boolean and enum columns and low-cardinality text, and
dropped for JSON and for columns whose names look sensitive (`email`, `name`, `phone`, `token`, `secret`, `passw`, `card`, `note`, `comment`, `body` and similar patterns; the
list is `_PII` in `src/lockcast/profile.py`) and for text columns with more than 200 distinct values or an average
width above 40 bytes. `--redact all` drops every value sample. `--temp-table-probes` (off by default) additionally
creates session-local `pg_temp` tables on that same server to time a sequential scan and an `UPDATE`; every
`DROP` / `VACUUM` / `UPDATE` is qualified `pg_temp.<name>` so a permanent table of the same name is never touched.
That flag needs a writable session and is not for a replica. The profile is one JSON file; read it before you
commit it.

**`lockcast check`** runs in CI against a **scratch Postgres** you give it with `--twin-dsn`, never against production.
It creates and drops databases whose names start with `--prefix`. Give it a server that holds nothing else you care
about. The twin holds synthetic rows generated from the profile's statistics. Host-speed probes on the twin use
`pg_temp` tables (`DROP TABLE IF EXISTS pg_temp.…`, `VACUUM pg_temp.…`, `UPDATE pg_temp.…`).

**`--probe-dsn`** (optional) is a read-only production DSN. With it lockcast runs a duplicate check before a `UNIQUE`
build and re-measures the CPU speed ratio at check time. The probes use `READ ONLY` transactions, a 100 ms
`lock_timeout` and a capped `statement_timeout`; the speed probe is `SELECT sum(hashint8(i)) FROM generate_series(...)`
and touches no table. Do not give a DSN with write access.

lockcast sends nothing to any server of ours. There is no telemetry and no account. The Team license check is done
offline against a signed key (see [docs/LICENSING.md](docs/LICENSING.md)).

## What to do on your side

- Use a role with only the `pg_monitor`-style read permissions the profile needs, not a superuser.
- Treat the profile file as internal. It contains table and column names, sizes and some value samples.
- Run `check` only on a throwaway Postgres in CI. Do not point `--twin-dsn` at a shared database.
- Review the GitHub Action's permissions: it needs `contents: read` and `pull-requests: write` (to comment).

## Known limits

- The scratch server needs permission to create databases and, for some checks, extensions that production has.
- A malicious migration file runs on the scratch server, with the privileges of the twin role. Do not run migrations from
  forks of untrusted contributors against a scratch server that holds secrets (the usual rule for CI).
