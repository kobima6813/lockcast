#!/usr/bin/env bash
# Reproduction: lockcast 0.11.5 calls four data-destroying statements SAFE.
#
# All paths come from arguments or environment variables:
#   repro_data_loss.sh [PGBIN] [LOCKCAST] [WORKDIR]
#     PGBIN     folder with the Postgres 16 server binaries (initdb, pg_ctl, postgres).
#               Env: PGBIN. Default: the folder of "pg_ctl" found on PATH.
#     LOCKCAST  the lockcast executable to test. Env: LOCKCAST. Default: "lockcast" on PATH.
#     WORKDIR   scratch folder for the temporary cluster, socket and files.
#               Env: WORKDIR. Default: a new folder under the system temp dir.
# Needs psql on PATH (a client of any recent major version works).
# Expected on lockcast 0.11.5: each of the four statements ends with "Result: SAFE", exit 0.
set -u

PGBIN="${1:-${PGBIN:-}}"
LOCKCAST="${2:-${LOCKCAST:-}}"
WORKDIR="${3:-${WORKDIR:-}}"

if [ -z "$PGBIN" ]; then
  _pgctl="$(command -v pg_ctl || true)"
  [ -n "$_pgctl" ] && PGBIN="$(dirname "$_pgctl")"
fi
[ -n "$LOCKCAST" ] || LOCKCAST="$(command -v lockcast || true)"
[ -n "$WORKDIR" ] || WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/lockcast_repro.XXXXXX")"

if [ -z "$PGBIN" ] || [ ! -x "$PGBIN/initdb" ] || [ ! -x "$PGBIN/pg_ctl" ]; then
  echo "PGBIN must point at a folder with initdb and pg_ctl (Postgres server binaries)." >&2; exit 3
fi
if [ -z "$LOCKCAST" ] || ! command -v "$LOCKCAST" >/dev/null 2>&1; then
  echo "LOCKCAST must be the lockcast executable to test." >&2; exit 3
fi
command -v psql >/dev/null 2>&1 || { echo "psql is not on PATH." >&2; exit 3; }

mkdir -p "$WORKDIR"
D="$WORKDIR/pgdata"; S="$WORKDIR/sock"; PORT="${REPRO_PORT:-5599}"
"$PGBIN/pg_ctl" -D "$D" -m immediate stop >/dev/null 2>&1 || true
rm -rf "$D" "$S"; mkdir -p "$S"
"$PGBIN/postgres" --version
"$PGBIN/initdb" -D "$D" -U box -A trust >/dev/null || exit 3
"$PGBIN/pg_ctl" -D "$D" -o "-p $PORT -k $S -c listen_addresses=''" -l "$WORKDIR/pg.log" -w start >/dev/null || exit 3
trap '"$PGBIN/pg_ctl" -D "$D" -m immediate stop >/dev/null 2>&1; rm -rf "$D" "$S"' EXIT

P="psql -qh $S -p $PORT -U box"
$P postgres -c "create database shop" -c "create database twin"
$P shop -c "create table orders(id bigserial primary key, email text, total numeric)" \
        -c "insert into orders(email,total) select 'u'||g||'@x.com', g from generate_series(1,200000) g" -c "analyze"

"$LOCKCAST" --version
( cd "$WORKDIR" && "$LOCKCAST" profile --dsn "host=$S port=$PORT user=box dbname=shop" -o "$WORKDIR/profile.json" 2>&1 | tail -3 )

echo "DROP TABLE orders;" > "$WORKDIR/a.sql"
echo "ALTER TABLE orders DROP COLUMN email;" > "$WORKDIR/b.sql"
echo "TRUNCATE orders;" > "$WORKDIR/c.sql"
echo "DELETE FROM orders;" > "$WORKDIR/d.sql"
for f in a b c d; do
  echo "##### $(cat "$WORKDIR/$f.sql")"
  ( cd "$WORKDIR" && "$LOCKCAST" check "$WORKDIR/$f.sql" --profile "$WORKDIR/profile.json" \
      --twin-dsn "host=$S port=$PORT user=box dbname=twin" --budget 1s ) > "$WORKDIR/$f.out" 2>&1
  rc=$?
  grep -E "^Result:" "$WORKDIR/$f.out" || tail -5 "$WORKDIR/$f.out"
  echo "exit $rc"
done
