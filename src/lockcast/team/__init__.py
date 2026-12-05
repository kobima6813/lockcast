# SPDX-License-Identifier: LicenseRef-lockcast-commercial
# Copyright (c) 2026 Yackov Mozgori. Use of this file requires a lockcast Team license: see LICENSE-COMMERCIAL.md
# in the repository root and the LICENSE file in this folder.
"""lockcast Team features, under the commercial license (LICENSE-COMMERCIAL.md), not MIT.

Everything in this folder is licensed under ``LicenseRef-lockcast-commercial``. The rest of lockcast (the core) is MIT.
The Team features are:

* ``commands.fix``: ``lockcast fix``, the verified safe rewrite written to a file
* ``commands.plan``: ``lockcast plan``, a check of an ordered multi-step deploy plan
* ``watch``: ``lockcast profile --watch``, sampling lock holders for the lock-queue forecast
* ``sarif`` and ``html``: the SARIF and HTML reports

The Team features run only with a valid license key, checked offline by ``lockcast.licensing`` (verifier: MIT, public key
in ``license_pubkey.txt``). ``gate`` is that check. The free core never imports this package unless a Team feature is
asked for, and a lapsed key never affects the core: ``lockcast check`` keeps working.
"""
from __future__ import annotations

import sys

TEAM_FORMATS = ("sarif", "html")


def gate(what: str) -> bool:
    """True when the Team license allows ``what``. Otherwise print why on stderr and return False."""
    from .. import licensing
    try:
        lic = licensing.require("team", what)
    except licensing.LicenseError as exc:
        print(f"lockcast: {exc}", file=sys.stderr)
        return False
    for w in lic.warnings:
        print(f"lockcast: warning: {w}", file=sys.stderr)
    return True


def gate_reports(wanted) -> bool:
    """Gate the Team report formats among ``wanted`` (a set of format names); True when none is asked for or all are allowed."""
    for fmt in TEAM_FORMATS:
        if fmt in wanted and not gate(f"the {fmt.upper()} report"):
            return False
    return True
