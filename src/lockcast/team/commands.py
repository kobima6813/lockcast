# SPDX-License-Identifier: LicenseRef-lockcast-commercial
# Copyright (c) 2026 Yackov Mozgori. Use of this file requires a lockcast Team license: see LICENSE-COMMERCIAL.md
# in the repository root and the LICENSE file in this folder.
"""The Team commands: ``lockcast fix`` and ``lockcast plan``."""
from __future__ import annotations

import sys

from . import gate


def fix(a) -> int:
    """``lockcast fix FILE``: write the verified safe rewrite of one migration to a file (or stdout)."""
    from .. import cli
    if not gate("fix (verified safe rewrite)"):
        return cli.EXIT_ERROR
    a.no_fix = False
    report = cli._run_check(a, cli.collect_files([a.file]))
    fr = report.files[0]
    fx = fr.fix or {}
    if fr.risks:
        print("lockcast: data safety needs review. Run lockcast check for the findings.", file=sys.stderr)
        return cli.EXIT_DANGEROUS
    if fr.verdict == "safe":
        print("lockcast: the migration is inside the budget as written; nothing to rewrite", file=sys.stderr)
        return cli.EXIT_SAFE
    if fx.get("status") != "verified":
        print(f"lockcast: no verified rewrite ({fx.get('reason') or fr.error or 'no automatic rewrite for this change'})",
              file=sys.stderr)
        for m in fx.get("manual", []):
            print(f"lockcast: {m}", file=sys.stderr)
        return cli.EXIT_DANGEROUS
    print(f"lockcast: {fx['summary']}", file=sys.stderr)
    if a.output:
        with open(a.output, "w", encoding="utf-8") as fh:
            fh.write(fx["sql"])
    else:
        sys.stdout.write(fx["sql"])
    return cli.EXIT_SAFE


def plan(a) -> int:
    """``lockcast plan FILES...``: the files run in order on the same twin; the check itself is the core ``check``."""
    from .. import cli
    if not gate("plan (multi-step deploy check)"):
        return cli.EXIT_ERROR
    return cli.cmd_check(a)
