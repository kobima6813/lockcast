"""A fail-closed preflight for a trusted caller. Optional operator schema check. No apply path."""
from __future__ import annotations

import hashlib
import math
from dataclasses import asdict

from pglast import ast

from .agent_sql import unsupported_statement
from .append_review import review_append
from .engine import Engine, Options, Policy
from .safety import Risk, analyze, rename_risks
from .schema_check import SchemaReview
from .sqlsplit import split_statements

MAX_BYTES = 128 * 1024
MAX_STATEMENTS = 32


def _evidence(risks: list[Risk]) -> list[dict]:
    # Executable suggestions only leave the agent boundary in the separate,
    # explicitly labelled alternative object after a successful rehearsal.
    return [{k: v for k, v in asdict(r).items() if k != "alternative_sql"} for r in risks]


def stop(message: str, verdict: str = "error", **details) -> dict:
    return {"decision": "block", "verdict": verdict, "rehearsal": "not-run", "risks": [],
            "alternative": None, "next_step": message, **details}


class Gate:
    """Operator controls the profile, isolated scratch server and maximum wait."""

    def __init__(self, profile: dict, twin_dsn: str, budget: float | None = None, tx: str = "auto",
                 *, schema_dsn: str | None = None, require_schema_check: bool = False, pg_dump: str = "pg_dump"):
        if not twin_dsn.strip() or (budget is not None and (not math.isfinite(budget) or budget < 0)):
            raise ValueError("Provide a scratch server and a finite non-negative budget.")
        self.profile, self.twin_dsn, self.budget, self.tx = profile, twin_dsn, budget, tx

        self._schema_dsn, self._required, self._pg_dump = schema_dsn, require_schema_check, pg_dump

    def __call__(self, sql: str) -> dict:
        review = SchemaReview(self.profile, self._schema_dsn, self._required, self._pg_dump)
        try:
            data = sql.encode("utf-8")
            if len(data) > MAX_BYTES:
                return review.annotate(stop("Split the request into smaller migrations for review.", "unverified"))
            result = self._review(sql, review)
            # A rehearsal can take minutes. Refresh the snapshot immediately before
            # returning an approval or executable alternative, even within one MCP session.
            if result["decision"] == "allow" or (result.get("alternative") or {}).get("sql"):
                review.verify()
            result["sql_sha256"] = hashlib.sha256(data).hexdigest()
            return review.annotate(result)
        except Exception:
            # Do not reflect DSNs, raw server diagnostics or profile contents.
            return review.annotate(stop("Check unavailable. Ask the operator to inspect the profile and scratch server.",
                                        rehearsal="incomplete"))

    def _review(self, sql: str, review: SchemaReview) -> dict:
        statements = split_statements(sql, raw=True)
        if not 1 <= len(statements) <= MAX_STATEMENTS:
            return stop("Submit between 1 and 32 complete SQL statements.", "unverified")
        risks = analyze(statements, self.profile)
        evidence = _evidence(risks + rename_risks(statements, self.profile))
        for st in statements:
            if st.parse_error:
                return stop(f"Correct invalid SQL near line {st.line} and resubmit the complete request.",
                            "fails", risks=evidence)
        unsupported = unsupported_statement(statements, self.profile["tables"])
        if unsupported is None:
            unsupported = review_append(statements, self.profile)
            reason = "The target may run unmodeled triggers, rules, defaults or index expressions on INSERT."
        else:
            reason = "Use a supported SQL form and explicitly name a profiled target or a new table in this batch."
        if unsupported:
            st = unsupported
            return stop(f"Unsupported agent SQL at statement {st.index} ({st.kind}, line {st.line}). "
                        f"{reason} Ask for operator review.",
                        "dangerous" if any(r.category == "data-loss" for r in risks) else "unverified",
                        reason_code="unsupported-sql", risks=evidence)
        if not review.verify():
            return stop("Stop. Check the profile.", "dangerous" if any(r.category == "data-loss" for r in risks)
                        else "unverified", risks=evidence)
        # Automatic lock rewrites may contain generated DO blocks. For raw
        # proposals restrict this path to simple index builds. Loss-related
        # first steps have their own independent rehearsal.
        index = len(statements) == 1 and isinstance(statements[0].node, ast.IndexStmt)
        opts = Options(raw_sql=True, tx_mode=self.tx, manage_server=False, prefix="lcagent",
                       policy=Policy(max_block_s=self.budget, strict=True), fix=bool(risks) or index)
        from .partition_seed import trial_profile
        measured_profile = trial_profile(self.profile, statements, review.status == "verified")
        report = Engine(measured_profile, self.twin_dsn, opts).check([("proposal.sql", sql)])
        fr, = report.files
        steps = report.twin["steps"]
        verdict = report.verdict
        findings = {f.code for f in fr.findings}
        duplicate = ("duplicates-in-statistics" in findings or any(f.sqlstate == "23505" for f in fr.statements))
        if verdict == "safe" and (duplicate or "orphans-in-statistics" in findings or fr.risks or fr.integrity or not steps or report.warnings or
                                  len(fr.statements) != len(statements) or any(f.error for f in fr.statements)):
            verdict = "unverified"
        alt = fr.alternative
        if alt and report.warnings and alt["status"] == "rehearsed":
            alt = {**alt, "status": "rejected", "reason": "Resolve twin warnings before relying on this measurement."}
        if alt and alt["status"] != "rehearsed":
            alt = {k: v for k, v in alt.items() if k != "sql"}
        if not fr.risks and fr.fix and fr.fix.get("status") == "verified" and not report.warnings:
            fx = fr.fix
            if fx.get("schema_identical") and fx.get("data_identical") and not fx.get("volatile_columns"):
                alt = {"equivalent": True, "status": "verified", "sql": fx["sql"], "reason": fx["summary"],
                       "worst_seconds": fx["worst_seconds"], "scope": "synthetic twin only"}
        if verdict == "safe":
            action = "Pass only the exact checked SQL to the approved deployment process. Nothing was applied."
            if "assumed-unique" in findings:
                action += " Synthetic keys were generated unique. Verify production uniqueness separately."
            if "assumed-referential" in findings:
                action += " Synthetic keys were generated to satisfy this relationship. Verify real references separately."
        elif duplicate:
            action = ("Stop. Duplicate keys were observed on the synthetic twin or indicated by planner statistics. "
                      "Review the key and confirm duplicates on the target before retrying. Do not delete rows automatically.")
        elif "orphans-in-statistics" in findings:
            action = "Stop. Statistics suggest missing parent keys. Verify references and review before retrying."
        elif alt and alt["status"] in ("verified", "rehearsed"):
            action = "Stop. Review the alternative with the user before submitting a revised migration."
        elif alt:
            action = "Stop. " + alt["reason"] + " Ask for manual review."
        elif fr.risks:
            first = next((r for r in fr.risks if r.category == "data-loss"), fr.risks[0])
            action = "Stop. " + first.advice
        elif verdict == "fails":
            action = "Stop. Correct the failing statement and check again on the twin."
        elif "blocks" in findings:
            action = ("Stop. The estimated stall exceeds the lock budget. Consider a concurrent index build "
                      "for a simple unique key, or split the migration and recheck each step.")
        elif report.warnings:
            action = "Stop. Have the operator resolve twin or profile warnings and recheck."
        else:
            action = "Stop. Split long transactions, bound lock waits and recheck each step against the budget."
        return {
            "decision": "allow" if verdict == "safe" else "block", "verdict": verdict,
            "rehearsal": "failed" if fr.verdict == "fails" else "measured" if steps else "incomplete",
            "twin_sizes": len(steps), "twin_warnings": len(report.warnings), "tx_mode": fr.tx_mode,
            "lock_verdict": fr.lock_verdict, "worst_seconds": fr.worst_seconds,
            "stalls": [{"table": e.table, "blocks": e.blocks, "statement": e.first_stmt,
                        "seconds": e.seconds, "upper_seconds": e.hi, "budget_seconds": opts.policy.budget_for(e),
                        "queue_p90_seconds": e.wait["p90"] if e.wait else 0.0} for e in fr.episodes],
            "risks": _evidence(fr.risks), "alternative": alt, "next_step": action,
        }
