# Example reports

Real output of `lockcast check` on cases from the benchmark corpus (`bench/cases/`), with the
profile of the benchmark's 9.2 GB database and a scratch server on the same machine.

| Files | Case | What it shows |
|---|---|---|
| `backfill_in_transaction.*` | `addcol_then_backfill_users_tx.sql` | a lock taken by a catalog-only `ADD COLUMN` and held through the backfill in the same transaction; the batched rewrite. Measured on the full database: 17.0 s; this run forecast 24.1 s, outside its range |
| `unique_orders.*` | `unique_orders.sql` | `ADD CONSTRAINT ... UNIQUE` on 20 million rows; the concurrent-index rewrite. Measured on the full database: 31.5 s; this run forecast 18.4 s, outside its range (one of the weaker cases) |
| `queue_behind_traffic.*` | `addcol_null_orders.sql` | a 1 ms lock that would wait 2.4 s behind running transactions, forecast from `profile --watch` under emulated traffic (`bench/queue/traffic.py`) |
| `shop.watch.profile.json` | | the profile used for the queue example, with 60 s of lock-holder samples |

`.txt` is the terminal output, `.md` the pull request comment, `.html` the standalone page, `.json`
and `.sarif` the machine-readable reports.

`ci/create_index_orders.sql` is the migration the GitHub Action self-test checks. It is not one of the benchmark reports above.
