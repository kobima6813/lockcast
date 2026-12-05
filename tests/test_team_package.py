"""The Team features live in src/lockcast/team (commercial license); the free core must work without them."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import lockcast

PKG = Path(lockcast.__file__).parent
TEAM = PKG / "team"
SPDX = "# SPDX-License-Identifier: LicenseRef-lockcast-commercial"


def test_team_folder_files_carry_the_commercial_header():
    files = sorted(TEAM.glob("*.py"))
    assert {f.name for f in files} >= {"__init__.py", "commands.py", "html.py", "sarif.py", "watch.py"}
    for f in files:
        assert f.read_text(encoding="utf-8").startswith(SPDX), f"{f.name} lacks the SPDX header"


def test_team_license_file_points_to_the_commercial_license():
    text = (TEAM / "LICENSE").read_text(encoding="utf-8")
    assert "LICENSE-COMMERCIAL.md" in text and "LicenseRef-lockcast-commercial" in text


def test_core_files_are_not_marked_commercial():
    for f in PKG.rglob("*.py"):
        if TEAM in f.parents:
            continue
        assert "LicenseRef-lockcast-commercial" not in f.read_text(encoding="utf-8"), f"{f} is core and must stay MIT"


def test_free_core_never_imports_team():
    code = ("import sys; import lockcast.cli, lockcast.engine, lockcast.notwin, lockcast.profile, lockcast.report; "
            "from lockcast.report import RENDERERS; "
            "assert not any(m.startswith('lockcast.team') for m in sys.modules), "
            "[m for m in sys.modules if m.startswith('lockcast.team')]")
    subprocess.run([sys.executable, "-c", code], check=True)


def test_moved_modules_are_gone_from_core():
    assert not (PKG / "report" / "sarif.py").exists() and not (PKG / "report" / "html.py").exists()
    from lockcast import profile
    assert not hasattr(profile, "watch")


def test_renderers_still_resolve_team_formats():
    from lockcast.report import RENDERERS
    assert set(RENDERERS) == {"text", "markdown", "md", "json", "sarif", "html"}


def test_without_the_team_package_free_works_and_team_says_so(tmp_path, monkeypatch, capsys):
    from lockcast import cli
    monkeypatch.setitem(sys.modules, "lockcast.team", None)        # import raises ModuleNotFoundError, as if the folder were absent
    f = tmp_path / "m.sql"
    f.write_text("select 1;")
    assert cli.main(["modes"]) == cli.EXIT_SAFE
    for argv in (["fix", str(f)], ["plan", str(f)], ["check", str(f), "--format", "sarif"], ["profile", "--watch", "1s", "--dsn", "x"]):
        with pytest.raises(SystemExit) as exc:                      # like a missing --dsn: a usage-style exit with code 3
            cli.main(argv)
        assert exc.value.code == cli.EXIT_ERROR
        assert "does not include the Team package" in capsys.readouterr().err
    assert cli.main(["license"]) == cli.EXIT_ERROR                  # the verifier is core and still answers


# ---- end to end with a valid key, against a real Postgres (LOCKCAST_TEST_DSN, a scratch server) ----

DSN = __import__("os").environ.get("LOCKCAST_TEST_DSN")
try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:
    Ed25519PrivateKey = None


@pytest.mark.skipif(not DSN or Ed25519PrivateKey is None, reason="needs LOCKCAST_TEST_DSN and cryptography")
def test_team_features_run_with_a_valid_key(tmp_path, monkeypatch, capsys):
    import json

    from lockcast import cli, licensing
    from lockcast.pgconn import connect, with_dbname

    sk = Ed25519PrivateKey.generate()
    pub = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    raw = json.dumps({"v": 1, "id": "t", "org": "Acme", "features": ["team"], "exp": "2099-01-01"}, separators=(",", ":")).encode()
    key = f"LC1.{licensing.b64e(raw)}.{licensing.b64e(sk.sign(licensing.SIGN_PREFIX + raw))}"
    monkeypatch.setattr(licensing, "public_keys", lambda: [pub])
    monkeypatch.setenv("LOCKCAST_LICENSE", key)

    name = "lockcast_team_prod"
    admin = connect(DSN, autocommit=True)
    admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    admin.execute(f"CREATE DATABASE {name} TEMPLATE template0")
    try:
        prod = connect(with_dbname(DSN, name), autocommit=True)
        prod.execute("CREATE TABLE public.t (id bigint PRIMARY KEY, ref text, memo text)")
        prod.execute("INSERT INTO public.t SELECT i, md5(i::text), repeat('x', 40) FROM generate_series(1, 20000) i")
        prod.execute("ANALYZE")
        prod.close()
        prof = tmp_path / "p.json"
        assert cli.main(["profile", "--dsn", with_dbname(DSN, name), "--watch", "1s", "-q", "-o", str(prof)]) == cli.EXIT_SAFE
        assert "workload" in json.loads(prof.read_text())                          # team.watch ran
        sql = tmp_path / "m.sql"
        sql.write_text("CREATE INDEX t_ref_idx ON t (ref);")
        common = ["--profile", str(prof), "--twin-dsn", DSN, "--budget", "1s", "-q"]
        sarif, html = tmp_path / "r.sarif", tmp_path / "r.html"
        rc = cli.main(["check", str(sql), *common, "--report", f"sarif={sarif}", "--report", f"html={html}"])
        assert rc in (cli.EXIT_SAFE, cli.EXIT_DANGEROUS)
        assert json.loads(sarif.read_text())["runs"] and "<html" in html.read_text().lower()   # team.sarif and team.html ran
        assert cli.main(["plan", str(sql), *common]) in (cli.EXIT_SAFE, cli.EXIT_DANGEROUS)    # team.commands.plan
        assert cli.main(["fix", str(sql), *common]) in (cli.EXIT_SAFE, cli.EXIT_DANGEROUS)     # team.commands.fix
        capsys.readouterr()
    finally:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.mark.skipif(Ed25519PrivateKey is None, reason="needs cryptography")
def test_lapsed_key_never_breaks_the_free_check(tmp_path, monkeypatch, capsys):
    import json

    from lockcast import cli, licensing

    sk = Ed25519PrivateKey.generate()
    pub = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    raw = json.dumps({"v": 1, "id": "t", "org": "Acme", "features": ["team"], "exp": "2020-01-01"}, separators=(",", ":")).encode()
    monkeypatch.setattr(licensing, "public_keys", lambda: [pub])
    monkeypatch.setenv("LOCKCAST_LICENSE", f"LC1.{licensing.b64e(raw)}.{licensing.b64e(sk.sign(licensing.SIGN_PREFIX + raw))}")
    sql = tmp_path / "m.sql"
    sql.write_text("select 1;")
    prof = str(Path(__file__).parent / "data" / "action_sim.profile.json")
    assert cli.main(["check", str(sql), "--profile", prof, "--no-twin", "-q"]) == cli.EXIT_SAFE      # free check: unaffected
    assert cli.main(["check", str(sql), "--profile", prof, "--no-twin", "-q", "--format", "sarif"]) == cli.EXIT_ERROR
    assert "expired on 2020-01-01" in capsys.readouterr().err                                         # Team: refused, says why
