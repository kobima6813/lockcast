# Licensing: what is free and what needs a key

The Team license is in [LICENSE-COMMERCIAL.md](../LICENSE-COMMERCIAL.md). It covers the code in [`src/lockcast/team/`](../src/lockcast/team/) (SPDX `LicenseRef-lockcast-commercial`). Everything else is MIT. Releases up to and including 0.11.0 were published entirely under MIT and stay MIT as released.

## Free (MIT, no key, no limits)

`lockcast profile`, `lockcast check` (verdict, forecast, range), text, JSON and Markdown reports, the rewrite shown in
the check report, the GitHub Action on **public** repositories, local use of anything above, on any private database, with no
limit on users or runs. The code is in this repository under [../LICENSE](../LICENSE) (the MIT License), everything
except the folder `src/lockcast/team/`.

## Team (license key)

The Team code lives in `src/lockcast/team/` (`fix`, `plan`, `profile --watch`, the SARIF and HTML reports) and runs only with a valid
key. The free core never loads it, so `profile`, `check` and the rest work the same without it.

| Feature | Command |
|---|---|
| Verified safe rewrite as a file | `lockcast fix` |
| Multi-step deploy plan | `lockcast plan` |
| Lock-queue forecast from sampled lock holders | `lockcast profile --watch` |
| SARIF and HTML reports | `--format sarif`, `--report html=PATH` |
| The Action on **private** repositories | `license-key:` input |

Prices (per organization, no per-seat count):

| Plan | Price |
|---|---|
| [Team](https://buy.polar.sh/polar_cl_cK78iJBERk4ALvF8oOCGW3s8GCEKYfxzfQ05b2p2u0a) | $149 / month |
| [Founders](https://buy.polar.sh/polar_cl_NY7gv8X9htKYHXmiNbZGSm0xcDzY0s3B5vN053VL5bK) (early adopters; price locked while subscribed) | $99 / month |
| Audit | $299, one-time — contact k2nmozgori@gmail.com |

Payments are processed by Polar (merchant of record). A license key is delivered on purchase.

Contact: GitHub Issues and Discussions on https://github.com/kobima6813/lockcast. For the audit, write to k2nmozgori@gmail.com. Seller: Yackov Mozgori.

## How a key works

- A key looks like `LC1.<payload>.<signature>`. The payload names the organization, the features and an expiry date. The
  signature is Ed25519, checked offline against the public key in `src/lockcast/license_pubkey.txt`.
- Nothing is sent anywhere. No account, no telemetry, no call home.
- Give the key with `LOCKCAST_LICENSE` (an environment variable, for CI use a secret), a file named
  `.lockcast-license`, or `~/.config/lockcast/license`. Check it with `lockcast license`.
- **Expiry:** an expired key works for 14 more days with a warning on stderr. After that the Team features stop and the
  free ones keep working. A lapsed payment never breaks `check`.
- In the Action: private repository without a valid key, the Action prints a warning, checks nothing and exits 0.
  The verdict output is `skipped`. Public repositories are never affected.

## Honest limits

This is a licence check in readable code. Anyone can remove it. What protects the paid tier is the licence text and the
fact that a paying team gets support and the right to use the key, not secrecy. We say so because it is true.

## For the maintainer

- `tools/mint_license.py keygen` makes the signing key (keep it **offline and backed up**; if you lose it, you cannot
  issue keys; if it leaks, anyone can). Put the printed public key in `src/lockcast/license_pubkey.txt`. Shipped builds
  have `UNSET`, in which case no key verifies; `tools/release_check.py` refuses to pass until it is set.
- `tools/mint_license.py mint --private KEY.pem --org "Acme" --days 365` prints a key.
- To revoke: a key cannot be revoked offline. Keep terms short (monthly or annual) and do not renew.
