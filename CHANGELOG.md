# Changelog

All notable changes. Dates are from the development history.

## Unreleased

## 0.11.5 (2026-12-19)

- **Safety:** `lockcast profile` is read-only by default. It no longer opens a writable session to `DROP TABLE`, `CREATE TEMP TABLE`, `VACUUM`, or `UPDATE` on production. The host-speed sample is a CPU `SELECT` in a `READ ONLY` transaction (`default_transaction_read_only = on`). Sequential-scan and update probes still run on the twin host. `--temp-table-probes` opts in to those probes on production; it is off by default and needs a writable session.
- **Safety:** temp-table probes never issue unqualified `DROP TABLE`. `DROP`, `VACUUM`, `UPDATE`, and `SELECT` of the bench tables are qualified `pg_temp.lockcast_bench_seq` / `pg_temp.lockcast_bench_upd`, so a permanent table of the same name is not resolved through `search_path` and dropped. In 0.11.4, `run_probes` used unqualified `DROP TABLE IF EXISTS lockcast_bench_seq` (and `_upd`) before `CREATE TEMP TABLE`; on the first iteration `pg_temp` did not yet hold that name, so Postgres could drop a real user table if the role had `DROP` privilege.
- Forecasts still work when the profile has no `seq` / `upd` timings: `speed_factor` uses the probes both sides measured (CPU by default), and scan / lag / no-twin estimates keep their existing fallbacks when `host_benchmark.seq` is absent.
- Docs, CLI help, and `SECURITY.md` now describe what `profile` runs on production versus the twin.

## 0.11.4 (2026-12-12)

- Fix: the safe rewrite no longer emits SQL that Postgres rejects on partitioned tables. `CREATE INDEX` / `DROP INDEX` on a partitioned parent were turned into `CONCURRENTLY` ("cannot create index on partitioned table ... concurrently"), a `UNIQUE` / `PRIMARY KEY` on one into a concurrent index plus `USING INDEX`, and a foreign key on one into `NOT VALID` + `VALIDATE` ("cannot add NOT VALID foreign key on partitioned table"). These are now left as written, with a manual note describing the per-partition procedure.
- Tests: two integration tests that failed intermittently on shared CI runners measure robustly. The index-build forecast test takes the median of three forecasts and of three real builds and also checks the forecast's own range. The batched-backfill test requires the rewrite to be equivalent and to cut the longest stall at least 5x, and requires the absolute 50 ms budget only when the engine reports "verified".

## 0.11.3 (2026-12-11)

- Fix: the safe-rewrite SQL (and `lockcast tune`'s apply plan) no longer drops indexes by name before a concurrent build. The old `DROP INDEX CONCURRENTLY IF EXISTS <name>` and `<name>_ccnew` lines could drop a valid index that an earlier run had already built when the file was run again. The build is now `CREATE INDEX CONCURRENTLY IF NOT EXISTS`, so a rerun keeps an index that exists, followed by a guard that stops with a clear error if that index is INVALID after a failed build. Failure cleanup is a separate, commented-out section at the end of the file: a query that returns `DROP INDEX CONCURRENTLY` only for an index on the named table that Postgres marks invalid (`pg_index.indisvalid = false`) and that no running build is still creating. `REINDEX ... CONCURRENTLY` rewrites get the same cleanup for `_ccnew` leftovers, selected by invalidity as well as the suffix.
- GitHub Action: install lockcast from PyPI (`version`, default the latest release) instead of the action's own tree. Search the usual migration directories, and accept path globs. Write the Markdown report to the job summary as well as one updated pull request comment. Mask an optional Team license key and do not print it. A workflow runs the action on a sample migration.

## 0.11.2 (2026-12-05)

- README: drop a broken link to `bench/queue/`, which is not in this repository. The lock-queue forecast table stays; the traffic scripts and raw result files are not shipped here.
- Integration test for a write-blocking index build: use the engine's default of 3 repeats (the helper used 2, which made the line fit noisier than a real run). Accept a scaling label of `unstable` as well as `linear` when the verdict and the 3× range still hold — on short, noisy twins the model already widens the range and uses the slowest size; that is not a product failure.

## 0.11.1 (2026-12-05)

- License-key error and renewal messages now point at the README pricing section (`#pricing`); the old `#team-license` anchor did not exist.
- Licensing structure: the Team (paid) code moved to `src/lockcast/team/`, under the commercial license (SPDX `LicenseRef-lockcast-commercial`, `LICENSE` file in the folder); the rest stays MIT. Moved: the SARIF and HTML report renderers (`report/sarif.py`, `report/html.py` to `team/sarif.py`, `team/html.py`), the lock-holder sampling of `profile --watch` (`profile.watch` to `team/watch.py`), and the `fix` and `plan` commands (`team/commands.py`). Behavior is unchanged: the free core never imports the Team package, Team features still need the offline license key, and a lapsed key never affects `check`. Package metadata now reads `MIT AND LicenseRef-lockcast-commercial` and ships both license texts. These moves are after 0.11.0; 0.11.0 and earlier were published entirely under MIT and stay MIT as released.
- Commercial license is in force as of 2026-12-05, governed by the laws of the State of Israel, with exclusive jurisdiction in the courts of Tel Aviv-Yafo. Licensor postal address is Israel; contact k2nmozgori@gmail.com.
- Commercial license names Polar Software, Inc. (Polar, https://polar.sh) as merchant of record. Team and Founders subscriptions are purchased through Polar checkout; a license key is delivered on purchase. The $299 one-time audit is sold separately — contact k2nmozgori@gmail.com.
- Checkout links: Team $149/month and Founders $99/month via Polar (merchant of record); a license key is delivered on purchase. The $299 one-time audit is sold separately — contact k2nmozgori@gmail.com.

## 0.11.0 (2026-12-04) - public release candidate

- Release version. The forecast model is the Part D model from 0.10.6 (unique-order stays experimental and off).
- Verdict equivalence, frozen 0.10.6 vs this tree: Part A 54/54, Part D 87/87 (fast 65 + heavy 22), ORM 36, Part C 4 of 70.
- License signing public key embedded in `src/lockcast/license_pubkey.txt` (was `UNSET`). The private key is not in the repository.
- Seller name Yackov Mozgori. Pricing: Team $149/month, Founders $99/month, Audit $299. Purchase link is a placeholder ("coming soon — open an issue to join the founders list"). Contact is GitHub Issues and Discussions.
- Postgres 18.7: integration suite 37 passed; A/D sample 9/9 same verdicts as PG 17.

## 0.10.6 (2026-12-03) - first candidate for a public release

- **Fix:** twin integrity. `enc()` in the synthesizer cast long unique strings to `numeric(40,0)` and overflowed, so some
  twins came out empty and the forecast was too low. A new twin-integrity gate returns `unverified` instead of a verdict
  when a touched table or a foreign-key parent holds less than 98% of the intended rows.
- Rehearsal budget scaled by the size of the touched tables (F2); no model override above 10x growth (F3); a strict
  secondary verdict (F4).
- **Result:** preregistered Part D, 87 migrations from 12 open-source projects. See [docs/BENCHMARK.md](docs/BENCHMARK.md).
- README rewritten around Part D; the earlier 88-case benchmark moved to `docs/archive/`; the 98% figure from Part A is
  withdrawn (inflated by the empty-twin bug).
- `pyproject.toml` version aligned with the code (was 0.10.5).
- **Fixes found while preparing the release**:
  the package did not import on Python 3.10/3.11 and every twin check crashed on Python 3.12 and older; no-twin mode
  under-estimated index builds, called syntax errors SAFE, and missed tables written in capitals; a usage error exited 2
  (= "migration fails"), now 3; SIGTERM left scratch databases on the twin server, now cleaned up; concurrent runs on
  one twin server broke each other; partitioned tables were loaded twice into the twin; files after a failing file were
  reported SAFE; UTF-8 BOM, NUL bytes and unterminated strings are handled; the GitHub Action handles multi-line `files`, a failed base fetch,
  renamed files and a failing comment step.
- **The forecast model is the one that passed Part D.** A change that made the twin's unique text keys follow production's
  order (it raised unique-index forecasts by about 10% to 25%) was tried during release preparation and **removed from
  the default path**: it was never validated against Part D and it flagged safe cases that the validated model did not.
  It stays behind `--experimental-unique-order` (or `LOCKCAST_EXPERIMENTAL_UNIQUE_ORDER=1`), off by default, unvalidated.
  Verdict equivalence with the frozen Part D build was re-checked: see docs/BENCHMARK.md.
- New: `lockcast cleanup` and automatic reaping of scratch databases left behind by a `kill -9`, a crash or a lost CI
  runner. Every twin and working copy carries an owner mark (host, pid, process start time); `check` drops, on its own,
  only those whose owner is dead on this host (or older than 24 h from another host). Kept twins (`--keep-twin`) and
  databases without a mark are never removed unless you pass `--kept` / `--unmarked` to `cleanup --yes`.
- Ctrl-C and SIGTERM during `lockcast profile` (pg_dump) leave no partial profile file; Ctrl-C exits 130.
- The GitHub Action was run for real with `act` and Docker (5 scenarios). Found and fixed: a
  misleading warning when the runner has no `gh`.
- A non-superuser `CREATEDB` role failed the whole check on Postgres 17+: `CHECKPOINT` now needs `pg_checkpoint`,
  and the error was mis-explained as "needs CREATEDB". The checkpoint is skipped when the role cannot run it.
- `lockcast profile` on a `SQL_ASCII` database crashed (`TypeError: cannot use a string pattern on a bytes-like object`
  and table keys like `b'public'.b'orders'`). Catalog bytes are now decoded.
- CLI: `--repeats 0`, `--twin-fraction 0` and `--twin-max-size 0` were treated as "not set" and silently became the
  defaults (3, 2%, 2 GB). They now error (exit 3). A config file whose `[tables]` is not a table also errors. Help and
  the README now say the default twin cap is 2% (it already was, since v10); the example `.lockcast.toml` no longer
  pastes `speed_factor = 1.0` (that would disable the measured speed ratio).

- A dropped connection to the twin mid-check (network cut, server restart) was reported as verdict FAILS (exit 2,
  "the migration will not complete"). It is now a tool error (exit 3) with a plain message. Scratch databases may
  remain if `--twin-dsn` itself is unreachable; `lockcast cleanup` on a live DSN drops them.
- `explain_error` for a full disk on the twin is a plain hint (free space or lower `--twin-max-size`); filling the
  filesystem can also stop Postgres itself.
- `CREATE DATABASE ... TEMPLATE` failed through pgbouncer ("template database is still in use") because the pool kept
  a server session after the client closed. Before cloning, lockcast now terminates backends on the template (scratch
  `lockcast_*` databases only). Session and transaction pooling then both completed a check with exit 0.

- New: offline license key check for Team features (`lockcast license`), warning when the live probe and the profile
  benchmark disagree about production speed, warning when the twin server looks like production.

## 0.10.0 to 0.10.5 (2026-11-28 to 2026-12-02)

0.10.0: duplicate-key probe before unique builds, a speed factor measured at check time with a read-only CPU probe
(`--probe-dsn`), exact `pg_sleep` timing, twin budget 0.02, a DML factor, a full-size re-measure near the budget line.
0.10.1 to 0.10.2: drop disturbed twin repeats; a pace probe around every timed twin run. 0.10.4: stall of a paused
loop is per-batch work. 0.10.5: raw-seconds clock, pricing and identity model fixes.

## Earlier

0.1.0 to 0.9.0 (2026-11-26 to 2026-11-27): the first twin-based forecaster and, per release, calibration and model
changes, each frozen and evaluated before use. History is in the git log (125 commits at the time of writing).
