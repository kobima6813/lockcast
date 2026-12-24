"""Plan and build the twin: a small, statistically faithful copy of production.

Sizing rule. Only tables the migration touches (plus the parents their foreign keys need) get
rows; every other table exists with its full schema and no data. Touched tables are scaled by
one fraction F chosen so the whole twin stays inside the budget (5% of production by default),
except tables small enough to keep whole. The twin is then built at F, F/2 and F/4, because
the forecast comes from how a statement's cost *changes* with size, not from one timing.
"""
from __future__ import annotations

import hashlib
import secrets
import os
import json
import math
import time
from dataclasses import dataclass, field

import psycopg

from .pgconn import connect, fetchall, scalar, with_dbname
from .profile import setting_bytes, setting_int
from .sqlsplit import quote_ident, quote_literal, split_statements
from .synth import DROP_HELPERS, HELPERS, TableSynth, Unsupported

SEED_ROWS = 200
EMPTY_DB_BYTES = 8 << 20


@dataclass
class TwinPlan:
    touched: list[str]
    closure: list[str]
    fraction: float
    steps: list[dict[str, int]]          # ladder: step 0 is the largest twin
    est_bytes: int
    budget_bytes: int
    small_rows: int
    notes: list[str] = field(default_factory=list)


def _bytes_per_row(t: dict) -> float:
    rows = max(t["rows"], 1.0)
    return (t["heap_bytes"] + t["toast_bytes"] + t["index_bytes"]) / rows


def fk_parents(profile: dict, key: str) -> set[str]:
    t = profile["tables"].get(key)
    if not t:
        return set()
    return {k["ref_table"] for k in t["constraints"] if k["type"] == "f" and k["ref_table"]}


def closure_of(profile: dict, touched: set[str]) -> set[str]:
    out, stack = set(), [k for k in touched if k in profile["tables"]]
    while stack:
        k = stack.pop()
        if k in out:
            continue
        out.add(k)
        stack.extend(p for p in fk_parents(profile, k) if p in profile["tables"] and p not in out)
        parent = profile["tables"][k].get("partition_of")
        if parent and parent in profile["tables"] and parent not in out:
            stack.append(parent)
    return out



ROW_COUNT_TOL = 0.02


def complete_fk_rows(profile: dict, rows: dict[str, int]) -> dict[str, int]:
    """Add missing FK / partition parents at a matching fraction of production. Does not shrink a request."""
    tables = profile.get("tables") or {}
    out = {k: int(n) for k, n in rows.items() if n and k in tables}
    needed = closure_of(profile, set(out))
    for parent in needed:
        if parent in out:
            continue
        if not loadable(tables[parent]):
            continue      # a partitioned parent holds no rows of its own: its leaves are loaded, asking for the parent too doubled them
        frac = 1.0
        found_child = False
        for child, n in out.items():
            if parent in closure_of(profile, {child}) and parent != child:
                found_child = True
                prod_c = int(tables[child]["rows"] or 0)
                if prod_c:
                    frac = min(frac, n / prod_c)
        if not found_child:
            continue
        prod_p = int(tables[parent]["rows"] or 0)
        if prod_p <= 0:
            continue
        out[parent] = prod_p if frac >= 0.99 else max(int(round(prod_p * frac)), 1)
    return out


def count_requested(conn, rows: dict[str, int]) -> dict[str, int]:
    got = {}
    for k in rows:
        if "." in k:
            schema, name = k.split(".", 1)
        else:
            schema, name = "public", k
        n = scalar(conn, f"SELECT count(*) FROM {quote_ident(schema)}.{quote_ident(name)}")
        got[k] = int(n or 0)
    return got


def rows_match(got: dict[str, int], want: dict[str, int], tol: float = ROW_COUNT_TOL) -> bool:
    for k, w in want.items():
        g = int(got.get(k) or 0)
        if w <= 0:
            if g != 0:
                return False
            continue
        if abs(g - w) / w > tol:
            return False
    return True


def loadable(t: dict) -> bool:
    return t["kind"] == "r"


MIN_BUDGET_BYTES = 64 << 20     # below this the fixed size of an empty database dominates
SMALL_DB_MAX_FRACTION = 0.05    # v10: cap for the floor-driven fraction on small databases (= v9 default)


def plan_twin(profile: dict, touched: set[str], budget_fraction: float = 0.05, max_bytes: int = 2 << 30,
              small_rows: int = 50_000, ladder: int = 3, min_rows: int = 2_000) -> TwinPlan:
    tables = profile["tables"]
    touched = {k for k in touched if k in tables}
    # a touched partitioned parent means its leaves carry the rows
    for k, t in tables.items():
        if t.get("partition_of") in touched:
            touched.add(k)
    closure = closure_of(profile, touched)
    budget = int(min(max(budget_fraction * profile["database_bytes"], MIN_BUDGET_BYTES), max_bytes))
    notes: list[str] = []

    def rows_at(F: float, small: int) -> dict[str, int]:
        out = {}
        for k in closure:
            t = tables[k]
            if not loadable(t):
                continue
            rows = int(max(t["rows"], 0))
            if k in touched:
                out[k] = rows if rows <= small else max(small, math.ceil(F * rows))
            else:
                out[k] = min(rows, small)
        return out

    def size_of(rows: dict[str, int]) -> int:
        return int(EMPTY_DB_BYTES + sum(n * _bytes_per_row(tables[k]) for k, n in rows.items()))

    small = small_rows
    while size_of(rows_at(0.0, small)) > 0.9 * budget and small > 500:
        small //= 2
    if small != small_rows:
        notes.append(f"tables are kept whole only up to {small:,} rows so the twin fits the budget")
    # v10: small databases may use the byte floor up to the v9 fraction (5%): at 2% a 400k-row table gives an
    # 8k-row twin whose ms timings are noise (flaky integration tests). Large databases (floor/size < 2%) are unchanged.
    lo, hi = 0.0, max(budget_fraction, min(SMALL_DB_MAX_FRACTION, MIN_BUDGET_BYTES / max(profile["database_bytes"], 1)))
    if size_of(rows_at(hi, small)) <= 0.9 * budget:
        F = hi
    else:
        for _ in range(40):
            mid = (lo + hi) / 2
            if size_of(rows_at(mid, small)) <= 0.9 * budget:
                lo = mid
            else:
                hi = mid
        F = lo
    top = rows_at(F, small)
    steps = []
    for s in range(max(ladder, 1)):
        step = {}
        for k, n in top.items():
            if k in touched:
                step[k] = n if n <= 16 else max(min(n, min_rows) if s else n, n >> s)
            else:
                step[k] = n
        steps.append(step)
    # drop ladder steps that would not differ from the previous one
    uniq = [steps[0]]
    for st in steps[1:]:
        if any(st[k] != uniq[-1][k] for k in st):
            uniq.append(st)
    return TwinPlan(touched=sorted(touched), closure=sorted(closure), fraction=F, steps=uniq,
                    est_bytes=size_of(top), budget_bytes=budget, small_rows=small, notes=notes)


def seed_rows(profile: dict) -> dict[str, int]:
    return {k: int(min(max(t["rows"], 0), SEED_ROWS)) for k, t in profile["tables"].items() if loadable(t)}


def _hash_parent(table: dict) -> str | None:
    # pg_get_expr(relpartbound) is canonical, including on quoted identifiers.
    bound = table.get("partition_bound") or ""
    if table.get("is_partition") and bound.lower().startswith("for values with (modulus "):
        return table.get("partition_of")
    return None


def _hash_redistributions(tables: dict, want: dict[str, int], got: dict[str, int],
                          routed: set[str]) -> set[str]:
    """Identify seed counts explained by PostgreSQL routing within one hash family.

    Each requested insert must have gone through the parent, and every row
    must still be present across its leaves. A surplus under another parent
    cannot cancel a shortfall. Leave mixed or incomplete families unclassified.
    """
    parents = {_hash_parent(tables[k]) for k in routed}
    families: dict[str, list[str]] = {}
    for key, table in tables.items():
        parent = table.get("partition_of")
        if parent and parent in parents:
            families.setdefault(parent, []).append(key)
    explained: set[str] = set()
    for parent, leaves in families.items():
        if tables.get(parent, {}).get("kind") != "p" or len(leaves) < 2:
            continue
        if any(_hash_parent(tables[k]) != parent or not loadable(tables[k]) or k not in got
               or (want.get(k, 0) and k not in routed) for k in leaves):
            continue
        if sum(got[k] for k in leaves) == sum(want.get(k, 0) for k in leaves):
            explained.update(leaves)
    return explained


@dataclass
class BuiltTwin:
    dbname: str
    rows: dict[str, int]
    bytes: int
    table_bytes: dict[str, int]
    warnings: list[str]
    seconds: float
    got: dict[str, int] | None = None     # v0.10.6: rows actually present per requested table (twin integrity)
    # Warning positions linked at the source to failed partition bounds
    # or row counts fully explained by those failures and hash routing.
    # Absence of metadata always leaves a warning in force.
    bound_warnings: dict[int, list[str]] = field(default_factory=dict)

    def discovery_warnings(self, profile: dict, touched: set[str]) -> list[str]:
        """Scope only the all-table discovery pass, never a measured twin.

        Keep a partition warning for every member of a referenced partition
        tree, including a tree that supplies keys to a referenced table.
        """
        if not self.bound_warnings:
            return self.warnings
        tables = profile["tables"]
        children: dict[str, list[str]] = {}
        for name, tab in tables.items():
            if tab.get("partition_of"):
                children.setdefault(tab["partition_of"], []).append(name)
        needed: set[str] = set()
        pending = list(touched)
        while pending:
            name = pending.pop()
            if name in needed or name not in tables:
                continue
            needed.add(name)
            pending.extend(fk_parents(profile, name))
            pending.extend(children.get(name, []))
            if tables[name].get("partition_of"):
                pending.append(tables[name]["partition_of"])
        return [w for i, w in enumerate(self.warnings)
                if not self.bound_warnings.get(i) or not needed.isdisjoint(self.bound_warnings[i])]


INTEGRITY_MIN = 0.98    # v0.10.6: a requested table holding fewer rows than this share makes the forecast unverified


def integrity_shortfall(tw: "BuiltTwin", min_share: float = INTEGRITY_MIN) -> dict[str, tuple[int, int]]:
    """Tables whose row count in the built twin is below ``min_share`` of what was requested: {table: (got, wanted)}."""
    if tw is None or tw.got is None:
        return {}
    out = {}
    for k, want in (tw.rows or {}).items():
        want = int(want or 0)
        if want <= 0:
            continue
        got = int(tw.got.get(k) or 0)
        if got < min_share * want:
            out[k] = (got, want)
    return out


BLOAT_CAP = 1.2     # fresh tables measure 1.00-1.15x the pg_stats width estimate


def live_row_bytes(t: dict) -> float | None:
    """Live bytes per heap row estimated from pg_stats (tuple header + line pointer + column widths)."""
    w, have = 0.0, 0
    for c in t.get("columns") or []:
        st = c.get("stats") or {}
        aw = st.get("avg_width")
        if aw is None:
            continue
        have += 1
        w += float(aw) * (1.0 - float(st.get("null_frac") or 0.0))
    if not t.get("columns") or have < len(t["columns"]):
        return None
    return 28.0 + w


# ---- ownership marks and the stale-twin reaper ----------------------------------------------------------------------
# Every scratch database lockcast creates carries a comment naming its owner (host, pid, process start, kept or not).
# A run that was killed with `kill -9` cannot clean up; the next run, or `lockcast cleanup`, can tell from the mark
# whether the owner is still alive and drop what is provably abandoned. Databases without a mark are never touched
# automatically.
MARK = "lockcast-twin:1"


def _proc_start(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as fh:
            return fh.read().rsplit(")", 1)[1].split()[19]        # field 22: start time in clock ticks since boot
    except (OSError, IndexError):
        return None


def make_mark(keep: bool = False, pid: int | None = None) -> str:
    import socket
    pid = pid or os.getpid()
    host = "".join(ch for ch in socket.gethostname() if ch.isalnum() or ch in "-._")[:60] or "unknown"
    return f"{MARK} host={host} pid={pid} pst={_proc_start(pid) or '-'} started={int(time.time())} keep={1 if keep else 0}"


def parse_mark(comment: str | None) -> dict | None:
    if comment and comment.lstrip().startswith("{"):          # a finished twin keeps its mark inside its JSON metadata
        try:
            comment = json.loads(comment).get("owner")
        except (ValueError, AttributeError):
            return None
    if not comment or not isinstance(comment, str) or not comment.startswith(MARK):
        return None
    out = {}
    for part in comment.split()[1:]:
        k, _, v = part.partition("=")
        out[k] = v
    try:
        out["pid"] = int(out.get("pid", ""))
        out["started"] = int(out.get("started", ""))
    except ValueError:
        return None
    out["keep"] = out.get("keep") == "1"
    return out


def owner_is_dead(mark: dict, host: str | None = None) -> bool | None:
    """True: the owning process is gone (same host, pid absent or reused). False: alive. None: cannot tell (other host)."""
    import socket
    here = "".join(ch for ch in (host or socket.gethostname()) if ch.isalnum() or ch in "-._")[:60] or "unknown"
    if mark.get("host") != here:
        return None
    pid = mark["pid"]
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    now_start = _proc_start(pid)
    if mark.get("pst") not in (None, "-") and now_start is not None and now_start != mark["pst"]:
        return True                                              # the pid was reused by another process
    return False


@dataclass
class Stale:
    name: str
    reason: str
    dropped: bool = False


def find_stale(admin, prefix: str, max_age_s: float = 24 * 3600, include_kept: bool = False,
               include_unmarked: bool = False, now: float | None = None) -> list[Stale]:
    """Scratch databases of ``prefix`` whose owner is provably gone. Only names lockcast generates are considered
    (``<prefix>_t_<12 hex>[_owner]`` and ``<prefix>_w<owner>_<n>``)."""
    import re
    now = now or time.time()
    rx = re.compile(rf"^{re.escape(prefix)}_(t_[0-9a-f]{{12}}(_[0-9a-f]+)?|w[0-9a-f]+_[0-9]+)$")
    rows = fetchall(admin, """SELECT d.datname, shobj_description(d.oid, 'pg_database') FROM pg_database d
                              WHERE NOT d.datistemplate AND d.datname <> current_database() ORDER BY 1""")
    found: list[Stale] = []
    for name, comment in rows:
        if not rx.match(name):
            continue
        mark = parse_mark(comment)
        if mark is None:
            if include_unmarked:
                found.append(Stale(name, "no owner mark (made by an older lockcast); dropped on request"))
            continue
        dead = owner_is_dead(mark)
        age = now - mark["started"]
        if mark["keep"]:
            if include_kept:
                found.append(Stale(name, "kept twin (--keep-twin); dropped on request"))
            continue
        if dead is True:
            found.append(Stale(name, f"owner pid {mark['pid']} on this host is gone"))
        elif dead is None and age > max_age_s:
            found.append(Stale(name, f"owned by another host ({mark.get('host')}), older than {max_age_s / 3600:.0f} h"))
    return found


def reap(admin, version: int, stale: list[Stale]) -> list[Stale]:
    for st in stale:
        try:
            if version >= 130000:
                admin.execute(f"DROP DATABASE IF EXISTS {quote_ident(st.name)} WITH (FORCE)")
            else:
                admin.execute(f"DROP DATABASE IF EXISTS {quote_ident(st.name)}")
            st.dropped = True
        except psycopg.Error as exc:
            st.reason += f" (could not drop: {_msg(exc)})"
    return stale


class TwinBuilder:
    def __init__(self, profile: dict, twin_dsn: str, prefix: str = "lockcast", log=None):
        self.profile = profile
        self.dsn = twin_dsn
        self.prefix = prefix
        self.log = log or (lambda *_: None)
        self.pads: dict[str, float] = {}
        self.bloat: dict[str, float] = {}
        self.cache: dict[str, BuiltTwin] = {}
        self._admin = None
        self.created: set[str] = set()          # working clones, always dropped
        self.templates: set[str] = set()        # built twins, kept when asked to
        self.version = None
        self._saved_autovacuum = None
        self._fingerprint = None
        self.reused = 0
        # A twin database is named after what it holds, so a later run can reuse a kept one. That name is shared by every
        # run with the same profile and rows: two runs at once (two pull requests on one CI twin server) rebuilt and
        # dropped each other's twin and failed with "the connection is closed". Unless the twin is to be kept, each
        # process gets its own name.
        self.shared_names = False
        self._owner = f"{os.getpid():x}{secrets.token_hex(2)}"

    # ---- server-level -----------------------------------------------------------------

    def admin(self):
        if self._admin is not None and not self._admin.closed:
            try:
                self._admin.execute("SELECT 1")
            except Exception:
                try:
                    self._admin.close()
                except Exception:
                    pass
                self._admin = None
        if self._admin is None or self._admin.closed:
            self._admin = connect(self.dsn, autocommit=True, app="lockcast-admin")
            self.version = int(scalar(self._admin, "SHOW server_version_num"))
        return self._admin

    def check_server(self) -> list[str]:
        """Things about the twin server that would make its measurements misleading."""
        a = self.admin()
        warns = []
        prod_major = self.profile["server_version_num"] // 10000
        twin_major = self.version // 10000
        if prod_major != twin_major:
            warns.append(f"twin server is Postgres {twin_major}, production is {prod_major}: "
                         "locking rules differ between major versions, use the same one")
        missing = set(self.profile.get("extensions", [])) - {
            r[0] for r in fetchall(a, "SELECT name FROM pg_available_extensions")}
        if missing:
            warns.append("extensions not installed on the twin server: " + ", ".join(sorted(missing)))
        try:
            # the twin server must not be production: the check creates and drops scratch databases and loads data
            name, size = self.profile.get("database"), float(self.profile.get("database_bytes") or 0)
            if name and size > 0:
                row = fetchall(a, "SELECT pg_database_size(datname) FROM pg_database WHERE datname = %s", (name,))
                if row and abs(float(row[0][0]) - size) <= 0.10 * size:
                    warns.append(f"the twin server holds a database named '{name}' of about the size of the profiled "
                                 "production database. If this server is production, stop: point --twin-dsn at a scratch "
                                 "server (a check creates and drops scratch databases and loads synthetic rows)")
        except psycopg.Error:
            pass
        return warns

    def quiet_server(self) -> None:
        """Stop autovacuum on the twin server while measuring (it steals CPU and takes locks)."""
        a = self.admin()
        try:
            if scalar(a, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
                self._saved_autovacuum = scalar(a, "SHOW autovacuum")
                if self._saved_autovacuum == "on":
                    a.execute("ALTER SYSTEM SET autovacuum = off")
                    a.execute("SELECT pg_reload_conf()")
        except psycopg.Error:
            self._saved_autovacuum = None

    def restore_server(self) -> None:
        if self._saved_autovacuum == "on":
            try:
                a = self.admin()
                a.execute("ALTER SYSTEM RESET autovacuum")
                a.execute("SELECT pg_reload_conf()")
            except psycopg.Error:
                pass
        self._saved_autovacuum = None

    def _mark(self, name: str) -> None:
        try:
            self.admin().execute(f"COMMENT ON DATABASE {quote_ident(name)} IS {quote_literal(make_mark(self.shared_names))}")
        except psycopg.Error:
            pass                     # an unmarked database is simply never reaped automatically

    def reap_stale(self, max_age_s: float = 24 * 3600) -> list[Stale]:
        """Drop scratch databases left by lockcast processes that are gone (see find_stale)."""
        a = self.admin()
        return [st for st in reap(a, self.version, find_stale(a, self.prefix, max_age_s)) if st.dropped]

    def _disconnect(self, name: str) -> None:
        """Kick sessions off a scratch database so CREATE ... TEMPLATE / DROP can proceed.

        A connection pooler (pgbouncer) keeps a server session after the client has closed, which
        leaves the template 'in use' and makes clone fail. Terminating those backends is safe:
        they only sit on lockcast_* scratch databases.
        """
        a = self.admin()
        try:
            a.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
        except psycopg.Error:
            pass

    def drop(self, name: str) -> None:
        a = self.admin()
        if self.version >= 130000:
            a.execute(f"DROP DATABASE IF EXISTS {quote_ident(name)} WITH (FORCE)")
        else:
            a.execute(f"DROP DATABASE IF EXISTS {quote_ident(name)}")
        self.created.discard(name)

    def clone(self, template: str, name: str) -> str:
        a = self.admin()
        self.drop(name)
        strategy = " STRATEGY file_copy" if self.version >= 150000 else ""
        for attempt in range(20):
            try:
                self._disconnect(template)
                a.execute(f"CREATE DATABASE {quote_ident(name)} TEMPLATE {quote_ident(template)}{strategy}")
                break
            except psycopg.errors.ObjectInUse:
                time.sleep(0.1 * (attempt + 1))
        else:
            raise RuntimeError(f"template database {template} is still in use")
        self._mark(name)
        self.created.add(name)
        return name

    def settle(self) -> None:
        """Let the server finish the I/O of the copy before anything is timed on it."""
        try:
            self.admin().execute("CHECKPOINT")
        except psycopg.Error:
            pass
        time.sleep(0.05)

    def cleanup(self, keep_twins: bool = False) -> None:
        doomed = list(self.created) + ([] if keep_twins else list(self.templates))
        for name in doomed:
            try:
                self.drop(name)
            except psycopg.Error:
                pass
            self.templates.discard(name)
        if not keep_twins:
            self.cache.clear()
        self.restore_server()
        if self._admin is not None and not self._admin.closed:
            self._admin.close()

    def db_dsn(self, name: str) -> str:
        return with_dbname(self.dsn, name)

    # ---- building ---------------------------------------------------------------------

    def fingerprint(self) -> str:
        """Identifies the profile (schema, statistics, asserted keys): a twin is reusable while it holds."""
        if self._fingerprint is None:
            p = self.profile
            raw = json.dumps({"schema": p["schema"], "tables": p["tables"], "enums": p.get("enums"),
                              "v": p.get("server_version_num"), "format": 9}, sort_keys=True, default=str)
            self._fingerprint = hashlib.sha1(raw.encode()).hexdigest()
        return self._fingerprint

    def _key(self, rows: dict[str, int]) -> str:
        raw = self.fingerprint() + repr(sorted((k, n) for k, n in rows.items() if n > 0))
        return hashlib.sha1(raw.encode()).hexdigest()[:12]

    def _tname(self, key: str) -> str:
        return f"{self.prefix}_t_{key}" if self.shared_names else f"{self.prefix}_t_{key}_{self._owner}"

    def is_built(self, rows: dict[str, int]) -> bool:
        rows = complete_fk_rows(self.profile, rows)
        key = self._key(rows)
        return key in self.cache or self._existing(self._tname(key)) is not None

    def _rows_ok(self, tw: BuiltTwin, rows: dict[str, int], live: bool = True) -> bool:
        meta = {k: int((tw.rows or {}).get(k) or 0) for k in rows}
        if not rows_match(meta, rows) and not rows_match(tw.rows or {}, rows):
            return False
        if not live:
            return True
        conn = connect(self.dsn, autocommit=True, dbname=tw.dbname, app="lockcast-rowcheck")
        try:
            return rows_match(count_requested(conn, rows), rows)
        except Exception:
            return False
        finally:
            conn.close()

    def _existing(self, name: str) -> BuiltTwin | None:
        """A finished twin left by an earlier run on this server (--keep-twin), if any."""
        row = fetchall(self.admin(), "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = %s",
                       (name,))
        if not row or not row[0][0]:
            return None
        try:
            meta = json.loads(row[0][0])
        except ValueError:
            return None
        if meta.get("lockcast_twin") != 1:
            return None
        for k, v in meta.get("pads", {}).items():
            self.pads.setdefault(k, v)
        return BuiltTwin(dbname=name, rows=meta["rows"], bytes=meta["bytes"], table_bytes=meta["table_bytes"],
                         warnings=meta.get("warnings", []), seconds=0.0, got=meta.get("got"),
                         bound_warnings={int(i): v for i, v in meta.get("bound_warnings", {}).items()})

    def build(self, rows: dict[str, int], label: str) -> BuiltTwin:
        rows = complete_fk_rows(self.profile, rows)
        key = self._key(rows)
        if key in self.cache:
            tw = self.cache[key]
            if self._rows_ok(tw, rows):
                return tw
            self.cache.pop(key, None)
            try:
                self.drop(tw.dbname)
            except Exception:
                pass
        t0 = time.time()
        name = self._tname(key)
        a = self.admin()
        found = self._existing(name)
        if found is not None:
            if self._rows_ok(found, rows):
                self.cache[key] = found
                self.templates.add(name)
                self.reused += 1
                return found
            self.drop(name)
            self.templates.discard(name)
        self.drop(name)
        a.execute(f"CREATE DATABASE {quote_ident(name)} TEMPLATE template0 ENCODING 'UTF8'")
        self._mark(name)
        self.templates.add(name)
        warnings: list[str] = []
        bound_warnings: dict[int, list[str]] = {}
        conn = connect(self.dsn, autocommit=True, dbname=name, app="lockcast-build")
        try:
            conn.execute("SET synchronous_commit = off")
            conn.execute("SET client_min_messages = warning")
            conn.execute("SET maintenance_work_mem = '256MB'")
            self._apply_ddl(conn, self.profile["schema"]["pre_data"], "pre-data", warnings, fatal=True)
            conn.execute("RESET search_path")
            for stmt in split_statements(HELPERS):
                conn.execute(stmt.sql)
            routed: set[str] = set()
            dropped_checks = self._load(conn, rows, warnings, bound_warnings, routed)
            conn.execute(DROP_HELPERS)
            self._apply_ddl(conn, self.profile["schema"]["post_data"], "post-data", warnings, fatal=False)
            conn.execute("RESET search_path")
            self._refresh_matviews(conn, warnings)
            for tbl, cname, cdef in dropped_checks:
                try:
                    conn.execute(f"ALTER TABLE {tbl} ADD CONSTRAINT {quote_ident(cname)} {cdef} NOT VALID")
                except psycopg.Error as exc:
                    warnings.append(f"could not restore check constraint {cname} on {tbl}: {_msg(exc)}")
            conn.execute("VACUUM (FREEZE, ANALYZE)")
            # Postgres 17+: CHECKPOINT needs the pg_checkpoint role; a plain CREATEDB role does not have it.
            # The checkpoint only flushes the just-written twin before we measure; skipping it is safe.
            try:
                conn.execute("CHECKPOINT")
            except psycopg.Error:
                pass
            got = count_requested(conn, rows)
            if not rows_match(got, rows):
                off = {k: (got.get(k, 0), n) for k, n in rows.items() if not rows_match({k: got.get(k, 0)}, {k: n})}
                explained = {name for names in bound_warnings.values() for name in names}
                if label == "seed" and routed:
                    # complete_fk_rows omits zero-row leaves. PostgreSQL may
                    # route some of their siblings' rows there regardless.
                    tables = self.profile["tables"]
                    parents = {_hash_parent(tables[k]) for k in routed}
                    extra = {k: 0 for k, t in tables.items() if k not in got and _hash_parent(t) in parents}
                    counts = {**got, **count_requested(conn, extra)}
                    explained.update(_hash_redistributions(tables, rows, counts, routed))
                if off.keys() <= explained:
                    bound_warnings[len(warnings)] = list(off)
                warnings.append(f"twin row counts off by more than {ROW_COUNT_TOL:.0%}: {off}")
            total = int(scalar(conn, "SELECT pg_database_size(current_database())"))
            tb = {f"{ns}.{rel}": int(b) for ns, rel, b in fetchall(conn, """
                SELECT n.nspname, c.relname, pg_total_relation_size(c.oid)
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND n.nspname !~ '^pg_toast'""")}
        finally:
            conn.close()
        built = BuiltTwin(dbname=name, rows={k: n for k, n in rows.items()}, bytes=total, table_bytes=tb,
                          warnings=warnings, seconds=time.time() - t0, got={k: int(v) for k, v in got.items()},
                          bound_warnings=bound_warnings)
        meta = {"lockcast_twin": 1, "rows": built.rows, "bytes": total, "table_bytes": tb, "warnings": warnings,
                "got": built.got, "bound_warnings": bound_warnings,
                "pads": {k: v for k, v in self.pads.items() if rows.get(k)},
                "owner": make_mark(self.shared_names)}
        a.execute(f"COMMENT ON DATABASE {quote_ident(name)} IS %s" % _lit(json.dumps(meta)))
        self.cache[key] = built
        return built

    def _refresh_matviews(self, conn, warnings: list[str]) -> None:
        """Populate materialized views from the twin's rows (a schema-only dump leaves them empty).

        A view built on another view can only be refreshed after it, so failures are retried
        until a pass makes no progress.
        """
        views = [f'{quote_ident(t["schema"])}.{quote_ident(t["name"])}' for t in self.profile["tables"].values()
                 if t["kind"] == "m"]
        errors: dict[str, str] = {}
        for _ in range(len(views) + 1):
            left = []
            for v in views:
                try:
                    conn.execute(f"REFRESH MATERIALIZED VIEW {v}")
                    errors.pop(v, None)
                except psycopg.Error as exc:
                    left.append(v)
                    errors[v] = _msg(exc)
            if not left or len(left) == len(views):
                break
            views = left
        for v, msg in errors.items():
            warnings.append(f"materialized view {v} could not be populated in the twin: {msg}")

    def _apply_ddl(self, conn, ddl: str, what: str, warnings: list[str], fatal: bool) -> None:
        for st in split_statements(ddl):
            try:
                conn.execute(st.sql)
            except psycopg.Error as exc:
                code = exc.sqlstate or ""
                if code in ("42P06", "42710", "42P07"):      # already exists
                    continue
                if code == "42704" and st.sql.lstrip()[:4].upper() == "SET ":
                    # a session setting from a newer pg_dump (for example transaction_timeout, PostgreSQL 17) that this
                    # older twin server does not know; it changes nothing the forecast depends on
                    warnings.append(f"{what}: ignored {st.short}: the twin server does not know this setting")
                    continue
                if fatal and code not in ("0A000",):
                    if code in ("58P01", "0A000", "42704") and st.kind == "CreateExtensionStmt":
                        raise RuntimeError(f"twin server cannot create an extension production uses: {_msg(exc)}") from exc
                    raise RuntimeError(f"twin {what} DDL failed at: {st.short}\n  {_msg(exc)}") from exc
                warnings.append(f"{what}: {st.short} -> {_msg(exc)}")

    def _synths(self, rows: dict[str, int]) -> dict[str, TableSynth]:
        tables = self.profile["tables"]
        synths: dict[str, TableSynth] = {}
        pending = [k for k, n in rows.items() if n > 0 and k in tables]
        # parents before children, so a child knows how many rows its parent has
        order, seen = [], set()

        def visit(k, trail=()):
            if k in seen or k in trail:
                return
            for p in fk_parents(self.profile, k):
                if p in rows and rows.get(p, 0) > 0 and p != k:
                    visit(p, trail + (k,))
            seen.add(k)
            order.append(k)
        for k in sorted(pending):
            visit(k)
        for k in order:
            try:
                synths[k] = TableSynth(k, tables[k], rows[k], tables[k]["rows"], synths, self.profile.get("enums", {}),
                                       pad=self.pads.get(k, 1.0))
            except Unsupported as exc:
                synths[k] = None
                self._unsupported = getattr(self, "_unsupported", {})
                self._unsupported[k] = str(exc)
        return synths

    def _calibrate(self, conn, key: str, synths: dict[str, TableSynth], rows: dict[str, int]) -> None:
        """Adjust padding of variable-width columns until bytes per row match production."""
        if key in self.pads:
            return
        t = self.profile["tables"][key]
        target = (t["heap_bytes"] + t["toast_bytes"]) / max(t["rows"], 1.0)
        live = live_row_bytes(t)
        if live and t["toast_bytes"] < 0.05 * max(t["heap_bytes"], 1) and target > BLOAT_CAP * live:
            # v5: dead tuples / free space inflate bytes-per-row, but a warm scan's cost follows live rows
            self.bloat[key] = target / live
            target = BLOAT_CAP * live
        sy = synths[key]
        payload = sy.paddable_payload()
        if payload <= 0 or t["rows"] < 5_000:
            self.pads[key] = 1.0
            return
        if sy.n < 2_000:
            return                      # too few rows to measure; calibrate when a larger twin is built
        m = min(sy.n, 20_000)
        pad = 1.0
        for _ in range(3):
            trial = TableSynth(key, t, sy.n, t["rows"], {k: v for k, v in synths.items() if v is not None},
                               self.profile.get("enums", {}), pad=pad)
            try:
                conn.execute("DROP TABLE IF EXISTS _lockcast.pilot")
                conn.execute(f"CREATE TABLE _lockcast.pilot (LIKE {trial.qname} INCLUDING DEFAULTS INCLUDING IDENTITY "
                             "INCLUDING GENERATED INCLUDING STORAGE)")
                conn.execute(trial.insert_sql(1, m, target="_lockcast.pilot"))
                got = scalar(conn, "SELECT pg_table_size('_lockcast.pilot')") / m
            except psycopg.Error:
                conn.execute("DROP TABLE IF EXISTS _lockcast.pilot")
                return
            if abs(got - target) / max(target, 1.0) < 0.04:
                break
            # bytes per row respond linearly to padded payload bytes; solve for the pad that closes the gap
            pad = min(max(pad + (target - got) / payload, 0.05), 40.0)
        conn.execute("DROP TABLE IF EXISTS _lockcast.pilot")
        self.pads[key] = pad

    def _load(self, conn, rows: dict[str, int], warnings: list[str],
              bound_warnings: dict[int, list[str]], routed: set[str]) -> list[tuple[str, str, str]]:
        tables = self.profile["tables"]
        self._unsupported = {}
        synths = self._synths(rows)
        dropped: list[tuple[str, str, str]] = []
        for key, sy in list(synths.items()):
            if sy is None:
                continue
            self._calibrate(conn, key, synths, rows)
        synths = self._synths(rows)          # rebuild with calibrated padding
        hash_parents = {}
        for key, sy in synths.items():
            t = tables[key]
            if sy is None:
                warnings.append(f"{key}: left empty, {self._unsupported.get(key, 'cannot synthesize rows')}")
                continue
            target = None
            selected = t.get("_lc_seed_parent")
            directed = None
            if selected and selected == t.get("partition_of") and selected in tables:
                from .partition_seed import leaf_insert
                directed = leaf_insert(conn, sy, tables[selected])
            parent = _hash_parent(t)
            if parent and parent in tables:
                # hash partitions: rows cannot be aimed at a leaf, so route them through the parent
                p = tables[parent]
                target = f'{quote_ident(p["schema"])}.{quote_ident(p["name"])}'
                base = hash_parents.get(target, 0)
                hash_parents[target] = base + sy.n
            for attempt in range(6):
                try:
                    if directed is not None:
                        written = conn.execute(directed).rowcount
                        if written != rows[key]:
                            warnings.append(f"{key}: inserted {written} of {rows[key]} planned synthetic rows")
                    elif target:
                        base = hash_parents[target] - sy.n
                        cursor = conn.execute(sy.insert_sql(1 + base, sy.n + base, target=target))
                        if cursor.rowcount == rows[key]:
                            routed.add(key)
                    else:
                        conn.execute(sy.insert_sql())
                    break
                except psycopg.errors.CheckViolation as exc:
                    cname = exc.diag.constraint_name
                    row = None
                    if cname:
                        row = fetchall(conn, """SELECT pg_get_constraintdef(oid) FROM pg_constraint
                                                WHERE conrelid = %s::regclass AND conname = %s AND contype = 'c'""",
                                       (sy.qname, cname))
                    if not row:
                        # A named CHECK failure, another table or an unknown
                        # parent is never classified as a local partition miss.
                        if (not target and not cname and t.get("is_partition") and t.get("partition_of") in tables
                                and (exc.diag.schema_name, exc.diag.table_name) == (t["schema"], t["name"])):
                            bound_warnings[len(warnings)] = [key]
                        warnings.append(f"{key}: left empty, synthetic rows violate {cname or 'a partition bound'}")
                        break
                    conn.execute(f"ALTER TABLE {sy.qname} DROP CONSTRAINT {quote_ident(cname)}")
                    dropped.append((sy.qname, cname, row[0][0]))
                    warnings.append(f"{key}: check constraint {cname} is NOT VALID in the twin "
                                    "(synthetic values do not satisfy it)")
                except psycopg.Error as exc:
                    warnings.append(f"{key}: left empty, {_msg(exc)}")
                    break
            for note in sy.notes:
                warnings.append(f"{key}: {note}")
            # move sequences past the generated keys
            for c in t["columns"]:
                if c["identity"] or (c["default"] or "").startswith("nextval("):
                    try:
                        conn.execute("SELECT setval(pg_get_serial_sequence(%s, %s), %s)",
                                     (sy.qname, c["name"], max(sy.max_key.get(c["name"], sy.n), sy.n, 1)))
                    except psycopg.Error:
                        pass
        return dropped


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _msg(exc: Exception) -> str:
    return str(exc).strip().split("\n")[0][:300]


def session_settings(profile: dict, fraction: float, twin_version: int) -> list[str]:
    """Settings for the migration session on the twin, so it works in production's regime.

    The twin is a scale model. A scale model only transfers if the ratios that decide which
    algorithm runs are kept: the size at which Postgres starts parallel workers is scaled
    with the data, and memory limits are production's own.
    """
    out = []
    mwm = setting_bytes(profile, "maintenance_work_mem", 64 << 20)
    wm = setting_bytes(profile, "work_mem", 4 << 20)
    out.append(f"SET maintenance_work_mem = '{max(mwm // 1024, 1024)}kB'")
    out.append(f"SET work_mem = '{max(wm // 1024, 64)}kB'")
    pmw = setting_int(profile, "max_parallel_maintenance_workers", 2)
    out.append(f"SET max_parallel_maintenance_workers = {pmw}")
    thr = setting_bytes(profile, "min_parallel_table_scan_size", 8 << 20)
    scaled = max(int(thr * max(fraction, 1e-6)) // 8192, 0)
    out.append(f"SET min_parallel_table_scan_size = '{scaled * 8}kB'")
    sc = profile.get("settings", {}).get("synchronous_commit", {}).get("setting")
    if sc in ("on", "off", "local", "remote_write", "remote_apply"):
        out.append(f"SET synchronous_commit = {sc}")
    return out


_PLANNER_COSTS_V7 = ("random_page_cost", "seq_page_cost", "cpu_tuple_cost", "cpu_index_tuple_cost",
                     "cpu_operator_cost", "parallel_setup_cost", "parallel_tuple_cost")


def planner_settings(profile: dict, fraction: float) -> list[str]:
    """v7: production's planner cost constants for workload replay on the twin (tune only).

    A twin with the server's default random_page_cost (4) prefers a sequential scan where production
    (often 1.1 on SSD) takes an index-only scan, so an index that helps production looks useless on
    the twin. Constants are copied; size thresholds (effective_cache_size, the parallel index scan
    threshold) are scaled with the data, like min_parallel_table_scan_size above; JIT is off on the twin.
    """
    out = []
    st = profile.get("settings", {})
    for k in _PLANNER_COSTS_V7:
        v = (st.get(k) or {}).get("setting")
        try:
            out.append(f"SET {k} = {float(v)!r}")
        except (TypeError, ValueError):
            pass
    f = max(min(fraction, 1.0), 1e-6)
    if st.get("effective_cache_size"):
        ecs = setting_bytes(profile, "effective_cache_size", 4 << 30)
        out.append(f"SET effective_cache_size = '{max(int(ecs * f) // 8192, 1) * 8}kB'")
    if st.get("min_parallel_index_scan_size"):
        mpi = setting_bytes(profile, "min_parallel_index_scan_size", 512 << 10)
        out.append(f"SET min_parallel_index_scan_size = '{max(int(mpi * f) // 8192, 0) * 8}kB'")
    # JIT compile time is a fixed per-query cost: it would be multiplied by the row ratio when twin
    # timings are extrapolated, and it never changes the plan shape, so the twin runs without it.
    out.append("SET jit = off")
    return out
