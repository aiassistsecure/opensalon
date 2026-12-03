# OpenSalon

Free, source-available salon software. Own your book, your prices, your client
data, and your payment provider — because all of it was always yours.

OpenSalon is the salon platform built by [Interchained](https://github.com/aiassistsecure)
out of running a real salon on closed software. The source is open to read,
download, and self-host: small salons run it free, and bigger ones pay once —
never a subscription. See [Licensing](#licensing) below.

## Why OpenSalon exists

Closed salon platforms share a pattern:

- Your prices live in three places at once and drift apart.
- Getting your own transaction history out is an export job, a fee, or both.
- Payments only flow on the vendor's rails, at the vendor's rates.
- Growth is taxed: per seat, per calendar, per new client.
- Leaving means paying to take your own data with you — if they let you.

OpenSalon is built to be structurally incapable of all of that:

- **One price book.** Services, durations, and prices live in exactly one
  place. Your website, booking page, and front desk all read from it.
- **Your data, in and out.** Full import and full export, in open formats,
  at any time, free. You hold the database.
- **Provider-agnostic payments.** Payments sit behind one interface and
  every provider is an adapter. Bring your own provider account, switch
  providers without leaving OpenSalon, or run cash-only. OpenSalon never
  takes custody of your money and never takes a cut of your processing.
- **No per-seat tax, no marketplace commission.** Ever. There is no
  marketplace. Your clients are your clients.
- **Open core, honest paid services** (see below).

## Free core, paid services

One rule decides what is free and what is paid:

> **If it runs on your box, the license is simple: free for a small salon,
> a one-time license for a bigger one. If it runs on ours, it's a service.**

The core in this repository is a complete salon system: price book,
staff and levels, clients, appointment calendar, checkout and transactions,
reporting, and your own self-hosted online booking page.

Interchained sells what it *operates*: managed hosting, the hosted online
booking platform, payments onboarding and support through the platform,
message delivery (SMS/email reminders), and custom features built as an
**add-on layer** on top of the core. Add-ons — ours and third parties' —
are built only on documented extension points in the core, so anyone can
build the same kind of extension without forking. See
[docs/architecture/addon-layer.md](docs/architecture/addon-layer.md).

## Status

Working software, in daily use at the pilot salon on its real book.
Built and verified so far:

1. **Price book** — services, categories, staff levels, and prices in
   exactly one place, with full import and export.
2. **Day book** — one column per stylist, one block per service,
   drag to move, check-in / no-show toggles, breaks, and a booking
   flow that paints in the click's own frame (see
   [0006](docs/decisions/0006-the-book-lives-in-the-client.md)).
3. **Roster book** — perpetual scheduling patterns with per-date
   overrides; the roster controls both the day book and online
   booking availability.
4. **Clients** — the full client record: opt-ins for reminders,
   appointment notes and persistent record notes (never blurred),
   full import and export.
5. **Checkout & cashup** — sales and receipts (including emailed
   receipts) behind the provider-agnostic payments interface, and a
   cashup that closes the day's takings by tender — more than once
   a day is fine; a cashup never locks the day. At checkout, assign each
   service line to the stylist who performed it. A guest can pay once for
   color and a cut while each stylist receives their own service revenue
   in Insights and payroll.
6. **Products & inventory** — the retail shelf with barcodes,
   receiving, and stock adjustments.
7. **Team** — staff records, levels, and a PIN time clock with
   attendance recorded against the schedule.
8. **Insights** — revenue splits, future-book value, busiest days.

Next lanes: the salon-branded online booking page, and automations
(appointment reminders first — marketing last).

The v1 test was simple: a real salon runs a full Saturday on
OpenSalon, and that night's numbers are queryable without an export
job. The pilot salon now does that as a matter of routine.

## Roadmap

Where OpenSalon goes next, in the open:

1. **Backup restore drills** — a backup you have never restored is a
   hope, not a backup. Scheduled, practised restores with a report.
2. **Color usage and waste tracking** — what was mixed, what was
   used, what went down the drain, per service and per stylist.
3. **Daybook disruption recovery** — when the day goes sideways
   (a stylist out sick, a room down), re-plan the book honestly
   instead of improvising it.
4. **Vendor ordering and partial receiving** — order from the shelf's
   own low-stock signals; receive part of an order without lying
   about the rest.
5. **Apprentice hours and skill sign-offs** — hours logged against
   the schedule, skills signed off by the stylists who taught them.
6. **Guest-directed accessibility preferences** — the guest's own
   preferences (lighting, noise, mobility, communication) recorded
   once and respected at every visit.
7. **Extension kit with a working color-scale plugin** — a real
   plugin API, proven by a plugin a salon actually wants: weighing
   and costing color at the scale.

## Quick start

```bash
cp .env.example .env
docker compose up
```

Then open http://localhost:8000/health/ — a healthy install answers
`{"status": "ok"}`.

## Try the demo

Want to click around before committing to an install? Demo mode
seeds a fully populated **fictional** salon — invented staff,
clients, price book, a busy day book and 30 days of sales — so
every screen has something to show. It runs on a throwaway
embedded NEDB store in a demo directory of your choosing:

```bash
export OPENSALON_NEDB_EMBEDDED=1
export NEDB_DATA_DIR=./demo-data
export OPENSALON_DEMO=1
python manage.py migrate
python manage.py demo
waitress-serve --host 127.0.0.1 --port 8000 opensalon.wsgi:application
```

Then open http://127.0.0.1:8000/ — the day book opens on a busy
day. A banner across the top marks it as demo mode: the data is
sample data, invented in code, and nothing in it is real.
`OPENSALON_DEMO=1` is also the guard: the `demo` command refuses
to run without it, so demo data can never be seeded into a real
store by accident. Re-running `python manage.py demo` rebuilds
the demo salon cleanly; delete the demo directory to remove it.

## Production serving (without Docker)

Django's `runserver` is a development tool. To serve a real install
(e.g. a single Windows pilot box) use Waitress — a production WSGI
server that runs as one process with multiple threads, which the
embedded NEDB store requires — with WhiteNoise serving static files:

```bash
# set the usual env first (database, secrets); for embedded NEDB also:
#   OPENSALON_NEDB_EMBEDDED=1
#   NEDB_DATA_DIR=<store root>
pip install -r requirements.txt
python manage.py collectstatic
waitress-serve --host 127.0.0.1 --port 8000 opensalon.wsgi:application
```

Then open http://127.0.0.1:8000/health/ as above.

## Stack

- Python / Django, server-rendered templates, vanilla JavaScript —
  no build step
- NEDB is the database
  ([0005](docs/decisions/0005-nedb-is-the-database.md)): Django
  reaches it over its Postgres-compatible wire. A SQLite mode
  exists for development only
- The day book runs on an embedded NEDB store in the browser
  ([0006](docs/decisions/0006-the-book-lives-in-the-client.md)) —
  the same engine at both ends
- Docker Compose packaging (app + nedbd)
- Payments: one provider interface; the core names no vendor and
  never takes custody of money. The shipped proof tenders are cash
  and external tender (a card run on the salon's own terminal);
  vendor adapters live in the add-on layer. See
  [docs/architecture/payments-interface.md](docs/architecture/payments-interface.md)

Decision records live in [docs/decisions/](docs/decisions/).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Contributions are accepted under
the Business Source License 1.1, no CLA.

## Licensing

OpenSalon is source-available under the
[Business Source License 1.1](LICENSE), licensed by INTERCHAINED LLC.
The full legal text is the LICENSE file; in plain language:

- **Free for small salons.** If your business takes in less than
  $100,000 a year, production use is free — no permission to ask, no
  fee. In practice that is suites and single-chair operators running
  one book, which is who the free tier is for.
- **One-time license above that line.** Businesses at $100,000 or more
  in annual revenue need a commercial license from Interchained. It is
  a one-time license — the software is never sold as a subscription.
- **Services are separate.** Hosting and maintenance, when Interchained
  provides them, are services, and they are the only recurring charges.
  The license itself never renews, per seat or otherwise.
- **It becomes open source.** On 2030-09-11 this code converts to the
  Apache License 2.0, automatically, under the terms in the LICENSE.

Versions released under the MIT License before 2026-12-03 stay MIT;
that grant is irrevocable for those copies.

## Trademark

The OpenSalon name and logo are not part of the license grant. See
[TRADEMARK.md](TRADEMARK.md): you may use the code under the LICENSE,
but a hosted offering to the public must use its own name.
