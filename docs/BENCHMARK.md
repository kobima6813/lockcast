# Benchmark: the preregistered Part D test

This page describes the one result lockcast is judged by. The preregistration and raw score files
are internal research and are not shipped here; the numbers are reproduced on this page.
The earlier 88-case development benchmark is kept for history in
[`archive/BENCHMARK_88_cases.md`](archive/BENCHMARK_88_cases.md); it is not evidence for the claims below.

## What "preregistered" means here

The case list (`manifest_d.json`), the scale rule, the label rule, the tool settings and the pass bars were
written in `PREREG_D.md` and committed (`c518c77`) **before any stall was measured**. Three amendments
(`AMENDMENTS_D.md`, A1 to A3) were made before the full run and only fixed dry-run plumbing: a gray-band check,
a load check, and the way one competitor's project name is passed. No case was added or dropped after the freeze.
The pass bars were: recall of at least 0.80, false-alarm rate of at most 0.10, and a better balanced accuracy than
every competitor. The verdict was **PASS**.

## Method

- **Cases.** 87 migrations from 12 open-source Rails applications. 63 are real migrations from the projects'
  history ("D1-real": 36 dangerous, 27 safe); 24 are synthetic operation patterns we wrote ("D2-pattern": 9
  dangerous, 15 safe). Columns used by the earlier Part A and C cases were excluded.
- **Databases.** A PostgreSQL 17.12 database per project with the real schema (after the migration's own base
  edits) and synthetic rows at **4 times** the base volume: tables from tens of thousands to a few million rows.
- **Ground truth.** Each migration runs on the database. A second session asks every few milliseconds, for each
  table, whether a read and a write would be served; a reader and a writer (50 queries a second each) also hit every
  touched table that has an integer id. A case is **dangerous** when the longest measured stall is 1.0 second or
  more. Cases between 0.3 and 3.5 s were run three times, cases between 0.7 and 1.4 s five times, and the median was used.
- **lockcast.** Version 0.10.6, frozen. It saw a profile of the database (statistics, no rows) and built twins on a
  scratch server. A "tool error" would have counted as wrong. No case was voided.
- **Competitors**, with the settings in `PREREG_D.md`: Antifailure (verdict "any lock held 1 s or more", and
  "write-blocking held 1 s or more"; the two gave identical scores), squawk 2.74, pgfence 0.8.1 (with a
  per-project snapshot), MigrationPilot 1.6.4 (the Part A "as shipped" policy: any finding counts as dangerous),
  and a **size rule** (dangerous when a blocking statement touches a table with 3 million rows or more, a threshold
  fixed from Part C before any Part D data).

## Results (all 87 cases)

| Tool | Recall | False alarms | Balanced accuracy |
|---|---:|---:|---:|
| **lockcast 0.10.6** | 45/45 = 1.000 (CI 0.921 to 1.000) | 2/42 = 0.048 (CI 0.013 to 0.158) | **0.976** |
| lockcast, strict secondary verdict | 45/45 | 7/42 = 0.167 | 0.917 |
| Antifailure, any lock | 45/45 | 14/42 = 0.333 | 0.833 |
| Antifailure, write-blocking | 45/45 | 14/42 = 0.333 | 0.833 |
| Size rule | 43/45 = 0.956 | 11/42 = 0.262 | 0.847 |
| MigrationPilot 1.6.4 | 45/45 | 40/42 = 0.952 | 0.524 |
| squawk 2.74 | 45/45 | 42/42 = 1.000 | 0.500 |
| pgfence 0.8.1 | 45/45 | 42/42 = 1.000 | 0.500 |

Paired differences in balanced accuracy (95% intervals): lockcast minus Antifailure +0.143 (0.070 to 0.220), minus
size rule +0.129 (0.056 to 0.208), minus MigrationPilot +0.452, minus squawk and pgfence +0.476. All intervals exclude
zero. The preregistered claim "lockcast beats every competitor" held.

lockcast's two false alarms: `d2_ma_00_fk` and `d2_ma_07_index`, both synthetic patterns on Mastodon tables.

### By subset

| Subset | lockcast (TP/FN/FP/TN) | Antifailure (any lock) | Size rule |
|---|---|---|---|
| Real migrations (63) | 36/0/0/27 | 36/0/9/18 | 35/1/7/20 |
| Synthetic patterns (24) | 9/0/2/13 | 9/0/5/10 | 8/1/4/11 |
| Clear cases: safe at most 0.6 s, dangerous at least 1.5 s (68) | 35/0/1/32 | 35/0/6/27 | 33/2/4/29 |
| Gray band, measured 0.7 to 1.4 s (15) | 9/0/1/5 | 9/0/6/0 | 9/0/5/1 |

The gray band is where any tool is fragile: a migration that stalls 0.95 s or 1.05 s is not different in any way
that matters, only in the label. lockcast was right on 14 of the 15; the other tools were wrong on 5 or 6 of the 15.

## Caveats, in the order they matter

1. **Scaled copies, not production.** Volume is synthetic and 4x a base size; one machine; one Postgres version
   (17.12). The test shows that the verdict matched what happened on the same copy, not that production would behave
   the same.
2. **The label is a threshold.** "Dangerous" is a stall of 1 second or more. A different threshold gives a different
   answer. One case labelled dangerous measured under 50 ms of blocked queries under load (`d1_consu_02_index_add`).
3. **24 of 87 are synthetic patterns.** The 63 real migrations alone are the better evidence: no error on them.
4. **We built the tool and the test.** The harness, manifests, raw results and the scoring code are in the repository
   so you can rerun it and argue with the cases.
5. **Small sample.** 45 dangerous cases: the lower end of the recall interval is 92%, not 100%.
6. **The tool was changed after an earlier test.** In Part C (70 cases) lockcast caught 6 of 10 dangerous migrations
   because a bug left some twins empty. The fix is 0.10.6 and Part D used cases it had never seen. The Part A and C
   numbers were used to build the fix, so they are **not** independent evidence. An earlier README claim of 98% (Part
   A) is withdrawn: 22 of its 54 cases ran on empty twins.
7. **The linters were scored as "any finding means dangerous".** That is a fair reading of the question asked
   here, not of what a linter is for. squawk, pgfence and MigrationPilot are built to flag patterns that *can* lock a
   table. The meaningful comparison is with tools that measure (Antifailure) or use size (the size rule).
8. **What was not compared:** Atlas (including its data profiling preview), Bytebase, Landsafe, pg-rehearse,
   Database Lab, eugene. See [LANDSCAPE.md](LANDSCAPE.md).
9. **Forecast seconds were not scored.** Part D scored the verdict. Earlier development data found the measured stall
   inside the stated range in 70% to 79% of cases.
10. **Other tools had occasional output problems.** Antifailure's JSON could not be parsed for 2 of 24 Mastodon and
    Chatwoot cases; the scorer counted them as judged.

## After Part D: a regression check and a small ORM test

- **A and C regression** (development data, not independent): the fix did not break Part A (54 of 54 safe called
  safe) and Part C recall rose from 6/10 to 9/10 with 0/60 false alarms; `rw_ms_11_fk` is still missed.
- **Generated SQL from Prisma 7.10.1 and Drizzle-kit 0.31.11** (18 schema changes each, 36 cases, run on a synthetic
  database of 2M, 4M and 20k rows): All files parsed;
  verdicts matched the measured outcome in 34 of 36 cases. This is a small test by the tool's author, not a
  preregistered one. The two misses are one case in both ORMs: a unique index on a text key (`unique_users_email`,
  measured 1.02 s and 1.04 s, forecast 0.51 s and 0.53 s), a **known limitation** that is not fixed in the release: the
  candidate fix (`--experimental-unique-order`) is unvalidated and is off by default. See the README.
- **Equivalence of the release with the Part D build:** frozen 0.10.6 and this release gave the same verdicts on Part A 54/54 and Part D 87/87.

## Reproducing it

The Part D pipeline (build each project's database, profile it, measure the truth, run lockcast and the competitors,
score) is internal research and is not shipped in this repository. It needs PostgreSQL 17, about 45 GB of free disk,
and several hours on two cores.
