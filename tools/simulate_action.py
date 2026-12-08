#!/usr/bin/env python3
"""Run the steps of action.yml locally, without GitHub (`act` needs Docker).

It extracts the `run:` scripts of the "Check migrations" and "Comment on the pull request" steps, creates a throwaway git
repository with a base branch and a pull-request commit, sets the same environment GitHub sets, and checks the outputs.
It does NOT test the `uses:` steps (setup-python, the pip install of the action path): those are plain GitHub actions.

    python tools/simulate_action.py --profile path/to/lockcast.profile.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))


def steps():
    doc = yaml.safe_load((ROOT / "action.yml").read_text())
    by_id = {}
    for st in doc["runs"]["steps"]:
        by_id[st.get("id") or st.get("name")] = st
    return doc, by_id["check"], by_id["Comment on the pull request"]


def sh(cmd, cwd, env=None, check=True):
    return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, check=check)


def make_repo(tmp: Path, profile: Path, files: dict[str, str]) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    sh(["git", "init", "-q", "-b", "main"], repo, env)
    (repo / "migrations").mkdir()
    (repo / "migrations" / "001_base.sql").write_text("select 1;\n")
    if str(profile).endswith(".gz"):
        import gzip
        (repo / "lockcast.profile.json").write_bytes(gzip.open(profile).read())
    else:
        shutil.copy(profile, repo / "lockcast.profile.json")
    sh(["git", "add", "-A"], repo, env)
    sh(["git", "commit", "-qm", "base"], repo, env)
    # the action does `git fetch origin <base>`: point origin at the repo itself
    sh(["git", "remote", "add", "origin", str(repo)], repo, env)
    sh(["git", "checkout", "-qb", "pr"], repo, env)
    for name, sql in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(sql)
    sh(["git", "add", "-A"], repo, env)
    sh(["git", "commit", "-qm", "pr", "--allow-empty"], repo, env)
    return repo


def run_case(name, tmp, profile, files, *, private, license_key="", pr=True, existing_comment=False, expect, bin_dir, pyenv,
             over=None, no_origin=False, gh_fail=False, event_base=True, rename=None, big_report=False, drop_profile=False):
    doc, check, comment = steps()
    case = tmp / name
    case.mkdir()
    repo = make_repo(case, profile, files)
    if rename:
        sh(["git", "mv", rename[0], rename[1]], repo)
        sh(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "rename"], repo)
    if no_origin:
        sh(["git", "remote", "remove", "origin"], repo)
    if drop_profile:
        (repo / "lockcast.profile.json").unlink()
    out = case / "github_output"
    out.write_text("")
    summary = case / "summary.md"
    gh_log = case / "gh.log"
    # Drop the host workflow's GITHUB_* vars. Inheriting GITHUB_BASE_REF when
    # this job itself is a pull_request makes a simulated push look like a PR.
    host = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
    env = {**host, **pyenv, "PATH": f"{bin_dir}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out),
           "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_REPOSITORY": "o/r", "GH_LOG": str(gh_log),
           "GITHUB_ACTION_PATH": str(ROOT), "GH_EXISTING": "1" if existing_comment else "", "GH_FAIL": "1" if gh_fail else ""}
    if pr and event_base:
        env["GITHUB_BASE_REF"] = "main"
    inputs = {k: str(v.get("default", "")) for k, v in doc["inputs"].items()}
    inputs["license-key"] = license_key
    inputs.update(over or {})
    ctx = {"inputs.%s" % k: v for k, v in inputs.items()}
    ctx["github.event.repository.private"] = "true" if private else "false"
    ctx["github.event.pull_request.number"] = "7"
    ctx["github.token"] = "fake"

    def expand(text):
        for k, v in ctx.items():
            text = text.replace("${{ %s }}" % k, v)
        return text

    cenv = {k: expand(str(v)) for k, v in (check.get("env") or {}).items()}
    r = subprocess.run(["bash", "-c", expand(check["run"])], cwd=repo, env={**env, **cenv}, text=True, capture_output=True)
    outputs = dict(ln.split("=", 1) for ln in out.read_text().splitlines() if "=" in ln)
    got = {"exit": r.returncode, "verdict": outputs.get("verdict"),
           "sarif": (repo / "lockcast.sarif").exists(), "md": (repo / "lockcast-report.md").exists(),
           "warning": "::warning" in r.stdout}
    problems = []
    # comment step, as GitHub would evaluate its `if`
    if big_report and (repo / "lockcast-report.md").exists():
        with open(repo / "lockcast-report.md", "a") as fh:
            fh.write("x" * 120000)
    if (repo / "lockcast-report.md").exists() and pr:
        cenv2 = {k: expand(str(v)) for k, v in (comment.get("env") or {}).items()}
        r2 = subprocess.run(["bash", "-c", comment["run"]], cwd=repo, env={**env, **cenv2}, text=True, capture_output=True)
        calls = gh_log.read_text() if gh_log.exists() else ""
        got["comment_exit"] = r2.returncode
        if big_report:
            posted = (repo / "lockcast-comment.md").stat().st_size
            got["comment_bytes_ok"] = posted < 65000
        got["comment_method"] = "PATCH" if "PATCH" in calls else ("POST" if "POST" in calls else None)
        if r2.returncode != 0:
            problems.append(f"comment step failed: {r2.stderr[-300:]}")
    problems += [f"{k}: expected {v!r}, got {got.get(k)!r}" for k, v in expect.items() if got.get(k) != v]
    return got, problems, r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", required=True)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError:
        sys.exit("pip install cryptography pyyaml")
    from lockcast.licensing import PREFIX, SIGN_PREFIX, b64e
    tmp = Path(tempfile.mkdtemp(prefix="lc-action-"))
    # a copy of the package whose public key is a throwaway test key
    pkg = tmp / "pkg" / "lockcast"
    shutil.copytree(ROOT / "src" / "lockcast", pkg, ignore=shutil.ignore_patterns("__pycache__"))
    sk = Ed25519PrivateKey.generate()
    (pkg / "license_pubkey.txt").write_text(
        sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex() + "\n")

    def key(exp):
        raw = json.dumps({"v": 1, "id": "sim", "org": "Sim", "features": ["team"], "exp": exp}, separators=(",", ":")).encode()
        return f"{PREFIX}.{b64e(raw)}.{b64e(sk.sign(SIGN_PREFIX + raw))}"

    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    py = sys.executable
    (bin_dir / "lockcast").write_text(f'#!/bin/sh\nexec {py} -m lockcast "$@"\n')
    (bin_dir / "python").write_text(f'#!/bin/sh\nexec {py} "$@"\n')
    (bin_dir / "gh").write_text(
        '#!/bin/sh\necho "$@" >> "$GH_LOG"\n'
        'case "$*" in *"--method"*) [ -n "$GH_FAIL" ] && exit 1;; esac\n'
        'case "$*" in *"--jq"*) [ -n "$GH_EXISTING" ] && echo 99;; esac\nexit 0\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    pyenv = {"PYTHONPATH": str(tmp / "pkg")}
    safe = {"migrations/002_safe.sql": "ALTER TABLE coupons ADD COLUMN note2 text;\n"}
    danger = {"migrations/002_idx.sql": "CREATE INDEX idx_orders_created ON orders (created_at);\n"}
    today = dt.date.today()
    cases = [
        ("public_safe", dict(files=safe, private=False), dict(exit=0, verdict="safe", sarif=False, md=True, warning=False)),
        ("public_updates_existing_comment", dict(files=safe, private=False, existing_comment=True), dict(exit=0, comment_method="PATCH")),
        ("public_dangerous", dict(files=danger, private=False), dict(exit=1, verdict="dangerous", sarif=False, md=True)),
        ("public_no_files", dict(files={}, private=False), dict(exit=0, verdict="safe", md=False)),
        ("private_no_key", dict(files=danger, private=True), dict(exit=0, verdict="skipped", md=False, warning=True)),
        ("private_valid_key", dict(files=danger, private=True, license_key=key((today + dt.timedelta(days=30)).isoformat())),
         dict(exit=1, verdict="dangerous", sarif=True, md=True)),
        ("private_expired_key", dict(files=danger, private=True, license_key=key((today - dt.timedelta(days=60)).isoformat())),
         dict(exit=0, verdict="skipped", warning=True)),
        ("private_garbled_key", dict(files=danger, private=True, license_key="LC1.garbage.garbage"),
         dict(exit=0, verdict="skipped", warning=True)),
        ("multiline_files_input", dict(files=danger, private=False, over={"files": "migrations/001_base.sql\nmigrations/002_idx.sql\n"}),
         dict(exit=1, verdict="dangerous")),
        ("base_fetch_fails_is_an_error_not_safe", dict(files=danger, private=False, no_origin=True),
         dict(exit=3, verdict="error", md=False)),
        ("push_event_without_files_says_so", dict(files=danger, private=False, pr=False),
         dict(exit=0, verdict="safe", md=False)),
        ("renamed_migration_is_checked", dict(files={}, private=False, rename=("migrations/001_base.sql", "migrations/001_renamed.sql")),
         dict(exit=0, verdict="safe", md=True)),
        ("comment_failure_does_not_fail_the_job", dict(files=safe, private=False, gh_fail=True), dict(exit=0, verdict="safe", comment_exit=0)),
        ("long_report_is_shortened_for_the_comment", dict(files=safe, private=False, big_report=True), dict(exit=0, comment_exit=0, comment_bytes_ok=True)),
        ("missing_profile_is_a_tool_error", dict(files=danger, private=False, drop_profile=True), dict(exit=3, verdict="error")),
        ("bad_fail_on_value_is_a_tool_error", dict(files=danger, private=False, over={"fail-on": "sometimes"}), dict(exit=3, verdict="error")),
        ("budget_input_with_shell_metacharacters", dict(files=safe, private=False, over={"budget": "1s; touch pwned"}), dict(exit=3, verdict="error")),
        ("public_with_key_gets_sarif", dict(files=safe, private=False, license_key=key((today + dt.timedelta(days=30)).isoformat())),
         dict(exit=0, verdict="safe", sarif=True)),
        ("glob_paths_find_the_changed_sql", dict(files=danger, private=False,
         over={"paths": "migrations/**/*.sql\nprisma/migrations/**/*.sql"}),
         dict(exit=1, verdict="dangerous", md=True)),
    ]
    bad = 0
    for name, kw, expect in cases:
        got, problems, r = run_case(name, tmp, Path(a.profile), expect=expect, bin_dir=bin_dir, pyenv=pyenv, **kw)
        status = "PASS" if not problems else "FAIL"
        bad += bool(problems)
        print(f"{status} {name}: {got}")
        for p in problems:
            print("   ", p)
        if problems:
            print("    stdout:", r.stdout[-400:], "\n    stderr:", r.stderr[-600:])
    # comment step: create then update
    print("RESULT:", "all passed" if not bad else f"{bad} failed", "| workdir", tmp if a.keep or bad else "(removed)")
    if not (a.keep or bad):
        shutil.rmtree(tmp)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
