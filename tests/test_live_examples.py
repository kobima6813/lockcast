"""Operator examples should fail closed even if the observer DSN disappears."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def test_documented_mcp_client_requires_an_operator_configured_live_source():
    page = (ROOT / 'docs' / 'AGENT_GATE.md').read_text(encoding='utf-8')
    examples = [json.loads(x)["mcpServers"]["lockcast"] for x in re.findall(r"```json\n(.*?)\n```", page, re.S)
                if '"mcpServers"' in x]
    assert examples
    for config in examples:
        assert "--require-schema-check" in config["args"]
        assert config["env"]["LOCKCAST_SCHEMA_DSN"]
        assert config["env"]["LOCKCAST_TWIN_DSN"] != config["env"]["LOCKCAST_SCHEMA_DSN"]
        assert "password=" not in json.dumps(config).lower()


def test_documented_operator_commands_require_verification():
    for name in ("docs/START_HERE_HE.md", "docs/AGENT_GATE.md"):
        doc = (ROOT / name).read_text(encoding="utf-8")
        for section in re.findall(r"```(?:bash|sh)\n(.*?)\n```", doc, re.S):
            for line in section.splitlines():
                if re.search(r"\blockcast (?:mcp|gate)\b", line):
                    assert "--require-schema-check" in line, line
