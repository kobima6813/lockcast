import datetime as dt
import json

import pytest

from lockcast import cli, ed25519, licensing

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:                         # the vector test below still runs
    Ed25519PrivateKey = None
needs_crypto = pytest.mark.skipif(Ed25519PrivateKey is None, reason="cryptography not installed (test-only dependency)")

TODAY = dt.date(2026, 12, 3)


def _pub(sk):
    return sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _mint(sk, exp="2027-12-03", features=("team",), org="Acme", prefix=licensing.SIGN_PREFIX):
    raw = json.dumps({"v": 1, "id": "t1", "org": org, "features": list(features), "exp": exp}, separators=(",", ":")).encode()
    return f"LC1.{licensing.b64e(raw)}.{licensing.b64e(sk.sign(prefix + raw))}"


@pytest.fixture
def sk():
    return Ed25519PrivateKey.generate() if Ed25519PrivateKey else None


def test_rfc8032_vectors():
    # RFC 8032 section 7.1, test 1 (empty message) and test 2 (one byte 0x72)
    pk = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    assert ed25519.verify(pk, b"", sig)
    assert not ed25519.verify(pk, b"x", sig)
    pk2 = bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
    sig2 = bytes.fromhex("92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00")
    assert ed25519.verify(pk2, b"\x72", sig2)


@needs_crypto
def test_verify_matches_cryptography(sk):
    pk = _pub(sk)
    for i in range(5):
        msg = bytes([i]) * (i * 7)
        sig = sk.sign(msg)
        assert ed25519.verify(pk, msg, sig)
        bad = bytearray(sig); bad[5] ^= 1
        assert not ed25519.verify(pk, msg, bytes(bad))
    assert not ed25519.verify(pk, b"a", b"\0" * 64)
    assert not ed25519.verify(b"\0" * 31, b"a", sk.sign(b"a"))


@needs_crypto
def test_valid_key(sk):
    lic = licensing.verify_key(_mint(sk), TODAY, [_pub(sk)])
    assert lic.ok and lic.allows("team") and lic.org == "Acme" and not lic.in_grace


@needs_crypto
def test_wrong_key_edited_payload_and_garbage(sk):
    other = Ed25519PrivateKey.generate()
    assert not licensing.verify_key(_mint(other), TODAY, [_pub(sk)]).ok
    k = _mint(sk).split(".")
    forged = json.dumps({"v": 1, "id": "t1", "org": "Evil", "features": ["team"], "exp": "2099-01-01"}, separators=(",", ":")).encode()
    assert not licensing.verify_key(f"LC1.{licensing.b64e(forged)}.{k[2]}", TODAY, [_pub(sk)]).ok
    for bad in ("", "abc", "LC1.x.y", "LC2.a.b", "LC1.%%%.%%%"):
        r = licensing.verify_key(bad, TODAY, [_pub(sk)])
        assert not r.ok and r.reason
    # a key signed without the domain prefix is not accepted
    assert not licensing.verify_key(_mint(sk, prefix=b""), TODAY, [_pub(sk)]).ok


@needs_crypto
def test_expiry_and_grace(sk):
    key = _mint(sk, exp="2026-12-01")
    lic = licensing.verify_key(key, TODAY, [_pub(sk)])
    assert lic.ok and lic.in_grace and lic.warnings
    late = licensing.verify_key(key, dt.date(2026, 12, 20), [_pub(sk)])
    assert not late.ok and "expired" in late.reason and not late.allows("team")


@needs_crypto
def test_feature_missing(sk):
    lic = licensing.verify_key(_mint(sk, features=()), TODAY, [_pub(sk)])
    assert lic.ok and not lic.allows("team")


@needs_crypto
def test_unset_public_key_means_nothing_verifies(sk):
    r = licensing.verify_key(_mint(sk), TODAY, [])
    assert not r.ok and "public key" in r.reason


def test_shipped_pubkey_file_parses():
    assert isinstance(licensing.public_keys(), list)


@needs_crypto
def test_gates_in_cli(monkeypatch, tmp_path, capsys, sk):
    monkeypatch.delenv("LOCKCAST_LICENSE", raising=False)
    monkeypatch.setenv("LOCKCAST_LICENSE_FILE", str(tmp_path / "none"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    f = tmp_path / "m.sql"; f.write_text("select 1;")
    for argv in (["fix", str(f)], ["plan", str(f)], ["check", str(f), "--format", "sarif"],
                 ["check", str(f), "--report", f"html={tmp_path/'r.html'}"]):
        assert cli.main(argv) == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "Team feature" in err and "free features keep working" in err
    assert cli.main(["license"]) == cli.EXIT_ERROR


@needs_crypto
def test_license_command_with_valid_key(monkeypatch, tmp_path, capsys, sk):
    monkeypatch.setattr(licensing, "public_keys", lambda: [_pub(sk)])
    monkeypatch.setenv("LOCKCAST_LICENSE", _mint(sk, exp="2099-01-01"))
    assert cli.main(["license", "--feature", "team"]) == cli.EXIT_SAFE
    assert "Acme" in capsys.readouterr().out
    assert cli.main(["license", "--feature", "enterprise"]) == cli.EXIT_ERROR
    assert licensing.require("team", "x").ok


# ---- bug hunt: edge cases ----
@needs_crypto
def test_key_with_line_breaks_or_quotes_still_verifies(sk):
    k = _mint(sk)
    pub = [_pub(sk)]
    wrapped = k[:30] + "\n" + k[30:60] + "\r\n " + k[60:]
    assert licensing.verify_key(wrapped, TODAY, pub).ok
    assert licensing.verify_key(f'"{k}"', TODAY, pub).ok
    assert licensing.verify_key(f"'{k}'\n", TODAY, pub).ok


@needs_crypto
def test_features_as_plain_string_or_wrong_type(sk):
    def mint_raw(obj):
        raw = json.dumps(obj).encode()
        return f"LC1.{licensing.b64e(raw)}.{licensing.b64e(sk.sign(licensing.SIGN_PREFIX + raw))}"
    ok = licensing.verify_key(mint_raw({"v": 1, "exp": "2027-01-01", "features": "team"}), TODAY, [_pub(sk)])
    assert ok.ok and ok.allows("team")
    bad = licensing.verify_key(mint_raw({"v": 1, "exp": "2027-01-01", "features": 5}), TODAY, [_pub(sk)])
    assert not bad.ok and "features" in bad.reason
    assert not licensing.verify_key(mint_raw([1, 2]), TODAY, [_pub(sk)]).ok
    assert not licensing.verify_key(mint_raw({"v": 1, "exp": "soon"}), TODAY, [_pub(sk)]).ok


@needs_crypto
def test_clock_set_back_before_issue_date_warns(sk):
    raw = json.dumps({"v": 1, "iat": "2026-12-01", "exp": "2027-12-01", "features": ["team"]}).encode()
    k = f"LC1.{licensing.b64e(raw)}.{licensing.b64e(sk.sign(licensing.SIGN_PREFIX + raw))}"
    lic = licensing.verify_key(k, dt.date(2024, 1, 1), [_pub(sk)])
    assert lic.ok and any("clock" in w for w in lic.warnings)
    assert not licensing.verify_key(k, TODAY, [_pub(sk)]).warnings


@needs_crypto
def test_signature_tampering_variants(sk):
    k = _mint(sk)
    head, payload, sig = k.split(".")
    pub = [_pub(sk)]
    raw_sig = bytearray(licensing._b64d(sig))
    for i in (0, 31, 32, 63):
        t = bytearray(raw_sig); t[i] ^= 1
        assert not licensing.verify_key(f"{head}.{payload}.{licensing.b64e(bytes(t))}", TODAY, pub).ok
    assert not licensing.verify_key(f"{head}.{payload}.{licensing.b64e(bytes(raw_sig) + b'x')}", TODAY, pub).ok
    assert not licensing.verify_key(f"{head}.{payload}.", TODAY, pub).ok
    assert not licensing.verify_key(f"{head}..{sig}", TODAY, pub).ok
    assert not licensing.verify_key(f"{head}.{payload}.{sig}.extra", TODAY, pub).ok
    assert not licensing.verify_key("LC1.\u00e9\u00e9.\u00e9", TODAY, pub).ok
    assert not licensing.verify_key("x" * 1_000_000, TODAY, pub).ok


@needs_crypto
def test_grace_boundaries(sk):
    k = _mint(sk, exp="2026-11-19")                                   # 14 days before TODAY
    assert licensing.verify_key(k, TODAY, [_pub(sk)]).in_grace
    assert not licensing.verify_key(k, dt.date(2026, 12, 4), [_pub(sk)]).ok
    assert licensing.verify_key(_mint(sk, exp="2026-12-03"), TODAY, [_pub(sk)]).warnings == []   # last valid day
