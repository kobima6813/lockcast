"""Command line interface."""
from __future__ import annotations

import argparse
import os
import re
import sys

from . import __version__

EXIT_SAFE, EXIT_DANGEROUS, EXIT_FAILS, EXIT_ERROR = 0, 1, 2, 3


def parse_duration(text: str) -> float:
    m = re.fullmatch(r"\s*([0-9.]+)\s*(ms|s|sec|m|min|h)?\s*", str(text))
    if not m:
        raise argparse.ArgumentTypeError(f"not a duration: {text!r} (examples: 500ms, 1s, 2min)")
    mult = {"ms": 0.001, "s": 1, "sec": 1, None: 1, "m": 60, "min": 60, "h": 3600}[m.group(2)]
    return float(m.group(1)) * mult


def parse_size(text: str) -> int:
    m = re.fullmatch(r"\s*([0-9.]+)\s*(B|kB|KB|MB|GB|TB)?\s*", str(text))
    if not m:
        raise argparse.ArgumentTypeError(f"not a size: {text!r} (examples: 500MB, 2GB)")
    mult = {None: 1, "B": 1, "kB": 1 << 10, "KB": 1 << 10, "MB": 1 << 20, "GB": 1 << 30, "TB": 1 << 40}[m.group(2)]
    return int(float(m.group(1)) * mult)


def load_config(path: str | None) -> dict:
    candidates = [path] if path else [".lockcast.toml", "lockcast.toml"]
    for p in candidates:
        if p and os.path.exists(p):
            try:
                import tomllib
            except ModuleNotFoundError:  # Python 3.10
                import tomli as tomllib
            try:
                with open(p, "rb") as fh:
                    cfg = tomllib.load(fh)
            except (OSError, ValueError) as exc:        # ValueError covers TOMLDecodeError and bad UTF-8
                print(f"lockcast: error: cannot read config file {p}: {exc}", file=sys.stderr)
                raise SystemExit(EXIT_ERROR) from None
            if not isinstance(cfg, dict):
                print(f"lockcast: error: config file {p} must be a TOML table, not a {type(cfg).__name__}", file=sys.stderr)
                raise SystemExit(EXIT_ERROR)
            if "tables" in cfg and cfg["tables"] is not None and not isinstance(cfg["tables"], dict):
                print(f"lockcast: error: config file {p}: [tables] must be a table of per-table settings", file=sys.stderr)
                raise SystemExit(EXIT_ERROR)
            return cfg
    if path:
        # a bare string in SystemExit would exit 1, which means "dangerous"; a tool error is 3
        print(f"lockcast: error: config file not found: {path}", file=sys.stderr)
        raise SystemExit(EXIT_ERROR)
    return {}


def collect_files(args: list[str]) -> list[tuple[str, str]]:
    from .extract import collect_migration_files, extract_sql
    out = []
    for a in args:
        if a == "-":
            sql, _ = extract_sql("<stdin>", sys.stdin.read())
            out.append(("<stdin>", sql))
            continue
        if os.path.isdir(a) or any(ch in a for ch in "*?["):
            for path, sql, _runner in collect_migration_files([a]):
                out.append((path, sql))
        else:
            sql, _runner = extract_sql(a)
            out.append((a, sql))
    return out


class _Parser(argparse.ArgumentParser):
    """A usage error exits 3 (tool error), not argparse's 2, which in lockcast means "the migration would fail"."""

    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(EXIT_ERROR)


EPILOG = """\
exit codes: 0 safe | 1 dangerous (or borderline/unverified) | 2 the migration would fail | 3 tool or usage error
(--fail-on never makes 0 the answer for 1 and 2; a tool error is always 3)

typical use:
  lockcast profile --dsn "$PROD_DSN" -o lockcast.profile.json       # once, read-only, no rows
  lockcast check migrations/0042.sql --profile lockcast.profile.json --twin-dsn "$TWIN_DSN" --budget 1s
  lockcast check migrations/0042.sql --profile lockcast.profile.json --no-twin   # rough, size-only estimate

Team features (fix, plan, SARIF/HTML, profile --watch) need a license key: lockcast license --help
docs: https://github.com/kobima6813/lockcast#readme
"""


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(
        prog="lockcast", epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Forecast how long a Postgres migration will make production wait, before it runs.")
    ap.add_argument("--version", action="version", version=f"lockcast {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=_Parser)

    p = sub.add_parser("profile", help="read sizes, statistics and schema from production (read-only, no row data)")
    p.add_argument("--dsn", default=os.environ.get("LOCKCAST_PROD_DSN"), help="production or replica connection string")
    p.add_argument("-o", "--output", default="lockcast.profile.json")
    p.add_argument("--redact", choices=["auto", "all", "none"], default="auto",
                   help="value samples kept from pg_stats: auto drops them for text and sensitive-looking columns")
    p.add_argument("--watch", type=parse_duration, default=0.0, metavar="DURATION",
                   help="also sample lock holders for this long, to forecast lock-queue waits (for example 60s)")
    p.add_argument("--pg-dump", default="pg_dump", help="pg_dump binary (must be at least the server's version)")
    p.add_argument("--temp-table-probes", action="store_true",
                   help="also run sequential-scan and update host probes on production, using pg_temp tables only "
                        "(CREATE TEMP TABLE, VACUUM, UPDATE of those temp tables). Off by default: profile stays "
                        "read-only and measures CPU only. Needs a writable session, not a replica.")
    p.add_argument("-q", "--quiet", action="store_true")

    cl = sub.add_parser("cleanup", help="list (and with --yes drop) scratch databases left on the twin server by killed runs")
    cl.add_argument("--twin-dsn", default=os.environ.get("LOCKCAST_TWIN_DSN"), help="the scratch Postgres (never production)")
    cl.add_argument("--prefix", default="lockcast", help="name prefix of the scratch databases (default lockcast)")
    cl.add_argument("--max-age", type=parse_duration, default=24 * 3600.0, metavar="DURATION",
                    help="databases owned by another host are dropped only when older than this (default 24h)")
    cl.add_argument("--kept", action="store_true", help="also drop twins kept on purpose with --keep-twin")
    cl.add_argument("--unmarked", action="store_true", help="also drop lockcast-named databases without an owner mark (older versions)")
    cl.add_argument("--yes", action="store_true", help="actually drop them; without it this only lists")

    c = sub.add_parser("check", help="forecast the stalls a migration causes and give a verdict")
    c.add_argument("files", nargs="+", help="migration files, directories or globs, in the order they run")
    c.add_argument("--profile", default=os.environ.get("LOCKCAST_PROFILE"))
    c.add_argument("--twin-dsn", default=os.environ.get("LOCKCAST_TWIN_DSN"),
                   help="scratch Postgres of the same major version; never production. Omit for no-twin mode.")
    c.add_argument("--no-twin", action="store_true", help="estimate from the profile only; do not build a twin")
    c.add_argument("--config")
    c.add_argument("--budget", type=parse_duration, help="optional production-second cap; default is 100 blocked queries")
    c.add_argument("--read-budget", type=parse_duration)
    c.add_argument("--write-budget", type=parse_duration)
    c.add_argument("--strict-updates", action="store_true", help="block reviewed UPDATEs using the conservative developer UPDATE policy")
    c.add_argument("--strict", action="store_true", help="judge by the upper end of the forecast range")
    c.add_argument("--tx", choices=["auto", "file", "statement"], default=None,
                   help="how your migration tool wraps a file: one transaction (file) or none (statement)")
    c.add_argument("--format", choices=["text", "markdown", "md", "json", "sarif", "html"], default="text")
    c.add_argument("-o", "--output", help="write the report here instead of standard output")
    c.add_argument("--report", action="append", default=[], metavar="FORMAT=PATH", help="extra reports, repeatable")
    c.add_argument("--twin-fraction", type=float, help="largest share of production the twin may take (default 0.02)")
    c.add_argument("--twin-max-size", type=parse_size, help="absolute cap on the twin (default 2GB)")
    c.add_argument("--repeats", type=int, help="runs per twin size (default 3)")
    c.add_argument("--probe-dsn", default=os.environ.get("LOCKCAST_PROBE_DSN"),
                   help="optional read-only production DSN: re-measures the CPU speed ratio between production and the twin "
                        "at check time and runs a duplicate-key check before a UNIQUE build (READ ONLY, lock_timeout 100ms)")
    c.add_argument("--speed-factor", type=float,
                   help="production seconds per twin-host second (default: the profile's host benchmark compared with one "
                        "taken on the twin host now; profile measures CPU only unless --temp-table-probes was used; "
                        "2.0 means production is twice as slow)")
    c.add_argument("--no-fix", action="store_true", help="do not generate and verify a safe rewrite")
    c.add_argument("--fail-on", choices=["dangerous", "fails", "never"], default="dangerous")
    c.add_argument("--keep-twin", action="store_true", help="leave the twin databases in place (faster next run)")
    c.add_argument("--experimental-unique-order", action="store_true", help="EXPERIMENTAL, unvalidated: build unique text keys on the twin in production's key order (raises unique-index forecasts by about 10-25%%); off by default, not part of the Part D tested model")
    c.add_argument("--prefix", default="lockcast", help="name prefix of the scratch databases")
    c.add_argument("-q", "--quiet", action="store_true")

    for name, description in (("gate", "check raw SQL from stdin and return one agent decision as JSON"),
                              ("mcp", "serve check_migration over MCP stdio (install the agent extra)")):
        g = sub.add_parser(name, help=description)
        g.add_argument("--profile", default=os.environ.get("LOCKCAST_PROFILE"), help="trusted profile JSON")
        g.add_argument("--twin-dsn", default=os.environ.get("LOCKCAST_TWIN_DSN"),
                       help="required isolated scratch PostgreSQL server, never production")
        g.add_argument("--schema-dsn", default=os.environ.get("LOCKCAST_SCHEMA_DSN"),
                       help="operator-only, read-only source for schema comparison. Prefer LOCKCAST_SCHEMA_DSN with a passfile")
        g.add_argument("--require-schema-check", action="store_true",
                       help="block if no live schema connection is configured")
        g.add_argument("--pg-dump", default="pg_dump", help="path to the same pg_dump used for the profile")
        g.add_argument("--budget", type=parse_duration, help="stall cap, judged at the upper end of the forecast")
        g.add_argument("--tx", choices=["auto", "file", "statement"], default="auto")

    f = sub.add_parser("fix", help="print the safe rewrite of one migration, proven on the twin")
    f.add_argument("file")
    f.add_argument("--profile", default=os.environ.get("LOCKCAST_PROFILE"))
    f.add_argument("--twin-dsn", default=os.environ.get("LOCKCAST_TWIN_DSN"))
    f.add_argument("--config")
    f.add_argument("--budget", type=parse_duration)
    f.add_argument("--tx", choices=["auto", "file", "statement"], default=None)
    f.add_argument("-o", "--output")
    f.add_argument("--prefix", default="lockcast")
    f.add_argument("--keep-twin", action="store_true", help="leave the twin databases in place (faster next run)")
    f.add_argument("--experimental-unique-order", action="store_true", help="EXPERIMENTAL, unvalidated: build unique text keys on the twin in production's key order (raises unique-index forecasts by about 10-25%%); off by default, not part of the Part D tested model")
    f.add_argument("-q", "--quiet", action="store_true")

    pl = sub.add_parser("plan", help="check an ordered multi-step deploy plan (files run in order on the same twin)")
    pl.add_argument("files", nargs="+")
    pl.add_argument("--profile", default=os.environ.get("LOCKCAST_PROFILE"))
    pl.add_argument("--twin-dsn", default=os.environ.get("LOCKCAST_TWIN_DSN"))
    pl.add_argument("--config")
    pl.add_argument("--budget", type=parse_duration)
    pl.add_argument("--tx", choices=["auto", "file", "statement"], default=None)
    pl.add_argument("--format", choices=["text", "markdown", "md", "json", "sarif", "html"], default="text")
    pl.add_argument("-o", "--output")
    pl.add_argument("--report", action="append", default=[], metavar="FORMAT=PATH")
    pl.add_argument("--fail-on", choices=["dangerous", "fails", "never"], default="dangerous")
    pl.add_argument("--no-fix", action="store_true")
    pl.add_argument("--no-twin", action="store_true")
    pl.add_argument("--keep-twin", action="store_true")
    pl.add_argument("--experimental-unique-order", action="store_true", help="EXPERIMENTAL, unvalidated: build unique text keys on the twin in production's key order (raises unique-index forecasts by about 10-25%%); off by default, not part of the Part D tested model")
    pl.add_argument("-q", "--quiet", action="store_true")

    lc = sub.add_parser("license", help="show whether a Team license key is valid (checked offline)")
    lc.add_argument("--key", help="the key; default: LOCKCAST_LICENSE, a file, or ./.lockcast-license")
    lc.add_argument("--feature", help="exit non-zero unless the key includes this feature (for example team)")

    sub.add_parser("modes", help="list Postgres lock modes and what each makes wait")

    t = sub.add_parser("tune", help="suggest indexes for a workload, measured on the twin, with a zero-downtime apply plan")
    t.add_argument("workload", help="file with one SQL statement per line (literal values)")
    t.add_argument("--profile", default=os.environ.get("LOCKCAST_PROFILE"))
    t.add_argument("--twin-dsn", default=os.environ.get("LOCKCAST_TWIN_DSN"))
    t.add_argument("-o", "--output", help="write the apply plan (SQL) here")
    t.add_argument("--json", help="write the full measurement record here")
    t.add_argument("--prefix", default="lctune")
    t.add_argument("--probe-dsn", default=os.environ.get("LOCKCAST_PROBE_DSN"),
                   help="experimental, inactive in v8 (see check --probe-dsn)")
    t.add_argument("-q", "--quiet", action="store_true")
    return ap


def cmd_cleanup(a) -> int:
    """Only databases named like lockcast's own scratch databases are ever considered. Owned ones whose process is
    gone are listed; --yes drops them. See twin.find_stale."""
    from .pgconn import connect
    from .twin import find_stale, reap
    dsn = _need(a.twin_dsn, "--twin-dsn (or LOCKCAST_TWIN_DSN) is required")
    admin = connect(dsn, autocommit=True, app="lockcast-cleanup")
    try:
        version = int(admin.execute("SHOW server_version_num").fetchone()[0])
        stale = find_stale(admin, a.prefix, a.max_age, include_kept=a.kept, include_unmarked=a.unmarked)
        if not stale:
            print(f"lockcast: no abandoned scratch databases named {a.prefix}_* found")
            return EXIT_SAFE
        if a.yes:
            reap(admin, version, stale)
        for st in stale:
            state = "dropped" if st.dropped else ("would drop" if not a.yes else "NOT dropped")
            print(f"{state:12s} {st.name}  ({st.reason})")
        if not a.yes:
            print(f"lockcast: {len(stale)} found; run again with --yes to drop them")
        elif not all(st.dropped for st in stale):
            return EXIT_ERROR
    finally:
        admin.close()
    return EXIT_SAFE


def cmd_tune(a) -> int:
    import json as _json
    from . import profile as P
    from .tune import Tuner
    prof = P.load(_need(a.profile, "--profile (or LOCKCAST_PROFILE) is required"))
    twin = _need(a.twin_dsn, "--twin-dsn (or LOCKCAST_TWIN_DSN) is required")
    say = (lambda *_: None) if a.quiet else (lambda m: print(f"lockcast: {m}", file=sys.stderr))
    with open(a.workload) as fh:
        out = Tuner(prof, twin, prefix=a.prefix, log=say, probe_dsn=a.probe_dsn).run(fh.read())
    if a.json:
        with open(a.json, "w") as fh:
            _json.dump(out, fh, indent=1, default=str)
    if a.output:
        with open(a.output, "w") as fh:
            fh.write(out["plan_sql"] + "\n")
    else:
        print(out["plan_sql"])
    say(f"{len(out['suggestions'])} suggestion(s); forecast workload "
        f"{sum(out['forecast']['prod_before_s'].values()):.3f}s -> {sum(out['forecast']['prod_after_s'].values()):.3f}s")
    return EXIT_SAFE


def _options(a, cfg: dict):
    from .engine import Options, Policy
    pol = Policy()
    if cfg.get("budget"):
        pol.max_block_s = parse_duration(cfg["budget"])
    if cfg.get("read_budget"):
        pol.max_read_block_s = parse_duration(cfg["read_budget"])
    if cfg.get("write_budget"):
        pol.max_write_block_s = parse_duration(cfg["write_budget"])
    for table, tcfg in (cfg.get("tables") or {}).items():
        if isinstance(tcfg, dict) and "budget" in tcfg:
            pol.per_table[table if "." in table else f"public.{table}"] = parse_duration(tcfg["budget"])
    if getattr(a, "budget", None) is not None:
        pol.max_block_s = a.budget
    if getattr(a, "read_budget", None) is not None:
        pol.max_read_block_s = a.read_budget
    if getattr(a, "write_budget", None) is not None:
        pol.max_write_block_s = a.write_budget
    pol.strict = bool(getattr(a, "strict", False) or cfg.get("strict", False))
    opt = Options(policy=pol, strict_updates=bool(getattr(a, "strict_updates", False)))
    opt.tx_mode = getattr(a, "tx", None) or cfg.get("tx", "auto")
    # `or` would treat a deliberate 0 as "missing" and silently restore the default
    def _pick(*vals, default):
        for v in vals:
            if v is not None:
                return v
        return default
    try:
        opt.budget_fraction = float(_pick(getattr(a, "twin_fraction", None), cfg.get("twin_fraction"), default=Options.budget_fraction))
        size = _pick(getattr(a, "twin_max_size", None),
                     parse_size(str(cfg["twin_max_size"])) if cfg.get("twin_max_size") is not None else None,
                     default=Options.max_twin_bytes)
        opt.max_twin_bytes = int(size)
        opt.repeats = int(_pick(getattr(a, "repeats", None), cfg.get("repeats"), default=Options.repeats))
    except (TypeError, ValueError, argparse.ArgumentTypeError) as exc:
        print(f"lockcast: error: invalid check option in flags or config: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_ERROR) from None
    if not (0 < opt.budget_fraction <= 1):
        print("lockcast: error: --twin-fraction / twin_fraction must be in (0, 1]", file=sys.stderr)
        raise SystemExit(EXIT_ERROR)
    if opt.max_twin_bytes < 1:
        print("lockcast: error: --twin-max-size / twin_max_size must be at least 1 byte", file=sys.stderr)
        raise SystemExit(EXIT_ERROR)
    if opt.repeats < 1:
        print("lockcast: error: --repeats / repeats must be an integer >= 1", file=sys.stderr)
        raise SystemExit(EXIT_ERROR)
    opt.probe_dsn = getattr(a, "probe_dsn", None) or cfg.get("probe_dsn")
    sf = getattr(a, "speed_factor", None)
    opt.speed_factor = sf if sf is not None else cfg.get("speed_factor")
    opt.fix = not getattr(a, "no_fix", False) and cfg.get("fix", True)
    opt.keep = bool(getattr(a, "keep_twin", False))
    opt.prefix = getattr(a, "prefix", "lockcast")
    return opt


def _team():
    """The Team package (src/lockcast/team, commercial license). Only imported when a Team feature is asked for."""
    try:
        from . import team
        from .team import commands as _commands  # noqa: F401  (makes team.commands available)
    except ModuleNotFoundError as exc:
        if exc.name != "lockcast.team":
            raise
        print("lockcast: this build does not include the Team package (lockcast.team). The free features keep working.",
              file=sys.stderr)
        raise SystemExit(EXIT_ERROR) from None
    return team


def _need(value, what: str):
    if not value:
        print(f"lockcast: {what}", file=sys.stderr)
        raise SystemExit(EXIT_ERROR)
    return value


def cmd_profile(a) -> int:
    from . import profile as P
    if a.watch and not _team().gate("profile --watch (lock-queue forecast)"):
        return EXIT_ERROR
    dsn = _need(a.dsn, "--dsn (or LOCKCAST_PROD_DSN) is required")
    say = (lambda *_: None) if a.quiet else (lambda m: print(f"lockcast: {m}", file=sys.stderr))
    out_dir = os.path.dirname(os.path.abspath(a.output))
    if os.path.isdir(a.output) or not os.path.isdir(out_dir) or not os.access(out_dir, os.W_OK):
        # find this out before the profile is collected, not after minutes of reading production
        print(f"lockcast: error: cannot write the profile to '{a.output}' (not a file, or the folder does not exist or "
              f"is not writable)", file=sys.stderr)
        return EXIT_ERROR
    prof = P.collect(dsn, redact=a.redact, watch_seconds=a.watch, pg_dump=a.pg_dump, progress=say,
                     temp_table_probes=bool(getattr(a, "temp_table_probes", False)))
    P.save(prof, a.output)
    tables = prof["tables"]
    kept = sum(1 for t in tables.values() for c in t["columns"] if not c["stats"].get("redacted"))
    total = sum(len(t["columns"]) for t in tables.values())
    say(f"wrote {a.output}: {len(tables)} tables, {prof['database_bytes'] / 2**30:.1f} GB, "
        f"value samples kept for {kept} of {total} columns (redact={a.redact})")
    return EXIT_SAFE


def _run_check(a, files, fmt_default="text"):
    from . import profile as P
    from .engine import Engine
    cfg = load_config(getattr(a, "config", None))
    prof_path = _need(a.profile or cfg.get("profile"), "--profile (or LOCKCAST_PROFILE) is required; create one with: lockcast profile")
    prof = P.load(prof_path)
    say = (lambda *_: None) if a.quiet else (lambda m: print(f"lockcast: {m}", file=sys.stderr))
    twin_dsn = getattr(a, "twin_dsn", None) or cfg.get("twin_dsn") or os.environ.get("LOCKCAST_TWIN_DSN")
    no_twin = bool(getattr(a, "no_twin", False) or cfg.get("no_twin") or not twin_dsn)
    if no_twin:
        from . import notwin
        say("no-twin mode (pass --twin-dsn for a measured forecast)")
        return notwin.check(prof, files, tx_mode=getattr(a, "tx", None) or cfg.get("tx", "auto"),
                            strict_updates=bool(getattr(a, "strict_updates", False)))
    eng = Engine(prof, twin_dsn, _options(a, cfg), log=say)
    return eng.check(files)


def cmd_check(a) -> int:
    from .report import RENDERERS
    wanted = {a.format} | {spec.partition("=")[0] for spec in a.report}
    if wanted & {"sarif", "html"} and not _team().gate_reports(wanted):
        return EXIT_ERROR
    files = collect_files(a.files)
    if not files:
        print("lockcast: no migration files matched", file=sys.stderr)
        return EXIT_ERROR
    report = _run_check(a, files)
    text = RENDERERS[a.format](report)
    if a.output:
        with open(a.output, "w", encoding="utf-8") as fh:
            fh.write(text)
    else:
        if a.format == "text" and sys.stdout.isatty():
            from .report.text import render_text
            text = render_text(report, color=True)
        sys.stdout.write(text)
    for spec in a.report:
        fmt, _, path = spec.partition("=")
        if fmt not in RENDERERS or not path:
            print(f"lockcast: --report expects FORMAT=PATH, got {spec!r}", file=sys.stderr)
            return EXIT_ERROR
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(RENDERERS[fmt](report))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(RENDERERS["markdown"](report))
    if report.verdict == "fails":
        return EXIT_SAFE if a.fail_on == "never" else EXIT_FAILS
    if report.verdict in ("dangerous", "borderline", "unverified"):
        return EXIT_DANGEROUS if a.fail_on == "dangerous" else EXIT_SAFE
    return EXIT_SAFE


def cmd_agent(a) -> int:
    import json
    from .gate import Gate, MAX_BYTES, stop
    from .profile import load

    from .schema_check import SchemaReview

    profile = None
    try:
        if not a.profile:
            raise ValueError
        profile = load(a.profile)
        if not a.twin_dsn:
            raise ValueError
        gate = Gate(profile, a.twin_dsn, a.budget, a.tx, schema_dsn=a.schema_dsn,
                    require_schema_check=a.require_schema_check, pg_dump=a.pg_dump)
    except (ValueError, OSError):
        result = stop("Configure a trusted --profile, an isolated --twin-dsn and a valid budget.")
        if a.cmd == "mcp":
            print("lockcast: " + result["next_step"], file=sys.stderr)
            return EXIT_ERROR
    else:
        if a.cmd == "mcp":
            from .mcp_server import serve
            try:
                serve(gate)
            except ImportError:
                print("lockcast: install the agent extra with python -m pip install '.[agent]'", file=sys.stderr)
                return EXIT_ERROR
            return EXIT_SAFE
        try:
            # Preserve CRLF exactly for the proposal digest and the SQL parser.
            if hasattr(sys.stdin, "buffer"):
                result = gate(sys.stdin.buffer.read(MAX_BYTES + 1).decode("utf-8"))
            else:
                result = gate(sys.stdin.read(MAX_BYTES + 1))
        except UnicodeError:
            result = stop("Submit complete UTF-8 SQL.", "unverified")
    if profile is not None and "schema_check" not in result:
        SchemaReview(profile, a.schema_dsn, a.require_schema_check, a.pg_dump).annotate(result)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    if result["decision"] == "allow":
        return EXIT_SAFE
    return {"fails": EXIT_FAILS, "error": EXIT_ERROR}.get(result["verdict"], EXIT_DANGEROUS)


def cmd_fix(a) -> int:
    return _team().commands.fix(a)


def cmd_plan(a) -> int:
    return _team().commands.plan(a)


def cmd_license(a) -> int:
    from . import licensing
    key, src = licensing.find_key(a.key)
    lic = licensing.verify_key(key or "")
    if not key:
        print("lockcast: no license key found (looked at --key, LOCKCAST_LICENSE, LOCKCAST_LICENSE_FILE, "
              "./.lockcast-license, ~/.config/lockcast/license). The free features need none.")
        return EXIT_ERROR
    if not lic.ok:
        print(f"lockcast: license from {src} is not usable: {lic.reason}")
        return EXIT_ERROR
    print(f"license {lic.license_id} for {lic.org or '(no name)'} from {src}: features {', '.join(lic.features) or 'none'}, "
          f"expires {lic.expires}")
    for w in lic.warnings:
        print(f"lockcast: warning: {w}")
    if a.feature and a.feature not in lic.features:
        print(f"lockcast: the license does not include {a.feature!r}")
        return EXIT_ERROR
    return EXIT_SAFE


def cmd_modes(_a) -> int:
    from .locks import MODES, explain
    print(f"{'lock mode':<24} {'reads wait':<11} {'writes wait':<12} typical statements")
    typical = {
        "AccessShareLock": "SELECT",
        "RowShareLock": "SELECT ... FOR UPDATE",
        "RowExclusiveLock": "INSERT, UPDATE, DELETE",
        "ShareUpdateExclusiveLock": "VACUUM, CREATE INDEX CONCURRENTLY, VALIDATE CONSTRAINT",
        "ShareLock": "CREATE INDEX",
        "ShareRowExclusiveLock": "ADD FOREIGN KEY, CREATE TRIGGER",
        "ExclusiveLock": "REFRESH MATERIALIZED VIEW CONCURRENTLY",
        "AccessExclusiveLock": "most ALTER TABLE, DROP, TRUNCATE, VACUUM FULL, REINDEX (on the index)",
    }
    for m in MODES:
        e = explain(m)
        print(f"{e['mode']:<24} {'yes' if e['blocks_reads'] else 'no':<11} {'yes' if e['blocks_writes'] else 'no':<12} {typical[m]}")
    return EXIT_SAFE


def _scrub_secret(text: str) -> str:
    """Drop passwords from a message so a raw exception can never print one."""
    text = re.sub(r"((?:postgres(?:ql)?)://[^:/\s]+):([^@/\s]+)@", r"\1:***@", text, flags=re.I)
    text = re.sub(r"(?i)\b(password|pwd)\s*=\s*\S+", r"\1=***", text)
    return text


def explain_error(exc: Exception, a=None) -> str:
    """One plain sentence, and what to do about it. Never echoes a connection string (it may hold a password)."""
    import json as _json
    name = type(exc).__name__
    text = _scrub_secret(" ".join(str(exc).split()))
    cmd = getattr(a, "cmd", "")
    if isinstance(exc, FileNotFoundError):
        fn = getattr(exc, "filename", None)
        if (fn and os.path.basename(str(fn)) == "pg_dump") or "pg_dump" in text:
            return ("pg_dump was not found. Install the PostgreSQL client tools (at least the server's major version), "
                    "or pass --pg-dump /path/to/pg_dump")
        extra = " Create it with: lockcast profile --dsn ... -o FILE" if fn and str(fn) == str(getattr(a, "profile", "")) else ""
        if fn:
            return f"cannot read {fn!r}: no such file.{extra}"
        return f"a required file was not found: {text}.{extra}" if text else "a required file was not found."
    if isinstance(exc, PermissionError):
        fn = getattr(exc, "filename", None)
        return f"cannot read {fn!r}: permission denied" if fn else (text or "permission denied")
    if isinstance(exc, _json.JSONDecodeError):
        return (f"the profile file is not valid JSON ({exc.msg} at line {exc.lineno}). It must be the file written by "
                "'lockcast profile'; it may be cut off or edited")
    mod = type(exc).__module__
    if mod.startswith("psycopg"):
        low = text.lower()
        if "password authentication failed" in low or "no password supplied" in low or "authentication failed" in low:
            return "the database rejected the user or password. Check the connection string (user, password, and pg_hba.conf)"
        if "does not exist" in low and "database" in low:
            return f"{text}. Check the database name in the connection string"
        if "timeout expired" in low or "timed out" in low:
            return ("the connection timed out (15 s). Check the host and port, a firewall or VPN, and that the server "
                    "accepts connections from this machine")
        if "connection refused" in low or "could not translate host" in low or "name or service not known" in low:
            short = text.split(" Is the server")[0].removeprefix("connection failed: ").rstrip(". ")
            return (f"cannot connect: {short}. Check the host, port and that Postgres is running and accepts connections "
                    "from this machine")
        if "ssl" in low and ("required" in low or "not support" in low):
            return f"{text}. Add sslmode=require (or disable) to the connection string as your server needs"
        if "permission denied" in low or name == "InsufficientPrivilege":
            if "checkpoint" in low:
                return (f"permission denied: {text}. On Postgres 17 and later CHECKPOINT needs the pg_checkpoint "
                        "privilege; lockcast skips that when the twin role does not have it. The twin role itself "
                        "needs CREATEDB, on a server that is NOT production")
            if "create database" in low or "createdb" in low:
                return ("permission denied: the twin role cannot create a database. Grant CREATEDB to the role used "
                        "in --twin-dsn (it creates and drops scratch databases named like 'lockcast_*'), on a server "
                        "that is NOT production")
            need = {"profile": "profile needs a role that can connect and read the catalog and pg_stats (the pg_monitor "
                               "role is enough; it reads no table rows). pg_dump --schema-only also needs USAGE on each "
                               "schema and SELECT on each table (pg_read_all_data covers this)",
                    "check": "the twin role needs CREATEDB (it creates and drops scratch databases named like "
                             "'lockcast_*'), on a server that is NOT production",
                    "plan": "the twin role needs CREATEDB, on a server that is NOT production",
                    "fix": "the twin role needs CREATEDB, on a server that is NOT production"}.get(cmd, "the role lacks a privilege")
            return f"permission denied: {text}. {need[0].upper() + need[1:]}"
        if name in ("QueryCanceled",) or "statement timeout" in low or "canceling statement" in low:
            return (f"a query was cancelled because it ran longer than the statement timeout ({text}). On a twin this "
                    "means the migration or a table build is very slow on this machine; use a bigger scratch server or lower "
                    "--twin-max-size")
        if "no space left" in low or name == "DiskFull":
            return ("the twin server is out of disk space. Free space on that machine, or lower --twin-max-size / "
                    "--twin-fraction. Filling the filesystem completely can also stop Postgres itself")
        if "lock timeout" in low or name == "LockNotAvailable":
            return f"a lock could not be taken in time ({text}). Something else is using the scratch database; retry"
        if name in ("OperationalError", "InterfaceError") and any(n in low for n in (
                "server closed the connection", "consuming input failed", "connection is closed",
                "connection is lost", "connection reset", "could not receive data",
                "could not send data", "broken pipe", "terminating connection due to")):
            return (f"the connection to the twin server was lost mid-run ({text}). This is a tool error, not a "
                    "migration that fails. Check that Postgres is still running, the network, and disk space. "
                    "Scratch databases named like 'lockcast_*' may have been left; the next check or "
                    "`lockcast cleanup` will drop them")
        if name in ("ProgrammingError", "OperationalError") and ("missing" in low and "=" in low or "invalid" in low and "connection" in low):
            return ("that is not a valid connection string. Use postgresql://user:password@host:5432/dbname "
                    "or key=value pairs such as 'host=... dbname=... user=...'")
        return f"database error ({name}): {text}"
    if "missing \"=\"" in text or "invalid connection option" in text or "invalid dsn" in text.lower():
        return ("that is not a valid connection string. Use postgresql://user:password@host:5432/dbname "
                "or key=value pairs such as 'host=... dbname=... user=...'")
    if name == "ParseError":
        return f"the SQL could not be parsed: {text}. lockcast reads PostgreSQL SQL; check the file or split it"
    if name == "UnicodeDecodeError":
        return "the file is not UTF-8 text"
    return text or name


def _install_signal_exits():
    """SIGTERM (a cancelled CI job, `kill`, a container stop) and SIGHUP must unwind like Ctrl-C does, so the scratch
    databases are dropped. Without this the process died at once and left `lockcast_*` databases on the twin server."""
    import signal
    import threading
    old = {}
    if threading.current_thread() is not threading.main_thread():
        return old

    def handler(signum, _frame):
        raise SystemExit(128 + signum)
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                old[sig] = signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
    return old


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    if getattr(a, "experimental_unique_order", False):
        os.environ["LOCKCAST_EXPERIMENTAL_UNIQUE_ORDER"] = "1"
    old = _install_signal_exits()
    try:
        return _dispatch(a)
    finally:
        import signal
        for sig, h in old.items():
            signal.signal(sig, h)


def _dispatch(a) -> int:
    try:
        commands = {
            "gate": cmd_agent, "mcp": cmd_agent, "profile": cmd_profile, "check": cmd_check,
            "fix": cmd_fix, "plan": cmd_plan, "modes": cmd_modes, "license": cmd_license,
            "tune": cmd_tune, "cleanup": cmd_cleanup,
        }
        return commands[a.cmd](a)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        print("lockcast: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # a tool error must never look like a verdict
        print(f"lockcast: error: {explain_error(exc, a)}", file=sys.stderr)
        if os.environ.get("LOCKCAST_DEBUG"):
            raise
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
