from __future__ import annotations

from .common import BLOCKS_WORD, VERDICT_WORD, dur, headline, mode, size, statement_locks

ICON = {"safe": "✅", "borderline": "🟠", "dangerous": "🔴", "fails": "⛔", "unverified": "❔"}
MARK = {"danger": "🔴", "warn": "⚠️", "info": "ℹ️"}


def _cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def _code(s: str) -> str:
    """An inline code span that survives backticks inside the text (file names and SQL are untrusted)."""
    import re
    s = s.replace("\n", " ")
    runs = [len(m) for m in re.findall(r"`+", s)]
    fence = "`" * (max(runs) + 1 if runs else 1)
    pad = " " if s.startswith("`") or s.endswith("`") else ""
    return f"{fence}{pad}{s}{pad}{fence}"


def render_markdown(report) -> str:
    L = ["<!-- lockcast -->", f"## lockcast: {ICON[report.verdict]} {VERDICT_WORD[report.verdict]}", ""]
    for fr in report.files:
        L.append(f"### {ICON[fr.verdict]} {_code(fr.path)}")
        L.append("")
        L.append(f"**{headline(fr).capitalize()}.**")
        L.append("")
        rows = [s for s in fr.statements if s.kind != "TransactionStmt"]
        if rows:
            L.append("| # | Line | Statement | On twin | In production | Locks taken |")
            L.append("|---:|---:|---|---:|---:|---|")
            for s in rows:
                rng = dur(s.seconds)
                if s.seconds > 0.05 and s.hi - s.lo > 0.05 * s.seconds:
                    rng += f" ({dur(s.lo)} to {dur(s.hi)})"
                if s.error:
                    rng = "fails"
                sql = s.sql if len(s.sql) <= 70 else s.sql[:67] + "..."
                L.append(f"| {s.index} | {s.line} | {_code(_cell(sql))} | {dur(s.twin_seconds)} | {rng} | {_cell(statement_locks(s))} |")
            L.append("")
        eps = [e for e in fr.episodes if e.seconds >= 0.0005]
        if eps:
            L.append("| Table | What waits | How long | Range | Lock |")
            L.append("|---|---|---:|---|---|")
            for e in sorted(eps, key=lambda x: -x.seconds):
                lock = f"{e.rows_fraction:.0%} of rows locked (estimate)" if e.blocks == "row-write" else mode(e.mode)
                wait = f" + {dur(e.wait['p90'])} queued (p90)" if e.wait and e.wait["p90"] > 0 else ""
                L.append(f"| {_code(e.table)} | {BLOCKS_WORD[e.blocks]} | **{dur(e.seconds)}**{wait} | {dur(e.lo)} to {dur(e.hi)} | {lock} |")
            L.append("")
        for f in fr.findings:
            where = f"line {f.line}: " if f.line else ""
            msg = _code(f.message) if f.code in ("data-loss", "unverified", "application-compatibility") else f.message
            L.append(f"- {MARK[f.level]} {where}{msg}")
        if fr.findings:
            L.append("")
        if fr.alternative:
            step = fr.alternative
            L.append(f"**Different first step (not equivalent, {step['status']})**")
            L.append("")
            if step["status"] != "rejected":
                L.append(_code(step["sql"]))
                L.append("")
            L.extend([step["reason"], ""])
        if fr.fix:
            fx = fr.fix
            if fx.get("scope") == "locks-only":
                L.append("**Lock comparison only. This rewrite still overwrites data.**")
            elif fx.get("status") == "verified":
                L.append(f"**Safe rewrite, proven on the twin:** {fx['summary']}.")
            elif fx.get("status") == "partial":
                L.append(f"**Rewrite (equivalent, still over budget):** {fx.get('reason', '')}.")
            elif fx.get("status") == "unverified":
                L.append(f"**Rewrite not verified:** {fx.get('reason', '')}.")
            if fx.get("sql") and fx.get("status") in ("verified", "partial"):
                L.append("")
                L.append("<details><summary>Show the rewrite</summary>")
                L.append("")
                import re as _re
                fence = "`" * max(3, max((len(m) for m in _re.findall(r"`+", fx["sql"])), default=0) + 1)
                L.append(f"{fence}sql")
                L.append(fx["sql"].rstrip())
                L.append(fence)
                L.append("")
                L.append("</details>")
            if fx.get("status") in ("verified", "partial"):
                for note in fx.get("notes", []):
                    L.append(f"- {note}")
            for mnl in fx.get("manual", []):
                L.append(f"- ⚠️ no automatic rewrite: {mnl}")
            L.append("")
    tw = report.twin
    if tw.get("steps"):
        L.append(f"<sub>Measured on a twin of {size(tw['bytes'])} ({tw['share_of_production']:.1%} of production's "
                 f"{size(report.profile['database_bytes'])}) at {len(tw['steps'])} sizes in {report.elapsed_s:.0f} s. "
                 f"Profile of {report.profile.get('created_at', '?')}. Times assume the twin host is as fast as production"
                 f"{'' if report.policy else ''}.</sub>")
    for w in report.warnings:
        L.append(f"<sub>note: {w}</sub>")
    return "\n".join(L).rstrip() + "\n"
