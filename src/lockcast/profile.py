"""Read-only profile of a production database.

The profile is everything lockcast needs to build a twin later, in CI, with no connection
to production: schema DDL, per-table sizes, per-column planner statistics, the settings
that decide how DDL performs, and optionally a short sample of who holds locks for how long.

Nothing here reads a row of user data. Value samples that Postgres already keeps in
pg_stats (most common values, histogram bounds) are dropped for columns that look
sensitive, and can be dropped for all columns with ``redact="all"``.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import subprocess
import time
from collections import defaultdict

from psycopg.conninfo import conninfo_to_dict

from . import __version__
from .locks import RANK, conflicts
from .pgconn import connect, fetchall, scalar

PROFILE_FORMAT = 1

SETTINGS = [
    "maintenance_work_mem", "work_mem", "shared_buffers", "max_parallel_maintenance_workers",
    "max_parallel_workers", "max_worker_processes", "min_parallel_table_scan_size", "max_wal_size",
    "wal_level", "checkpoint_timeout", "block_size", "fsync", "synchronous_commit", "wal_compression",
    "lock_timeout", "statement_timeout", "default_statistics_target", "full_page_writes",
    "autovacuum", "effective_io_concurrency", "default_toast_compression", "effective_cache_size",
    # v7: planner cost constants (tune replays production's plan choices on the twin)
    "random_page_cost", "seq_page_cost", "cpu_tuple_cost", "cpu_index_tuple_cost", "cpu_operator_cost",
    "parallel_setup_cost", "parallel_tuple_cost", "min_parallel_index_scan_size", "jit", "jit_above_cost",
    "jit_inline_above_cost", "jit_optimize_above_cost",
]

_PII = re.compile(
    r"(e?mail|name|phone|mobile|addr|street|city|zip|postal|ssn|passport|token|secret|passw|pwd|card|iban|"
    r"account|birth|dob|salary|ip$|^ip_|session|cookie|api_?key|license|tax|vat|note|comment|message|body|"
    r"description|text$)",
    re.I,
)

_REL_SQL = """
SELECT c.oid::bigint, n.nspname, c.relname, c.relkind::text, c.reltuples::float8, c.relpages::bigint,
       pg_relation_size(c.oid)::bigint AS heap_bytes,
       CASE WHEN c.reltoastrelid <> 0 THEN pg_total_relation_size(c.reltoastrelid)::bigint ELSE 0 END AS toast_bytes,
       pg_indexes_size(c.oid)::bigint AS index_bytes,
       c.relispartition, c.relpersistence::text,
       (SELECT (pn.nspname || '.' || pc.relname) FROM pg_inherits h JOIN pg_class pc ON pc.oid = h.inhparent
          JOIN pg_namespace pn ON pn.oid = pc.relnamespace WHERE h.inhrelid = c.oid LIMIT 1) AS parent,
       coalesce(s.n_live_tup, -1)::bigint,
       pg_get_expr(c.relpartbound, c.oid) AS partbound
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid
WHERE c.relkind IN ('r', 'm', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname !~ '^pg_toast' AND n.nspname !~ '^pg_temp'
ORDER BY 2, 3
"""

_COL_SQL = """
SELECT a.attrelid::bigint, a.attnum, a.attname, format_type(a.atttypid, a.atttypmod), t.typname, t.typtype::text,
       t.typcategory::text, a.atttypmod, a.attnotnull, pg_get_expr(d.adbin, d.adrelid), a.attidentity::text,
       a.attgenerated::text,
       (SELECT bt.typname FROM pg_type bt WHERE bt.oid = t.typbasetype) AS basetype,
       (SELECT et.typname FROM pg_type et WHERE et.oid = t.typelem AND t.typcategory = 'A') AS elemtype,
       s.null_frac, s.avg_width, s.n_distinct, s.correlation,
       CASE WHEN t.typcategory <> 'A' THEN s.most_common_vals::text::text[] END,
       CASE WHEN t.typcategory <> 'A' THEN s.most_common_freqs END,
       CASE WHEN t.typcategory <> 'A' THEN s.histogram_bounds::text::text[] END,
       (SELECT (tn.nspname || '.' || t.typname) FROM pg_namespace tn WHERE tn.oid = t.typnamespace) AS typqual
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_type t ON t.oid = a.atttypid
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
LEFT JOIN pg_stats s ON s.schemaname = n.nspname AND s.tablename = c.relname AND s.attname = a.attname
          AND NOT s.inherited
WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'm', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_toast' AND n.nspname !~ '^pg_temp'
ORDER BY 1, 2
"""

_IDX_SQL = """
SELECT i.indrelid::bigint, ic.relname, pg_relation_size(i.indexrelid)::bigint, i.indisunique, i.indisprimary,
       i.indisvalid, pg_get_indexdef(i.indexrelid), am.amname,
       ARRAY(SELECT a.attname::text FROM unnest(i.indkey::int[]) WITH ORDINALITY k(attnum, ord)
             JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
             WHERE k.ord <= i.indnkeyatts ORDER BY k.ord),
       i.indpred IS NOT NULL, i.indexprs IS NOT NULL
FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_class tc ON tc.oid = i.indrelid
JOIN pg_namespace n ON n.oid = tc.relnamespace
JOIN pg_am am ON am.oid = ic.relam
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_toast' AND n.nspname !~ '^pg_temp'
ORDER BY 1, 2
"""

_CON_SQL = """
SELECT k.conrelid::bigint, k.conname, k.contype::text, k.convalidated, pg_get_constraintdef(k.oid),
       ARRAY(SELECT a.attname::text FROM unnest(k.conkey::int[]) WITH ORDINALITY x(attnum, ord)
             JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = x.attnum ORDER BY x.ord),
       (SELECT fn.nspname || '.' || fc.relname FROM pg_class fc JOIN pg_namespace fn ON fn.oid = fc.relnamespace
          WHERE fc.oid = k.confrelid),
       ARRAY(SELECT a.attname::text FROM unnest(k.confkey::int[]) WITH ORDINALITY x(attnum, ord)
             JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = x.attnum ORDER BY x.ord)
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE k.conrelid <> 0 AND n.nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY 1, 2
"""

_ENUM_SQL = """
SELECT n.nspname || '.' || t.typname, array_agg(e.enumlabel::text ORDER BY e.enumsortorder)
FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid JOIN pg_namespace n ON n.oid = t.typnamespace
GROUP BY 1
"""


def _shape(samples: list[str]) -> dict | None:
    """A value-free description of what the strings look like, kept when samples are dropped."""
    vals = [v for v in samples if v is not None]
    if not vals:
        return None
    lens = [len(v) for v in vals]
    out = {"min_len": min(lens), "max_len": max(lens)}
    if all(re.fullmatch(r"-?\d{1,18}", v) for v in vals):
        out["charset"] = "integer"
    elif all(re.fullmatch(r"-?\d+(\.\d+)?", v) for v in vals):
        out["charset"] = "numeric"
    elif all(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", v) for v in vals):
        out["charset"] = "uuid"
    elif all(re.fullmatch(r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?([+-]\d{2}(:?\d{2})?|Z)?)?", v) for v in vals):
        out["charset"] = "datetime"
    elif all(re.fullmatch(r"[0-9a-f]+", v) for v in vals):
        out["charset"] = "hex"
    elif all(v[:1] in "{[" for v in vals):
        out["charset"] = "json"
    else:
        out["charset"] = "text"
    sk = _skeleton(vals)
    if sk:
        out["skeleton"] = sk
    return out


_WORD = re.compile(r"[A-Za-z0-9]+")


def _tokens(v: str) -> list:
    """split into alnum words and single punctuation characters"""
    out, pos = [], 0
    for m in _WORD.finditer(v):
        out.extend(("p", ch) for ch in v[pos:m.start()])
        out.append(("w", m.group(0)))
        pos = m.end()
    out.extend(("p", ch) for ch in v[pos:])
    return out


def _skeleton(vals: list[str]) -> dict | None:
    """v6: a value-free structural template of the strings (e.g. word '@' word '.' word), so the twin can
    produce values with the same shape (CHECK / LIKE / regex constraints then behave as on production).
    Kept: punctuation, the character classes and mean length of each word, and words that are identical
    in >= 90% of the samples (structure such as 'SKU' or 'obj', not per-row data). Dropped: everything else."""
    if len(vals) < 5:
        return None
    sigs: dict[tuple, list] = {}
    for v in vals:
        toks = _tokens(v)
        if len(toks) > 12:
            return None
        sig = tuple(t[1] if t[0] == "p" else "w" for t in toks)
        sigs.setdefault(sig, []).append(toks)
    sig, group = max(sigs.items(), key=lambda kv: len(kv[1]))
    share = len(group) / len(vals)
    if share < 0.6:
        return None
    parts = []
    for j, s in enumerate(sig):
        if s != "w":
            parts.append({"lit": s})
            continue
        words = [g[j][1] for g in group]
        top = max(set(words), key=words.count)
        if words.count(top) >= 0.9 * len(words) and len(top) <= 16 and len(group) >= 5:
            parts.append({"lit": top})
            continue
        chars = "".join(words)
        alpha = ""
        if all(c in "0123456789abcdef" for c in chars) and any(c.isdigit() for c in chars) and any(c.isalpha() for c in chars):
            alpha = "0123456789abcdef"
        else:
            if any(c.isdigit() for c in chars):
                alpha += "0123456789"
            if any(c.islower() for c in chars):
                alpha += "abcdefghijklmnopqrstuvwxyz"
            if any(c.isupper() for c in chars):
                alpha += "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        # a literal alphabetic prefix shared by >= 90% of the words (e.g. 'user' in 'user123'), at most 8 chars
        pre = ""
        for k in range(1, 9):
            cand = [w[:k] for w in words if len(w) > k]
            if not cand:
                break
            t = max(set(cand), key=cand.count)
            if not t.isalpha() or cand.count(t) < 0.9 * len(words):
                break
            pre = t
        if pre:
            rest = "".join(w[len(pre):] for w in words if w.startswith(pre))
            if rest and all(c.isdigit() for c in rest):
                alpha = "0123456789"
        lens = [len(w) - len(pre) for w in words]
        parts.append({"alpha": alpha, "len": max(1, round(sum(lens) / len(lens))), "min": max(1, min(lens)), "max": max(lens), "prefix": pre})
    if all("lit" in x for x in parts):
        return None
    return {"parts": parts, "share": round(share, 3)}


def _thin(seq: list, keep: int) -> list:
    if seq is None or len(seq) <= keep:
        return seq
    step = (len(seq) - 1) / (keep - 1)
    return [seq[round(i * step)] for i in range(keep)]


def _as_text(value):
    """Catalog values from a SQL_ASCII (or other non-UTF8) database arrive as bytes under psycopg."""
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return value


def _decode_tree(obj):
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return _as_text(obj)
    if isinstance(obj, dict):
        return {_decode_tree(k): _decode_tree(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decode_tree(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_decode_tree(x) for x in obj)
    return obj


def _is_sensitive(col: dict, rows: float) -> bool:
    st = col["stats"]
    if _PII.search(_as_text(col["name"])):
        return True
    cat = col["category"]
    stringy = cat == "S" or col["typname"] in ("json", "jsonb", "bytea", "xml", "citext", "hstore")
    if not stringy:
        return False
    nd = st.get("n_distinct")
    if nd is None:
        return True
    distinct = -nd * max(rows, 1.0) if nd < 0 else nd
    if (st.get("avg_width") or 0) > 40:
        return True
    return distinct > 200


def _redact(col: dict, rows: float, mode: str) -> None:
    st = col["stats"]
    samples = (st.get("mcv") or []) + (st.get("hist") or [])
    drop = mode == "all" or (mode == "auto" and _is_sensitive(col, rows))
    if col["typtype"] == "e" or col["category"] == "B":
        drop = False if mode != "all" else True   # enum labels and booleans are schema, not data
    if drop:
        st["shape"] = _shape(samples)
        st["mcv"] = st["mcf"] = st["hist"] = None
        st["redacted"] = True
    else:
        if st.get("mcv") and len(st["mcv"]) > 25:
            st["mcv"], st["mcf"] = st["mcv"][:25], st["mcf"][:25]
        st["hist"] = _thin(st.get("hist"), 51)
        st["redacted"] = False


def json_shapes(conn, t: dict, col: str, max_rows: int = 20000, top: int = 4, max_keys: int = 20) -> dict | None:
    """v7: value-free shape of a JSON column: the most common top-level key sets, and per key its JSON type,
    mean value width and distinct share in a page sample. Keys are schema-like; no value is kept."""
    from .sqlsplit import quote_ident
    rel = f"{quote_ident(t['schema'])}.{quote_ident(t['name'])}"
    qc = quote_ident(col)
    pct = min(100.0, max(0.01, 100.0 * 4.0 * max_rows / max(float(t["rows"]), 1.0)))
    base = (f"WITH s AS (SELECT {qc}::jsonb AS v FROM {rel} TABLESAMPLE SYSTEM ({pct:.4f}) REPEATABLE (7) "
            f"WHERE {qc} IS NOT NULL LIMIT {max_rows}), "
            "o AS (SELECT v, (SELECT string_agg(k, ',' ORDER BY k) FROM jsonb_object_keys(v) k) AS sig "
            "FROM s WHERE jsonb_typeof(v) = 'object') ")
    total = scalar(conn, base + "SELECT count(*) FROM s")
    if not total:
        return None
    sigs = fetchall(conn, base + f"SELECT coalesce(sig, ''), count(*) FROM o GROUP BY 1 ORDER BY 2 DESC LIMIT {top}")
    if not sigs:
        return None
    rows = fetchall(conn, base + "SELECT coalesce(o.sig, ''), k, mode() WITHIN GROUP (ORDER BY jsonb_typeof(o.v -> k)), "
                    "avg(octet_length(o.v ->> k)), count(DISTINCT o.v ->> k), count(*) FROM o, jsonb_object_keys(o.v) k "
                    "WHERE coalesce(o.sig, '') = ANY(%s) GROUP BY 1, 2", ([sg for sg, _ in sigs],))
    shapes = []
    for sg, n in sigs:
        keys = [{"k": k, "type": typ, "w": float(w or 0), "d": int(d), "n": int(nn)}
                for sig2, k, typ, w, d, nn in rows if sig2 == sg][:max_keys]
        shapes.append({"share": n / total, "n": int(n), "keys": sorted(keys, key=lambda x: x["k"])})
    return {"sampled": int(total), "shapes": shapes}


def dump_schema(dsn: str, section: str, pg_dump: str = "pg_dump", timeout: int = 600) -> str:
    params = conninfo_to_dict(dsn)
    env_dsn = " ".join(f"{k}={v}" for k, v in params.items())
    cmd = [pg_dump, "--schema-only", "--no-owner", "--no-privileges", "--no-comments", "--no-publications",
           "--no-subscriptions", "--no-security-labels", "--no-tablespaces", "--lock-wait-timeout=5000",
           f"--section={section}", "-d", env_dsn]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError(f"pg_dump was not found ('{pg_dump}'). Install the PostgreSQL client tools (postgresql-client) "
                           f"or pass --pg-dump /path/to/pg_dump") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"pg_dump did not finish in {timeout} s (a long lock wait or a very large schema)") from None
    if res.returncode != 0:
        err = res.stderr.strip()
        low = err.lower()
        hint = ""
        if "server version mismatch" in low or "aborting because of server version" in low:
            hint = " Use a pg_dump at least as new as the server (--pg-dump /usr/lib/postgresql/NN/bin/pg_dump)."
        elif "permission denied" in low:
            hint = (" The profile role needs USAGE on every schema and SELECT on every table (pg_dump --schema-only locks "
                    "them; it reads no rows). The built-in role pg_read_all_data covers this.")
        # pg_dump echoes the whole LOCK TABLE query, which can list every table name: keep the error line only
        first = [ln for ln in err.splitlines() if "Query was:" not in ln and not ln.startswith("pg_dump: detail")]
        raise RuntimeError(f"pg_dump failed: {' '.join(first)[:400]}.{hint}")
    return res.stdout


def collect(dsn: str, redact: str = "auto", watch_seconds: float = 0.0, watch_interval: float = 0.25,
            pg_dump: str = "pg_dump", schema_pre: str | None = None, schema_post: str | None = None,
            progress=None) -> dict:
    """Build the profile dict. Runs catalog and statistics queries only, in a read-only session."""
    say = progress or (lambda *_: None)
    conn = connect(dsn, autocommit=True, app="lockcast-profile")
    conn.execute("SET default_transaction_read_only = on")
    conn.execute("SET statement_timeout = '60s'")
    conn.execute("SET lock_timeout = '2s'")
    conn.execute("SET search_path = pg_catalog")
    vnum = int(scalar(conn, "SHOW server_version_num"))
    prof: dict = {
        "lockcast_profile": PROFILE_FORMAT,
        "lockcast_version": __version__,
        "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "database": scalar(conn, "SELECT current_database()"),
        "server_version_num": vnum,
        "server_version": scalar(conn, "SHOW server_version"),
        "database_bytes": int(scalar(conn, "SELECT pg_database_size(current_database())")),
        "redaction": redact,
    }
    prof["settings"] = {
        name: {"setting": setting, "unit": unit}
        for name, setting, unit in fetchall(
            conn, "SELECT name, setting, unit FROM pg_settings WHERE name = ANY(%s)", (SETTINGS,))
    }
    prof["extensions"] = [r[0] for r in fetchall(conn, "SELECT extname FROM pg_extension WHERE extname <> 'plpgsql'")]
    prof["enums"] = {name: labels for name, labels in fetchall(conn, _ENUM_SQL)}

    say("reading table sizes and planner statistics")
    tables: dict[str, dict] = {}
    by_oid: dict[int, dict] = {}
    for (oid, ns, name, kind, reltuples, relpages, heap_b, toast_b, idx_b, ispart, persist, parent, live,
         partbound) in fetchall(conn, _REL_SQL):
        rows = reltuples
        estimated = False
        if rows is None or rows < 0:
            rows = float(live) if live is not None and live >= 0 else -1.0
            estimated = True
        # f"{bytes}.{bytes}" would become the string "b'public'.b'orders'", which _decode_tree cannot undo
        ns, name = _as_text(ns), _as_text(name)
        t = {
            "schema": ns, "name": name, "kind": kind, "rows": rows, "rows_estimated": estimated,
            "heap_bytes": heap_b, "toast_bytes": toast_b, "index_bytes": idx_b, "is_partition": ispart,
            "partition_of": parent, "partition_bound": partbound, "persistence": persist,
            "columns": [], "indexes": [], "constraints": [],
        }
        tables[f"{ns}.{name}"] = t
        by_oid[oid] = t

    for (relid, attnum, attname, ftype, typname, typtype, typcat, typmod, notnull, default, identity, generated,
         basetype, elemtype, null_frac, avg_width, n_distinct, corr, mcv, mcf, hist, typqual) in fetchall(conn, _COL_SQL):
        t = by_oid.get(relid)
        if t is None:
            continue
        t["columns"].append({
            "name": attname, "type": ftype, "typname": typname, "typqual": typqual, "typtype": typtype,
            "category": typcat, "typmod": typmod, "notnull": notnull, "default": default, "identity": identity,
            "generated": generated, "base": basetype, "elem": elemtype,
            "stats": {
                "null_frac": null_frac, "avg_width": avg_width, "n_distinct": n_distinct, "correlation": corr,
                "mcv": list(mcv) if mcv is not None else None,
                "mcf": [float(x) for x in mcf] if mcf is not None else None,
                "hist": list(hist) if hist is not None else None,
            },
        })
    for relid, iname, ibytes, uniq, primary, valid, idef, method, cols, partial, has_expr in fetchall(conn, _IDX_SQL):
        t = by_oid.get(relid)
        if t is not None:
            t["indexes"].append({"name": iname, "bytes": ibytes, "unique": uniq, "primary": primary, "valid": valid,
                                 "def": idef, "method": method, "cols": list(cols), "partial": partial,
                                 "has_expr": has_expr})
    for relid, cname, ctype, validated, cdef, cols, reftable, refcols in fetchall(conn, _CON_SQL):
        t = by_oid.get(relid)
        if t is not None:
            t["constraints"].append({"name": cname, "type": ctype, "validated": validated, "def": cdef,
                                     "cols": list(cols), "ref_table": reftable, "ref_cols": list(refcols or [])})

    # rows for never-analyzed tables: fall back to bytes / typical row width
    # a SQL_ASCII session returns catalog strings as bytes; the rest of lockcast expects str
    tables = _decode_tree(tables)
    for t in tables.values():
        if t["rows"] < 0:
            width = sum((c["stats"]["avg_width"] or 8) for c in t["columns"]) + 28
            t["rows"] = float(t["heap_bytes"] // max(width, 1))
        # partition keys must keep their value ranges or rows would not fit the partition bound
        keep_cols = set()
        if t["is_partition"] and t["partition_bound"]:
            keep_cols = {c["name"] for c in t["columns"]}
        for c in t["columns"]:
            if c["name"] in keep_cols and redact != "all":
                c["stats"]["redacted"] = False
                c["stats"]["hist"] = _thin(c["stats"].get("hist"), 51)
                continue
            _redact(c, t["rows"], redact)
    prof["tables"] = tables
    if redact != "all":
        say("reading JSON key shapes (keys, value widths and types only; no values kept)")
        for t in tables.values():
            for c in t["columns"]:
                if c["typname"] in ("json", "jsonb") and t["kind"] in ("r", "p", "m") and (t["rows"] or 0) > 0:
                    try:
                        c["stats"]["json_shapes"] = json_shapes(conn, t, c["name"])
                    except Exception:            # noqa: BLE001 - optional detail, never fatal
                        pass

    if schema_pre is None or schema_post is None:
        say("dumping schema DDL (pg_dump --schema-only)")
        schema_pre = dump_schema(dsn, "pre-data", pg_dump)
        schema_post = dump_schema(dsn, "post-data", pg_dump)
    prof["schema"] = {"pre_data": schema_pre, "post_data": schema_post}

    prof["io"] = read_latency(conn, vnum)

    if watch_seconds and watch_seconds > 0:
        say(f"sampling lock holders for {watch_seconds:.0f}s")
        prof["workload"] = watch(conn, by_oid, watch_seconds, watch_interval)
    prof["replication"] = read_replication(conn)
    conn.close()
    say("host-speed benchmark (temp tables only)")
    from .hostbench import run_probes_robust
    # v9: same robust protocol as the twin side (3 rounds x best of 5), so the factor compares like with like
    prof["host_benchmark"] = run_probes_robust(dsn, rounds=3, repeats=5)
    return _decode_tree(prof)


def read_replication(conn) -> dict:
    """Replay rate from pg_stat_replication when this database is a primary with standbys."""
    out: dict = {"clients": 0}
    try:
        rows = fetchall(conn, """
            SELECT application_name,
                   EXTRACT(EPOCH FROM replay_lag),
                   CASE WHEN replay_lag IS NOT NULL AND EXTRACT(EPOCH FROM replay_lag) > 0.05
                        THEN pg_wal_lsn_diff(sent_lsn, replay_lsn) / EXTRACT(EPOCH FROM replay_lag)
                   END
            FROM pg_stat_replication
            """)
        rates = []
        for name, lag, rate in rows:
            out["clients"] += 1
            if rate and rate > 0:
                rates.append(float(rate))
        if rates:
            rates.sort()
            out["replay_bytes_per_s"] = rates[len(rates) // 2]
    except Exception:
        pass
    return out


def read_latency(conn, vnum: int) -> dict:

    """Average time production has spent per block read, from its own statistics.

    Needs track_io_timing = on. On Postgres 16+ the figure for large sequential reads
    (pg_stat_io, context "bulkread") is reported separately, which is the kind of read a
    migration does to a big table. This is how the forecast learns whether big tables are
    served from memory or from disk, without measuring anything on production.
    """
    out: dict = {"track_io_timing": scalar(conn, "SHOW track_io_timing")}
    try:
        row = fetchall(conn, """SELECT blks_read, blk_read_time FROM pg_stat_database
                                WHERE datname = current_database()""")[0]
        if row[0] and row[1]:
            out["all_reads"] = int(row[0])
            out["all_us_per_block"] = round(float(row[1]) * 1000.0 / float(row[0]), 2)
        if vnum >= 160000:
            row = fetchall(conn, """SELECT sum(reads), sum(read_time) FROM pg_stat_io
                                    WHERE context = 'bulkread' AND object = 'relation'
                                      AND backend_type IN ('client backend', 'background worker')""")[0]
            if row[0] and row[1]:
                out["bulk_reads"] = int(row[0])
                out["bulk_us_per_block"] = round(float(row[1]) * 1000.0 / float(row[0]), 2)
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------------------
# workload sampling: who holds locks on each table, and for how long
# --------------------------------------------------------------------------------------

_HOLD_SQL = """
SELECT l.pid, coalesce(i.indrelid, l.relation)::bigint AS rel, l.mode,
       extract(epoch FROM a.xact_start)::float8, a.backend_type
FROM pg_locks l
JOIN pg_stat_activity a ON a.pid = l.pid
LEFT JOIN pg_index i ON i.indexrelid = l.relation
WHERE l.locktype = 'relation' AND l.granted AND l.pid <> pg_backend_pid()
  AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""

_ACT_SQL = """
SELECT relid::bigint, coalesce(seq_scan, 0) + coalesce(idx_scan, 0),
       coalesce(n_tup_ins, 0) + coalesce(n_tup_upd, 0) + coalesce(n_tup_del, 0)
FROM pg_stat_all_tables
"""

# The three kinds of lock request a migration makes, and which holders make it wait.
REQUESTS = {
    "exclusive": "AccessExclusiveLock",      # most ALTER TABLE forms, DROP, TRUNCATE, VACUUM FULL
    "share": "ShareRowExclusiveLock",        # CREATE INDEX, ADD FOREIGN KEY, CREATE TRIGGER
    "maintenance": "ShareUpdateExclusiveLock",  # CREATE INDEX CONCURRENTLY, VALIDATE CONSTRAINT
}


def _quantiles(xs: list[float]) -> dict:
    if not xs:
        return {"p50": 0.0, "p90": 0.0, "p99": 0.0, "max": 0.0, "busy_fraction": 0.0, "samples": 0, "curve": []}
    s = sorted(xs)
    n = len(s)

    def q(p):
        return s[min(n - 1, int(p * n))]

    return {
        "p50": round(q(0.50), 3), "p90": round(q(0.90), 3), "p99": round(q(0.99), 3), "max": round(s[-1], 3),
        "busy_fraction": round(sum(1 for x in s if x > 0) / n, 4), "samples": n,
        "curve": [round(v, 3) for v in _thin(s, 41)],
    }


def watch(conn, by_oid: dict[int, dict], seconds: float, interval: float = 0.25) -> dict:
    """Sample lock holders; return, per table, how long a new lock request would have waited.

    For a sample taken at time t, the wait of a request that conflicts with a set of holders is
    the time until the last of those holders is gone. Holders are followed across samples by
    (pid, transaction start), so the wait is observed, not modelled. Holders still present when
    sampling stops are counted as ending then, which makes the result a lower bound.
    """
    names = {oid: f'{t["schema"]}.{t["name"]}' for oid, t in by_oid.items()}
    act0 = {r[0]: (r[1], r[2]) for r in fetchall(conn, _ACT_SQL)}
    t_start = time.time()
    samples: list[tuple[float, dict]] = []
    last_seen: dict[tuple, float] = {}
    while True:
        now = time.time()
        if now - t_start >= seconds:
            break
        snap: dict[int, dict[tuple, str]] = defaultdict(dict)
        for pid, rel, mode, xstart, btype in fetchall(conn, _HOLD_SQL):
            if rel not in names:
                continue
            key = (pid, xstart)
            prev = snap[rel].get(key)
            if prev is None or RANK[mode] > RANK[prev]:
                snap[rel][key] = mode
            last_seen[(rel, key)] = now
        samples.append((now, snap))
        time.sleep(max(0.0, interval - (time.time() - now)))
    t_end = time.time()
    act1 = {r[0]: (r[1], r[2]) for r in fetchall(conn, _ACT_SQL)}

    waits: dict[str, dict[str, list[float]]] = defaultdict(lambda: {k: [] for k in REQUESTS})
    touched = {rel for _, snap in samples for rel in snap}
    for ts, snap in samples:
        for rel in touched:
            holders = snap.get(rel, {})
            for kind, req in REQUESTS.items():
                w = 0.0
                for key, mode in holders.items():
                    if conflicts(mode, req):
                        w = max(w, last_seen[(rel, key)] + interval / 2 - ts)
                waits[names[rel]][kind].append(w)
    out_tables: dict[str, dict] = {}
    dur = max(t_end - t_start, 1e-6)
    for oid, name in names.items():
        entry: dict = {}
        if name in waits:
            entry["lock_wait_seconds"] = {k: _quantiles(v) for k, v in waits[name].items()}
        a0, a1 = act0.get(oid), act1.get(oid)
        if a0 and a1:
            entry["scans_per_s"] = round(max(a1[0] - a0[0], 0) / dur, 2)
            entry["rows_written_per_s"] = round(max(a1[1] - a0[1], 0) / dur, 2)
        if entry:
            out_tables[name] = entry
    return {"watch_seconds": round(dur, 1), "interval": interval, "samples": len(samples), "tables": out_tables}


def save(prof: dict, path: str) -> None:
    """Write the profile atomically: a crash or a full disk must not leave a half-written file in place of a good one."""
    import os
    import tempfile
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".lockcast-profile-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(prof, fh, indent=1, ensure_ascii=False, default=str)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        prof = json.load(fh)
    fmt = prof.get("lockcast_profile") if isinstance(prof, dict) else None
    if fmt != PROFILE_FORMAT:
        raise ValueError(f"{path}: not a lockcast profile (expected the file written by 'lockcast profile'; format {fmt!r}, "
                         f"this version reads format {PROFILE_FORMAT})")
    return prof


def setting_bytes(prof: dict, name: str, default: int) -> int:
    s = prof.get("settings", {}).get(name)
    if not s:
        return default
    try:
        val = float(s["setting"])
    except (TypeError, ValueError):
        return default
    unit = (s.get("unit") or "").strip()
    mult = {"kB": 1024, "8kB": 8192, "MB": 1 << 20, "16MB": 16 << 20, "B": 1, "": 1}.get(unit, 1)
    return int(val * mult)


def setting_int(prof: dict, name: str, default: int) -> int:
    s = prof.get("settings", {}).get(name)
    try:
        return int(float(s["setting"])) if s else default
    except (TypeError, ValueError):
        return default
