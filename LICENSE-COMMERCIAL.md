# lockcast Team License

Version 0.1, effective 2026-12-05.

## 1. Parties and definitions

- **"Licensor"**: Yackov Mozgori (sole proprietor / עוסק). Postal address: Israel. Contact: k2nmozgori@gmail.com.
- **"Customer"**: the organization named in the License Key (the "Licensed Organization").
- **"Software"**: the lockcast program, in source and binary form.
- **"Core"**: every part of the Software that is licensed under the MIT License in the file `LICENSE`. The Core is not
  covered by this agreement and stays MIT.
- **"Team Features"**: the parts listed in Schedule A.
- **"License Key"**: the signed string issued by the Licensor to the Customer, naming the Licensed Organization, the
  features and an expiry date.
- **"Affiliate"**: an entity that controls, is controlled by, or is under common control with the Customer.

## 2. Grant

Subject to this agreement and payment of the fees, the Licensor grants the Customer a non-exclusive, non-transferable,
worldwide license, during the term shown on the License Key, to use, run and modify the Team Features for the internal
business purposes of the Licensed Organization and its Affiliates, with no limit on the number of developers or
machines.

## 3. Restrictions

The Customer may not, and may not let others: (a) sell, sublicense, rent or distribute the Team Features, or a product
that is substantially them; (b) share the License Key outside the Licensed Organization and its Affiliates, or publish it;
(c) remove or bypass the license check, or alter the Team Features to run without a valid License Key, except where the
law does not allow this restriction; (d) use the Team Features to provide a competing hosted service to third parties.

Nothing here restricts what the MIT License gives the Customer for the Core.

## 4. Fees, term, renewal

The fee, the billing period and the term are those of the order (monthly or annual). The term renews as the order says.
If it is not renewed, the License Key expires. After a **14-day grace period** the Team Features stop working; the Core
keeps working. No data is deleted by the Software, because the Software stores none and sends none.

## 5. Where the money goes

Payments for Team ($149/month) and Founders ($99/month) subscriptions are taken by a merchant of record, Polar Software, Inc. (Polar, https://polar.sh), which is the seller of record for tax purposes
and issues the invoice. A license key is delivered on purchase. The $299 one-time audit is sold separately — contact k2nmozgori@gmail.com.

## 6. Privacy

The Software contains no telemetry and does not connect to the Licensor. The License Key is verified offline. The
Licensor holds only what the order and the merchant of record record: the Customer's name, billing contact and the key
issued.

## 7. Warranty, liability

The Software forecasts. A forecast is not a guarantee. The Software is provided **as is**; to the fullest extent the law
allows, the Licensor gives no warranty (including of fitness for a purpose or of the accuracy of a forecast) and is not
liable for indirect or consequential loss, including downtime, lost revenue or data loss caused by running a migration.
The Licensor's total liability is limited to the fees paid in the twelve months before the claim.

## 8. Support

Support is through GitHub Issues and GitHub Discussions on https://github.com/kobima6813/lockcast. For the $299 one-time audit and other commercial contact, write to k2nmozgori@gmail.com. Business days, no service level, unless the order says so.

## 9. Termination

Either party may end this agreement for a material breach that is not fixed within 30 days of notice. On termination the
License Key stops being valid and Section 3 and 7 continue.

## 10. Law and courts

This agreement is governed by the laws of the State of Israel. The competent courts of Tel Aviv-Yafo, Israel shall have exclusive jurisdiction over any dispute arising from it.

---

## Schedule A: Team Features

1. `lockcast fix`: a verified safe rewrite written to a file.
2. `lockcast plan`: a check of an ordered multi-step deploy plan.
3. `lockcast profile --watch`: sampling lock holders for the lock-queue forecast.
4. The SARIF report and the HTML report.
5. Use of the GitHub Action on **private** repositories.

Everything else, including `profile`, `check`, the verdict and forecast, text, JSON and Markdown reports, and the Action on public repositories,
is Core and MIT.

**Open point for the lawyer and the owner:** today the code of items 1 to 3 lives in files that are MIT-licensed (the
rewrite, profile and engine modules). A commercial license over code that is also MIT only protects what is in files that are *not*
MIT. Before the first public release, decide either (a) to move Team code into its own directory under this license
(`src/lockcast/team/`), or (b) to keep everything MIT and treat the License Key and this text as the terms of a paid
tier (support, the right to use the key, the Action on private repositories), without a code-level restriction.
Section 3(c) assumes (a).
