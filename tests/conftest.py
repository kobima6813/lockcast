import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def _col(name, typ, typname, cat="N", notnull=False, default=None, nd=-1.0, hist=None, mcv=None, mcf=None, width=8,
         null_frac=0.0, corr=1.0, typtype="b", typmod=-1, redacted=False):
    return {"name": name, "type": typ, "typname": typname, "typqual": f"pg_catalog.{typname}", "typtype": typtype,
            "category": cat, "typmod": typmod, "notnull": notnull, "default": default, "identity": "", "generated": "",
            "base": None, "elem": None,
            "stats": {"null_frac": null_frac, "avg_width": width, "n_distinct": nd, "correlation": corr, "mcv": mcv,
                      "mcf": mcf, "hist": hist, "redacted": redacted}}


def _table(name, rows, cols, indexes=(), constraints=(), kind="r", bytes_per_row=100):
    return {"schema": "public", "name": name, "kind": kind, "rows": float(rows), "rows_estimated": False,
            "heap_bytes": int(rows * bytes_per_row), "toast_bytes": 0, "index_bytes": int(rows * 30),
            "is_partition": False, "partition_of": None, "partition_bound": None, "persistence": "p",
            "columns": list(cols), "indexes": list(indexes), "constraints": list(constraints)}


@pytest.fixture
def toy_profile():
    """A hand-written profile: accounts (parent), invoices (child, large), plus a view."""
    accounts = _table("accounts", 1000, [
        _col("id", "bigint", "int8", notnull=True, hist=["1", "500", "1000"]),
        _col("email", "text", "text", cat="S", notnull=True, width=24, redacted=True),
        _col("region", "text", "text", cat="S", nd=4.0, mcv=["eu", "us", "il", "jp"], mcf=[0.4, 0.3, 0.2, 0.1], width=3, corr=0.1),
    ], indexes=[{"name": "accounts_pkey", "bytes": 1, "unique": True, "primary": True, "valid": True, "def": "",
                 "method": "btree", "cols": ["id"], "partial": False, "has_expr": False}],
        constraints=[{"name": "accounts_pkey", "type": "p", "validated": True, "def": "PRIMARY KEY (id)", "cols": ["id"],
                      "ref_table": None, "ref_cols": []}])
    invoices = _table("invoices", 2_000_000, [
        _col("id", "bigint", "int8", notnull=True, hist=["1", "1000000", "2000000"]),
        _col("account_id", "bigint", "int8", notnull=True, nd=1000.0, hist=["1", "500", "1000"], corr=0.0),
        _col("cents", "integer", "int4", notnull=False, nd=5000.0, hist=["0", "2500", "5000"], corr=0.0, width=4, null_frac=0.02),
        _col("ref", "character varying(40)", "varchar", cat="S", nd=-1.0, width=33, corr=0.0, redacted=True, typmod=44),
        _col("status", "text", "text", cat="S", nd=3.0, mcv=["paid", "open", "void"], mcf=[0.7, 0.2, 0.1], width=5, corr=0.2),
    ], indexes=[{"name": "invoices_pkey", "bytes": 1, "unique": True, "primary": True, "valid": True, "def": "",
                 "method": "btree", "cols": ["id"], "partial": False, "has_expr": False}],
        constraints=[{"name": "invoices_pkey", "type": "p", "validated": True, "def": "PRIMARY KEY (id)", "cols": ["id"],
                      "ref_table": None, "ref_cols": []}])
    nopk = _table("events_nopk", 500_000, [_col("at", "timestamp with time zone", "timestamptz", cat="D", nd=-1.0),
                                           _col("kind", "text", "text", cat="S", nd=5.0, width=6, redacted=True)])
    mv = _table("mv_totals", 1000, [_col("account_id", "bigint", "int8")], kind="m",
                indexes=[{"name": "mv_totals_key", "bytes": 1, "unique": True, "primary": False, "valid": True, "def": "",
                          "method": "btree", "cols": ["account_id"], "partial": False, "has_expr": False}])
    return {"lockcast_profile": 1, "database": "toy", "server_version_num": 160004, "server_version": "16.4",
            "database_bytes": 300_000_000, "settings": {}, "extensions": [], "enums": {}, "redaction": "auto",
            "schema": {"pre_data": "", "post_data": ""},
            "tables": {"public.accounts": accounts, "public.invoices": invoices, "public.events_nopk": nopk,
                       "public.mv_totals": mv}}
