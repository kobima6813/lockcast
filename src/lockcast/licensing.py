"""Offline license keys for the Team features.

A key is ``LC1.<payload>.<signature>``: the payload is JSON, the signature is Ed25519 over a fixed prefix plus the payload
bytes, both base64url without padding. The public key is in ``license_pubkey.txt`` next to this file. Nothing is sent
anywhere: there is no account server and no telemetry.

Be clear about what this is. It keeps honest users honest and tells them how to buy. The code is readable, so anyone
can remove the check; the protection that matters is the license text (``LICENSE-COMMERCIAL.md``), not this module.

Behaviour on purpose: an expired key keeps working for ``GRACE_DAYS`` with a warning, and after that the Team features
stop and the free features keep working. A lapsed payment never breaks the free core.
"""
from __future__ import annotations

import base64
import datetime as _dt
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from . import ed25519

PREFIX = "LC1"
SIGN_PREFIX = b"lockcast-license-v1\n"
GRACE_DAYS = 14
FEATURES = ("team",)                      # one tier for now; the field leaves room for more
BUY_URL = "https://github.com/kobima6813/lockcast#team-license"   # placeholder until the page exists
_PUBKEY_FILE = Path(__file__).with_name("license_pubkey.txt")


class LicenseError(Exception):
    """The key is malformed, not signed by us, or not usable."""


@dataclass
class License:
    ok: bool
    reason: str = ""                       # why it is not ok, or a warning when ok
    org: str = ""
    license_id: str = ""
    features: tuple = ()
    expires: _dt.date | None = None
    in_grace: bool = False
    warnings: list = field(default_factory=list)

    def allows(self, feature: str) -> bool:
        return self.ok and feature in self.features


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def public_keys() -> list[bytes]:
    """Public keys accepted. The file holds one hex key per line; ``UNSET`` means this build cannot verify anything."""
    try:
        lines = _PUBKEY_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    keys = []
    for ln in lines:
        ln = ln.strip()
        if not ln or ln.startswith("#") or ln.upper() == "UNSET":
            continue
        try:
            k = bytes.fromhex(ln)
        except ValueError:
            continue
        if len(k) == 32:
            keys.append(k)
    return keys


def verify_key(key: str, today: _dt.date | None = None, pubkeys: list[bytes] | None = None) -> License:
    """Check a key. Never raises: a bad key gives ``License(ok=False, reason=...)``."""
    today = today or _dt.date.today()
    keys = public_keys() if pubkeys is None else pubkeys
    # a key pasted from an email or a .env file often carries quotes or line breaks
    key = "".join((key or "").split()).strip("\"'`")
    if not key:
        return License(False, "no license key")
    parts = key.split(".")
    if len(parts) != 3 or parts[0] != PREFIX:
        return License(False, "not a lockcast license key (expected LC1.<payload>.<signature>)")
    try:
        payload_raw = _b64d(parts[1])
        sig = _b64d(parts[2])
    except Exception:                       # noqa: BLE001
        return License(False, "the license key is damaged (bad encoding); copy it again without spaces or line breaks")
    if not keys:
        return License(False, "this build has no license public key configured, so keys cannot be verified")
    if not any(ed25519.verify(k, SIGN_PREFIX + payload_raw, sig) for k in keys):
        return License(False, "the signature does not match; the key is wrong, edited, or from another product")
    try:
        data = json.loads(payload_raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("v") != 1:
            raise ValueError("unsupported key version")
        exp = _dt.date.fromisoformat(str(data["exp"]))
        raw_feats = data.get("features", [])
        if isinstance(raw_feats, str):
            raw_feats = [raw_feats]
        if not isinstance(raw_feats, list):
            raise ValueError("features must be a list")
        feats = tuple(str(f) for f in raw_feats)
        lic = License(True, org=str(data.get("org", "")), license_id=str(data.get("id", "")), features=feats, expires=exp)
    except Exception as exc:                # noqa: BLE001
        return License(False, f"the license payload is not valid ({exc})")
    try:
        issued = _dt.date.fromisoformat(str(data.get("iat", ""))[:10])
    except ValueError:
        issued = None
    if issued and today < issued - _dt.timedelta(days=2):
        lic.warnings.append(f"the system clock ({today.isoformat()}) is earlier than the date this license was issued "
                            f"({issued.isoformat()}); check the clock, an expiry cannot be judged while it is wrong")
    if today > exp:
        late = (today - exp).days
        if late > GRACE_DAYS:
            return License(False, f"the license expired on {exp.isoformat()} ({late} days ago)", lic.org, lic.license_id,
                           feats, exp)
        lic.in_grace = True
        lic.warnings.append(f"the license expired on {exp.isoformat()}; it keeps working for {GRACE_DAYS - late} more days. "
                            f"Renew: {BUY_URL}")
    return lic


def find_key(cli_key: str | None = None) -> tuple[str | None, str]:
    """Where the key comes from: ``--key`` value, ``LOCKCAST_LICENSE``, ``LOCKCAST_LICENSE_FILE``, then
    ``./.lockcast-license`` and ``~/.config/lockcast/license``. Returns (key, source description)."""
    if cli_key:
        return cli_key, "--key"
    env = os.environ.get("LOCKCAST_LICENSE")
    if env:
        return env, "LOCKCAST_LICENSE"
    paths = []
    if os.environ.get("LOCKCAST_LICENSE_FILE"):
        paths.append(Path(os.environ["LOCKCAST_LICENSE_FILE"]))
    paths.append(Path(".lockcast-license"))
    paths.append(Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "lockcast" / "license")
    for p in paths:
        try:
            text = p.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):     # unreadable, a directory, or not UTF-8 text
            continue
        if text:
            return text, str(p)
    return None, "none"


def current(cli_key: str | None = None, today: _dt.date | None = None) -> License:
    key, _src = find_key(cli_key)
    return verify_key(key or "", today)


def require(feature: str, what: str, cli_key: str | None = None) -> License:
    """Return the license when it allows ``feature``; otherwise raise ``LicenseError`` with a plain message."""
    lic = current(cli_key)
    if lic.allows(feature):
        return lic
    why = lic.reason or "the license does not include this feature"
    raise LicenseError(f"{what} is a Team feature and needs a license key ({why}). "
                       f"The free features keep working. Details: {BUY_URL}")
