# SPDX-License-Identifier: LicenseRef-lockcast-commercial
# Copyright (c) 2026 Yackov Mozgori. Use of this file requires a lockcast Team license: see LICENSE-COMMERCIAL.md
# in the repository root and the LICENSE file in this folder.
from __future__ import annotations

from html import escape as h

from ..report.common import BLOCKS_WORD, VERDICT_WORD, dur, headline, size, statement_locks

CSS = """
:root{--bg:#fbfaf7;--card:#fff;--ink:#1d1c1a;--mute:#6b6862;--line:#e6e2da;--ok:#1f7a4d;--bad:#b3261e;--warn:#9a6700;
--okbg:#e5f3ec;--badbg:#fbe9e7;--warnbg:#fff4d6;--read:#b3261e;--write:#d9822b;--row:#c9a227;--stmt:#4a6fa5;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#161513;--card:#201f1c;--ink:#ece9e2;--mute:#a09c93;--line:#34322d;--ok:#6fcf97;--bad:#ff8a80;
--warn:#f2c94c;--okbg:#17301f;--badbg:#3a1a17;--warnbg:#33290d;--read:#ff8a80;--write:#f2a65a;--row:#e2c44d;--stmt:#8fb0de}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:980px;margin:0 auto;padding:20px 16px 48px}h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:0;word-break:break-all}
.sub{color:var(--mute);font-size:13px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:16px 0}
.pill{display:inline-block;font-weight:700;font-size:12px;letter-spacing:.04em;padding:3px 10px;border-radius:999px;vertical-align:middle}
.safe{color:var(--ok);background:var(--okbg)}.dangerous,.fails{color:var(--bad);background:var(--badbg)}
.head{display:flex;gap:10px;align-items:center;flex-wrap:wrap;justify-content:space-between}
.lead{font-size:16px;margin:10px 0 2px;font-weight:600}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin:14px 0 4px}
.kpi{border:1px solid var(--line);border-radius:8px;padding:8px 10px}.kpi b{display:block;font-size:18px}.kpi span{color:var(--mute);font-size:12px}
.tl{margin:14px 0 6px}.tr{display:grid;grid-template-columns:150px 1fr;gap:8px;align-items:center;margin:5px 0;font-size:12px}
.tr .lab{color:var(--mute);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.track{position:relative;height:18px;background:var(--line);border-radius:4px;overflow:hidden}
.seg{position:absolute;top:0;bottom:0;border-right:1px solid var(--card);min-width:2px}.seg.s{background:var(--stmt)}.seg.read{background:var(--read)}
.seg.write{background:var(--write)}.seg.rowl{background:var(--row)}.seg i{position:absolute;left:4px;top:1px;font-style:normal;color:#fff;font-size:11px;white-space:nowrap}
.legend{font-size:12px;color:var(--mute);display:flex;gap:14px;flex-wrap:wrap;margin-top:6px}.dot{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px;margin-top:8px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mute);font-weight:600;font-size:12px}
@media (max-width:640px){table.st,table.st tbody,table.st tr,table.st td{display:block;width:auto}
table.st tr:first-child{display:none}table.st tr{border-bottom:1px solid var(--line);padding:8px 0}
table.st td{border:0;padding:2px 0;text-align:left;white-space:normal}
table.st td:nth-child(1),table.st td:nth-child(2){display:inline-block;margin-right:10px}
table.st td.q{margin:4px 0}table.st td[data-l]::before{content:attr(data-l) ": ";color:var(--mute);font-size:12px}
table.st td .sub{display:inline;margin-left:6px}}td.n,th.n{text-align:right;white-space:nowrap}code,pre{font-family:var(--mono);font-size:12.5px}
pre{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:12px;overflow-x:auto;margin:8px 0 0}
ul.f{list-style:none;padding:0;margin:10px 0 0}ul.f li{padding:7px 10px;border-radius:6px;margin:5px 0;font-size:13.5px}
li.danger{background:var(--badbg)}li.warn{background:var(--warnbg)}li.info{background:transparent;border:1px solid var(--line);color:var(--mute)}
.fix{border-left:4px solid var(--ok);padding-left:12px;margin-top:16px}.fix.no{border-color:var(--warn)}details summary{cursor:pointer;color:var(--mute);font-size:13px;margin-top:8px}
"""


def _timeline(fr) -> str:
    stmts = [s for s in fr.statements if s.kind != "TransactionStmt"]
    total = sum(max(s.seconds, 0) for s in stmts)
    if total <= 0 or not stmts:
        return ""
    start = {}
    x = 0.0
    for s in stmts:
        start[s.index] = x
        x += max(s.seconds, 0)
    end = {s.index: start[s.index] + max(s.seconds, 0) for s in stmts}
    out = ['<div class="tl">', '<div class="tr"><div class="lab">statements</div><div class="track">']
    for s in stmts:
        left = 100 * start[s.index] / total
        width = max(100 * max(s.seconds, 0) / total, 0.4)
        label = f"<i>{s.index}</i>" if width > 4 else ""
        out.append(f'<div class="seg s" style="left:{left:.2f}%;width:{width:.2f}%" title="{h(s.sql)}: {dur(s.seconds)}">{label}</div>')
    out.append("</div></div>")
    for e in sorted(fr.episodes, key=lambda z: -z.seconds):
        if e.seconds < 0.0005:
            continue
        b = end.get(e.last_stmt, total)
        a = max(b - e.seconds, 0)
        cls = {"read+write": "read", "write": "write", "row-write": "rowl"}[e.blocks]
        left, width = 100 * a / total, max(100 * (b - a) / total, 0.6)
        lab = dur(e.seconds) if width > 10 else ""
        out.append(f'<div class="tr"><div class="lab" title="{h(e.table)}">{h(e.table.split(".", 1)[-1])}: {BLOCKS_WORD[e.blocks]}</div>'
                   f'<div class="track"><div class="seg {cls}" style="left:{left:.2f}%;width:{width:.2f}%" '
                   f'title="{h(e.table)}: {BLOCKS_WORD[e.blocks]} wait {dur(e.seconds)}"><i>{lab}</i></div></div></div>')
    out.append('<div class="legend"><span><span class="dot" style="background:var(--stmt)"></span>statement running</span>'
               '<span><span class="dot" style="background:var(--read)"></span>reads and writes wait</span>'
               '<span><span class="dot" style="background:var(--write)"></span>writes wait</span>'
               '<span><span class="dot" style="background:var(--row)"></span>locked rows</span>'
               f'<span>scale: {dur(total)} of forecast run time</span></div></div>')
    return "\n".join(out)


def render_html(report) -> str:
    tw = report.twin
    P = ['<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
         f"<title>lockcast: {VERDICT_WORD[report.verdict]}</title><style>{CSS}</style></head><body><main>",
         f'<div class="head"><h1>lockcast report</h1><span class="pill {report.verdict}">{VERDICT_WORD[report.verdict]}</span></div>']
    if tw.get("steps"):
        P.append(f'<div class="sub">Twin of {size(tw["bytes"])}, {tw["share_of_production"]:.1%} of production '
                 f'({size(report.profile["database_bytes"])}), measured at {len(tw["steps"])} sizes in {report.elapsed_s:.0f} s. '
                 f'Profile taken {h(str(report.profile.get("created_at", "")))}.</div>')
    for fr in report.files:
        P.append('<div class="card">')
        P.append(f'<div class="head"><h2>{h(fr.path)}</h2><span class="pill {fr.verdict}">{VERDICT_WORD[fr.verdict]}</span></div>')
        P.append(f'<div class="lead">{h(headline(fr).capitalize())}.</div>')
        P.append('<div class="kpis">')
        P.append(f'<div class="kpi"><b>{dur(fr.worst_seconds)}</b><span>longest stall in production</span></div>')
        P.append(f'<div class="kpi"><b>{dur(fr.total_seconds)}</b><span>forecast run time</span></div>')
        P.append(f'<div class="kpi"><b>{dur(fr.twin_seconds)}</b><span>measured on the twin</span></div>')
        P.append(f'<div class="kpi"><b>{size(fr.wal_bytes)}</b><span>WAL written</span></div>')
        P.append("</div>")
        P.append(_timeline(fr))
        rows = [s for s in fr.statements if s.kind != "TransactionStmt"]
        if rows:
            P.append('<div class="scroll"><table class="st"><tr><th class="n">#</th><th class="n">line</th><th>statement</th><th class="n">on twin</th>'
                     '<th class="n">in production</th><th>locks taken</th></tr>')
            for s in rows:
                rng = "fails" if s.error else dur(s.seconds)
                if not s.error and s.seconds > 0.05:
                    rng += f'<div class="sub">{dur(s.lo)} to {dur(s.hi)}</div>'
                P.append(f'<tr><td class="n" data-l="statement">{s.index}</td><td class="n" data-l="line">{s.line}</td>'
                         f'<td class="q"><code>{h(s.sql)}</code></td>'
                         f'<td class="n" data-l="on twin">{dur(s.twin_seconds)}</td>'
                         f'<td class="n" data-l="in production">{rng}</td>'
                         f'<td data-l="locks">{h(statement_locks(s))}</td></tr>')
            P.append("</table></div>")
        if fr.findings:
            P.append('<ul class="f">')
            for f in fr.findings:
                where = f"line {f.line}: " if f.line else ""
                P.append(f'<li class="{f.level}">{h(where + f.message)}</li>')
            P.append("</ul>")
        if fr.fix:
            fx = fr.fix
            ok = fx.get("status") == "verified"
            P.append(f'<div class="fix{"" if ok else " no"}">')
            if fx.get("scope") == "locks-only":
                P.append("<b>Lock comparison only. This rewrite still overwrites data.</b>")
            elif ok:
                P.append(f'<b>Safe rewrite, proven on the twin.</b> {h(fx["summary"].capitalize())}.')
            elif fx.get("status") == "partial":
                P.append(f'<b>Rewrite, equivalent but still over budget.</b> {h(fx.get("reason", ""))}.')
            elif fx.get("status") == "unverified":
                P.append(f'<b>Rewrite not verified.</b> {h(fx.get("reason", ""))}.')
            if fx.get("status") in ("verified", "partial"):
                for note in fx.get("notes", []):
                    P.append(f'<div class="sub">{h(note)}</div>')
            for mnl in fx.get("manual", []):
                P.append(f'<div class="sub">No automatic rewrite: {h(mnl)}</div>')
            if fx.get("sql") and fx.get("status") in ("verified", "partial"):
                P.append(f'<details{" open" if ok else ""}><summary>The rewrite</summary><pre>{h(fx["sql"])}</pre></details>')
            P.append("</div>")
        P.append("</div>")
    if report.warnings:
        P.append('<div class="sub">' + "<br>".join(h("note: " + w) for w in report.warnings) + "</div>")
    P.append('<div class="sub" style="margin-top:14px">Locks are the ones Postgres reported on the twin. Times are extrapolated from '
             'measurements at several twin sizes and assume the twin host is as fast as production.</div>')
    P.append("</main></body></html>")
    return "\n".join(P) + "\n"
