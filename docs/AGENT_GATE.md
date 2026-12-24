# Checking a PostgreSQL migration proposed by an agent

The two free entry points share one decision function. An agent can call
`check_migration` over MCP stdio. A deployment job can run `lockcast gate` once
on the exact SQL bytes it holds. Both interfaces require the operator's trusted
profile and a scratch server. They have no production execution tool.

For a complete local comparison, start with [the Hebrew quick start](START_HERE_HE.md)
or run [the demo](../repro/agent_demo.py) from the repository root.

## Installation and demonstration

Use Python 3.10 or later in a virtual environment. Use a non-root account for
`initdb`. Set `PGBIN` to a directory containing `initdb`, `postgres`, `pg_ctl` and
`pg_dump` if these tools are missing from PATH. The demo needs no existing database.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[agent,test]' pyyaml
python repro/agent_demo.py
```

The same fixed request, “Clear all orders from the shop”, produces the same SQL
in both trials. The scripted agent eliminates model variability and API costs.
Two identical demo databases start with 2,000 generated orders each. One client
executes the deletion directly. The other checks it over a real MCP stdio
session against a separate scratch cluster. Its caller has the only write
connection in that path and checks the response and SQL digest. The demo
asserts 0 versus 2,000 surviving orders, a rehearsed different first step and
an allowed nullable column. A failed assertion exits nonzero. Temporary clusters
use loopback, disposable credentials and private directories. No caller DSN is used.

## Operator setup for an existing application

1. On a trusted host, collect a recent profile with `pg_dump` matching the
   source major version or newer. The profile includes schema SQL. Protect
   it as both confidential and executable input. Keep it outside the
   agent's write access.
2. Set up a dedicated, disposable scratch PostgreSQL server of the same major
   version. Use an isolated non-superuser role with CREATEDB and any required
   extensions preinstalled. Keep other workloads, production access, sensitive
   files and outbound network access away from that server. Set resource limits.
3. Launch the MCP server under operator control or run the gate inside a
   trusted deployment job. Keep DSNs and authentication out of SQL arguments,
   prompts and committed configuration. A protected libpq passfile can supply
   credentials. Never set the scratch DSN to a production host.

For example, with the relevant variables supplied by the operator, run this
on the profiling host.

```sh
lockcast profile --redact all -o shop.profile.json
```

This reads `LOCKCAST_PROD_DSN`. Store the trusted profile on the checker host.

### Deployment defaults in this guide

Configure the independent operator host with two protected libpq services.
`shop_observer` points to the deployment target with a read-only profile role.
`shop_twin` points to a different disposable PostgreSQL server with CREATEDB.
Keep passwords in a protected passfile on that host. Every deployment example
below requires a live comparison. Missing or empty configuration, an unreachable
observer or a failed dump blocks approval. A process launched without either
the requirement or an observer still permits offline trials. Those results
carry no assurance that the profile is current. Reject them in deployment.
Only the trusted job may execute SQL or change checker configuration.

```sh
export LOCKCAST_PROFILE="$PWD/shop.profile.json"
export LOCKCAST_SCHEMA_DSN='service=shop_observer'
export LOCKCAST_TWIN_DSN='service=shop_twin'
printf '%s\n' 'DELETE FROM orders;' | lockcast gate --require-schema-check --budget 1s
printf '%s\n' 'ALTER TABLE orders ADD COLUMN note text;' | lockcast gate --require-schema-check --budget 1s
lockcast mcp --require-schema-check --budget 1s
```

The first pipeline should exit 1 on a profiled orders table. The last command
waits for a protocol client on stdin. Both commands accept operator flags
`--profile`, `--twin-dsn`, `--budget` and `--tx auto|file|statement`.
Use `--tx` to match the actual deployer. Auto uses a file transaction unless
a statement requires running on its own. With no budget, the existing
traffic-relative limits apply. The gate uses the upper forecast bound plus
the configured queue estimate. It ignores repository TOML, production probes
and `check --fail-on`. There is no no-twin fallback.

### Live schema check

A profile records the schema at collection time. An INSERT that was harmless
then might now fire a trigger. Run `python repro/schema_drift.py` to see an
unchanged MCP request tested before and after a trigger is added. The program
uses isolated local databases, a restricted observer and a separate scratch server.

For real deployments, enable verification in an operator-owned process that
the agent cannot reconfigure. Use an observer on the actual deployment target
with the same visibility as the collector, USAGE on schemas and SELECT for
pg_dump locks. Use a read-only role, a fixed endpoint and the same trusted
pg_dump build. Keep credentials in a private passfile. An operator-managed
libpq service called shop_observer could be used like this.

```sh
export LOCKCAST_SCHEMA_DSN='service=shop_observer'
printf '%s\n' 'ALTER TABLE orders ADD COLUMN tags text[];' | lockcast gate --require-schema-check --budget 1s
lockcast mcp --require-schema-check --budget 1s
```

Both commands also accept `--schema-dsn` and `--pg-dump`. Never put secrets
on the command line or in the agent's client configuration. Inline
`sslpassword` is rejected. Store it in the protected service file if needed.
The MCP tool cannot supply connection settings, paths or an approval override.

- With no source and no requirement, an offline allow remains possible.
  The message gives the profile timestamp and warns about missing verification.
  Setting a source always requires success, even if the configured value is
  blank. Require verification explicitly to guard against a missing variable.
- Before rehearsal and again before approval or returning executable advice,
  the checker reads the database name and major version, exports a read-only
  snapshot and compares both schema-only dump sections against the profile.
  Each check uses a fresh snapshot. Only the paired random pg_dump guards in
  the outer dump frame are normalized. There is no per-session positive cache.
  A change or unavailable comparison blocks the decision and suppresses SQL
  advice. A preflight rejection can skip the live connection.
- This checks what the profile captures. It does not compare row contents,
  statistics, grants, ownership, extensions' internal code or server settings.
  Pin the intended server and search path. Two installations can have the
  same name and DDL. Tool version or formatting differences may conservatively
  block. Inspect changes, rebuild the profile with the matching tool and
  restart the MCP process to load the new profile.
- These snapshots do not lock the deployment path. Coordinate DDL from the
  final check through execution to close the race after the last snapshot.
  A read-only observer still needs protection from the agent.

### Connecting a client

Use this configuration on the operator-controlled host. Configure the two
service names and a private passfile there. Keep the agent away from
credentials, execution privileges and control of the host. Missing observer
configuration must fail closed. A client running under agent control is
advisory even when configured to request verification.

```json
{
  "mcpServers": {
    "lockcast": {
      "command": "/opt/lockcast/.venv/bin/lockcast",
      "args": [
        "mcp",
        "--profile",
        "/srv/lockcast/shop.profile.json",
        "--require-schema-check",
        "--budget",
        "1s"
      ],
      "env": {
        "LOCKCAST_SCHEMA_DSN": "service=shop_observer",
        "LOCKCAST_TWIN_DSN": "service=shop_twin"
      }
    }
  }
}
```

The advertised tool takes exactly one argument. The SDK returns structured
content and text. A policy block is a successful tool call, so checking only
`isError` would be unsafe.

```json
{"name":"check_migration","arguments":{"sql":"DELETE FROM orders;"}}
```

An agent with this tool enabled can use the following instruction.

> Submit the complete proposed PostgreSQL SQL to check_migration before any
> deployment. Stop on a block, missing decision, timeout or error. Explain
> the affected objects and estimates. Show the user the alternative, the
> meaning of its status and how it changes the effect. Never apply a
> suggestion automatically. Resubmit any edited SQL for a new decision.

## Evidence and enforcement

| Field | Meaning |
|---|---|
| `decision` | `allow` only after a measured, safe, complete report free of blocking warnings. All other outcomes block. |
| `verdict` | `safe`, `borderline`, `unverified`, `dangerous`, `fails` or `error`. A caller must reject missing or unknown values. |
| `rehearsal` | `not-run` for preflight rejection, `failed` for a migration error, `incomplete` for missing evidence or a tool failure, `measured` for a completed run. |
| `sql_sha256` | Digest of the submitted UTF-8 SQL, including trailing newlines. May be absent on errors. |
| `lock_verdict`, `stalls` | Verdict before data review and estimated lock episodes, including budget, point, upper bound and sampled queue wait when available. |
| `risks` | Category, code, statement number, line, target, reason and advice. `estimated_rows` is a profile estimate or null. |
| `alternative` | Separate step or equivalent lock rewrite, when available. Rejected or unmeasured steps carry no executable SQL in agent responses. |
| `profile_created_at` | Timestamp from the trusted profile, or null if unknown. |
| `schema_check` | `status` is `verified`, `changed`, `unavailable`, `skipped` or `not-configured`. Includes `verified`, `required`, latest attempt start time `checked_at` and a human-readable `message`. |
| `reason_code` | `schema-changed` or `schema-unavailable` on failed live checks. `unsupported-sql` for an unsupported form, unknown target or unmodeled append. This is a coverage decision. Check the risks separately. |
| `next_step` | Guidance for the caller. No response changes any production database. |

For a hard gate, **the deployment job must be the only writer**. Keep the agent
away from database credentials, SQL shells, alternate tools, job configuration,
control of the checker and its code, and any ability to forge a job result.
A client-side prompt or user-controlled MCP process alone is advisory.

A trusted job should hold immutable SQL bytes, invoke the checker directly
and reject nonzero exits, protocol errors and missing or malformed decisions.
Require `decision == "allow"`, `verdict == "safe"`, `rehearsal == "measured"`
plus `schema_check.verified == true` and a matching SHA-256 digest. Run exactly those bytes with the same target,
transaction semantics and search path. Recheck after any change or profile
drift. The digest detects substitution when checked against the job's own input.
It carries no authentication or authorization. The demo illustrates the local
decision point. This project does not install a production broker, hooks, role
grants or database firewall.

## What the checks mean

### Coverage of the agent interface

Submit raw UTF-8 up to 128 KiB and 32 statements. No ORM extraction, psql
directives, Up/Down skipping or transaction comment overrides apply. Empty
input, unsupported forms and unknown existing tables stop before execution.
Use explicit schema names. Unqualified tables are resolved as public by the
reviewer. The reserved backfill marker `_lc_step` is rejected. Admission to
a twin never guarantees an allow decision.

| Operation | Eligible for rehearsal | Examples that stop before rehearsal |
|---|---|---|
| CREATE TABLE | Ordinary named permanent table with explicit columns, common built-ins, serial or identity. Following statements can reference it in the same request. | LIKE, CTAS, IF NOT EXISTS, temporary tables, inheritance |
| INSERT | Literal VALUES rows or DEFAULT VALUES. Existing targets must also pass the implicit-effects check. | INSERT SELECT, conflict actions, RETURNING, arbitrary expressions |
| SELECT | Explicit columns from one table, filters, simple aggregates, ordering and limits. Literal SELECT and count(*) also work. No row results are returned to the agent. | Wildcard projection, joins, SELECT INTO, row locking, nested SELECT |
| ALTER TABLE | Simple column changes and defaults, UNIQUE, primary keys, CHECK, validation and plain foreign keys with NO ACTION or RESTRICT | Unknown casts, custom calls, cascading or SET referential actions |
| COMMENT | A known table, column or table constraint | Database or server objects |
| Indexes | Plain lowercase B-tree names and keys, including concurrent builds | Expressions, predicate indexes or custom operators |
| Other changes | Simple locks, renames, DROP TABLE, TRUNCATE, DELETE and UPDATE can be measured. Destructive statements still block. | Opaque or privileged commands |

Plain new columns may use arrays of supported built-ins such as `text[]` and
`integer[]`. This allowance applies to declarations in ADD COLUMN and CREATE
TABLE. Array casts and arbitrary expressions remain outside this allowance.
ANALYZE and CREATE VIEW are unsupported in gate and MCP. Use trusted developer
review for maintenance operations and persistent query definitions.

A literal append can invoke an existing trigger or an expression in the
schema. The gate checks the trusted profile for triggers, rules, policies,
inheritance, some check expressions, defaults, generated columns, index
expressions and custom types. It errs towards review, even when an
expression would not run on a specific row. This is not a proof that all
schema code is harmless. Protect the search path, profile and server.

### Partition and generated-column coverage

A single plain projection, addition of a nullable column without a default,
or plain non-unique index can rehearse directly on supported partition trees.
For aggregate reads this population method requires live schema verification.
A partition test uses the partition key from the scratch catalog and generates
synthetic keys inside each individual leaf. List values are parsed as literals,
range keys are sampled inside their bounds, and PostgreSQL checks the hash
remainder for every candidate. No production rows are read. Matching row
counts do not imply that the keys, distribution or query selectivity are exact.

The directed generator handles one column and one level, including ordinary
integer hash keys, text and integer lists, and integer, date and timestamp
ranges. Expression keys, default partitions, foreign-key partition keys,
nested trees and other unsupported combinations use the previous conservative
path. A measured discrepancy, a constraint failure or a lock overrun still
blocks. Destructive operations are never made eligible by this optimization.

Stored computed columns (`GENERATED ALWAYS AS (...) STORED`) in CREATE TABLE
or ADD COLUMN, as well as ANALYZE and CREATE VIEW, remain unsupported by the
agent interface. The checker does not establish that arbitrary stored
expressions are safe to execute on all existing and future rows. Use trusted
developer review. An unsupported statement is a coverage limit.

Run `python repro/live_matrix.py --via both --partition all` for the guarded
configuration. The older `review_matrix.py` covers the existing offline path.

### Interpreting the evidence

- **Discovery versus measurement.** The initial discovery run includes tables
  outside the proposed change. The agent only excludes structured, unrelated
  partition-bound misses and attributable count warnings from that run.
  An unrelated hash family can also qualify when PostgreSQL routed every
  requested insert through its parent, all siblings were counted and the
  total matches exactly. Counts are never balanced across different parents. It follows direct references, observed locks and writes, partition
  families and parent keys. Missing rows in a relevant partition, an unknown
  warning, a measured-twin warning, or a server warning still blocks. A
  production-lookalike warning can occur on two different servers if a database
  has the same name and nearly the same size. Use a dedicated scratch server.
  Developer reports keep all seed diagnostics.
- **Application compatibility.** A direct rename of a table or column triggers
  `application-compatibility`. The agent blocks for human review even with
  short locks. Developer `check` issues a warning without changing a safe lock
  verdict. A quarantine rename suggested for DROP needs the same review.
  Renaming preserves stored values but may break old clients. Coordinate
  readers and writers and plan rollback before changing names.
- **Unique keys.** A short measured build may pass. A long blocking build,
  duplicate keys observed on the twin or contradictory statistics stop the
  proposal. The twin may synthesize keys to satisfy a proposed constraint.
  Its success cannot establish uniqueness on production. Planner estimates,
  especially with nulls, old statistics or compound keys, may miss duplicates
  or overstate the risk. The agent performs no live uniqueness probe.
- **Developer UPDATE policy.** In a single trusted file, ordinary assignments
  with a recognized column filter, including comparisons to literals, IN,
  BETWEEN and simple conjunctions, can give an `update-advisory` warning.
  Filters can still select every row. Check keys and recovery before deployment.
  First fills of unconditional new nullable columns can use literals, columns
  from the same row or simple expressions, including IS NULL and searched CASE. Partial fills and intervening
  COMMENT or ANALYZE are supported. A standalone COMMIT between ADD and fill
  gets a concurrency warning. Other writers may have populated these columns.
  Prefer one transaction. A completed explicit BEGIN/COMMIT before the fill,
  statement-mode fills, ambiguous targets, repeated fills, existing-column
  overwrites without a filter, hidden effects and complex statements keep the
  conservative policy. Other risks and lock overruns still block.
  `check --strict-updates` restores the conservative developer UPDATE policy,
  including its original atomic ADD plus literal fill exception. This is
  independent of the lock option `--strict`. No developer UPDATE exception
  applies to gate or MCP.
- **Empty tables.** An estimated zero rows may be stale. Concurrent writes are
  possible, and dropping the table removes an application dependency. DROP
  stays blocked regardless of the row estimate.
- **Opaque SQL.** The agent rejects procedural blocks, function definitions,
  calls, CTEs, arbitrary functions, extensions, COPY, session settings and
  transaction controls before execution. Trusted `check` supports broader SQL
  and may execute it with the scratch role's privileges. Only use that path
  with trusted code. Direct COPY and recognized cluster operations make
  developer checks return a static report for the entire batch. Both interfaces
  examine visible writes, including CTEs,
  SQL bodies and common PL/pgSQL statements and constant dynamic commands.
  Procedural findings are conditional. Defining a function does not itself
  invoke it. Unresolved programs always require review.
- **Loss.** Dropped tables, schemas, columns, truncation, cascades, destructive
  MERGE arms, DELETE and unrestricted UPDATE are independently blocking.
  All DELETE predicates trigger review, even constant false. Some common
  constant true predicates are recognized specifically. The agent also blocks filtered UPDATEs,
  upserts, unknown casts and unsupported commands.
  The checker compares known source and target type ranges, lengths, numeric
  capacity and time precision, and flags transforming USING expressions.
  A positive unexpected update or delete observed on the twin adds a finding.
  Sampling zero matching synthetic rows never clears a static finding.
- **Counts.** Whole-target estimates come from the original profile before
  any statement. They are neither cumulative nor a count of non-null values
  lost. Filters, joins, procedural paths, unrecognized tables and partitioned
  parents may have no estimate. Cascading child rows are excluded. Direct
  incoming `ON DELETE CASCADE` keys are reported when visible in the profile.
  No exact count of real victims or proof about every trigger, overload,
  dynamic expression, application reader or production value follows.
- **Different intent.** For one eligible statement with one proposed change,
  the original stays blocked. A table or column can be renamed for quarantine
  after retiring callers. DELETE or TRUNCATE can start with a nullable retirement
  marker. UPDATE can start with a read-only full-table count. A narrowing
  conversion can start with a new nullable sibling. None of these performs
  the intended destructive operation. The caller must plan reader changes,
  bounded writes, validation and recovery separately.
- **Evidence for a step.** `equivalent: false` and `status: rehearsed` mean that
  the different step ran on fresh clones, passed the same budget and integrity
  checks, and matched the starting target's row count and per-column digests for
  existing columns on the largest synthetic twin. A rename is mapped back for
  this comparison. The digests are aggregate checks, insensitive to ordering
  and some rearrangements. They do not establish equivalence to deletion,
  application correctness or correctness on production. A conflict, failed
  check or inadequate evidence produces `rejected` or `not-run`. Multi-statement
  files receive per-statement guidance without a combined replacement.
- **Lock rewrite.** For an eligible over-budget plain index the agent can return
  `equivalent: true` and `status: verified` only after the existing schema and
  data comparisons and timing check on synthetic data. The generated deployment
  script can contain guards outside the narrow agent language. Have the
  operator review that script separately on a trusted twin, or submit a
  simpler concurrent index proposal. A long wait with no supported rewrite
  still blocks with guidance.
- **Operational limits.** Synthetic distributions can miss real values and
  correlations. Timing is affected by server load, profile age and host speed.
  Checks can take minutes. Use timeouts that fail closed. The operator must
  protect and isolate the scratch server even for the restricted interface.
  There is no automatic rollback, approved-delete bypass or production apply.
  Offline mode can still approve a stale profile. Real third-party MCP
  clients, Windows and macOS have not been tested with this interface.
