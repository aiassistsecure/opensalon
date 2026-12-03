# 0009 — License OpenSalon under BUSL 1.1

Date: 2026-12-03. Status: decided.

Decider: Mark Evans, INTERCHAINED LLC.

OpenSalon is licensed under the Business Source License 1.1
(INTERCHAINED LLC), the same license family as NEDB. This supersedes
[0001](0001-mit-license.md), which licensed the core under MIT.

The terms:

- **Free production use under $100,000 Annual Revenue** (whole
  organisation, as defined in the LICENSE). In practice that is suites
  and single-chair operators running one book — the free tier is drawn
  at one stylist.
- **A one-time commercial license above that line.** The software is
  never sold as a subscription. Hosting and maintenance, when
  Interchained provides them, are services and the only recurring
  charges.
- **No hosted-service grant.** Offering OpenSalon, or a substantially
  similar derivative, to third parties as a managed or hosted service
  requires a separate commercial license, at any revenue.
- **Non-production use is unrestricted** for everyone, at any revenue.
- **Change Date 2030-09-11**, when the work converts to the Apache
  License, Version 2.0 (full text in `COPYING-APACHE-2.0.txt` at the
  repo root). Same change date as NEDB.

Why the change: OpenSalon is past the free-software stage — it runs a
real salon's book in production, and the product is the asset. MIT let
anyone, including the closed platforms OpenSalon exists to replace,
take the code, close it, and sell it back to the same market. BUSL
keeps the source open to read, audit, and self-host, keeps it free for
the smallest operators, and reserves commercial exploitation to
Interchained.

What does not change:

- **Prior MIT releases stay MIT.** The MIT grant on versions released
  before 2026-12-03 is irrevocable for those copies, as the new
  LICENSE states.
- **Trademark still does the naming work.** The OpenSalon name and
  logo stay Interchained marks. See `TRADEMARK.md` at the repo root.
- **Contributions stay inbound = outbound, no CLA**, now under BUSL
  1.1 instead of MIT.
