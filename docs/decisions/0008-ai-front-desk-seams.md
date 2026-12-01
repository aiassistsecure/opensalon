# 0008 — AI front desk: interface seams only (AFD-1)

Date: 2026-11-30. Status: decided (spec + seams only).

An external, hosted agent may act as a salon's front desk —
answering guests, reading availability, and creating or holding
bookings. The agent itself is NOT part of OpenSalon core. This ADR
records the seam core provides; it builds no agent, makes no
network calls, and stores no credentials.

## Boundary rule (founding rule, same shape as ADR 0002/0003)

Core = the seams, on the salon's own box. The hosted agent is a
paid service that lives elsewhere, is reached only through these
seams, and must NOT be named, assumed, or referenced in core code:
no vendor name, no provider SDK, no API key, no endpoint. Any
concrete agent is an adapter outside core, swappable without
touching booking logic — exactly as payment and SMS providers are
adapters, never core assumptions.

## Where the seam lives, and why

`onlinebooking/frontdesk.py` — not `messaging`. The front desk's
operations are the guest booking door's operations (availability,
booking, branding), which already live in `onlinebooking`;
`messaging` owns outbound sends (reminders, campaigns) and is not
a booking surface. Putting the seam in `messaging` would give a
second app a reason to create appointments. The seam therefore
sits beside the door it delegates to, and reaches messaging's
domain only through the client record's opt-in fields (below).

## The interface

`FrontDeskAgent` (a `typing.Protocol`) is the contract a hosted
agent's adapter is written against, and `LocalFrontDesk` is the
in-core implementation of that contract:

- `availability(salon, service, day)` — delegates to
  `onlinebooking.services.bookable_slots`, which delegates to the
  shared `bookings.availability.available_slots(online_only=True)`.
- `book(*, client, staff_member, service, start, ...)` — delegates
  to `onlinebooking.services.create_online_booking`, which
  delegates to `bookings.lifecycle.create_appointment(online=True)`
  (toggle, roster, overlap, and deposit rules enforced there).
- `branding(salon)` — delegates to
  `onlinebooking.branding.salon_branding`. The front desk is
  branded BY THE SALON (name, tagline, colours from the salon
  record); no platform or agent identity is ever presented.
- `message_permitted(client, channel)` — consent check only
  (below); the seam sends nothing itself.
- `handoff(...)` — returns a `HandoffRequest` for a human; it
  creates no booking and sends nothing.

There is deliberately no parallel availability, booking, or
hold implementation: a hold is a booking created through the
same delegate (its deposit obligation is the existing
`deposit_due_amount`/`deposit_state` record), never a second
reservation store. If a future hold needs new semantics, it is
built in the shared booking services first, for every door.

## Opt-in and consent for guest messaging

- The front desk may message a guest only on a channel the guest
  opted in to on the client record — `Client.sms_opt_in` /
  `Client.email_opt_in`, independent, both default False. That
  record is the one source of truth; the seam reads it and never
  keeps its own consent copy.
- An inactive client record is never messageable.
- Unknown channels are never permitted (fail closed).
- Consent gates messaging only, never a guest-initiated booking
  request the guest themselves is making through the desk.

## Kill switch and human handoff (required, not optional)

- `FrontDeskPolicy(enabled=False)` is the default: a salon runs
  no front desk until it explicitly enables one. Every operation
  except `handoff` raises `FrontDeskDisabled` while disabled —
  disabling is the kill switch, and it takes effect on the next
  call with no other state to unwind (the seam is stateless and
  holds nothing of its own).
- `handoff` works even while disabled, so a killed or failing
  agent always degrades to a human at the desk, never to silence.
  Any adapter MUST surface handoff to salon staff; an agent that
  cannot hand off must not be enabled.

## Data

The seam adds no models and no salon-entered data, so there is
no salon_data export/import section. Bookings it creates are
ordinary appointments (origin `online`) and export through the
existing bookings sections like any other door's bookings.
