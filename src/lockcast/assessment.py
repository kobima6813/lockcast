"""Combine static risks with lock forecasts. A staging step is never a rewrite."""
from __future__ import annotations

from typing import TYPE_CHECKING

from pglast import ast

from .safety import Risk, analyze, rename_risks
from .sqlsplit import split_statements

if TYPE_CHECKING:
    from .engine import Engine, FileReport, Unit


_UPDATE_ADVICE = {
    "scoped-update": (
        "Filtered UPDATE can overwrite existing values. Its filter may match many or all rows.",
        "Review affected keys and recovery before applying. Use --strict-updates to block this change.",
    ),
    "new-column-initialization": (
        "UPDATE initializes only newly added columns in this transaction.",
        "Check the assigned values and intended rows before applying. The lock budget still applies.",
    ),
    "cross-commit-initialization": (
        "UPDATE targets only new columns, but COMMIT separates the addition and the fill.",
        "Concurrent writes can be overwritten. Use one transaction or guard the fill against overwrites.",
    ),
}


# Direct commands with effects outside the working clone. This is an
# extra precaution for trusted check jobs, not a sandbox for arbitrary SQL.
_EXTERNAL = {
    "DropdbStmt", "CreatedbStmt", "AlterDatabaseStmt", "AlterDatabaseSetStmt",
    "CreateTableSpaceStmt", "DropTableSpaceStmt", "AlterTableSpaceOptionsStmt",
    "AlterSystemStmt", "CreateRoleStmt", "DropRoleStmt", "AlterRoleStmt",
    "AlterRoleSetStmt", "GrantRoleStmt", "CopyStmt",
}


def outside_clone(st) -> bool:
    if st.kind in _EXTERNAL:
        return True
    if isinstance(st.node, ast.RenameStmt):
        return getattr(st.node.renameType, "name", "") in {"OBJECT_DATABASE", "OBJECT_ROLE", "OBJECT_TABLESPACE"}
    return False


def assess(unit: Unit, report: FileReport, profile: dict, *, developer: bool = False, strict_updates: bool = False) -> None:
    """Called once after lock calibration, even if the file failed or was skipped."""
    from .engine import Finding, worst_verdict

    report.lock_verdict = report.verdict
    report.risks = analyze(unit.statements, profile)
    fresh = set()
    if developer and any(r.code == "update-all" for r in report.risks):
        from .backfill import fresh_updates
        fresh = fresh_updates(unit, profile)
        report.risks = [r for r in report.risks if not (
            r.code == "update-all" and (r.statement, r.table) in fresh)]
        for idx, table in sorted(fresh):
            report.findings.append(Finding(
                "info", "new-column-initialization",
                f"Statement {idx} initializes only new columns on {table} in the same transaction. "
                "The lock budget still applies.", unit.statements[idx - 1].line, table))
    if developer and not strict_updates and any(r.code in ("update-all", "scoped-update") for r in report.risks):
        from .backfill import update_advisories
        try:
            advice = update_advisories(unit, profile)
        except (AttributeError, IndexError, KeyError, RecursionError, TypeError, ValueError):
            advice = {}  # Incomplete evidence can never downgrade a finding.
        for risk in report.risks:
            code = advice.get((risk.statement, risk.table))
            if not code or risk.code not in ("scoped-update", "update-all"):
                continue
            risk.code = code
            risk.category = "update-advisory"
            risk.alternative_sql = None
            risk.message, risk.advice = _UPDATE_ADVICE[code]
    for st in unit.statements:
        if outside_clone(st):
            report.risks.append(Risk(
                "outside-clone", "unverified", st.index, st.line, "",
                f"{st.kind} needs a separate review outside the working database.",
                "Remove this command and check the remaining migration separately.",
            ))
    # pg_stat_* records writes by called code and triggers as well. A
    # positive observation can add a warning, a zero can never clear one.
    known = fresh | {(r.statement, r.table) for r in report.risks}
    for fc in report.statements:
        for table, activity in fc.tuples_prod.items():
            if (fc.index, table) not in known and activity.get("locked_rows", 0) > 0:
                report.risks.append(Risk(
                    "observed-write", "data-loss", fc.index, fc.line, table,
                    f"The twin recorded an update or deletion on {table} beyond the identified targets.",
                    "Inspect triggers, functions, rules and cascading keys. Review affected keys and recovery first.",
                ))
    for risk in report.risks:
        if risk.category == "update-advisory":
            report.findings.append(Finding(
                "warn", risk.code, f"Statement {risk.statement}. {risk.message} {risk.advice}", risk.line, risk.table))
            continue
        loss = risk.category == "data-loss"
        label = "Data loss risk" if loss else "Needs review"
        message = f"{label} ({risk.code}, statement {risk.statement}). {risk.message}"
        message += " " + risk.advice
        report.findings.append(Finding("danger", risk.category, message, risk.line, risk.table))
        report.verdict = worst_verdict([report.verdict, "dangerous" if loss else "unverified"])

    # Compatibility is independent of both data preservation and lock duration.
    # The agent requires human review. Developer check keeps the lock verdict.
    for risk in rename_risks(unit.statements, profile):
        report.risks.append(risk)
        report.findings.append(Finding("warn", risk.category, risk.message + " " + risk.advice, risk.line, risk.table))

    # Never present a fragment as a replacement for an entire migration.
    if (len(unit.statements) == 1 and report.risks
            and all(r.code == "cascade" for r in report.risks[1:])):
        item = report.risks[0]
        if item.alternative_sql:
            report.alternative = {
                "sql": item.alternative_sql, "equivalent": False,
                "status": "not-run", "advice": item.advice,
                "reason": "Standalone suggestion only. Recheck on a twin before review.",
            }


def rehearse_step(engine: Engine, report: FileReport) -> None:
    """Run a different first step from the same starting state, on fresh clones.

    Compare the target's synthetic row count and existing column digests before
    and after the step. The destructive original is never the comparison target.
    """
    from .engine import Unit
    from .pgconn import connect
    from .verify import data_digest

    alt = report.alternative
    if not alt:
        return
    stmts = split_statements(alt["sql"], raw=True)
    if len(stmts) != 1 or stmts[0].parse_error or analyze(stmts, engine.profile):
        alt["reason"] = "The suggested step did not pass static review."
        return
    table = report.risks[0].table
    if table not in engine.profile["tables"] or table.count(".") != 1:
        alt["reason"] = "Cannot identify a single profiled table for the comparison."
        return
    node = stmts[0].node
    target = table
    if isinstance(node, ast.RenameStmt):
        alt["requires_human_review"] = True
        alt["compatibility_warning"] = rename_risks(stmts, engine.profile)[0].message
    if isinstance(node, ast.RenameStmt) and node.newname and not node.subname:
        target = table.split(".", 1)[0] + "." + node.newname
    step = Unit("staging step", alt["sql"], stmts, "file")
    after: dict = {}

    def capture(dsn, results):
        if not results[0].failed:
            with connect(dsn, app="lockcast-stage") as conn:
                after.update(data_digest(conn, [target]).get(target, {}))

    engine.log("rehearsing a non-equivalent first step on fresh twin clones")
    try:
        engine.adopt_intent([stmts])
        run = engine.measure([step], after_top=capture)
        checks = engine.judge([step], run)
        engine._integrity_gate(checks, run)
        check = checks[0]
        assess(step, check, engine.profile)
        alt.update(status="rejected", verdict=check.verdict, worst_seconds=check.worst_seconds,
                   twin_sizes=len(run["twins"]), reason="Step failed, exceeded the budget or lacks reliable measurements.")
        if (check.verdict != "safe" or not after or not run["twins"]
                or any(r.category != "application-compatibility" for r in check.risks)):
            return
        top = run["twins"][0]
        with connect(engine.builder.db_dsn(top.dbname), app="lockcast-stage") as conn:
            before = data_digest(conn, [table]).get(table)
        if isinstance(node, ast.RenameStmt) and node.subname:
            after["columns"][node.subname] = after["columns"].pop(node.newname)
        same = bool(before and before["rows"] == after["rows"] and all(
            after["columns"].get(col) == value for col, value in before["columns"].items()))
        alt.update(existing_data_match=same)
        if (not same or top.warnings or top.got is None or
                (engine.prod_rows.get(table, 0) > 0 and not after["rows"])):
            alt["reason"] = "Could not confirm preservation on a fully built twin."
            return
        alt.update(status="rehearsed", reason="Within budget. Row count and existing column digests matched "
                   "the starting table on the largest synthetic twin. Review application compatibility.")
    except Exception:
        # A broken suggestion cannot obscure or downgrade the original block.
        alt.update(status="rejected", reason="Could not complete the separate rehearsal. Do not apply this step.")
