from __future__ import annotations

from .common import BLOCKS_WORD, VERDICT_WORD, dur, headline, mode, size, statement_locks

MARK = {"danger": "x", "warn": "!", "info": "i"}


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 3] + "..."


def render_text(report, color: bool = False) -> str:
    def paint(text, code):
        return f"\033[{code}m{text}\033[0m" if color else text
    tone = {"safe": "32", "borderline": "33", "dangerous": "31", "fails": "31", "unverified": "35"}
    L = []
    tw = report.twin
    if tw.get("steps"):
        L.append(f"lockcast {report.version}   twin {size(tw['bytes'])} = {tw['share_of_production']:.1%} of production "
                 f"({size(report.profile['database_bytes'])}), measured at {len(tw['steps'])} sizes, {report.elapsed_s:.0f} s")
    else:
        L.append(f"lockcast {report.version}   {report.elapsed_s:.0f} s")
    for fr in report.files:
        L.append("")
        L.append(f"{fr.path}   {paint(VERDICT_WORD[fr.verdict], tone[fr.verdict] + ';1')}")
        L.append(f"  {headline(fr)}")
        rows = [s for s in fr.statements if s.kind != "TransactionStmt"]
        if rows and fr.verdict != "fails" or any(s.seconds for s in rows):
            L.append("")
            L.append(f"  {'#':>2} {'line':>4}  {'statement':<46} {'on twin':>9} {'production':>22}  locks")
            for s in rows:
                rng = f"{dur(s.seconds)}" + (f" ({dur(s.lo)}-{dur(s.hi)})" if s.hi - s.lo > 0.05 * max(s.seconds, 1e-9) and s.seconds > 0.05 else "")
                err = "  FAILED" if s.error else ""
                L.append(f"  {s.index:>2} {s.line:>4}  {_clip(s.sql, 46):<46} {dur(s.twin_seconds):>9} {rng:>22}  "
                         f"{statement_locks(s)}{err}")
        eps = [e for e in fr.episodes if e.seconds >= 0.0005 or (e.wait and e.wait['p90'] > 0)]
        if eps:
            L.append("")
            L.append("  Stalls in production")
            for e in sorted(eps, key=lambda x: -x.seconds):
                span = f"statement {e.first_stmt}" if e.first_stmt == e.last_stmt else f"statements {e.first_stmt}-{e.last_stmt}"
                extra = f", {e.rows_fraction:.0%} of rows locked (estimate)" if e.blocks == "row-write" else f", {mode(e.mode)}"
                wait = f"  + queue wait p90 {dur(e.wait['p90'])}" if e.wait and e.wait["p90"] > 0 else ""
                L.append(f"    {e.table:<24} {BLOCKS_WORD[e.blocks]:<22} {dur(e.seconds):>9}  "
                         f"({dur(e.lo)} to {dur(e.hi)})  {span}{extra}{wait}")
        if fr.findings:
            L.append("")
            for f in fr.findings:
                where = f"line {f.line}: " if f.line else ""
                L.append(f"  {MARK[f.level]} {where}{f.message}")
        if fr.alternative:
            step = fr.alternative
            L.append("")
            L.append(f"  Different first step (not equivalent, {step['status']})")
            if step["status"] != "rejected":
                L.append("      " + step["sql"])
            L.append("  " + step["reason"])
        if fr.fix:
            fx = fr.fix
            L.append("")
            if fx.get("scope") == "locks-only":
                L.append("  Lock comparison only. This rewrite still overwrites data.")
            elif fx.get("status") == "verified":
                L.append("  " + paint("Safe rewrite, proven on the twin: ", "32;1") + fx["summary"])
            elif fx.get("status") == "partial":
                L.append("  Rewrite (equivalent, but still over budget): " + fx.get("reason", ""))
            elif fx.get("status") == "unverified":
                L.append("  Rewrite NOT verified: " + fx.get("reason", ""))
            if fx.get("sql") and fx.get("status") in ("verified", "partial"):
                for ln in fx["sql"].rstrip().split("\n"):
                    L.append("      " + ln)
            if fx.get("status") in ("verified", "partial"):
                for note in fx.get("notes", []):
                    L.append(f"  i {note}")
            for mnl in fx.get("manual", []):
                L.append(f"  ! no automatic rewrite: {mnl}")
        if fr.wal_bytes > 64 << 20:
            L.append(f"  WAL written: about {size(fr.wal_bytes)}")
    if report.warnings:
        L.append("")
        for w in report.warnings:
            L.append(f"  note: {w}")
    L.append("")
    L.append(f"Result: {VERDICT_WORD[report.verdict]}")
    return "\n".join(L) + "\n"
