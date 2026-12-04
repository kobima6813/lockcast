"""Synthetic rows for the twin, generated from planner statistics only.

Every column value is a deterministic SQL expression of the row number ``i``. That has two
consequences the rest of lockcast relies on:

* a child table can compute the key of parent row ``j`` without looking it up, so foreign
  keys are valid by construction, whatever order tables are loaded in;
* building the same twin twice gives the same bytes, so timings are comparable run to run.

What is reproduced from the profile: row count (scaled), null fraction, number of distinct
values, average width, physical ordering (pg_stats.correlation, which decides how fast an
index build sorts), most common values and histogram shape for non-sensitive columns, enum
labels, uniqueness and foreign keys. After a pilot load the padding of variable-width columns
is adjusted until bytes per row on disk match production.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field

from .sqlsplit import quote_ident, quote_literal

HELPERS = """
CREATE SCHEMA IF NOT EXISTS _lockcast;
CREATE OR REPLACE FUNCTION _lockcast.u(i bigint, salt int) RETURNS float8 LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
$f$ SELECT (hashint8(i * 1000003 + salt)::bigint & 2147483647) / 2147483648.0 $f$;
CREATE OR REPLACE FUNCTION _lockcast.txt(v bigint, w int) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
$f$ SELECT CASE WHEN w <= 0 THEN '' ELSE left(repeat(md5(v::text), (w + 31) / 32), w) END $f$;
CREATE OR REPLACE FUNCTION _lockcast.code(i bigint, len int) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
$f$ SELECT string_agg(substr('ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789',
                              1 + ((i / (36::numeric ^ p)::bigint) % 36)::int, 1), '' ORDER BY p DESC)
    FROM generate_series(0, len - 1) p $f$;
CREATE OR REPLACE FUNCTION _lockcast.enc(v bigint, len int, alpha text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
$f$ SELECT string_agg(CASE WHEN length(alpha)::numeric ^ p > 9223372036854775807::numeric
                            -- v0.10.6: positions a bigint carrier can never reach (they were all-zero, and overflowed
                            -- numeric(40,0) for long keys): a deterministic filler; the low digits keep the bijection
                            THEN substr(alpha, 1 + ((hashtext(v::text || ':' || p) & 2147483647) % length(alpha))::int, 1)
                            ELSE substr(alpha, 1 + (trunc(v::numeric / (length(alpha)::numeric ^ p)) % length(alpha))::int, 1)
                       END, '' ORDER BY p DESC)
    FROM generate_series(0, len - 1) p $f$;
CREATE OR REPLACE FUNCTION _lockcast.rnd(seed text, len int, alpha text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
$f$ SELECT translate(left(repeat(md5(seed), (len + 31) / 32), len), '0123456789abcdef',
                     left(repeat(alpha, (16 + length(alpha) - 1) / length(alpha)), 16)) $f$;
CREATE OR REPLACE FUNCTION _lockcast.ntxt(v bigint, w int) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
$f$ SELECT CASE WHEN w <= 0 THEN '' ELSE left((SELECT string_agg(md5(v::text || ':' || g), '') FROM generate_series(1, (w + 31) / 32) g), w) END $f$;
CREATE OR REPLACE FUNCTION _lockcast.utxt(v bigint, w int) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
$f$ SELECT v::text || CASE WHEN w > length(v::text) + 1
                           THEN '_' || left(repeat(md5(v::text), (w + 31) / 32), w - length(v::text) - 1)
                           ELSE '' END $f$;
"""

DROP_HELPERS = "DROP SCHEMA IF EXISTS _lockcast CASCADE"

_INT_TYPES = {"int2", "int4", "int8", "oid"}
_NUM_TYPES = {"numeric", "float4", "float8", "money"}
_TEXT_TYPES = {"text", "varchar", "bpchar", "name", "citext"}
_TIME_TYPES = {"timestamp", "timestamptz", "date", "time", "timetz"}
_INT_MAX = {"int2": 32767, "int4": 2147483647, "int8": 9223372036854775807, "oid": 4294967295}


def _salt(table: str, col: str, k: int = 0) -> int:
    h = 0
    for ch in f"{table}.{col}.{k}":
        h = (h * 131 + ord(ch)) % 1000003
    return h


@dataclass
class ColumnPlan:
    name: str
    include: bool = True
    unique: bool = False
    paddable: bool = False          # width follows the table's pad factor
    payload: float = 0.0            # average payload bytes the pad factor scales
    how: str = ""                   # short description of how values are made (for reports)
    _fn: object = field(default=None, repr=False)

    def expr(self, i: str, U=None) -> str:
        """SQL for this column's value at row number ``i``.

        ``U(salt)`` supplies a uniform [0,1) value for that row; by default it is computed
        inline from ``i``, which is what a child table uses to recompute a parent's key.
        """
        if U is None:
            def U(salt, _i=i):
                return f"_lockcast.u({_i}, {salt})"
        return self._fn(i, U)


class Unsupported(Exception):
    pass


class TableSynth:
    """Row generator for one table at one twin size."""

    def __init__(self, key: str, tprof: dict, n: int, prod_rows: float, parents: dict[str, "TableSynth"],
                 enums: dict[str, list[str]], pad: float = 1.0):
        self.key = key
        self.t = tprof
        self.n = max(int(n), 0)
        self.prod_rows = max(float(prod_rows), 1.0)
        self.parents = parents
        self.enums = enums
        self.pad = pad
        self.qname = f'{quote_ident(tprof["schema"])}.{quote_ident(tprof["name"])}'
        self.notes: list[str] = []
        self.cols: dict[str, ColumnPlan] = {}
        self.max_key: dict[str, int] = {}
        self._plan()

    # ---- planning -------------------------------------------------------------------

    def _plan(self) -> None:
        t = self.t
        colmap = {c["name"]: c for c in t["columns"]}
        self.unique_cols: set[str] = set()
        fk_of: dict[str, tuple[str, str, tuple]] = {}   # col -> (parent key, parent col, group id)
        for k in t["constraints"]:
            if k["type"] == "f" and k["ref_table"] and len(k["cols"]) == len(k["ref_cols"]):
                gid = tuple(k["cols"])
                for c, rc in zip(k["cols"], k["ref_cols"]):
                    fk_of.setdefault(c, (k["ref_table"], rc, gid))
        self.fk_of = fk_of
        # uniqueness: one carrier column per unique index is made a bijection of the row number
        radix_groups: list[list[str]] = []
        uniq_sets = [ix["cols"] for ix in t["indexes"] if ix["unique"] and ix["cols"]]
        uniq_sets.sort(key=len)
        for cols in uniq_sets:
            if any(c in self.unique_cols for c in cols):
                continue
            free = [c for c in cols if c not in fk_of and colmap.get(c)]
            if free:
                # prefer the column whose statistics say it is the most distinct
                def distinctness(cn):
                    nd = colmap[cn]["stats"].get("n_distinct")
                    if nd is None:
                        return 0.0
                    return -nd if nd < 0 else nd / self.prod_rows
                self.unique_cols.add(max(free, key=distinctness))
            else:
                radix_groups.append(list(cols))
        self.radix: dict[str, tuple[int, int]] = {}      # col -> (divisor, modulus) over parent domains
        for cols in radix_groups:
            div = 1
            cap = 1
            for c in cols:
                p = self.parents.get(fk_of[c][0])
                dom = max(p.n if p else 1, 1)
                self.radix[c] = (div, dom)
                div *= dom
                cap *= dom
            if self.n > cap:
                self.notes.append(f"rows capped at {cap} to keep ({', '.join(cols)}) unique")
                self.n = cap
        for c in t["columns"]:
            self.cols[c["name"]] = self._plan_col(c)

    def _distinct(self, st: dict) -> int:
        nd = st.get("n_distinct")
        if nd is None or nd == 0:
            return max(self.n, 1)
        if nd < 0:
            return max(1, int(round(-nd * self.n)))
        # an absolute count means a fixed domain (status, country): keep it, scaled only if huge
        frac = nd / self.prod_rows
        if frac > 0.05:
            return max(1, int(round(frac * self.n)))
        return max(1, int(min(nd, max(self.n, 1))))

    def _pos(self, i: str, U, corr: float | None, salt: int) -> str:
        """A value in [0,1) that follows the row order as strongly as production's correlation."""
        n = max(self.n, 1)
        if corr is None or abs(corr) <= 0.2:
            return U(salt)
        lin = f"(({i}) - 0.5) / {n}.0"
        if corr < 0:
            lin = f"(1.0 - {lin})"
        if abs(corr) >= 0.9:
            return lin
        a = round(abs(corr), 3)
        # A convex combination of two Uniform(0,1) draws is *not* Uniform(0,1): it piles
        # values near 0.5 and wrecks histogram / predicate selectivity (e.g. a date cutoff
        # that should hit 20% of rows hitting 8%). Use a mixture so the margin stays uniform
        # while still following row order with probability |corr|.
        return f"(CASE WHEN {U(salt + 1_000_003)} < {a} THEN {lin} ELSE {U(salt)} END)"

    def _plan_col(self, c: dict) -> ColumnPlan:
        name, st = c["name"], c["stats"]
        cp = ColumnPlan(name=name)
        if c["generated"]:
            cp.include = False
            cp.how = "generated column"
            return cp
        typ = c["type"]
        base = c["base"] or c["typname"]
        nullf = float(st.get("null_frac") or 0.0)
        if c["notnull"]:
            nullf = 0.0
        s_null, s_val, s_mcv = _salt(self.key, name, 1), _salt(self.key, name, 2), _salt(self.key, name, 3)

        def wrap(fn):
            if nullf <= 0:
                return fn
            if nullf >= 1:
                return lambda i, U: f"NULL::{typ}"
            return lambda i, U: f"CASE WHEN {U(s_null)} < {nullf:.6f} THEN NULL ELSE {fn(i, U)} END"

        try:
            if name in self.fk_of:
                fn, how = self._fk_expr(c, s_val)
                cp.unique = False
            elif name in self.unique_cols:
                fn, how = self._unique_expr(c, base)
                cp.unique = True
                nullf = 0.0 if c["notnull"] else nullf
            else:
                fn, how, cp.paddable, cp.payload = self._value_expr(c, base, s_val, s_mcv)
            cp._fn = wrap(fn)
            cp.how = how
        except Unsupported as exc:
            if c["default"] is not None or c["identity"]:
                cp.include = False
                cp.how = "column default"
            elif not c["notnull"]:
                cp._fn = lambda i, U: f"NULL::{typ}"
                cp.how = "NULL (type not synthesized)"
                self.notes.append(f"{name}: {exc}; filled with NULL")
            else:
                raise Unsupported(f"{self.key}.{name}: {exc}") from None
        return cp

    def _fk_expr(self, c: dict, salt: int):
        parent_key, parent_col, _ = self.fk_of[c["name"]]
        parent = self if parent_key == self.key else self.parents.get(parent_key)
        if parent is None or parent.n <= 0:
            raise Unsupported(f"parent {parent_key} is not materialized")
        pn = parent.n
        if c["name"] in self.radix:
            div, mod = self.radix[c["name"]]

            def j(i, U):
                return f"(1 + ((({i}) - 1) / {div}) % {mod})"
        else:
            d = min(self._distinct(c["stats"]), pn)

            def j(i, U):
                # d distinct parents, spread over the parent's whole key range. Pointing only at
                # the first d parents would let a merge join stop early on the twin and make
                # Postgres choose a plan there that production would never use.
                return f"(1 + (floor({d} * {U(salt)})::bigint * {pn}) / {d})"
        if parent is self:
            # self reference: point at another row of this table, using the key column's own rule
            def fn(i, U):
                return self._self_key(parent_col, j(i, U))
        else:
            pcol = parent.cols.get(parent_col)
            if pcol is None or pcol._fn is None:
                raise Unsupported(f"parent column {parent_key}.{parent_col} has no generator")

            def fn(i, U):
                return f"({pcol.expr(j(i, U))})::{c['type']}"
        return fn, f"foreign key into {parent_key} ({pn} rows)"

    def _self_key(self, col: str, j: str) -> str:
        cp = self.cols.get(col)
        if cp is None or cp._fn is None:
            return j
        return cp.expr(j)

    def _unique_order(self, c: dict, i: str) -> str:
        """The row number a unique text key is built from, in the order production's data has.

        A unique index build sorts the keys. Sorted input is the cheapest case for a sort, random input the dearest.
        ``pg_stats.correlation`` says how closely production's key order follows its physical order; when that is not
        near 1 (keys such as emails, tokens, slugs, or numbers sorted as text), handing the build keys in row order
        would make the twin's build much cheaper than production's and the forecast too low. So below 0.9 the keys are a
        pseudo-random permutation of 1..n (a multiplicative bijection, so they stay unique). A random order is the
        upper bound for a partly sorted column: it errs towards flagging. At 0.9 or above, or with no statistic, the
        keys follow the row number as before.

        EXPERIMENTAL and OFF by default. The forecast model that passed the preregistered Part D test builds unique text
        keys in row order; this permutation was never validated against that test (it raises unique-index forecasts by
        roughly 10 to 25% and over-flags some safe cases). Switch it on with ``--experimental-unique-order`` or
        ``LOCKCAST_EXPERIMENTAL_UNIQUE_ORDER=1``."""
        if os.environ.get("LOCKCAST_EXPERIMENTAL_UNIQUE_ORDER", "").lower() not in ("1", "true", "yes", "on"):
            return i
        corr = c["stats"].get("correlation")
        n = max(self.n, 1)
        if corr is None or abs(corr) >= 0.9 or n < 3:
            return i
        a = int(n * 0.6180339887)
        while a > 1 and math.gcd(a, n) != 1:
            a -= 1
        if a <= 1:
            return i
        return f"(((({i}) - 1)::bigint * {a}) % {n} + 1)"

    def _unique_expr(self, c: dict, base: str):
        typ, typmod = c["type"], c["typmod"]
        hist = c["stats"].get("hist")
        if base in _INT_TYPES:
            if self.n > _INT_MAX[base]:
                raise Unsupported("more rows than the integer type can number")
            # spread the keys evenly over production's key range, so a predicate like
            # "id > 15000000" selects the same share of rows on the twin as in production
            try:
                lo, hi = int(hist[0]), int(hist[-1])
            except (TypeError, ValueError, IndexError):
                lo, hi = 1, self.n
            stride = max(1, (hi - lo) // max(self.n - 1, 1))
            self.max_key[c["name"]] = lo + (max(self.n, 1) - 1) * stride
            if stride == 1 and lo == 1:
                return (lambda i, U: f"({i})::{typ}"), "unique: row number"
            return (lambda i, U: f"({lo} + (({i}) - 1) * {stride})::{typ}"), f"unique: every {stride}th key from {lo}"
        if base in ("numeric", "float8", "float4"):
            return (lambda i, U: f"({i})::{typ}"), "unique: row number"
        if base == "uuid":
            s = _salt(self.key, c["name"], 9)
            return (lambda i, U: f"md5('{s}:' || ({i})::text)::uuid"), "unique: uuid from row number"
        if base in _TEXT_TYPES:
            limit = typmod - 4 if typmod and typmod > 4 else None
            shaped = self._skel_unique(c, typ, limit)
            if shaped is not None:
                return shaped
            digits = len(str(max(self.n, 1)))
            width = int(round(max((c["stats"].get("avg_width") or 8) - 1, 1)))
            if base == "bpchar" and limit:
                width = limit
            if limit is not None and limit < digits + 0:
                need = max(1, math.ceil(math.log(max(self.n, 2), 36)))
                if need > limit:
                    cap = 36 ** limit
                    self.notes.append(f"rows capped at {cap}: {c['name']} is {typ} and must stay unique")
                    self.n = min(self.n, cap)
                return (lambda i, U: f"_lockcast.code(({self._unique_order(c, i)}) - 1, {limit})::{typ}"), "unique: short code"
            if limit is not None:
                width = min(width, limit)
            width = max(width, digits)
            return (lambda i, U: f"_lockcast.utxt({self._unique_order(c, i)}, {width})::{typ}"), "unique: text from row number"
        if base in ("timestamp", "timestamptz"):
            if hist and len(hist) >= 2 and self.n > 1:
                lo_l, hi_l = quote_literal(hist[0]), quote_literal(hist[-1])
                return (lambda i, U: f"({lo_l}::{typ} + ({hi_l}::{typ} - {lo_l}::{typ}) * ((({i}) - 1)::float8 / {self.n}))::{typ}"), "unique: timestamps over the production range"
            return (lambda i, U: f"(timestamp '2015-01-01' + ({i}) * interval '1 second')::{typ}"), "unique: timestamps"
        if base == "date":
            return (lambda i, U: f"(date '1900-01-01' + ({i})::int)::{typ}"), "unique: dates"
        raise Unsupported(f"cannot make unique values of type {typ}")

    # ---- v6: value shape from the profile's value-free skeleton -----------------------

    @staticmethod
    def _skel(c: dict, limit: int | None):
        sk = ((c["stats"].get("shape") or {}).get("skeleton") or {})
        parts = sk.get("parts")
        if not parts:
            return None
        total = sum(len(p["lit"]) if "lit" in p else len(p.get("prefix", "")) + p["len"] for p in parts)
        if limit is not None and total > limit:
            return None
        if any("alpha" in p and not p["alpha"] for p in parts):
            return None
        return sk

    def _skel_sql(self, parts, seed_sql: str, salt: int, carrier: int | None = None, carrier_sql: str | None = None) -> str:
        out = []
        for j, p in enumerate(parts):
            if "lit" in p:
                out.append(quote_literal(p["lit"]))
                continue
            if p.get("prefix"):
                out.append(quote_literal(p["prefix"]))
            if carrier is not None and j == carrier:
                out.append(f"_lockcast.enc({carrier_sql}, {p['len']}, {quote_literal(p['alpha'])})")
            else:
                out.append(f"_lockcast.rnd(({seed_sql})::text || '/{salt}.{j}', {p['len']}, {quote_literal(p['alpha'])})")
        return "(" + " || ".join(out) + ")"

    def _skel_unique(self, c: dict, typ: str, limit: int | None):
        sk = self._skel(c, limit)
        if not sk or sk.get("share", 0) < 0.9:
            return None
        parts = sk["parts"]
        n = max(self.n, 1)
        for j, p in enumerate(parts):
            if "alpha" in p and len(p["alpha"]) ** p["len"] >= n:
                salt = _salt(self.key, c["name"], 11)
                return (lambda i, U, j=j: f"{self._skel_sql(parts, i, salt, carrier=j, carrier_sql=f'(({self._unique_order(c, i)}) - 1)')}::{typ}"), "unique: production value shape"
        return None

    def _skel_value(self, c: dict, typ: str, limit: int | None, v):
        sk = self._skel(c, limit)
        if not sk:
            return None
        parts, share = sk["parts"], float(sk.get("share", 1.0))
        salt = _salt(self.key, c["name"], 12)
        if share >= 0.98:
            return (lambda i, U: f"{self._skel_sql(parts, v(i, U), salt)}::{typ}"), "production value shape"
        s_mix = _salt(self.key, c["name"], 13)
        w = max(1, int((c["stats"].get("avg_width") or 8) - 1))
        if limit is not None:
            w = min(w, limit)
        return (lambda i, U: f"(CASE WHEN {U(s_mix)} < {share:.4f} THEN {self._skel_sql(parts, v(i, U), salt)} "
                             f"ELSE _lockcast.txt({v(i, U)}, {w}) END)::{typ}"), f"production value shape ({share:.0%})"

    # ---- v7: JSON columns follow production's key shapes (keys, value types, widths, distinct shares) ----------
    def _json_shape_expr(self, js: dict, typ: str, salt: int):
        shapes = [sh for sh in js["shapes"] if sh.get("keys")]
        if not shapes:
            raise Unsupported("json shape without keys")
        tot = sum(sh["share"] for sh in shapes) or 1.0
        n = max(self.n, 1)

        def val(k: dict, i: str, U, ks: int, share: float) -> str:
            d = int(k.get("d") or 1)
            nn = max(int(k.get("n") or 1), 1)
            ratio = d / nn
            dk = max(1, int(round(ratio * n * share))) if ratio > 0.5 else max(1, d)
            idx = f"(1 + least(floor({dk} * {U(ks)})::bigint, {dk} - 1))" if dk < n else f"({i})::bigint"
            w = max(0, int(round(k.get("w") or 0)))
            t = k.get("type")
            if t == "number":
                return f"{idx}"
            if t == "boolean":
                return f"({U(ks)} < 0.5)"
            if t == "null":
                return "NULL::text"
            if w > 64:
                return f"_lockcast.ntxt({idx} * 7919 + {ks % 997}, {w})"
            return f"_lockcast.txt({idx} + {ks % 997}, {max(w, 1)})"

        def fn(i, U):
            parts, acc = [], 0.0
            for si, sh in enumerate(shapes):
                share = sh["share"] / tot
                args = ", ".join(f"{quote_literal(k['k'])}, {val(k, i, U, salt + 7 * (si * 31 + ki + 1), share)}"
                                 for ki, k in enumerate(sh["keys"]))
                obj = f"jsonb_build_object({args})"
                acc += share
                if si == len(shapes) - 1:
                    parts.append(f"ELSE {obj}")
                else:
                    parts.append(f"WHEN {U(salt + 5)} < {acc:.6f} THEN {obj}")
            body = parts[0][5:] if len(parts) == 1 else "CASE " + " ".join(parts) + " END"
            return f"({body})::{typ}"
        w_mean = sum(sh["share"] / tot * sum(k.get("w") or 0 for k in sh["keys"]) for sh in shapes)
        return fn, f"json with production key shapes ({len(shapes)} shapes, about {w_mean:.0f} value bytes)", False, 0

    def _lit_array(self, vals: list[str], typ: str) -> str:
        return "ARRAY[" + ", ".join(quote_literal(v) for v in vals) + f"]::{typ}[]"

    def _value_expr(self, c: dict, base: str, s_val: int, s_mcv: int):
        """-> (fn, how, paddable, payload_bytes)"""
        st, typ, typmod = c["stats"], c["type"], c["typmod"]
        mcv, mcf, hist = st.get("mcv"), st.get("mcf"), st.get("hist")
        corr = st.get("correlation")
        width = float(st.get("avg_width") or 0)
        d = self._distinct(st)

        # enums: labels are part of the schema
        if c["typtype"] == "e":
            labels = self.enums.get(c["typqual"]) or (mcv or [])
            if not labels:
                raise Unsupported("enum without labels")
            if mcv and mcf:
                return self._mcv_case(mcv, mcf, typ, s_mcv, rest=quote_literal(mcv[0]) + f"::{typ}"), "enum by frequency", False, 0
            arr = self._lit_array(labels, typ)
            m = len(labels)
            return (lambda i, U: f"({arr})[1 + floor({m} * {U(s_val)})::int]"), "enum uniform", False, 0
        if base == "bool":
            p_true = 0.5
            if mcv and mcf:
                p_true = sum(f for v, f in zip(mcv, mcf) if v in ("t", "true"))
                tot = sum(mcf) or 1.0
                p_true = p_true / tot
            return (lambda i, U: f"({U(s_val)} < {p_true:.6f})"), f"boolean, {p_true:.0%} true", False, 0

        rangey = base in _INT_TYPES or base in _NUM_TYPES or base in _TIME_TYPES or base == "interval"
        if hist and len(hist) >= 2 and rangey:
            rest_fn = self._hist_fn(hist, typ, base, corr, s_val)
            how = "histogram"
        elif hist and len(hist) >= 1 and not st.get("redacted"):
            arr = self._lit_array(hist, typ)
            m = len(hist)

            def rest_fn(i, U, arr=arr, m=m):
                return f"({arr})[1 + least(floor({m} * {self._pos(i, U, corr, s_val)})::int, {m} - 1)]"
            how = "histogram values"
        else:
            rest_fn = None
            how = ""
        if mcv and mcf and not st.get("redacted"):
            total = sum(mcf)
            if rest_fn is None:
                rest_sql = quote_literal(mcv[0]) + f"::{typ}"
                fn = self._mcv_case(mcv, [f / total for f in mcf], typ, s_mcv, rest=rest_sql)
            else:
                fn = self._mcv_case(mcv, mcf, typ, s_mcv, rest_fn=rest_fn)
            return fn, "most common values" + (" + " + how if how else ""), False, 0
        if rest_fn is not None:
            return rest_fn, how, False, 0

        # no value samples (redacted or never analyzed): synthesize from type, width and distinct count
        pos = lambda i, U: self._pos(i, U, corr, s_val)   # noqa: E731
        v = lambda i, U: f"(1 + least(floor({d} * {pos(i, U)})::bigint, {d} - 1))"   # noqa: E731
        shape = (st.get("shape") or {}).get("charset")
        if base in _INT_TYPES:
            cap = _INT_MAX[base]
            dd = min(d, cap)
            return (lambda i, U: f"(1 + least(floor({dd} * {pos(i, U)})::bigint, {dd} - 1))::{typ}"), f"{dd} distinct integers", False, 0
        if base in _NUM_TYPES:
            return (lambda i, U: f"({v(i, U)})::{typ}"), f"{d} distinct numbers", False, 0
        if base in _TEXT_TYPES:
            limit = typmod - 4 if typmod and typmod > 4 else None
            payload = max(width - 1, 1) if width else 16
            shaped = self._skel_value(c, typ, limit, v)
            if shaped is not None:
                return shaped[0], shaped[1], False, 0
            if base == "bpchar" and limit:
                w = limit
                return (lambda i, U: f"_lockcast.code({v(i, U)}, {w})::{typ}"), f"{d} distinct codes", False, 0
            if shape in ("integer", "numeric"):
                digs = max(1, min(int(round(payload)), 9))
                return (lambda i, U: f"(({v(i, U)}) % {10 ** digs})::text::{typ}"), "numeric strings", False, 0
            if shape == "uuid":
                return (lambda i, U: f"(md5(({v(i, U)})::text)::uuid)::text::{typ}"), "uuid strings", False, 0
            if shape == "datetime":
                return (lambda i, U: f"((timestamp '2020-01-01' + ({v(i, U)}) * interval '1 minute')::text)::{typ}"), "timestamp strings", False, 0
            w = max(1, int(round(payload * self.pad)))
            if limit is not None:
                w = min(w, limit)
            return (lambda i, U: f"_lockcast.txt({v(i, U)}, {w})::{typ}"), f"text, {w} chars, {d} distinct", True, payload
        if base in ("json", "jsonb") and (st.get("json_shapes") or {}).get("shapes"):
            return self._json_shape_expr(st["json_shapes"], typ, s_val)
        if base in ("json", "jsonb"):
            payload = max(width - 20, 4) if width else 40
            w = max(1, int(round(payload * self.pad)))
            return (lambda i, U: f"jsonb_build_object('k', _lockcast.txt({v(i, U)}, {w}))::{typ}"), f"json, about {w} bytes", True, payload
        if base == "bytea":
            payload = max(width - 1, 1) if width else 16
            w = max(1, int(round(payload * self.pad)))
            return (lambda i, U: f"decode(_lockcast.txt({v(i, U)}, {2 * w}), 'hex')"), f"bytea, {w} bytes", True, payload
        if base == "uuid":
            return (lambda i, U: f"md5(({v(i, U)})::text)::uuid"), f"{d} distinct uuids", False, 0
        if base in ("timestamp", "timestamptz"):
            return (lambda i, U: f"(timestamp '2020-01-01' + ({v(i, U)}) * interval '1 minute')::{typ}"), "timestamps", False, 0
        if base == "date":
            return (lambda i, U: f"(date '2000-01-01' + (({v(i, U)}) % 20000)::int)::{typ}"), "dates", False, 0
        if base in ("time", "timetz"):
            return (lambda i, U: f"(time '00:00' + (({v(i, U)}) % 86400) * interval '1 second')::{typ}"), "times", False, 0
        if base == "interval":
            return (lambda i, U: f"(({v(i, U)}) * interval '1 second')::{typ}"), "intervals", False, 0
        if base in ("inet", "cidr"):
            return (lambda i, U: f"('10.' || (({v(i, U)}) % 250) || '.' || ((({v(i, U)}) / 250) % 250) || '.' || "
                              f"((({v(i, U)}) / 62500) % 250))::{typ}"), "addresses", False, 0
        if base == "macaddr":
            return (lambda i, U: f"('08:00:2b:' || substr(md5(({v(i, U)})::text), 1, 2) || ':' || "
                              f"substr(md5(({v(i, U)})::text), 3, 2) || ':' || substr(md5(({v(i, U)})::text), 5, 2))::{typ}"), "mac addresses", False, 0
        if base == "xml":
            return (lambda i, U: f"('<v>' || ({v(i, U)}) || '</v>')::xml"), "xml", False, 0
        if base in ("tsvector",):
            return (lambda i, U: f"to_tsvector('simple', _lockcast.txt({v(i, U)}, 12))"), "tsvector", False, 0
        if c["category"] == "A" and c["elem"]:
            elem = c["elem"]
            el_typ = typ[:-2] if typ.endswith("[]") else None
            if el_typ and elem in _INT_TYPES | _NUM_TYPES:
                return (lambda i, U: f"ARRAY[{v(i, U)}]::{typ}"), "one-element arrays", False, 0
            if el_typ and elem in _TEXT_TYPES:
                payload = max(width - 25, 1) if width else 8
                w = max(1, int(round(payload * self.pad)))
                return (lambda i, U: f"ARRAY[_lockcast.txt({v(i, U)}, {w})]::{typ}"), "one-element arrays", True, payload
            if el_typ and elem == "uuid":
                return (lambda i, U: f"ARRAY[md5(({v(i, U)})::text)::uuid]::{typ}"), "one-element arrays", False, 0
            return (lambda i, U: f"'{{}}'::{typ}"), "empty arrays", False, 0
        if c["category"] == "R":
            if base in ("int4range", "int8range", "numrange"):
                return (lambda i, U: f"{base}(({v(i, U)})::int, ({v(i, U)})::int + 1)"), "ranges", False, 0
            if base in ("tsrange", "tstzrange"):
                return (lambda i, U: f"{base}(timestamp '2020-01-01' + ({v(i, U)}) * interval '1 hour', "
                                  f"timestamp '2020-01-01' + ({v(i, U)} + 1) * interval '1 hour')"), "ranges", False, 0
            if base == "daterange":
                return (lambda i, U: f"daterange(date '2000-01-01' + (({v(i, U)}) % 20000)::int, "
                                  f"date '2000-01-01' + (({v(i, U)}) % 20000)::int + 1)"), "ranges", False, 0
        raise Unsupported(f"no generator for type {typ}")

    def _mcv_case(self, mcv, mcf, typ, salt, rest: str | None = None, rest_fn=None):
        cum, acc = [], 0.0
        for f in mcf:
            acc += float(f)
            cum.append(acc)
        vals = [quote_literal(v) + f"::{typ}" for v in mcv]

        def fn(i, U):
            u = U(salt)
            parts = [f"WHEN {u} < {c:.8f} THEN {v}" for c, v in zip(cum, vals)]
            tail = rest_fn(i, U) if rest_fn is not None else rest
            return f"(CASE {' '.join(parts)} ELSE {tail} END)"
        return fn

    def _hist_fn(self, hist, typ, base, corr, salt):
        arr = "(" + self._lit_array(hist, typ) + ")"
        m = len(hist) - 1

        def fn(i, U):
            p = self._pos(i, U, corr, salt)
            k = f"least(floor(({p}) * {m})::int, {m - 1})"
            f = f"(({p}) * {m} - {k})"
            lo = f"{arr}[1 + {k}]"
            hi = f"{arr}[2 + {k}]"
            if base in _INT_TYPES:
                return f"({lo} + floor(({hi} - {lo}) * {f}))::{typ}"
            if base == "date":
                return f"({lo} + floor(({hi} - {lo}) * {f})::int)::{typ}"
            if base in ("numeric", "float4", "float8"):
                return f"({lo} + ({hi} - {lo}) * ({f})::{base})::{typ}"
            # money, timestamps, times, intervals: scale the difference by a float
            return f"({lo} + ({hi} - {lo}) * {f})::{typ}"
        return fn

    # ---- SQL ------------------------------------------------------------------------

    def insert_sql(self, lo: int = 1, hi: int | None = None, target: str | None = None) -> str | None:
        hi = self.n if hi is None else hi
        if hi < lo:
            return None
        cols = [cp for cp in self.cols.values() if cp.include and cp._fn is not None]
        tgt = target or self.qname
        if not cols:
            return f"INSERT INTO {tgt} SELECT FROM generate_series({lo}, {hi})"
        used: dict[int, str] = {}

        def U(salt):
            # each uniform is computed once per row in the inner query and reused by name
            return used.setdefault(salt, f"lc_r.u{salt}")
        names = ", ".join(quote_ident(cp.name) for cp in cols)
        exprs = ",\n       ".join(cp.expr("lc_r.i", U) for cp in cols)
        inner = ", ".join(["i"] + [f"_lockcast.u(i, {salt}) AS u{salt}" for salt in used])
        return (f"INSERT INTO {tgt} ({names}) OVERRIDING SYSTEM VALUE\n"
                f"SELECT {exprs}\n"
                f"FROM (SELECT {inner} FROM generate_series({lo}::bigint, {hi}::bigint) AS lc_g(i) OFFSET 0) lc_r")

    def paddable_payload(self) -> float:
        tot = 0.0
        for c in self.t["columns"]:
            cp = self.cols.get(c["name"])
            if cp and cp.paddable:
                nullf = 0.0 if c["notnull"] else float(c["stats"].get("null_frac") or 0.0)
                tot += cp.payload * (1 - nullf)
        return tot
