# SPDX-License-Identifier: LicenseRef-lockcast-commercial
# Copyright (c) 2026 Yackov Mozgori. Use of this file requires a lockcast Team license: see LICENSE-COMMERCIAL.md
# in the repository root and the LICENSE file in this folder.
from __future__ import annotations

import json

LEVEL = {"danger": "error", "warn": "warning", "info": "note"}
RULES = {
    "blocks": "Reads or writes wait longer than the budget",
    "fails": "The migration does not complete",
    "borderline": "A stall is close to the budget",
    "twin-integrity": "The twin did not load the rows the forecast needs (verdict unverified)",
    "statement-timeout": "A statement outlasts statement_timeout",
    "no-lock-timeout": "A blocking lock is requested without lock_timeout",
    "lock-held-across-statements": "A blocking lock is held while later statements run",
    "rewrite": "A table is rewritten",
    "wal": "A large volume of WAL is written",
    "assumed-referential": "Twin data was generated to satisfy a new foreign key",
    "assumed-unique": "Twin data was generated to satisfy a new unique key",
    "duplicates-in-statistics": "Statistics show duplicates in a column about to become unique",
    "orphans-in-statistics": "Statistics show child values outside the parent's key range",
}


def render_sarif(report) -> str:
    results = []
    used = set()
    for fr in report.files:
        for f in fr.findings:
            used.add(f.code)
            results.append({
                "ruleId": f"lockcast/{f.code}",
                "level": LEVEL[f.level],
                "message": {"text": f.message},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": fr.path},
                                                    "region": {"startLine": max(f.line, 1)}}}],
            })
    doc = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {
                "name": "lockcast", "version": report.version,
                "rules": [{"id": f"lockcast/{c}", "shortDescription": {"text": RULES.get(c, c)}} for c in sorted(used)],
            }},
            "results": results,
        }],
    }
    return json.dumps(doc, indent=1) + "\n"
