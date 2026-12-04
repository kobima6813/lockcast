from __future__ import annotations

import json


def render_json(report) -> str:
    return json.dumps(report.to_dict(), indent=1, default=str, ensure_ascii=False) + "\n"
