"""Import salon core data from an export_salon_data JSON file.

Usage:
    python manage.py import_salon_data INPUT.json

This is the restore side of the Exit Test: it consumes exactly the
JSON format written by ``export_salon_data`` (see that command for the
section list) and restores Salon, ServiceCategory, Service,
StaffLevel, ServicePrice, Client, ClientNote, StaffMember,
StaffService, Appointment, AppointmentNote, Product, RosterPattern,
ShiftOverride, Sale, SaleItem, Payment, StockMovement,
AttendanceRecord, PriceChange, Refund, Break, Cashup, Receipt,
ReminderSend, Campaign, CampaignSend and StaffNotification
records. The ``products``,
``roster_patterns``, ``shift_overrides``, ``sales``, ``sale_items``,
``sale_payments``, ``stock_movements``, ``attendance_records``,
``price_changes``, ``refunds``, ``breaks``, ``cashups``, ``receipts``,
``reminder_sends``, ``campaigns``, ``campaign_sends``,
``staff_services`` and ``staff_notifications`` sections are optional on read: an export
file written before they existed (no such section, no ``counts``
entry for it) imports exactly as before, with the section
treated as empty. Roster rows restore idempotently too:
RosterPattern keyed by (staff_member, weekday, start_time,
end_time) — the model allows multiple patterns per weekday —
and ShiftOverride by (staff_member, date), its unique
constraint; both resolve their staff member by ``external_id``
when present, else by the file-local id map, like appointments.

The exporter's ``id`` values are file-local: foreign keys in the
file refer to those ids, so the import builds old-id -> new-record
maps section by section (salons, then categories/levels, then
services, prices, clients, notes, staff) and never writes the file's
ids into the database.

Idempotent: every record is keyed by its natural identity, so
re-running an import updates in place and creates nothing twice.
The write itself follows the ``import_clients`` pattern: each
section preloads its stored rows once, partitions the file's
rows against them in memory, writes new rows in bulk batches,
and keeps the per-row write only for rows whose defaults
actually changed (the ``get_or_create`` sections below never
update an existing row at all):

- Salon            <- name
- ServiceCategory  <- (salon, name)
- StaffLevel       <- (salon, name)
- Service          <- external_id when present, else (category, name)
- ServicePrice     <- (service, staff_level) — the model's own
  unique constraint
- Client           <- (salon, external_id) when present, else
  (salon, first_name, last_name, email, phone)
- ClientNote       <- (client, body, author_name)
- StaffMember      <- (salon, external_id) when present, else
  (salon, display_name). Its time-clock ``pin`` restores in
  plaintext (Mark's 2026-11-01 decision); an older file with no
  ``pin`` key restores ``""``. Phase 1 rejects a non-string pin,
  a pin over the field's 8 characters, and two rows in the same
  salon carrying the same non-empty pin — all with zero writes.
  The payment ``provider_reference`` strip is a separate rule
  and is untouched by this.
- StaffService   <- (staff_member, service) — the model's own
  unique constraint. The capability matrix is mutable salon
  data, so restore uses ``update_or_create`` with ``enabled``
  as a default — a re-import updates a row in place (including
  an ``enabled=False`` row, which is part of the truth) and
  never duplicates it. Restored after staff_members and
  services; both links resolve by the related record's
  ``*_external_id`` first, falling back to the file-local
  ``*_id`` map, like appointments; a link that resolves by
  neither fails closed in phase 1. ``enabled`` is STRICT-parsed
  (TF-3): missing / null / non-bool is a named CommandError,
  never guessed.
- Appointment      <- external_id when present, else
  (client, staff_member, start, end). Its client / staff_member /
  service links resolve by the related record's ``*_external_id``
  first, falling back to the file-local ``*_id`` map (the same maps
  the other sections use); a link that resolves by neither fails
  closed in phase 1 — no link is ever fabricated.
- AppointmentNote  <- (appointment, body, author_name), attached to
  the restored appointment its ``appointment_id`` names.
- Product          <- external_id when present, else
  (salon, name, sku, barcode). Stock is never imported: it is
  derived from StockMovement rows, not stored on Product.
- Sale             <- (salon, client, created_at, completed_at,
  voided_at); restored after products so sale lines can resolve
  them. SaleItem <- (sale, kind, service, product, description, performed_by, appointment);
  Payment (sale_payments) <- (sale, method, created_at). Sale and
  SaleItem each carry ``discount_amount`` as an exact string,
  parsed as Decimal, never a float, restored as a default so a
  re-import updates it in place; the key is optional for
  back-compat (an older file without it restores ``0.00``), and
  a present value that does not parse or is negative fails
  closed in phase 1 with zero writes — the model's discount
  fields are never negative.
- StockMovement    <- (product, kind, quantity_delta, note,
  created_at) when ``created_at`` is present, else (product,
  kind, quantity_delta, note). The model has no unique
  constraint and no external_id of its own; created_at is the
  anchor that distinguishes two otherwise identical movements,
  exactly as for Sale/Payment. Its product link resolves by
  ``product_external_id`` first, falling back to the file-local
  ``product_id`` map; a link that resolves by neither fails
  closed in phase 1.
- AttendanceRecord <- (staff_member, recorded_at, event_type).
  The model has no external_id of its own and no unique
  constraint; ``recorded_at`` is the anchor that distinguishes
  two otherwise identical events, exactly as ``created_at``
  anchors Sale/Payment/StockMovement, and ``event_type`` keeps a
  check-in and a check-out recorded at the same instant distinct.
  ``note`` is a default (updated in place on re-import). Its
  staff link resolves by ``staff_member_external_id`` first,
  falling back to the file-local ``staff_member_id`` map; a link
  that resolves by neither fails closed in phase 1.
  ``recorded_at`` must be timezone-explicit (TF-7): it is the
  identity anchor, so unlike a best-effort ``created_at`` it is
  required, and a naive value is rejected in phase 1, never
  guessed into a zone.
- PriceChange    <- (service_price, changed_at, old_amount,
  new_amount, changed_by, note). PriceChange is an append-only
  audit trail, so restore never updates an existing row: the
  natural key above is looked up with ``get_or_create``
  semantics — a change already restored is returned untouched
  and a re-import never duplicates history. Its price link
  resolves by the price's service ``service_external_id`` plus
  ``staff_level_id`` (the price's own identity) first, falling
  back to the file-local ``service_price_id`` map; a link that
  resolves by neither fails closed in phase 1. ``changed_at``
  must be timezone-explicit (TF-7) for the same reason as
  ``recorded_at``: it is the identity anchor, required, and a
  naive value is rejected in phase 1. Amounts are exact
  strings, parsed as Decimal, never floats. Restoring the
  historical ``changed_at`` on a newly created row is the one
  write past the model's append-only guard: creation stamps
  ``auto_now_add``, so the importer re-stamps the exported
  instant once, at creation only, through a plain queryset
  update (``PriceChangeQuerySet.update`` blocks updates by
  design, and no existing row is ever re-stamped).
  FOUNDING RULE: Payment's ``provider_reference`` is never
  imported or exported — it is a payment-provider identifier and
  provider-agnostic core carries none; if a file carries it, it
  is an unknown key and TF-11 names it as dropped
  (``sale_payments.provider_reference``).
- Refund         <- (sale, amount, reason, tender, created_at).
  Refund is an append-only record of money returned, so restore
  never updates an existing row: the natural key above is
  looked up with ``get_or_create`` semantics — a refund
  already restored is returned untouched and a re-import never
  duplicates it. Its sale link resolves by the file-local
  ``sale_id`` map, like sale items and payments (Sale carries
  no external_id); a link that resolves by neither fails
  closed in phase 1. ``created_at`` must be
  timezone-explicit (TF-7) for the same reason as
  ``changed_at`` / ``recorded_at``: it is the identity anchor,
  required, and a naive value is rejected in phase 1.
  ``amount`` is an exact string, parsed as Decimal, never a
  float, and ``tender`` is a core ``Payment.Method`` slug —
  no provider concept. Restoring the historical
  ``created_at`` on a newly created row follows the
  price_changes pattern: creation stamps ``auto_now_add``, so
  the importer re-stamps the exported instant once, at
  creation only, and no existing row is ever re-stamped.
- Break          <- (staff_member, start, end). Restore uses
  ``get_or_create`` with ``paid`` as a default — a break
  already restored is returned untouched and a re-import
  never duplicates it. Its staff link resolves by
  ``staff_member_external_id`` first, falling back to the
  file-local ``staff_member_id`` map, like attendance; a
  link that resolves by neither fails closed in phase 1.
  ``start`` / ``end`` must be timezone-explicit (TF-7):
  they are the identity anchor, required, and a naive
  value is rejected in phase 1. ``paid`` is STRICT-parsed
  (TF-3): missing / null / non-bool is a named
  CommandError, never guessed.
- Cashup         <- (salon, period_start, period_end,
  created_at). A cashup is a snapshot, so restore never updates
  an existing row: the natural key above is looked up with
  ``get_or_create`` semantics — a cashup already restored is
  returned untouched and a re-import never duplicates it;
  ``tender_totals``, ``total`` and ``note`` are creation
  defaults only. Its salon link resolves by the file-local
  ``salon_id`` map; a link that resolves by neither fails
  closed in phase 1. ``period_start``, ``period_end`` and
  ``created_at`` must be timezone-explicit (TF-7): they are
  identity anchors, required, and naive values are rejected
  in phase 1. ``total`` is an exact string, parsed as Decimal,
  never a float, and ``tender_totals`` must be a dict of
  Decimal-parseable string values keyed by core
  ``Payment.Method`` slugs — no provider concept. Restoring
  ``created_at`` follows the refunds pattern: re-stamped once
  at creation only, never on an existing row.
- Receipt        <- (sale). Receipt is an immutable snapshot
  of a sale and carries a OneToOne to it, so the sale alone is
  the natural key: restore uses ``get_or_create`` on the sale —
  a receipt already restored is returned untouched, never
  updated and never duplicated. Its sale link resolves by the
  file-local ``sale_id`` map, like refunds (Sale carries no
  external_id); a link that resolves by neither fails closed
  in phase 1. ``issued_at`` and ``sent_at`` must be
  timezone-explicit (TF-7) when present: ``issued_at`` is
  required and a naive value is rejected in phase 1;
  ``sent_at`` is nullable, so an absent/null value stays
  unsent while a present naive value is still rejected.
  ``total`` is an exact string, parsed as Decimal, never a
  float, and ``lines`` / ``tender`` must be lists (the JSON
  snapshots, money inside them as strings) — a non-list is
  rejected in phase 1. Restoring ``issued_at`` follows the
  ``_restore_created_at`` pattern adapted to ``issued_at``
  (that helper only handles a ``created_at`` attribute, which
  Receipt does not carry): re-stamped once at creation only,
  never on an existing row.
- ReminderSend <- (appointment, client, channel, sent_at).
  ReminderSend is the log of dispatched reminders, with no
  salon link of its own, so restore runs after appointments
  and clients. Its appointment and client links both resolve
  by the file-local ``appointment_id`` / ``client_id`` maps,
  like refunds resolve their sale; a link that resolves by
  neither fails closed in phase 1. Restore uses
  ``get_or_create`` on the natural key — a send already
  restored is returned untouched and a re-import never
  duplicates it; ``status`` and ``detail`` are creation
  defaults only, and ``detail`` is free-form send detail
  restored verbatim. ``sent_at`` must be timezone-explicit
  (TF-7): it is part of the identity, required, and a naive
  value is rejected in phase 1. ``channel`` / ``status`` must
  be the model's own values, rejected in phase 1 otherwise.
  Restoring ``sent_at`` follows the
  ``_restore_created_at`` pattern adapted to ``sent_at``:
  re-stamped once at creation only, never on an existing row.
- Campaign     <- (salon, name, channel, created_at). Campaign
  is a mutable record (not a log or snapshot), so restore uses
  ``update_or_create`` on the natural key — a campaign already
  restored is updated in place and a re-import never duplicates
  it; ``subject``, ``body``, ``status`` and ``sent_at`` are
  defaults updated in place. Its salon link resolves by the file-local
  ``salon_id`` map, like cashups; a link that resolves by
  neither fails closed in phase 1. ``created_at`` must be
  timezone-explicit (TF-7): it is part of the identity,
  required, and a naive value is rejected in phase 1.
  ``channel`` / ``status`` must be the model's own values,
  rejected in phase 1 otherwise. ``sent_at`` must agree with
  ``status``: required and timezone-explicit for a sent
  campaign, absent/null for a draft — a mismatch is rejected
  in phase 1, and ``sent_at`` is restored as a default.
  ``subject`` / ``body`` are restored verbatim. Restoring
  ``created_at`` follows the sales pattern: parsed for the
  lookup, then re-stamped once via ``_restore_created_at``
  (creation stamps ``auto_now_add``); ``updated_at`` is a
  known key set by the model's ``auto_now`` on save, like
  salons and appointments.
- CampaignSend <- (campaign, client) — the model's own
  unique constraint (``uniq_campaign_send_per_client``).
  CampaignSend is the per-recipient campaign send log, with
  no salon link of its own, so restore runs after campaigns
  and clients. Its campaign and client links both resolve
  by the file-local ``campaign_id`` / ``client_id`` maps,
  like reminder sends resolve their appointment and client;
  a link that resolves by neither fails closed in phase 1.
  Restore uses ``get_or_create`` on the natural key — a send
  already restored is returned untouched and a re-import
  never duplicates it; ``channel``, ``status``, ``sent_at``
  and ``detail`` are creation defaults only, and ``detail``
  is free-form send detail restored verbatim. ``sent_at``
  must be timezone-explicit (TF-7): it is required, and a
  naive value is rejected in phase 1. ``channel`` /
  ``status`` must be the model's own values (channel uses
  the campaign channel choices the model declares), rejected
  in phase 1 otherwise. Restoring ``sent_at`` follows the
  ``_restore_created_at`` pattern adapted to ``sent_at``
  (``_restore_sent_at``): re-stamped once at creation only,
  never on an existing row.
- StaffNotification <- (staff_member, appointment, kind,
  created_at). A ping in one staff member's account inbox,
  with no salon link of its own, so restore runs after staff
  members and appointments. Its staff and appointment links
  both resolve by the related record's ``*_external_id``
  first, falling back to the file-local ``*_id`` maps, like
  staff services resolve their links; a link that resolves
  by neither fails closed in phase 1. Restore uses
  ``update_or_create`` on the natural key — a ping already
  restored is updated in place and a re-import never
  duplicates it; ``seen_at`` is a default updated in place
  (a ping seen since the export restores as seen).
  ``created_at`` must be timezone-explicit (TF-7): it is
  part of the identity, required, and a naive value is
  rejected in phase 1; ``seen_at`` is nullable, so an
  absent/null value stays unseen while a present naive
  value is still rejected. Restoring ``created_at``
  follows the sales pattern: parsed for the lookup, then
  re-stamped once via ``_restore_created_at`` (creation
  stamps ``auto_now_add``).

No provider concepts: external ids are the generic fields the models
already carry.

Two-phase, validate-before-write (N-M19): phase 1 validates the
ENTIRE file — every reference resolves to an id present in the file,
every required field is present, every price amount parses — before
phase 2 writes a single row. A bad file (bad JSON, missing sections,
missing fields, dangling references anywhere including the last
section, counts that disagree with the sections) raises
``CommandError`` and changes nothing on ANY backend. This must not
rely on ``transaction.atomic`` rollback: on NEDB ``atomic()`` rolls
back nothing (DYOR §9.4; strictness probe §4 signature 8), so the
atomicity guarantee lives in this command layer (probe §5). The
``atomic`` decorator is kept only as defence-in-depth on backends
that do support transactions.

Strict boolean types (TF-3): the boolean fields the exporter always
carries — ``active`` (service_categories, services, staff_levels,
service_prices, clients, staff_members, products), ``is_from``
(service_prices), ``online_bookable`` (staff_members) and
``enabled`` (staff_services) — are
validated in phase 1 and never guessed in phase 2. The three bad
shapes are distinct, named errors: a missing key is not a value, an
explicit ``null`` is rejected because none of these model fields can
hold null, and any non-boolean value (the string ``"false"``, the
number ``1``) is rejected rather than coerced — under plain Python
truthiness ``"false"`` would silently restore as ``True``. A file
that passes phase 1 therefore carries a real JSON boolean for every
one of these fields, and phase 2 restores exactly that value.

Timezone-explicit datetimes (TF-7): every datetime this command
restores — ``created_at`` on salons, clients, client notes,
appointments and appointment notes, plus appointment ``start`` /
``end`` — must carry an explicit timezone offset. A naive value
(e.g. ``2026-01-01T10:00:00`` with no offset) is rejected in
phase 1 with a named ``CommandError`` and zero writes, never
stored as-if-UTC under ``USE_TZ`` and never silently made aware:
this command's restore contract is fail-closed validation
(TF-3 precedent), so an ambiguous wall time fails the whole file
rather than being guessed into the salon's timezone. An absent
``created_at`` (missing / ``null`` / empty) is distinct from a
naive one — there is simply no timestamp to restore, so it stays
a best-effort skip; a present but unparseable ``created_at`` is
likewise a phase-1 ``CommandError``, never a silent drop.

Faithful external ids (TF-6): every id this command consumes —
file-local ``id`` values, every ``*_id`` reference (including
``category_id``), the ``external_id`` of the clients, staff_members,
services, appointments and products sections, and appointments'
and stock_movements' ``*_external_id`` link fields — is normalised to ``str`` in phase 1,
so a numeric id and its string spelling (``123`` vs ``"123"``) are
the same identity in every lookup, map and ``update_or_create`` key.
An ``external_id`` / ``*_external_id`` longer than its model field's
``max_length`` is never silently truncated (a shortened id would
become a different identity, and two overlong ids sharing a prefix
would collide into one): it raises ``CommandError`` in phase 1
naming the section and record, so the whole file writes zero rows.

Payloads (verbatim retention): the ``payload`` field carried by
``Service`` / ``Client`` / ``Appointment`` / ``Product`` is a known
key in those four sections and is restored verbatim when present —
stored exactly as exported, never transformed. Sections whose models
carry no payload (Salon, ServiceCategory, StaffLevel,
ServicePrice, the notes and StaffMember — StaffMember has no
``payload`` field) emit and consume none. An older export file
without ``payload`` keys imports exactly as before: new records
land with the model's empty default and nothing errors.

Unknown sections / keys (TF-11): anything in the file this command
does not consume — an unknown top-level section, or an unknown key
inside a record of a known section (or inside ``counts``) — has no
model home in the salon_data shape. Such data is therefore never
dropped silently: every unknown section and key is listed BY NAME
in an ``IMPORT_DROPPED`` line in the import summary output (an
explicit ``none`` when there is nothing dropped), while all known
data imports exactly as before.

Summary: a successful (non-dry-run) import ends with an
``IMPORT_SUMMARY `` + ``json.dumps(..., sort_keys=True)`` line
carrying the per-section record counts keyed by section
name, matching the sibling ``import_*`` commands, followed
by the ``IMPORT_DROPPED`` line and an ``Imported <path>``
line naming the source file.

Dry run (TF-12): with ``--dry-run`` the file is loaded and
validated in phase 1 exactly as for a real import, then a JSON
report from ``saloncore.dry_run`` is printed to stdout — one
report per section, over that section's rows, with that section's
``KNOWN_KEYS`` as the mapped keys (so its ``unmapped_keys`` name
exactly the keys TF-11 would list as dropped for that section,
keeping null / missing / empty-string counts distinct) — and the
command returns before phase 2 writes a single row.

Dry-run preview (slices 1–6): the salon / price-book sections
listed in ``PREVIEW_SECTIONS``, the client / team sections in
``SLICE2_PREVIEW_SECTIONS``, the bookings / catalog sections
in ``SLICE3_PREVIEW_SECTIONS``, the roster / attendance
sections in ``SLICE4_PREVIEW_SECTIONS`` and the sales-family
sections in ``SLICE5_PREVIEW_SECTIONS`` additionally carry an
``import_preview`` — read-only would-create / would-update /
would-unchanged / would-skip counts from
``_build_slice1_previews`` / ``_build_slice2_previews`` /
``_build_slice3_previews`` / ``_build_slice4_previews`` /
``_build_slice5_previews``, following the preview-twin pattern
of ``import_clients`` / ``import_products``. Every other
section's report is shape-only, exactly as before. Breaks are
``get_or_create`` in the writer, so an existing break is
previewed as would-unchanged even when ``paid`` differs —
the writer returns it untouched, never updated. The same
``get_or_create`` rule covers refunds, cashups and receipts
in slice 5 (creation-only defaults, never an update), and a
sale payment without ``created_at`` (empty defaults in the
writer's fallback lookup, so amount/status form its identity).
Slice 6 (``SLICE6_PREVIEW_SECTIONS`` /
``_build_slice6_previews``) completes the set: price changes,
reminder sends and campaign sends follow the same
``get_or_create`` rule, and a stock movement's
``update_or_create`` carries empty defaults in both lookups.
"""

import json
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Q
from django.db.models.query import QuerySet as PlainQuerySet
from django.utils.dateparse import parse_date, parse_datetime, parse_time
from django.utils.timezone import is_naive

from bookings.models import (
    Appointment, AppointmentNote, Break, StandingSeries,
)
from checkout.models import (
    Cashup,
    ClientMembership,
    FeeReviewEntry,
    NoShowFeePolicy,
    ClientPackage,
    MembershipTemplate,
    Package,
    PackageRedemption,
    Payment,
    Receipt,
    Refund,
    Sale,
    SaleItem,
)
from catalog.models import Product, StockMovement
from clients.models import (
    Client,
    ClientNote,
    FormSubmission,
    FormTemplate,
    PatchTestRecord,
)
from messaging.models import Campaign, CampaignSend, ReminderSend, ReviewRequest
from saloncore.dry_run import build_dry_run_reports
from saloncore.models import (
    Location,
    PriceChange,
    Resource,
    Salon,
    Service,
    ServiceCategory,
    ServicePrice,
    ServiceResourceRequirement,
    StaffLevel,
)
from team.models import (
    AttendanceRecord,
    RosterPattern,
    ShiftOverride,
    StaffMember,
    StaffNotification,
    StaffService,
)

SECTIONS = (
    "salons", "locations", "service_categories", "services", "staff_levels",
    "service_prices", "resources", "service_resource_requirements",
    "clients", "client_notes", "staff_members",
    "staff_services",
    "appointments", "appointment_notes", "products",
    "roster_patterns", "shift_overrides",
    "sales", "sale_items", "sale_payments", "stock_movements",
    "attendance_records", "price_changes", "refunds", "breaks", "cashups",
    "receipts", "reminder_sends", "campaigns", "campaign_sends",
    "review_requests", "staff_notifications",
    "packages", "client_packages", "package_redemptions",
    "membership_templates", "client_memberships",
    "form_templates", "form_submissions", "patch_test_records",
    "standing_series", "noshow_fee_policies", "fee_review_entries",
)

# Sections an older export file may legitimately lack entirely:
# missing means empty, never an error (back-compat).
OPTIONAL_SECTIONS = ("products", "roster_patterns", "shift_overrides",
                     "sales", "sale_items", "sale_payments",
                     "stock_movements", "attendance_records",
                     "price_changes", "refunds", "breaks", "cashups",
                     "receipts", "reminder_sends", "campaigns",
                     "campaign_sends", "review_requests", "staff_services",
                     "staff_notifications", "packages",
                     "client_packages", "package_redemptions",
                     "membership_templates", "client_memberships",
                     "form_templates", "form_submissions",
                     "patch_test_records", "resources",
                     "service_resource_requirements", "standing_series",
                     "locations", "noshow_fee_policies", "fee_review_entries")

# Every key the exporter emits (hence the importer may consume) per
# section. Any other key in a record is unknown (TF-11).
KNOWN_KEYS = {
    "salons": {"id", "name", "timezone", "currency",
               "payroll_commission_rate", "payroll_fallback_hourly_rate",
               "turn_rotation_enabled",
               "tagline", "logo_url", "primary_color", "accent_color",
               "created_at", "updated_at"},
    "service_categories": {"id", "salon_id", "name", "sort_order",
                           "active"},
    "services": {"id", "category_id", "external_id", "name",
                 "description", "service_minutes", "apply_minutes",
                 "processing_minutes", "finishing_minutes", "active",
                 "payload", "requires_patch_test"},
    "staff_levels": {"id", "salon_id", "name", "sort_order", "active"},
    "service_prices": {"id", "service_id", "staff_level_id", "amount",
                       "is_from", "apply_minutes", "processing_minutes",
                       "finishing_minutes", "active"},
    "locations": {"id", "salon_id", "name", "address_line1",
                  "address_line2", "city", "region", "postal_code",
                  "phone", "timezone", "is_active", "created_at",
                  "updated_at"},
    "resources": {"id", "salon_id", "name", "location_id", "kind",
                  "capacity", "active"},
    "service_resource_requirements": {
        "id", "service_id", "service_external_id", "resource_id",
        "resource_name", "quantity"},
    "clients": {"id", "salon_id", "external_id", "first_name",
                "last_name", "email", "phone", "sms_opt_in",
                "email_opt_in", "active", "created_at", "payload"},
    "client_notes": {"id", "client_id", "body", "author_name",
                     "created_at"},
    "staff_members": {"id", "salon_id", "external_id", "display_name",
                      "staff_level_id", "online_bookable", "active",
                      "pin", "email", "daily_service_goal",
                      "payroll_commission_rate",
                      "payroll_fallback_hourly_rate"},
    "staff_services": {"id", "staff_member_id",
                       "staff_member_external_id", "service_id",
                       "service_external_id", "enabled"},
    "appointments": {"id", "external_id", "client_id",
                     "client_external_id", "staff_member_id",
                     "staff_member_external_id", "service_id",
                     "service_external_id", "service_name", "start",
                     "end", "status", "origin", "price_override",
                     "deposit_due_amount", "deposit_state",
                     "corrective_of_id", "corrective_of_external_id",
                     "recovery_promise",
                     "created_at", "updated_at", "payload"},
    "appointment_notes": {"id", "appointment_id", "body",
                          "author_name", "created_at"},
    "products": {"id", "salon_id", "external_id", "name", "sku",
                 "barcode", "price", "cost_price", "active",
                 "brand_name", "category_name", "product_type",
                 "payload"},
    "roster_patterns": {"id", "staff_member_id",
                        "staff_member_external_id", "weekday",
                        "start_time", "end_time", "active"},
    "shift_overrides": {"id", "staff_member_id",
                        "staff_member_external_id", "date", "is_off",
                        "start_time", "end_time"},
    "sales": {"id", "salon_id", "client_id", "client_external_id",
              "status", "discount_amount", "tip_amount", "created_at",
              "completed_at", "voided_at", "void_reason"},
    "sale_items": {"id", "sale_id", "kind", "service_id",
                   "service_external_id", "product_id",
                   "product_external_id", "description", "quantity",
                   "unit_price", "discount_amount", "performed_by_id",
                   "performed_by_external_id", "appointment_id",
                   "appointment_external_id"},
    "sale_payments": {"id", "sale_id", "method", "amount", "status",
                      "created_at", "updated_at"},
    "stock_movements": {"id", "product_id", "product_external_id",
                        "kind", "quantity_delta", "note",
                        "created_at"},
    "attendance_records": {"id", "staff_member_id",
                           "staff_member_external_id", "event_type",
                           "recorded_at", "note"},
    "price_changes": {"id", "service_price_id", "service_id",
                      "service_external_id", "staff_level_id",
                      "old_amount", "new_amount", "changed_by",
                      "changed_at", "note"},
    "refunds": {"id", "sale_id", "amount", "reason", "tender",
                "created_at"},
    "breaks": {"id", "staff_member_id",
               "staff_member_external_id", "start", "end", "paid"},
    "cashups": {"id", "salon_id", "period_start", "period_end",
                "tender_totals", "total", "note", "created_at"},
    "receipts": {"id", "sale_id", "salon_name", "lines", "total",
                 "tender", "recipient_email", "issued_at", "sent_at"},
    "reminder_sends": {"id", "appointment_id", "client_id",
                       "channel", "status", "sent_at", "detail"},
    "campaigns": {"id", "salon_id", "name", "channel", "subject",
                  "body", "status", "sent_at", "created_at", "updated_at"},
    "campaign_sends": {"id", "campaign_id", "client_id", "channel",
                       "status", "sent_at", "detail"},
    "review_requests": {"id", "sale_id", "appointment_id", "client_id",
                        "channel", "status", "sent_at", "detail",
                        "review_url", "review_rating", "created_at"},
    "staff_notifications": {"id", "staff_member_id",
                            "staff_member_external_id",
                            "appointment_id",
                            "appointment_external_id", "kind",
                            "created_at", "seen_at"},
    "packages": {"id", "salon_id", "name", "service_id",
                 "service_external_id", "sessions", "price", "active"},
    "client_packages": {"id", "client_id", "client_external_id",
                        "package_id", "sale_id", "sessions_total",
                        "purchased_at", "status"},
    "package_redemptions": {"id", "client_package_id", "sale_id",
                            "appointment_id",
                            "appointment_external_id", "redeemed_at"},
    "membership_templates": {"id", "salon_id", "name", "price",
                             "duration_days", "discount_percent",
                             "service_ids", "service_external_ids",
                             "active"},
    "client_memberships": {"id", "client_id", "client_external_id",
                           "template_id", "sale_id", "starts_at",
                           "ends_at", "cancelled"},
    "form_templates": {"id", "salon_id", "name", "fields", "active",
                       "created_at", "updated_at"},
    "form_submissions": {"id", "client_id", "client_external_id",
                         "template_id", "answers", "submitted_at"},
    "patch_test_records": {"id", "client_id", "client_external_id",
                           "performed_on", "result", "expires_on",
                           "created_at"},
    "standing_series": {"id", "client_id", "client_external_id",
                        "staff_member_id", "staff_member_external_id",
                        "service_id", "service_external_id", "cadence",
                        "interval_weeks", "weekday", "start_time",
                        "start_date", "end_date", "occurrence_count",
                        "active", "skipped_dates", "cancelled_on",
                        "created_at", "updated_at"},
    "noshow_fee_policies": {"id", "salon_id", "no_show_enabled",
                            "no_show_kind", "no_show_value",
                            "late_cancel_enabled", "late_cancel_kind",
                            "late_cancel_value", "late_cancel_cutoff_hours"},
    "fee_review_entries": {"id", "salon_id", "client_id",
                           "client_external_id", "appointment_id",
                           "appointment_external_id", "fee_type",
                           "service_total", "proposed_amount",
                           "final_amount", "status", "decided_by",
                           "decided_at", "created_at"},
}

TOP_LEVEL_KEYS = set(SECTIONS) | {"counts"}


def _unknown_drops(data):
    """Return (unknown_sections, unknown_keys) present in ``data``.

    ``unknown_sections``: sorted top-level keys that are neither a
    known section nor ``counts``. ``unknown_keys``: sorted unique
    ``section.key`` names for keys outside KNOWN_KEYS in known
    sections, plus ``counts.<key>`` for counts entries naming no
    known section. Pure inspection — writes nothing.
    """
    unknown_sections = sorted(set(data) - TOP_LEVEL_KEYS)
    unknown_keys = set()
    counts = data.get("counts")
    if isinstance(counts, dict):
        for key in counts:
            if key not in SECTIONS:
                unknown_keys.add(f"counts.{key}")
    for section in SECTIONS:
        rows = data.get(section)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict):
                for key in row:
                    if key not in KNOWN_KEYS[section]:
                        unknown_keys.add(f"{section}.{key}")
    return unknown_sections, sorted(unknown_keys)


def _load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        raise CommandError(f"Cannot read import file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise CommandError(f"Import file {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CommandError("Import file must contain a JSON object.")
    for section in SECTIONS:
        if section in OPTIONAL_SECTIONS and section not in data:
            # Back-compat: a pre-products export has no section at
            # all; it imports exactly as before, as an empty one.
            data[section] = []
        if not isinstance(data.get(section), list):
            raise CommandError(f"Import file is missing section {section!r}.")
    counts = data.get("counts")
    if counts is not None:
        for section in SECTIONS:
            if section in OPTIONAL_SECTIONS and section not in counts:
                continue
            if counts.get(section) != len(data[section]):
                raise CommandError(
                    f"counts[{section!r}]={counts.get(section)} disagrees "
                    f"with the section's {len(data[section])} records."
                )
    return data


def _require(row, section, fields):
    if not isinstance(row, dict):
        raise CommandError(f"Record in section {section!r} is not an object.")
    for field in fields:
        if field not in row:
            raise CommandError(
                f"Record in section {section!r} is missing {field!r}.")


BOOL_FIELDS = {
    "service_categories": ("active",),
    "services": ("active",),
    "staff_levels": ("active",),
    "service_prices": ("is_from", "active"),
    "locations": ("is_active",),
    "resources": ("active",),
    "clients": ("active",),
    "staff_members": ("online_bookable", "active"),
    "staff_services": ("enabled",),
    "products": ("active",),
    "roster_patterns": ("active",),
    "shift_overrides": ("is_off",),
    "breaks": ("paid",),
    "packages": ("active",),
    "membership_templates": ("active",),
    "client_memberships": ("cancelled",),
    "form_templates": ("active",),
    "standing_series": ("active",),
    "noshow_fee_policies": ("no_show_enabled", "late_cancel_enabled"),
}


def _check_bool(row, section, field):
    """Phase-1 strict check for one boolean field (TF-3).

    Missing, explicit null and non-boolean values are three
    different problems and get three different messages; none of
    them is ever repaired by guessing a default.
    """
    label = f"section {section!r} record id {row.get('id')!r}"
    if field not in row:
        raise CommandError(
            f"Missing boolean field: {label} has no {field!r}; "
            f"export files always carry it and it is never guessed.")
    value = row[field]
    if value is None:
        raise CommandError(
            f"Null boolean field: {label} has {field!r}=null, but "
            f"the model field cannot hold null.")
    if not isinstance(value, bool):
        raise CommandError(
            f"Bad boolean field: {label} has {field!r}={value!r} "
            f"({type(value).__name__}), not a JSON boolean.")


def _norm_id(value):
    """Normalise an id scalar to its string spelling (TF-6).

    Ints and strings become ``str(value)`` (strings stripped, like
    the other TF-6 importers); anything else (None, bool, containers,
    floats) is returned unchanged so existing validation treats it
    exactly as before.
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value


# Id-bearing fields per section, normalised in phase 1 (TF-6).
_ID_FIELDS = {
    "salons": ("id",),
    "service_categories": ("id", "salon_id"),
    "services": ("id", "category_id", "external_id"),
    "staff_levels": ("id", "salon_id"),
    "service_prices": ("id", "service_id", "staff_level_id"),
    "locations": ("id", "salon_id"),
    "resources": ("id", "salon_id", "location_id"),
    "service_resource_requirements": (
        "id", "service_id", "service_external_id", "resource_id"),
    "clients": ("id", "salon_id", "external_id"),
    "client_notes": ("id", "client_id"),
    "staff_members": ("id", "salon_id", "staff_level_id",
                      "external_id"),
    "staff_services": ("id", "staff_member_id",
                       "staff_member_external_id", "service_id",
                       "service_external_id"),
    "appointments": ("id", "external_id", "client_id",
                     "client_external_id", "staff_member_id",
                     "staff_member_external_id", "service_id",
                     "service_external_id", "corrective_of_id",
                     "corrective_of_external_id"),
    "appointment_notes": ("id", "appointment_id"),
    "products": ("id", "salon_id", "external_id"),
    "roster_patterns": ("id", "staff_member_id",
                        "staff_member_external_id"),
    "shift_overrides": ("id", "staff_member_id",
                        "staff_member_external_id"),
    "sales": ("id", "salon_id", "client_id", "client_external_id"),
    "sale_items": ("id", "sale_id", "service_id",
                   "service_external_id", "product_id",
                   "product_external_id", "performed_by_id",
                   "performed_by_external_id", "appointment_id",
                   "appointment_external_id"),
    "sale_payments": ("id", "sale_id"),
    "stock_movements": ("id", "product_id", "product_external_id"),
    "attendance_records": ("id", "staff_member_id",
                           "staff_member_external_id"),
    "price_changes": ("id", "service_price_id", "service_id",
                      "service_external_id", "staff_level_id"),
    "refunds": ("id", "sale_id"),
    "breaks": ("id", "staff_member_id",
               "staff_member_external_id"),
    "cashups": ("id", "salon_id"),
    "receipts": ("id", "sale_id"),
    "reminder_sends": ("id", "appointment_id", "client_id"),
    "campaigns": ("id", "salon_id"),
    "campaign_sends": ("id", "campaign_id", "client_id"),
    "review_requests": ("id", "sale_id", "appointment_id", "client_id"),
    "staff_notifications": ("id", "staff_member_id",
                            "staff_member_external_id",
                            "appointment_id",
                            "appointment_external_id"),
    "packages": ("id", "salon_id", "service_id",
                 "service_external_id"),
    "client_packages": ("id", "client_id", "client_external_id",
                        "package_id", "sale_id"),
    "package_redemptions": ("id", "client_package_id", "sale_id",
                            "appointment_id",
                            "appointment_external_id"),
    "membership_templates": ("id", "salon_id"),
    "client_memberships": ("id", "client_id", "client_external_id",
                           "template_id", "sale_id"),
    "form_templates": ("id", "salon_id"),
    "form_submissions": ("id", "client_id", "client_external_id",
                         "template_id"),
    "patch_test_records": ("id", "client_id", "client_external_id"),
    "standing_series": ("id", "client_id", "client_external_id",
                        "staff_member_id", "staff_member_external_id",
                        "service_id", "service_external_id"),
    "noshow_fee_policies": ("id", "salon_id"),
    "fee_review_entries": ("id", "salon_id", "client_id",
                           "client_external_id", "appointment_id",
                           "appointment_external_id"),
}

# (section, field) -> model whose external_id limit governs it.
_EXTERNAL_ID_LIMITS = {
    ("services", "external_id"):
        Service._meta.get_field("external_id").max_length,
    ("clients", "external_id"):
        Client._meta.get_field("external_id").max_length,
    ("staff_members", "external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("appointments", "external_id"):
        Appointment._meta.get_field("external_id").max_length,
    ("appointments", "client_external_id"):
        Client._meta.get_field("external_id").max_length,
    ("appointments", "staff_member_external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("appointments", "service_external_id"):
        Service._meta.get_field("external_id").max_length,
    ("appointments", "corrective_of_external_id"):
        Appointment._meta.get_field("external_id").max_length,
    ("products", "external_id"):
        Product._meta.get_field("external_id").max_length,
    ("roster_patterns", "staff_member_external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("shift_overrides", "staff_member_external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("sales", "client_external_id"):
        Client._meta.get_field("external_id").max_length,
    ("sale_items", "service_external_id"):
        Service._meta.get_field("external_id").max_length,
    ("sale_items", "appointment_external_id"):
        Appointment._meta.get_field("external_id").max_length,
    ("sale_items", "performed_by_external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("sale_items", "product_external_id"):
        Product._meta.get_field("external_id").max_length,
    ("stock_movements", "product_external_id"):
        Product._meta.get_field("external_id").max_length,
    ("attendance_records", "staff_member_external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("price_changes", "service_external_id"):
        Service._meta.get_field("external_id").max_length,
    ("breaks", "staff_member_external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("staff_services", "staff_member_external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("staff_services", "service_external_id"):
        Service._meta.get_field("external_id").max_length,
    ("staff_notifications", "staff_member_external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("staff_notifications", "appointment_external_id"):
        Appointment._meta.get_field("external_id").max_length,
    ("packages", "service_external_id"):
        Service._meta.get_field("external_id").max_length,
    ("client_packages", "client_external_id"):
        Client._meta.get_field("external_id").max_length,
    ("package_redemptions", "appointment_external_id"):
        Appointment._meta.get_field("external_id").max_length,
    ("client_memberships", "client_external_id"):
        Client._meta.get_field("external_id").max_length,
    ("form_submissions", "client_external_id"):
        Client._meta.get_field("external_id").max_length,
    ("patch_test_records", "client_external_id"):
        Client._meta.get_field("external_id").max_length,
    ("service_resource_requirements", "service_external_id"):
        Service._meta.get_field("external_id").max_length,
    ("standing_series", "client_external_id"):
        Client._meta.get_field("external_id").max_length,
    ("standing_series", "staff_member_external_id"):
        StaffMember._meta.get_field("external_id").max_length,
    ("standing_series", "service_external_id"):
        Service._meta.get_field("external_id").max_length,
    ("fee_review_entries", "client_external_id"):
        Client._meta.get_field("external_id").max_length,
    ("fee_review_entries", "appointment_external_id"):
        Appointment._meta.get_field("external_id").max_length,
}


def _normalise_ids(data):
    """Phase-1 TF-6 pass: stringify ids in place, reject overlong.

    Runs before any reference set is built, so phase 1 and phase 2
    both see the normalised spellings. An overlong external id
    raises CommandError naming the section and record — before a
    single row is written, and never as a truncated identity.
    """
    for section, fields in _ID_FIELDS.items():
        for row in data[section]:
            if not isinstance(row, dict):
                continue
            for field in fields:
                if field in row:
                    row[field] = _norm_id(row[field])
    for (section, field), limit in _EXTERNAL_ID_LIMITS.items():
        for row in data[section]:
            if not isinstance(row, dict):
                continue
            value = row.get(field)
            if isinstance(value, str) and len(value) > limit:
                raise CommandError(
                    f"Overlong external id: section {section!r} "
                    f"record id {row.get('id')!r} has "
                    f"{field!r}={value!r} ({len(value)} characters), "
                    f"which exceeds the {limit}-character limit; "
                    f"refusing to truncate an id (truncation would "
                    f"create a different identity).")


def _sale_item_links(data):
    """Resolve optional service credit and booked visits using file-local IDs."""
    sales = {r["id"]: r for r in data["sales"]}
    staff_salon = {r["id"]: r["salon_id"] for r in data["staff_members"]}
    staff_by_ext = {(r["salon_id"], r["external_id"]): r["id"]
                    for r in data["staff_members"] if r.get("external_id")}
    appointments = {r["id"]: r for r in data["appointments"]}
    appt_by_ext = {r["external_id"]: r["id"] for r in data["appointments"]
                   if r.get("external_id")}
    client_salon = {r["id"]: r["salon_id"] for r in data["clients"]}
    client_by_ext = {r["external_id"]: r["id"] for r in data["clients"]
                     if r.get("external_id")}
    appt_staff_by_ext = {r["external_id"]: r["id"] for r in data["staff_members"]
                         if r.get("external_id")}
    links = []
    for item in data["sale_items"]:
        sale = sales[item["sale_id"]]
        salon = sale["salon_id"]
        staff_ext = item.get("performed_by_external_id")
        staff_id = staff_by_ext.get((salon, staff_ext), item.get("performed_by_id"))
        if (staff_ext or staff_id is not None) and staff_salon.get(staff_id) != salon:
            raise CommandError(
                f"Dangling reference: sale item {item['id']!r} performed_by "
                f"is absent from the sale's salon.")
        appt_ext = item.get("appointment_external_id")
        appt_id = appt_by_ext.get(appt_ext, item.get("appointment_id"))
        if appt_ext or appt_id is not None:
            appt = _ref(appointments, appt_id, "appointment")
            client = client_by_ext.get(sale.get("client_external_id"), sale.get("client_id"))
            appt_client = client_by_ext.get(appt.get("client_external_id"), appt.get("client_id"))
            appt_staff = appt_staff_by_ext.get(appt.get("staff_member_external_id"),
                                                appt.get("staff_member_id"))
            if (client != appt_client or client_salon.get(appt_client) != salon
                    or staff_salon.get(appt_staff) != salon):
                raise CommandError(f"Sale item {item['id']!r} appointment must "
                                   "belong to the sale's client and salon.")
        links.append((staff_id, appt_id))
    return links


def _match_sale_lines(existing_keys, incoming):
    """Match old portable identities without erasing credit or adding a charge.

    Match explicit links first. A single remaining uncredited stored line can
    acquire the links on its one incoming counterpart. Legacy rows cannot
    identify which of several credited versions to update.
    """
    available = defaultdict(set)
    requested = defaultdict(set)
    for key in existing_keys:
        available[key[:-2]].add(key)
    for key, _, _ in incoming:
        if key is not None:
            requested[key[:-2]].add(key)
    for key, row, defaults in incoming:
        if key is None or key in available[key[:-2]]:
            yield key, defaults
            continue
        base = key[:-2]
        unmatched = available[base] - requested[base]
        legacy = not any(field in row for field in (
            "performed_by_id", "performed_by_external_id",
            "appointment_id", "appointment_external_id"))
        if legacy and unmatched:
            if len(unmatched) != 1:
                raise CommandError(f"Ambiguous legacy sale item {row['id']!r}: "
                                   "multiple stored lines match its description and catalog item.")
            yield next(iter(unmatched)), defaults
        elif (key[-2:] != (None, None) and unmatched == {base + (None, None)}
              and len(requested[base] - available[base]) == 1):
            yield base + (None, None), dict(defaults, performed_by_id=key[-2],
                                           appointment_id=key[-1])
        else:
            yield key, defaults


def _check_ref(ids, old_id, what):
    if old_id not in ids:
        raise CommandError(
            f"Dangling reference: {what} id {old_id!r} not in the file.")


def _check_appt_ref(ids, ext_ids, old_id, external_id, what):
    """Appointment link check: external_id first, file id fallback.

    The link resolves if EITHER identifier names a record present
    in the file; if neither does, the reference is dangling and the
    whole file fails closed — a link is never fabricated.
    """
    external_id = _norm_id(external_id)
    if external_id and external_id in ext_ids:
        return
    if _norm_id(old_id) in ids:
        return
    raise CommandError(
        f"Dangling reference: {what} id {old_id!r} / external_id "
        f"{external_id!r} not in the file.")


def _check_price_ref(price_ids, price_pairs, row):
    """PriceChange price-link check (phase 1).

    The link resolves if the file-local ``service_price_id``
    names a price row in the file, OR the composite price
    identity — the price's service ``service_external_id`` plus
    its ``staff_level_id`` — matches a price row in the file
    (``price_pairs`` holds both spellings). Neither resolving
    means dangling: fail closed, never fabricate a link.
    """
    if _norm_id(row.get("service_price_id")) in price_ids:
        return
    external_id = _norm_id(row.get("service_external_id"))
    level_id = _norm_id(row.get("staff_level_id"))
    if external_id and (external_id, level_id) in price_pairs:
        return
    raise CommandError(
        f"Dangling reference: service_price id "
        f"{row.get('service_price_id')!r} / service_external_id "
        f"{row.get('service_external_id')!r} not in the file.")


CREATED_AT_SECTIONS = (
    "salons", "clients", "client_notes", "appointments",
    "appointment_notes", "sales", "sale_payments", "stock_movements",
)


def _checked_datetime(raw, label):
    """Parse ``raw``, requiring an explicit timezone (TF-7).

    Returns the aware datetime. Raises CommandError for a
    non-string or unparseable value and for a naive value — a
    datetime with no offset is never stored silently under USE_TZ.
    """
    if not isinstance(raw, str):
        raise CommandError(
            f"Bad datetime: {label}={raw!r} "
            f"({type(raw).__name__}), not an ISO-8601 string.")
    try:
        parsed = parse_datetime(raw)
    except (ValueError, TypeError) as exc:
        raise CommandError(
            f"Bad datetime: {label}={raw!r} cannot be parsed.") from exc
    if parsed is None:
        raise CommandError(
            f"Bad datetime: {label}={raw!r} cannot be parsed.")
    if is_naive(parsed):
        raise CommandError(
            f"Naive datetime: {label}={raw!r} has no timezone "
            f"offset; datetimes must be timezone-explicit and a "
            f"naive value is never stored or guessed into a zone.")
    return parsed


def _checked_time(raw, section):
    """Parse a phase-1 time value; missing/unparseable fails closed."""
    parsed = parse_time(raw) if isinstance(raw, str) else None
    if parsed is None:
        raise CommandError(
            f"Bad time: section {section!r} value {raw!r} "
            f"is not an ISO-8601 time string.")
    return parsed


def _checked_date(raw, section):
    """Parse a phase-1 date value; missing/unparseable fails closed."""
    parsed = parse_date(raw) if isinstance(raw, str) else None
    if parsed is None:
        raise CommandError(
            f"Bad date: section {section!r} value {raw!r} "
            f"is not an ISO-8601 date string.")
    return parsed


def _check_created_at(row, section):
    """Phase-1 TF-7 check for one record's ``created_at``.

    Absent (missing / null / empty) means no timestamp to restore
    and is not an error; a present value must parse and be aware.
    """
    raw = row.get("created_at")
    if raw is None or raw == "":
        return
    label = (
        f"section {section!r} record id {row.get('id')!r} 'created_at'")
    _checked_datetime(raw, label)


def _validate(data):
    """Phase 1: validate the whole file; write nothing.

    Checks every section's required fields and every file-local
    reference against the ids present in the file, and parses every
    service_prices amount. Raises CommandError on the first problem.
    """
    required = {
        "salons": ("id", "name"),
        "service_categories": ("id", "salon_id", "name"),
        "services": ("id", "category_id", "name", "service_minutes"),
        "staff_levels": ("id", "salon_id", "name"),
        "service_prices": ("service_id", "staff_level_id", "amount"),
        "locations": ("id", "salon_id", "name"),
        "resources": ("id", "salon_id", "name"),
        "service_resource_requirements": (
            "id", "service_id", "resource_id", "quantity"),
        "clients": ("id", "salon_id", "first_name", "last_name"),
        "client_notes": ("client_id", "body"),
        "staff_members": ("id", "salon_id", "display_name"),
        "staff_services": ("id", "staff_member_id", "service_id"),
        "appointments": ("id", "client_id", "staff_member_id",
                         "start", "end"),
        "appointment_notes": ("appointment_id", "body"),
        "products": ("id", "salon_id", "name", "price"),
        "roster_patterns": ("id", "staff_member_id", "weekday",
                            "start_time", "end_time"),
        "shift_overrides": ("id", "staff_member_id", "date"),
        "sales": ("id", "salon_id", "status"),
        "sale_items": ("id", "sale_id", "kind", "unit_price"),
        "sale_payments": ("id", "sale_id", "method", "amount",
                          "status"),
        "stock_movements": ("id", "product_id", "kind",
                            "quantity_delta"),
        "attendance_records": ("id", "staff_member_id",
                               "event_type", "recorded_at"),
        "price_changes": ("id", "service_price_id", "new_amount",
                          "changed_at"),
        "refunds": ("id", "sale_id", "amount", "tender",
                    "created_at"),
        "breaks": ("id", "staff_member_id", "start", "end"),
        "cashups": ("id", "salon_id", "period_start", "period_end",
                    "total", "created_at"),
        "receipts": ("id", "sale_id", "total", "issued_at"),
        "reminder_sends": ("id", "appointment_id", "client_id",
                           "channel", "sent_at"),
        "campaigns": ("id", "salon_id", "name", "channel",
                      "created_at"),
        "campaign_sends": ("id", "campaign_id", "client_id",
                           "channel", "sent_at"),
        "review_requests": ("id", "sale_id", "client_id",
                            "channel", "created_at"),
        "staff_notifications": ("id", "staff_member_id",
                                "appointment_id", "kind",
                                "created_at"),
        "packages": ("id", "salon_id", "name", "service_id",
                     "sessions", "price"),
        "client_packages": ("id", "client_id", "package_id",
                            "sessions_total", "purchased_at", "status"),
        "package_redemptions": ("id", "client_package_id",
                                "redeemed_at"),
        "membership_templates": ("id", "salon_id", "name", "price",
                                 "duration_days", "discount_percent"),
        "client_memberships": ("id", "client_id", "template_id",
                               "starts_at", "ends_at"),
        "form_templates": ("id", "salon_id", "name"),
        "form_submissions": ("id", "client_id", "template_id",
                             "submitted_at"),
        "patch_test_records": ("id", "client_id", "performed_on",
                               "result", "expires_on"),
        "standing_series": ("id", "client_id", "staff_member_id",
                            "cadence", "weekday", "start_time",
                            "start_date"),
        "noshow_fee_policies": ("id", "salon_id", "no_show_kind",
                                "no_show_value", "late_cancel_kind",
                                "late_cancel_value",
                                "late_cancel_cutoff_hours"),
        "fee_review_entries": ("id", "salon_id", "client_id",
                               "appointment_id", "fee_type",
                               "service_total", "proposed_amount",
                               "status"),
    }
    for section, fields in required.items():
        for row in data[section]:
            _require(row, section, fields)

    _normalise_ids(data)

    for section, fields in BOOL_FIELDS.items():
        for row in data[section]:
            for field in fields:
                _check_bool(row, section, field)

    for section in CREATED_AT_SECTIONS:
        for row in data[section]:
            _check_created_at(row, section)

    salon_ids = {row["id"] for row in data["salons"]}
    category_ids = {row["id"] for row in data["service_categories"]}
    level_ids = {row["id"] for row in data["staff_levels"]}
    service_ids = {row["id"] for row in data["services"]}
    client_ids = {row["id"] for row in data["clients"]}
    staff_ids = {row["id"] for row in data["staff_members"]}
    appointment_ids = {row["id"] for row in data["appointments"]}
    client_ext_ids = {
        row.get("external_id") for row in data["clients"]
        if row.get("external_id")}
    staff_ext_ids = {
        row.get("external_id") for row in data["staff_members"]
        if row.get("external_id")}
    service_ext_ids = {
        row.get("external_id") for row in data["services"]
        if row.get("external_id")}
    appointment_ext_ids = {
        row.get("external_id") for row in data["appointments"]
        if row.get("external_id")}
    product_ids = {row["id"] for row in data["products"]}
    product_ext_ids = {
        row.get("external_id") for row in data["products"]
        if row.get("external_id")}
    sale_ids = {row["id"] for row in data["sales"]}
    campaign_ids = {row["id"] for row in data["campaigns"]}
    package_ids = {row["id"] for row in data["packages"]}
    client_package_ids = {row["id"] for row in data["client_packages"]}
    membership_template_ids = {
        row["id"] for row in data["membership_templates"]}
    price_ids = {row["id"] for row in data["service_prices"]
                 if "id" in row}
    service_ext_by_id = {
        row["id"]: row.get("external_id") for row in data["services"]}
    # Composite price identities present in the file, in both the
    # file-local service id spelling and the service external_id
    # spelling, each paired with the price's staff_level_id.
    price_pairs = set()
    for row in data["service_prices"]:
        price_pairs.add((row["service_id"], row["staff_level_id"]))
        ext = service_ext_by_id.get(row["service_id"])
        if ext:
            price_pairs.add((ext, row["staff_level_id"]))

    for row in data["service_categories"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
    for row in data["staff_levels"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
    for row in data["services"]:
        _check_ref(category_ids, row["category_id"], "category")
    for row in data["service_prices"]:
        _check_ref(service_ids, row["service_id"], "service")
        _check_ref(level_ids, row["staff_level_id"], "staff_level")
        try:
            Decimal(str(row["amount"]))
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(
                f"Bad service_prices amount: {row.get('amount')!r}."
            ) from exc
    location_ids = {row["id"] for row in data["locations"]}
    for row in data["locations"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
    resource_ids = {row["id"] for row in data["resources"]}
    for row in data["resources"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        if row.get("location_id") is not None:
            _check_ref(location_ids, row["location_id"], "location")
    for row in data["service_resource_requirements"]:
        _check_ref(service_ids, row["service_id"], "service")
        _check_ref(resource_ids, row["resource_id"], "resource")
        quantity = row["quantity"]
        if (not isinstance(quantity, int) or isinstance(quantity, bool)
                or quantity < 1):
            raise CommandError(
                f"Bad service_resource_requirements quantity: "
                f"{quantity!r} (must be an integer >= 1).")
    for row in data["clients"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
    for row in data["client_notes"]:
        _check_ref(client_ids, row["client_id"], "client")
    _pin_limit = StaffMember._meta.get_field("pin").max_length
    _seen_pins = {}
    for row in data["staff_members"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        if row.get("staff_level_id") is not None:
            _check_ref(level_ids, row["staff_level_id"], "staff_level")
        # pin is optional for back-compat (an older file has no
        # pin key and restores ""); when present it is strict:
        # a real string, at most max_length, and non-empty pins
        # unique per salon in the file (uniq_staff_pin_per_salon).
        if "pin" in row:
            pin = row["pin"]
            label = (
                f"section 'staff_members' record id {row.get('id')!r}")
            if not isinstance(pin, str):
                raise CommandError(
                    f"Bad staff_members pin: {label} has 'pin'="
                    f"{pin!r} ({type(pin).__name__}), not a string.")
            if len(pin) > _pin_limit:
                raise CommandError(
                    f"Overlong staff_members pin: {label} has 'pin'="
                    f"{pin!r} ({len(pin)} characters), which exceeds "
                    f"the {_pin_limit}-character limit.")
            if pin:
                key = (row["salon_id"], pin)
                if key in _seen_pins:
                    raise CommandError(
                        f"Duplicate staff_members pin: {label} has "
                        f"'pin'={pin!r}, already used by record id "
                        f"{_seen_pins[key]!r} in the same salon; "
                        f"non-empty pins are unique per salon.")
                _seen_pins[key] = row.get("id")
    for row in data["staff_services"]:
        _check_appt_ref(
            staff_ids, staff_ext_ids, row.get("staff_member_id"),
            row.get("staff_member_external_id"), "staff_member")
        _check_appt_ref(
            service_ids, service_ext_ids, row.get("service_id"),
            row.get("service_external_id"), "service")
    for row in data["appointments"]:
        _check_appt_ref(
            client_ids, client_ext_ids, row.get("client_id"),
            row.get("client_external_id"), "client")
        _check_appt_ref(
            staff_ids, staff_ext_ids, row.get("staff_member_id"),
            row.get("staff_member_external_id"), "staff_member")
        # service is nullable: both refs absent/None is the honest
        # off-book case; any ref present must resolve by one of them.
        if (row.get("service_id") is not None
                or row.get("service_external_id")):
            _check_appt_ref(
                service_ids, service_ext_ids, row.get("service_id"),
                row.get("service_external_id"), "service")
        # corrective_of is nullable like service: both refs
        # absent/None is a plain (non-recovery) visit; any ref
        # present must resolve to an appointment in the file.
        if (row.get("corrective_of_id") is not None
                or row.get("corrective_of_external_id")):
            _check_appt_ref(
                appointment_ids, appointment_ext_ids,
                row.get("corrective_of_id"),
                row.get("corrective_of_external_id"),
                "corrective_of appointment")
        for field in ("start", "end"):
            _checked_datetime(
                row[field], f"appointments {field} "
                f"record id {row.get('id')!r}")
        if row.get("price_override") is not None:
            try:
                Decimal(str(row["price_override"]))
            except (InvalidOperation, ValueError) as exc:
                raise CommandError(
                    f"Bad appointments price_override: "
                    f"{row.get('price_override')!r}.") from exc
        if ("status" in row
                and row["status"] not in Appointment.Status.values):
            raise CommandError(
                f"Bad appointments status: {row['status']!r}.")
        if ("origin" in row
                and row["origin"] not in Appointment.Origin.values):
            raise CommandError(
                f"Bad appointments origin: {row['origin']!r}.")
        if row.get("deposit_due_amount") is not None:
            try:
                Decimal(str(row["deposit_due_amount"]))
            except (InvalidOperation, ValueError) as exc:
                raise CommandError(
                    f"Bad appointments deposit_due_amount: "
                    f"{row.get('deposit_due_amount')!r}.") from exc
        if ("deposit_state" in row
                and row["deposit_state"]
                not in Appointment.DepositState.values):
            raise CommandError(
                f"Bad appointments deposit_state: "
                f"{row['deposit_state']!r}.")
    for row in data["appointment_notes"]:
        _check_ref(appointment_ids, row["appointment_id"], "appointment")
    for row in data["roster_patterns"]:
        _check_appt_ref(
            staff_ids, staff_ext_ids, row.get("staff_member_id"),
            row.get("staff_member_external_id"), "staff_member")
        if row["weekday"] not in RosterPattern.Weekday.values:
            raise CommandError(
                f"Bad roster_patterns weekday: {row['weekday']!r}.")
        start = _checked_time(row["start_time"], "roster_patterns")
        end = _checked_time(row["end_time"], "roster_patterns")
        if end <= start:
            raise CommandError(
                f"Bad roster_patterns window: end_time {row['end_time']!r} "
                f"is not after start_time {row['start_time']!r}.")
    for row in data["shift_overrides"]:
        _check_appt_ref(
            staff_ids, staff_ext_ids, row.get("staff_member_id"),
            row.get("staff_member_external_id"), "staff_member")
        _checked_date(row["date"], "shift_overrides")
        # Model shape: a day off carries no times; a placed shift
        # carries both, end after start (shift_override_shape).
        if row.get("is_off"):
            if (row.get("start_time") is not None
                    or row.get("end_time") is not None):
                raise CommandError(
                    "Bad shift_overrides row: a day off (is_off) "
                    "must not carry start_time/end_time.")
        else:
            start = _checked_time(
                row.get("start_time"), "shift_overrides")
            end = _checked_time(row.get("end_time"), "shift_overrides")
            if end <= start:
                raise CommandError(
                    f"Bad shift_overrides window: end_time "
                    f"{row['end_time']!r} is not after start_time "
                    f"{row['start_time']!r}.")
    for row in data["products"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        try:
            Decimal(str(row["price"]))
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(
                f"Bad products price: {row.get('price')!r}."
            ) from exc
        if row.get("cost_price") is not None:
            try:
                Decimal(str(row["cost_price"]))
            except (InvalidOperation, ValueError) as exc:
                raise CommandError(
                    f"Bad products cost_price: "
                    f"{row.get('cost_price')!r}.") from exc
    for row in data["sales"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        if (row.get("client_id") is not None
                or row.get("client_external_id")):
            _check_appt_ref(
                client_ids, client_ext_ids, row.get("client_id"),
                row.get("client_external_id"), "client")
        if row["status"] not in Sale.Status.values:
            raise CommandError(
                f"Bad sales status: {row['status']!r}.")
        if "discount_amount" in row:
            try:
                discount = Decimal(str(row["discount_amount"]))
            except (InvalidOperation, ValueError) as exc:
                raise CommandError(
                    f"Bad sales discount_amount: "
                    f"{row.get('discount_amount')!r}.") from exc
            if discount < 0:
                raise CommandError(
                    f"Bad sales discount_amount: "
                    f"{row.get('discount_amount')!r} is negative.")
        if "tip_amount" in row:
            try:
                tip = Decimal(str(row["tip_amount"]))
            except (InvalidOperation, ValueError) as exc:
                raise CommandError(
                    f"Bad sales tip_amount: "
                    f"{row.get('tip_amount')!r}.") from exc
            if tip < 0:
                raise CommandError(
                    f"Bad sales tip_amount: "
                    f"{row.get('tip_amount')!r} is negative.")
        for field in ("completed_at", "voided_at"):
            if row.get(field) is not None:
                _checked_datetime(
                    row[field], f"sales {field} "
                    f"record id {row.get('id')!r}")
    for row in data["sale_items"]:
        _check_ref(sale_ids, row["sale_id"], "sale")
        if row["kind"] not in SaleItem.Kind.values:
            raise CommandError(
                f"Bad sale_items kind: {row['kind']!r}.")
        if (row.get("service_id") is not None
                or row.get("service_external_id")):
            _check_appt_ref(
                service_ids, service_ext_ids, row.get("service_id"),
                row.get("service_external_id"), "service")
        if (row.get("product_id") is not None
                or row.get("product_external_id")):
            _check_appt_ref(
                product_ids, product_ext_ids, row.get("product_id"),
                row.get("product_external_id"), "product")
        quantity = row.get("quantity", 1)
        if (not isinstance(quantity, int)
                or isinstance(quantity, bool) or quantity < 1):
            raise CommandError(
                f"Bad sale_items quantity: {quantity!r}.")
        try:
            Decimal(str(row["unit_price"]))
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(
                f"Bad sale_items unit_price: "
                f"{row.get('unit_price')!r}.") from exc
        if "discount_amount" in row:
            try:
                discount = Decimal(str(row["discount_amount"]))
            except (InvalidOperation, ValueError) as exc:
                raise CommandError(
                    f"Bad sale_items discount_amount: "
                    f"{row.get('discount_amount')!r}.") from exc
            if discount < 0:
                raise CommandError(
                    f"Bad sale_items discount_amount: "
                    f"{row.get('discount_amount')!r} is negative.")
    _sale_item_links(data)
    for row in data["sale_payments"]:
        _check_ref(sale_ids, row["sale_id"], "sale")
        if row["method"] not in Payment.Method.values:
            raise CommandError(
                f"Bad sale_payments method: {row['method']!r}.")
        if row["status"] not in Payment.Status.values:
            raise CommandError(
                f"Bad sale_payments status: {row['status']!r}.")
        try:
            Decimal(str(row["amount"]))
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(
                f"Bad sale_payments amount: "
                f"{row.get('amount')!r}.") from exc
    for row in data["stock_movements"]:
        _check_appt_ref(
            product_ids, product_ext_ids, row.get("product_id"),
            row.get("product_external_id"), "product")
        if row["kind"] not in StockMovement.Kind.values:
            raise CommandError(
                f"Bad stock_movements kind: {row['kind']!r}.")
        delta = row["quantity_delta"]
        if not isinstance(delta, int) or isinstance(delta, bool):
            raise CommandError(
                f"Bad stock_movements quantity_delta: {delta!r}.")
    for row in data["attendance_records"]:
        _check_appt_ref(
            staff_ids, staff_ext_ids, row.get("staff_member_id"),
            row.get("staff_member_external_id"), "staff_member")
        if row["event_type"] not in AttendanceRecord.EventType.values:
            raise CommandError(
                f"Bad attendance_records event_type: "
                f"{row['event_type']!r}.")
        _checked_datetime(
            row["recorded_at"], f"attendance_records recorded_at "
            f"record id {row.get('id')!r}")
    for row in data["price_changes"]:
        _check_price_ref(price_ids, price_pairs, row)
        # changed_at is the idempotency anchor: required and
        # timezone-explicit (TF-7), like attendance recorded_at.
        _checked_datetime(
            row["changed_at"], f"price_changes changed_at "
            f"record id {row.get('id')!r}")
        for field in ("old_amount", "new_amount"):
            if row.get(field) is not None:
                try:
                    Decimal(str(row[field]))
                except (InvalidOperation, ValueError) as exc:
                    raise CommandError(
                        f"Bad price_changes {field}: "
                        f"{row.get(field)!r}.") from exc
    for row in data["refunds"]:
        _check_ref(sale_ids, row["sale_id"], "sale")
        if row["tender"] not in Payment.Method.values:
            raise CommandError(
                f"Bad refunds tender: {row['tender']!r}.")
        # created_at is the idempotency anchor: required and
        # timezone-explicit (TF-7), like price_changes changed_at.
        _checked_datetime(
            row["created_at"], f"refunds created_at "
            f"record id {row.get('id')!r}")
        try:
            Decimal(str(row["amount"]))
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(
                f"Bad refunds amount: {row.get('amount')!r}."
            ) from exc
    for row in data["breaks"]:
        _check_appt_ref(
            staff_ids, staff_ext_ids, row.get("staff_member_id"),
            row.get("staff_member_external_id"), "staff_member")
        for field in ("start", "end"):
            _checked_datetime(
                row[field], f"breaks {field} "
                f"record id {row.get('id')!r}")
    for row in data["cashups"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        for field in ("period_start", "period_end", "created_at"):
            _checked_datetime(
                row[field], f"cashups {field} "
                f"record id {row.get('id')!r}")
        try:
            Decimal(str(row["total"]))
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(
                f"Bad cashups total: {row.get('total')!r}."
            ) from exc
        tender_totals = row.get("tender_totals", {})
        if not isinstance(tender_totals, dict):
            raise CommandError(
                f"Bad cashups tender_totals: {tender_totals!r} "
                f"is not an object.")
        for key, value in tender_totals.items():
            if key not in Payment.Method.values:
                raise CommandError(
                    f"Bad cashups tender_totals key: {key!r}.")
            if not isinstance(value, str):
                raise CommandError(
                    f"Bad cashups tender_totals value: "
                    f"{key!r}={value!r} is not a string.")
            try:
                Decimal(value)
            except (InvalidOperation, ValueError) as exc:
                raise CommandError(
                    f"Bad cashups tender_totals value: "
                    f"{key!r}={value!r}.") from exc
    for row in data["receipts"]:
        _check_ref(sale_ids, row["sale_id"], "sale")
        _checked_datetime(
            row["issued_at"], f"receipts issued_at "
            f"record id {row.get('id')!r}")
        if row.get("sent_at") is not None:
            _checked_datetime(
                row["sent_at"], f"receipts sent_at "
                f"record id {row.get('id')!r}")
        try:
            Decimal(str(row["total"]))
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(
                f"Bad receipts total: {row.get('total')!r}."
            ) from exc
        for field in ("lines", "tender"):
            if field in row and not isinstance(row[field], list):
                raise CommandError(
                    f"Bad receipts {field}: {row[field]!r} "
                    f"is not a list.")
    for row in data["reminder_sends"]:
        _check_ref(appointment_ids, row["appointment_id"], "appointment")
        _check_ref(client_ids, row["client_id"], "client")
        if row["channel"] not in ReminderSend.Channel.values:
            raise CommandError(
                f"Bad reminder_sends channel: {row['channel']!r}.")
        if ("status" in row
                and row["status"] not in ReminderSend.Status.values):
            raise CommandError(
                f"Bad reminder_sends status: {row['status']!r}.")
        # sent_at is part of the identity: required and
        # timezone-explicit (TF-7), like refunds created_at.
        _checked_datetime(
            row["sent_at"], f"reminder_sends sent_at "
            f"record id {row.get('id')!r}")
    for row in data["campaigns"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        if row["channel"] not in Campaign.Channel.values:
            raise CommandError(
                f"Bad campaigns channel: {row['channel']!r}.")
        if ("status" in row
                and row["status"] not in Campaign.Status.values):
            raise CommandError(
                f"Bad campaigns status: {row['status']!r}.")
        # sent_at must agree with status (Campaign.save guard):
        # a sent campaign requires a timezone-explicit sent_at;
        # a draft must carry none. Checked here so a bad file
        # fails closed in phase 1 with zero writes.
        _status = row.get("status", Campaign.Status.DRAFT)
        if _status == Campaign.Status.SENT:
            _checked_datetime(
                row.get("sent_at"), f"campaigns sent_at "
                f"record id {row.get('id')!r}")
        elif row.get("sent_at") is not None:
            raise CommandError(
                f"Bad campaigns sent_at: {row['sent_at']!r} "
                f"present for a draft campaign "
                f"record id {row.get('id')!r}.")
        # created_at is part of the identity: required and
        # timezone-explicit (TF-7), like reminder_sends sent_at.
        _checked_datetime(
            row["created_at"], f"campaigns created_at "
            f"record id {row.get('id')!r}")
    for row in data["campaign_sends"]:
        _check_ref(campaign_ids, row["campaign_id"], "campaign")
        _check_ref(client_ids, row["client_id"], "client")
        if row["channel"] not in Campaign.Channel.values:
            raise CommandError(
                f"Bad campaign_sends channel: {row['channel']!r}.")
        if ("status" in row
                and row["status"] not in CampaignSend.Status.values):
            raise CommandError(
                f"Bad campaign_sends status: {row['status']!r}.")
        # sent_at is required and timezone-explicit (TF-7),
        # like reminder_sends sent_at.
        _checked_datetime(
            row["sent_at"], f"campaign_sends sent_at "
            f"record id {row.get('id')!r}")
    for row in data["review_requests"]:
        _check_ref(sale_ids, row["sale_id"], "sale")
        _check_ref(client_ids, row["client_id"], "client")
        if row.get("appointment_id") is not None:
            _check_ref(appointment_ids, row["appointment_id"],
                       "appointment")
        if row["channel"] not in ReviewRequest.Channel.values:
            raise CommandError(
                f"Bad review_requests channel: {row['channel']!r}.")
        if ("status" in row
                and row["status"] not in ReviewRequest.Status.values):
            raise CommandError(
                f"Bad review_requests status: {row['status']!r}.")
        if row.get("sent_at") is not None:
            _checked_datetime(
                row["sent_at"], f"review_requests sent_at "
                f"record id {row.get('id')!r}")
        _check_created_at(row, "review_requests")
    for row in data["staff_notifications"]:
        _check_appt_ref(
            staff_ids, staff_ext_ids, row.get("staff_member_id"),
            row.get("staff_member_external_id"), "staff_member")
        _check_appt_ref(
            appointment_ids, appointment_ext_ids,
            row.get("appointment_id"),
            row.get("appointment_external_id"), "appointment")
        # created_at is part of the identity: required and
        # timezone-explicit (TF-7), like campaign_sends sent_at.
        _checked_datetime(
            row["created_at"], f"staff_notifications created_at "
            f"record id {row.get('id')!r}")
        if row.get("seen_at") is not None:
            _checked_datetime(
                row["seen_at"], f"staff_notifications seen_at "
                f"record id {row.get('id')!r}")
    for row in data["packages"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        _check_appt_ref(
            service_ids, service_ext_ids, row.get("service_id"),
            row.get("service_external_id"), "service")
        sessions = row["sessions"]
        if (not isinstance(sessions, int)
                or isinstance(sessions, bool) or sessions < 1):
            raise CommandError(
                f"Bad packages sessions: {sessions!r}.")
        try:
            price = Decimal(str(row["price"]))
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(
                f"Bad packages price: {row.get('price')!r}.") from exc
        if price < 0:
            raise CommandError(
                f"Bad packages price: {row.get('price')!r} is negative.")
    for row in data["client_packages"]:
        _check_appt_ref(
            client_ids, client_ext_ids, row.get("client_id"),
            row.get("client_external_id"), "client")
        _check_ref(package_ids, row["package_id"], "package")
        if row.get("sale_id") is not None:
            _check_ref(sale_ids, row["sale_id"], "sale")
        if row["status"] not in ClientPackage.Status.values:
            raise CommandError(
                f"Bad client_packages status: {row['status']!r}.")
        total = row["sessions_total"]
        if (not isinstance(total, int)
                or isinstance(total, bool) or total < 1):
            raise CommandError(
                f"Bad client_packages sessions_total: {total!r}.")
        # purchased_at is part of the bundle's identity:
        # required and timezone-explicit (TF-7).
        _checked_datetime(
            row["purchased_at"], f"client_packages purchased_at "
            f"record id {row.get('id')!r}")
    for row in data["package_redemptions"]:
        _check_ref(
            client_package_ids, row["client_package_id"],
            "client_package")
        if row.get("sale_id") is not None:
            _check_ref(sale_ids, row["sale_id"], "sale")
        if (row.get("appointment_id") is not None
                or row.get("appointment_external_id")):
            _check_appt_ref(
                appointment_ids, appointment_ext_ids,
                row.get("appointment_id"),
                row.get("appointment_external_id"), "appointment")
        _checked_datetime(
            row["redeemed_at"], f"package_redemptions redeemed_at "
            f"record id {row.get('id')!r}")
    for row in data["membership_templates"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        try:
            price = Decimal(str(row["price"]))
            percent = Decimal(str(row["discount_percent"]))
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(
                f"Bad membership_templates money/percent: "
                f"{row.get('price')!r} / "
                f"{row.get('discount_percent')!r}.") from exc
        if price < 0:
            raise CommandError(
                f"Bad membership_templates price: "
                f"{row.get('price')!r} is negative.")
        if percent < 0 or percent > 100:
            raise CommandError(
                f"Bad membership_templates discount_percent: "
                f"{row.get('discount_percent')!r} is outside 0-100.")
        duration = row["duration_days"]
        if (not isinstance(duration, int)
                or isinstance(duration, bool) or duration < 1):
            raise CommandError(
                f"Bad membership_templates duration_days: "
                f"{duration!r}.")
        service_ids_raw = row.get("service_ids") or []
        service_ext_raw = row.get("service_external_ids") or []
        if (not isinstance(service_ids_raw, list)
                or not isinstance(service_ext_raw, list)
                or len(service_ids_raw) != len(service_ext_raw)):
            raise CommandError(
                f"Bad membership_templates service lists: "
                f"record id {row.get('id')!r} carries mismatched "
                f"service_ids / service_external_ids.")
        for old_id, external_id in zip(
                service_ids_raw, service_ext_raw):
            _check_appt_ref(
                service_ids, service_ext_ids, old_id, external_id,
                "service")
    for row in data["client_memberships"]:
        _check_appt_ref(
            client_ids, client_ext_ids, row.get("client_id"),
            row.get("client_external_id"), "client")
        _check_ref(
            membership_template_ids, row["template_id"],
            "membership_template")
        if row.get("sale_id") is not None:
            _check_ref(sale_ids, row["sale_id"], "sale")
        for field in ("starts_at", "ends_at"):
            _checked_datetime(
                row[field], f"client_memberships {field} "
                f"record id {row.get('id')!r}")
    form_template_ids = {
        row["id"] for row in data["form_templates"]}
    for row in data["form_templates"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        if not isinstance(row.get("fields", []), list):
            raise CommandError(
                f"Bad form_templates fields: record id "
                f"{row.get('id')!r} is not a list.")
    for row in data["form_submissions"]:
        _check_appt_ref(
            client_ids, client_ext_ids, row.get("client_id"),
            row.get("client_external_id"), "client")
        _check_ref(
            form_template_ids, row["template_id"], "form_template")
        _checked_datetime(
            row["submitted_at"], f"form_submissions submitted_at "
            f"record id {row.get('id')!r}")
    for row in data["patch_test_records"]:
        _check_appt_ref(
            client_ids, client_ext_ids, row.get("client_id"),
            row.get("client_external_id"), "client")
        _checked_date(row["performed_on"], "patch_test_records")
        _checked_date(row["expires_on"], "patch_test_records")
    for row in data["standing_series"]:
        _check_appt_ref(
            client_ids, client_ext_ids, row.get("client_id"),
            row.get("client_external_id"), "client")
        _check_appt_ref(
            staff_ids, staff_ext_ids, row.get("staff_member_id"),
            row.get("staff_member_external_id"), "staff_member")
        if row.get("service_id") is not None or \
                row.get("service_external_id"):
            _check_appt_ref(
                service_ids, service_ext_ids, row.get("service_id"),
                row.get("service_external_id"), "service")
        if row["cadence"] not in ("weekly", "fortnightly",
                                  "every_n_weeks"):
            raise CommandError(
                f"Bad standing_series cadence: {row['cadence']!r}.")
        _checked_time(row["start_time"], "standing_series")
        _checked_date(row["start_date"], "standing_series")
        if row.get("end_date") is not None:
            _checked_date(row["end_date"], "standing_series")
    for row in data["noshow_fee_policies"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        for kind in (row["no_show_kind"], row["late_cancel_kind"]):
            if kind not in ("flat", "percent"):
                raise CommandError(
                    f"Bad noshow_fee_policies kind: {kind!r}.")
    for row in data["fee_review_entries"]:
        _check_ref(salon_ids, row["salon_id"], "salon")
        _check_appt_ref(
            client_ids, client_ext_ids, row.get("client_id"),
            row.get("client_external_id"), "client")
        _check_appt_ref(
            appointment_ids, appointment_ext_ids, row.get("appointment_id"),
            row.get("appointment_external_id"), "appointment")
        if row["fee_type"] not in ("no_show", "late_cancel"):
            raise CommandError(
                f"Bad fee_review_entries fee_type: {row['fee_type']!r}.")
        if row["status"] not in ("pending", "approved", "waived", "reduced"):
            raise CommandError(
                f"Bad fee_review_entries status: {row['status']!r}.")
        if row.get("decided_at") is not None:
            _checked_datetime(
                row["decided_at"], "fee_review_entries decided_at")
        if row.get("cancelled_on") is not None:
            _checked_date(row["cancelled_on"], "standing_series")
        for skipped in row.get("skipped_dates") or []:
            _checked_date(skipped, "standing_series")


def _ref(mapping, old_id, what):
    try:
        return mapping[old_id]
    except KeyError:
        raise CommandError(
            f"Dangling reference: {what} id {old_id!r} not in the file."
        ) from None


def _by_external(rows, mapping):
    return {
        _norm_id(row["external_id"]): mapping[_norm_id(row["id"])]
        for row in rows if row.get("external_id")
    }


def _resolve_appt_ref(by_id, by_ext, row, id_field, ext_field, what):
    """Resolve an appointment link: external_id first, id fallback."""
    external_id = _norm_id(row.get(ext_field))
    if external_id and external_id in by_ext:
        return by_ext[external_id]
    return _ref(by_id, _norm_id(row.get(id_field)), what)


def _resolve_price_ref(prices, prices_by_pair, levels, services_by_ext,
                       row):
    """Resolve a PriceChange's price: external identity first.

    The price's own identity is (service, staff_level): try the
    price whose service matches ``service_external_id`` and whose
    level matches ``staff_level_id``; fall back to the file-local
    ``service_price_id`` map, like the other sections' parents.
    """
    external_id = _norm_id(row.get("service_external_id"))
    service = services_by_ext.get(external_id) if external_id else None
    level = levels.get(_norm_id(row.get("staff_level_id")))
    if service is not None and level is not None:
        price = prices_by_pair.get((service.pk, level.pk))
        if price is not None:
            return price
    return _ref(prices, _norm_id(row.get("service_price_id")),
                "service_price")


def _restore_created_at(obj, raw):
    """Best-effort restore of an exported created_at timestamp.

    Absent values skip; present values must already have passed
    phase 1, and are re-checked here so a naive or unparseable
    value can never reach the database even if validation changes.
    """
    if not raw:
        return
    parsed = _checked_datetime(
        raw, f"{type(obj).__name__} 'created_at'")
    if obj.created_at != parsed:
        type(obj).objects.filter(pk=obj.pk).update(created_at=parsed)
        obj.created_at = parsed


def _restore_issued_at(obj, raw):
    """Receipt analogue of ``_restore_created_at`` for issued_at.

    ``_restore_created_at`` only handles a ``created_at``
    attribute, which Receipt does not carry, so this follows the
    same pattern for ``issued_at``: absent skips, present values
    were already phase-1 checked, and the exported instant is
    re-stamped once, at creation only.
    """
    if not raw:
        return
    parsed = _checked_datetime(raw, "Receipt 'issued_at'")
    if obj.issued_at != parsed:
        type(obj).objects.filter(pk=obj.pk).update(issued_at=parsed)
        obj.issued_at = parsed


def _restore_sent_at(obj, raw):
    """ReminderSend analogue of ``_restore_created_at`` for sent_at.

    Same pattern as ``_restore_issued_at``: absent skips, present
    values were already phase-1 checked, and the exported instant
    is re-stamped once, at creation only.
    """
    if not raw:
        return
    parsed = _checked_datetime(raw, "ReminderSend 'sent_at'")
    if obj.sent_at != parsed:
        type(obj).objects.filter(pk=obj.pk).update(sent_at=parsed)
        obj.sent_at = parsed


def _flush_creates(model, batch, bulk_ok):
    """Write a batch of new rows in one multi-row insert.

    The write is base-class ``QuerySet.bulk_create`` — the
    StrictConstraints guard's own ``super()`` write — called
    directly, skipping the guard's per-instance
    ``validate_constraints()``. That skip is caller-validated,
    not casual (the ``import_clients`` pattern): the caller has
    already proven every key in the batch absent from a complete
    preload of the section's stored rows, so the validation's
    per-row SELECTs would only re-ask what the preload already
    answered. On NEDB that per-row read chain — not the write —
    is the throughput wall. Falls back to per-row saves if the
    backend refuses the batch, or up front when the backend
    cannot return the new rows' ids (later sections key off
    them), so such a backend still imports correctly, just
    slower. The savepoint around the attempt lets a refused
    batch roll back cleanly inside ``handle``'s atomic block so
    the fallback can run (on backends without savepoints the
    nested atomic is a pass-through and a refused statement
    poisons nothing).
    """
    if not batch:
        return
    if bulk_ok:
        try:
            with transaction.atomic():
                PlainQuerySet.bulk_create(
                    model.objects.all(), batch, batch_size=200)
            return
        except Exception:
            pass
    for obj in batch:
        obj.save()


class _Partition:
    """One section's preload + in-memory partition state.

    Mirrors the preview twins' planned-state fold: ``by_key``
    maps the section's natural identity to the stored or pending
    instance, and ``states`` maps each instance to the defaults
    last landed for it, so an incoming row is judged new /
    unchanged / changed in memory instead of with a
    select+write per row. New rows collect in ``pending`` and
    are written by :func:`_flush_creates` at the end of the
    section — before any later section resolves them as parents.
    """

    def __init__(self):
        self.by_key = {}
        self.states = {}
        self.pending = []

    def seed(self, key, obj, state):
        if key not in self.by_key:
            self.by_key[key] = obj
            self.states[id(obj)] = state

    def alias(self, key, obj):
        """Register ``obj`` under a second identity key (the
        dual created_at / no-created_at lookups of the sales
        family), without displacing an existing registration."""
        self.by_key.setdefault(key, obj)

    def apply(self, key, obj, defaults, *, update=True):
        """Partition one row; return ``(instance, created)``.

        ``obj`` is the unsaved instance built from the row, used
        only when the row is new. With ``update=False`` (the
        get_or_create sections) an existing row is returned
        untouched, never updated. A changed row keeps the per-row
        write: the defaults are set on the stored instance and
        saved; a row created earlier in this same file and not
        yet flushed just folds the new defaults into the pending
        instance.
        """
        current = self.by_key.get(key)
        if current is None:
            self.by_key[key] = obj
            self.states[id(obj)] = dict(defaults)
            self.pending.append(obj)
            return obj, True
        if update and any(
                self.states[id(current)].get(field) != value
                for field, value in defaults.items()):
            for field, value in defaults.items():
                setattr(current, field, value)
            if current.pk is not None:
                current.save()
            self.states[id(current)].update(defaults)
        return current, False


# Slice-1 preview sections: salon profile/settings plus the
# price-book group. All other sections stay shape-only in dry-run.
PREVIEW_SECTIONS = (
    "salons", "service_categories", "services", "staff_levels",
    "service_prices",
)

# Slice-2 preview sections: clients and the team group.
SLICE2_PREVIEW_SECTIONS = (
    "clients", "client_notes", "staff_members", "staff_services",
)

# Slice-3 preview sections: bookings and the catalog group.
SLICE3_PREVIEW_SECTIONS = (
    "appointments", "appointment_notes", "products",
)

# Slice-4 preview sections: roster, overrides, attendance, breaks.
SLICE4_PREVIEW_SECTIONS = (
    "roster_patterns", "shift_overrides", "attendance_records",
    "breaks",
)

# Slice-5 preview sections: the sales family (checkout app).
SLICE5_PREVIEW_SECTIONS = (
    "sales", "sale_items", "sale_payments", "refunds", "cashups",
    "receipts",
)

# Slice-6 preview sections: stock, price history, messaging logs
# and the staff inbox (the final sections).
SLICE6_PREVIEW_SECTIONS = (
    "stock_movements", "price_changes", "reminder_sends",
    "campaigns", "campaign_sends", "staff_notifications",
)


def _preview_counter(total):
    return {"total": total, "would_create": 0, "would_update": 0,
            "would_unchanged": 0, "would_skip": 0, "skipped_rows": []}


def _preview_tally(preview, planned, key, defaults, row_index):
    """Judge one row against planned state; fold it in (twin rule)."""
    if key is None:
        preview["would_skip"] += 1
        preview["skipped_rows"].append(
            {"row": row_index, "reason": "unresolved_reference"})
        return
    current = planned.get(key)
    if current is None:
        preview["would_create"] += 1
    elif all(current.get(k) == v for k, v in defaults.items()):
        preview["would_unchanged"] += 1
    else:
        preview["would_update"] += 1
    planned[key] = {**current, **defaults} if current else dict(defaults)


def _build_slice1_previews(data):
    """Read-only preview twin for PREVIEW_SECTIONS only.

    Mirrors phase 2's identity rules and defaults for those
    sections against planned state seeded from the database and
    folded in file order (salons, categories, levels, services,
    prices — the writer's order), so in-file repeats and parents
    created earlier in the file are judged as the writer sees
    them. Identities are comparable tuples (names / external ids),
    never DB objects. Reads only: the writer is never entered.
    """
    salon_name = {str(r["id"]): r["name"] for r in data["salons"]}
    cat_key = {str(r["id"]): (salon_name.get(str(r["salon_id"])),
                              r["name"])
               for r in data["service_categories"]}
    level_key = {str(r["id"]): (salon_name.get(str(r["salon_id"])),
                                r["name"])
                 for r in data["staff_levels"]}

    def service_key(row, cat):
        ext = _norm_id(row.get("external_id")) or ""
        return ("ext", ext) if ext else ("cat", cat, row["name"])

    file_svc_key = {str(r["id"]): service_key(
        r, cat_key.get(str(r["category_id"]))) for r in data["services"]}

    previews = {s: _preview_counter(len(data[s]))
                for s in PREVIEW_SECTIONS}

    planned = {s.name: {
        "timezone": s.timezone, "currency": s.currency,
        "payroll_commission_rate": str(s.payroll_commission_rate),
        "payroll_fallback_hourly_rate": str(
            s.payroll_fallback_hourly_rate),
        "turn_rotation_enabled": s.turn_rotation_enabled,
        "tagline": s.tagline, "logo_url": s.logo_url,
        "primary_color": s.primary_color,
        "accent_color": s.accent_color}
        for s in Salon.objects.all()}
    for i, row in enumerate(data["salons"]):
        _preview_tally(previews["salons"], planned, row["name"], {
            "timezone": row.get("timezone", "UTC"),
            "currency": row.get("currency", "USD"),
            "payroll_commission_rate": str(
                row.get("payroll_commission_rate", "0.4300")),
            "payroll_fallback_hourly_rate": str(
                row.get("payroll_fallback_hourly_rate", "15.00")),
            "turn_rotation_enabled": row.get(
                "turn_rotation_enabled", False),
            "tagline": row.get("tagline", ""),
            "logo_url": row.get("logo_url", ""),
            "primary_color": row.get("primary_color", ""),
            "accent_color": row.get("accent_color", "")}, i)

    db_cat = {c.pk: (c.salon.name, c.name)
              for c in ServiceCategory.objects.select_related("salon")}
    planned = {key: {"sort_order": c.sort_order, "active": c.active}
               for c in ServiceCategory.objects.all()
               for key in [db_cat[c.pk]]}
    for i, row in enumerate(data["service_categories"]):
        _preview_tally(previews["service_categories"], planned,
                       cat_key.get(str(row["id"])),
                       {"sort_order": row.get("sort_order", 0),
                        "active": row["active"]}, i)

    planned = {(lv.salon.name, lv.name): {
        "sort_order": lv.sort_order, "active": lv.active}
        for lv in StaffLevel.objects.select_related("salon")}
    for i, row in enumerate(data["staff_levels"]):
        _preview_tally(previews["staff_levels"], planned,
                       level_key.get(str(row["id"])),
                       {"sort_order": row.get("sort_order", 0),
                        "active": row["active"]}, i)

    planned = {}
    for svc in Service.objects.select_related("category__salon"):
        key = service_key(
            {"external_id": svc.external_id, "name": svc.name},
            db_cat.get(svc.category_id))
        planned[key] = {
            "name": svc.name, "category": db_cat.get(svc.category_id),
            "description": svc.description,
            "service_minutes": svc.service_minutes,
            "apply_minutes": svc.apply_minutes,
            "processing_minutes": svc.processing_minutes,
            "finishing_minutes": svc.finishing_minutes,
            "active": svc.active, "payload": svc.payload,
            "requires_patch_test": svc.requires_patch_test}
    for i, row in enumerate(data["services"]):
        defaults = {
            "name": row["name"],
            "category": cat_key.get(str(row["category_id"])),
            "description": row.get("description", ""),
            "service_minutes": row["service_minutes"],
            "apply_minutes": row.get("apply_minutes", 0),
            "processing_minutes": row.get("processing_minutes", 0),
            "finishing_minutes": row.get("finishing_minutes", 0),
            "active": row["active"],
            "requires_patch_test": row.get("requires_patch_test", False)}
        if "payload" in row:
            defaults["payload"] = row["payload"]
        key = file_svc_key.get(str(row["id"]))
        if key and key[0] == "cat" and key[1] is None:
            key = None
        _preview_tally(previews["services"], planned, key, defaults, i)

    db_level = {lv.pk: (lv.salon.name, lv.name) for lv in
                StaffLevel.objects.select_related("salon")}
    db_svc = {}
    for svc in Service.objects.select_related("category__salon"):
        db_svc[svc.pk] = service_key(
            {"external_id": svc.external_id, "name": svc.name},
            db_cat.get(svc.category_id))
    planned = {(db_svc.get(p.service_id), db_level.get(p.staff_level_id)): {
        "amount": p.amount, "is_from": p.is_from,
        "apply_minutes": p.apply_minutes,
        "processing_minutes": p.processing_minutes,
        "finishing_minutes": p.finishing_minutes, "active": p.active}
        for p in ServicePrice.objects.all()}
    for i, row in enumerate(data["service_prices"]):
        svc = file_svc_key.get(str(row["service_id"]))
        lvl = level_key.get(str(row["staff_level_id"]))
        key = (svc, lvl) if svc and lvl else None
        _preview_tally(previews["service_prices"], planned, key, {
            "amount": Decimal(str(row["amount"])),
            "is_from": row["is_from"],
            "apply_minutes": row.get("apply_minutes"),
            "processing_minutes": row.get("processing_minutes"),
            "finishing_minutes": row.get("finishing_minutes"),
            "active": row["active"]}, i)
    return previews


def _build_slice2_previews(data):
    """Read-only preview twin for SLICE2_PREVIEW_SECTIONS only.

    Mirrors phase 2's identity rules and defaults for clients,
    client notes, staff members and staff services against
    planned state seeded from the database and folded in file
    order (the writer's order), so in-file repeats and parents
    created earlier in the file are judged as the writer sees
    them. Identities are comparable tuples, never DB objects.
    Reads only: the writer is never entered.
    """
    salon_name = {str(r["id"]): r["name"] for r in data["salons"]}
    level_key = {str(r["id"]): (salon_name.get(str(r["salon_id"])),
                                r["name"])
                 for r in data["staff_levels"]}
    cat_key = {str(r["id"]): (salon_name.get(str(r["salon_id"])),
                              r["name"])
               for r in data["service_categories"]}

    def client_key(salon, ext, first, last, email, phone):
        ext = _norm_id(ext) or ""
        return ((salon, "ext", ext) if ext else
                (salon, "name", first, last, email, phone))

    def staff_key(salon, ext, display_name):
        ext = _norm_id(ext) or ""
        return ((salon, "ext", ext) if ext else
                (salon, "name", display_name))

    def service_key(row, cat):
        ext = _norm_id(row.get("external_id")) or ""
        return ("ext", ext) if ext else ("cat", cat, row["name"])

    def db_client_key(c):
        return client_key(c.salon.name, c.external_id, c.first_name,
                          c.last_name, c.email, c.phone)

    def db_staff_key(m):
        return staff_key(m.salon.name, m.external_id, m.display_name)

    file_client = {str(r["id"]): client_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["first_name"], r["last_name"], r.get("email", ""),
        r.get("phone", "")) for r in data["clients"]}
    file_staff = {str(r["id"]): staff_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["display_name"]) for r in data["staff_members"]}
    file_svc = {str(r["id"]): service_key(
        r, cat_key.get(str(r["category_id"]))) for r in data["services"]}
    staff_by_ext = {_norm_id(r["external_id"]): file_staff[str(r["id"])]
                    for r in data["staff_members"] if r.get("external_id")}
    svc_by_ext = {_norm_id(r["external_id"]): file_svc[str(r["id"])]
                  for r in data["services"] if r.get("external_id")}

    def resolve(by_id, by_ext, row, id_field, ext_field):
        ext = _norm_id(row.get(ext_field))
        if ext and ext in by_ext:
            return by_ext[ext]
        return by_id.get(str(row.get(id_field)))

    previews = {s: _preview_counter(len(data[s]))
                for s in SLICE2_PREVIEW_SECTIONS}

    planned = {}
    for c in Client.objects.select_related("salon"):
        planned[db_client_key(c)] = {
            "first_name": c.first_name, "last_name": c.last_name,
            "email": c.email, "phone": c.phone,
            "sms_opt_in": c.sms_opt_in, "email_opt_in": c.email_opt_in,
            "active": c.active, "payload": c.payload}
    for i, row in enumerate(data["clients"]):
        defaults = {
            "first_name": row["first_name"],
            "last_name": row["last_name"],
            "email": row.get("email", ""), "phone": row.get("phone", ""),
            "sms_opt_in": row.get("sms_opt_in", False),
            "email_opt_in": row.get("email_opt_in", False),
            "active": row["active"]}
        if "payload" in row:
            defaults["payload"] = row["payload"]
        _preview_tally(previews["clients"], planned,
                       file_client.get(str(row["id"])), defaults, i)

    planned = {(db_client_key(n.client), n.body, n.author_name): {}
               for n in ClientNote.objects.select_related(
                   "client__salon")}
    for i, row in enumerate(data["client_notes"]):
        client = file_client.get(str(row["client_id"]))
        key = ((client, row["body"], row.get("author_name", ""))
               if client is not None else None)
        _preview_tally(previews["client_notes"], planned, key, {}, i)

    planned = {}
    for m in StaffMember.objects.select_related("salon", "staff_level"):
        planned[db_staff_key(m)] = {
            "display_name": m.display_name,
            "staff_level": ((m.staff_level.salon.name, m.staff_level.name)
                            if m.staff_level_id is not None else None),
            "online_bookable": m.online_bookable, "active": m.active,
            "pin": m.pin, "email": m.email,
            "daily_service_goal": str(m.daily_service_goal),
            "payroll_commission_rate": (
                str(m.payroll_commission_rate)
                if m.payroll_commission_rate is not None else None),
            "payroll_fallback_hourly_rate": (
                str(m.payroll_fallback_hourly_rate)
                if m.payroll_fallback_hourly_rate is not None
                else None)}
    for i, row in enumerate(data["staff_members"]):
        _preview_tally(previews["staff_members"], planned,
                       file_staff.get(str(row["id"])), {
                           "display_name": row["display_name"],
                           "staff_level": (
                               level_key.get(str(row["staff_level_id"]))
                               if row.get("staff_level_id") is not None
                               else None),
                           "online_bookable": row["online_bookable"],
                           "active": row["active"],
                           "pin": row.get("pin", ""),
                           "email": row.get("email", ""),
                           "daily_service_goal": str(
                               row.get("daily_service_goal", "300.00")),
                           "payroll_commission_rate": row.get(
                               "payroll_commission_rate"),
                           "payroll_fallback_hourly_rate": row.get(
                               "payroll_fallback_hourly_rate")}, i)

    db_cat = {c.pk: (c.salon.name, c.name)
              for c in ServiceCategory.objects.select_related("salon")}
    planned = {}
    for link in StaffService.objects.select_related(
            "staff_member__salon", "service__category"):
        svc = link.service
        key = (db_staff_key(link.staff_member), service_key(
            {"external_id": svc.external_id, "name": svc.name},
            db_cat.get(svc.category_id)))
        planned[key] = {"enabled": link.enabled}
    for i, row in enumerate(data["staff_services"]):
        member = resolve(file_staff, staff_by_ext, row,
                         "staff_member_id", "staff_member_external_id")
        service = resolve(file_svc, svc_by_ext, row,
                          "service_id", "service_external_id")
        key = ((member, service)
               if member is not None and service is not None else None)
        _preview_tally(previews["staff_services"], planned, key,
                       {"enabled": row["enabled"]}, i)
    return previews


def _build_slice3_previews(data):
    """Read-only preview twin for SLICE3_PREVIEW_SECTIONS only.

    Mirrors phase 2's identity rules and defaults for appointments,
    appointment notes and products against planned state seeded
    from the database and folded in file order (the writer's
    order), so in-file repeats and parents created earlier in the
    file are judged as the writer sees them. Identities are
    comparable tuples, never DB objects. Reads only: the writer
    is never entered.
    """
    salon_name = {str(r["id"]): r["name"] for r in data["salons"]}
    cat_key = {str(r["id"]): (salon_name.get(str(r["salon_id"])),
                              r["name"])
               for r in data["service_categories"]}

    def client_key(salon, ext, first, last, email, phone):
        ext = _norm_id(ext) or ""
        return ((salon, "ext", ext) if ext else
                (salon, "name", first, last, email, phone))

    def staff_key(salon, ext, display_name):
        ext = _norm_id(ext) or ""
        return ((salon, "ext", ext) if ext else
                (salon, "name", display_name))

    def service_key(row, cat):
        ext = _norm_id(row.get("external_id")) or ""
        return ("ext", ext) if ext else ("cat", cat, row["name"])

    def product_key(salon, ext, name, sku, barcode):
        ext = _norm_id(ext) or ""
        return (("ext", ext) if ext else
                (salon, "name", name, sku, barcode))

    def db_client_key(c):
        return client_key(c.salon.name, c.external_id, c.first_name,
                          c.last_name, c.email, c.phone)

    def db_staff_key(m):
        return staff_key(m.salon.name, m.external_id, m.display_name)

    def db_service_key(svc):
        if svc is None:
            return None
        cat = (svc.category.salon.name, svc.category.name)
        return service_key(
            {"external_id": svc.external_id, "name": svc.name}, cat)

    def db_product_key(p):
        return product_key(p.salon.name, p.external_id, p.name,
                           p.sku, p.barcode)

    def appt_key(ext, client, staff, start, end):
        ext = _norm_id(ext) or ""
        return (("ext", ext) if ext else
                ("appt", client, staff, start, end))

    def db_appt_key(a):
        return appt_key(a.external_id, db_client_key(a.client),
                        db_staff_key(a.staff_member), a.start, a.end)

    file_client = {str(r["id"]): client_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["first_name"], r["last_name"], r.get("email", ""),
        r.get("phone", "")) for r in data["clients"]}
    file_staff = {str(r["id"]): staff_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["display_name"]) for r in data["staff_members"]}
    file_svc = {str(r["id"]): service_key(
        r, cat_key.get(str(r["category_id"]))) for r in data["services"]}
    client_by_ext = {_norm_id(r["external_id"]): file_client[str(r["id"])]
                     for r in data["clients"] if r.get("external_id")}
    staff_by_ext = {_norm_id(r["external_id"]): file_staff[str(r["id"])]
                    for r in data["staff_members"]
                    if r.get("external_id")}
    svc_by_ext = {_norm_id(r["external_id"]): file_svc[str(r["id"])]
                  for r in data["services"] if r.get("external_id")}

    def resolve(by_id, by_ext, row, id_field, ext_field):
        ext = _norm_id(row.get(ext_field))
        if ext and ext in by_ext:
            return by_ext[ext]
        return by_id.get(str(row.get(id_field)))

    def file_appt_parts(row):
        client = resolve(file_client, client_by_ext, row,
                         "client_id", "client_external_id")
        staff = resolve(file_staff, staff_by_ext, row,
                        "staff_member_id", "staff_member_external_id")
        if (row.get("service_id") is None
                and not row.get("service_external_id")):
            service, service_ok = None, True
        else:
            service = resolve(file_svc, svc_by_ext, row,
                              "service_id", "service_external_id")
            service_ok = service is not None
        start = _checked_datetime(row["start"], "appointments start")
        end = _checked_datetime(row["end"], "appointments end")
        return client, staff, service, service_ok, start, end

    file_appt = {}
    for r in data["appointments"]:
        client, staff, _svc, _ok, start, end = file_appt_parts(r)
        file_appt[str(r["id"])] = (
            appt_key(r.get("external_id"), client, staff, start, end)
            if client is not None and staff is not None else None)

    previews = {s: _preview_counter(len(data[s]))
                for s in SLICE3_PREVIEW_SECTIONS}

    planned = {}
    for a in Appointment.objects.select_related(
            "client__salon", "staff_member__salon",
            "service__category__salon"):
        planned[db_appt_key(a)] = {
            "client": db_client_key(a.client),
            "staff_member": db_staff_key(a.staff_member),
            "service": db_service_key(a.service),
            "service_name": a.service_name, "start": a.start,
            "end": a.end, "status": a.status, "origin": a.origin,
            "price_override": a.price_override,
            "deposit_due_amount": a.deposit_due_amount,
            "deposit_state": a.deposit_state,
            "recovery_promise": a.recovery_promise,
            "payload": a.payload}
    for i, row in enumerate(data["appointments"]):
        client, staff, service, service_ok, start, end = (
            file_appt_parts(row))
        defaults = {
            "client": client, "staff_member": staff, "service": service,
            "service_name": row.get("service_name", ""),
            "start": start, "end": end,
            "status": row.get("status", Appointment.Status.BOOKED),
            "origin": row.get("origin", Appointment.Origin.UNKNOWN),
            "price_override": (
                Decimal(str(row["price_override"]))
                if row.get("price_override") is not None else None),
            "deposit_due_amount": (
                Decimal(str(row["deposit_due_amount"]))
                if row.get("deposit_due_amount") is not None
                else Decimal("0.00")),
            "deposit_state": row.get(
                "deposit_state", Appointment.DepositState.NONE),
            "recovery_promise": row.get("recovery_promise", "")}
        if "payload" in row:
            defaults["payload"] = row["payload"]
        key = file_appt.get(str(row["id"]))
        if key is None or not service_ok:
            key = None
        _preview_tally(previews["appointments"], planned, key,
                       defaults, i)

    planned = {(db_appt_key(n.appointment), n.body, n.author_name): {}
               for n in AppointmentNote.objects.select_related(
                   "appointment__client__salon",
                   "appointment__staff_member__salon",
                   "appointment__service__category__salon")}
    for i, row in enumerate(data["appointment_notes"]):
        appt = file_appt.get(str(row["appointment_id"]))
        key = ((appt, row["body"], row.get("author_name", ""))
               if appt is not None else None)
        _preview_tally(previews["appointment_notes"], planned, key,
                       {}, i)

    planned = {}
    for p in Product.objects.select_related("salon"):
        planned[db_product_key(p)] = {
            "salon": p.salon.name, "name": p.name, "sku": p.sku,
            "barcode": p.barcode, "price": p.price,
            "cost_price": p.cost_price, "active": p.active,
            "brand_name": p.brand_name,
            "category_name": p.category_name,
            "product_type": p.product_type, "payload": p.payload}
    for i, row in enumerate(data["products"]):
        salon = salon_name.get(str(row["salon_id"]))
        defaults = {
            "salon": salon, "name": row["name"],
            "sku": row.get("sku", ""), "barcode": row.get("barcode", ""),
            "price": Decimal(str(row["price"])),
            "cost_price": (
                Decimal(str(row["cost_price"]))
                if row.get("cost_price") is not None else None),
            "active": row["active"],
            "brand_name": row.get("brand_name", ""),
            "category_name": row.get("category_name", ""),
            "product_type": row.get("product_type", "")}
        if "payload" in row:
            defaults["payload"] = row["payload"]
        key = product_key(salon, row.get("external_id"), row["name"],
                          defaults["sku"], defaults["barcode"])
        if salon is None and not (_norm_id(row.get("external_id")) or ""):
            key = None
        _preview_tally(previews["products"], planned, key, defaults, i)
    return previews


def _build_slice4_previews(data):
    """Read-only preview twin for SLICE4_PREVIEW_SECTIONS only.

    Mirrors phase 2's identity rules and defaults for roster
    patterns, shift overrides, attendance records and breaks
    against planned state seeded from the database and folded
    in file order (the writer's order), so in-file repeats are
    judged as the writer sees them. Identities are comparable
    tuples, never DB objects. Reads only: writer never entered.
    Breaks use ``get_or_create`` (``paid`` is a creation-only
    default), so they tally against empty defaults: an existing
    break is would-unchanged even if ``paid`` differs.
    """
    salon_name = {str(r["id"]): r["name"] for r in data["salons"]}

    def staff_key(salon, ext, display_name):
        ext = _norm_id(ext) or ""
        return ((salon, "ext", ext) if ext else
                (salon, "name", display_name))

    def db_staff_key(m):
        return staff_key(m.salon.name, m.external_id, m.display_name)

    file_staff = {str(r["id"]): staff_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["display_name"]) for r in data["staff_members"]}
    staff_by_ext = {_norm_id(r["external_id"]): file_staff[str(r["id"])]
                    for r in data["staff_members"]
                    if r.get("external_id")}

    def resolve(row):
        ext = _norm_id(row.get("staff_member_external_id"))
        if ext and ext in staff_by_ext:
            return staff_by_ext[ext]
        return file_staff.get(str(row.get("staff_member_id")))

    def shift_time(row, field):
        return (_checked_time(row[field], "shift_overrides")
                if row.get(field) is not None else None)

    previews = {s: _preview_counter(len(data[s]))
                for s in SLICE4_PREVIEW_SECTIONS}

    planned = {(db_staff_key(p.staff_member), p.weekday,
                p.start_time, p.end_time): {"active": p.active}
               for p in RosterPattern.objects.select_related(
                   "staff_member__salon")}
    for i, row in enumerate(data["roster_patterns"]):
        staff = resolve(row)
        key = ((staff, row["weekday"],
                _checked_time(row["start_time"], "roster_patterns"),
                _checked_time(row["end_time"], "roster_patterns"))
               if staff is not None else None)
        _preview_tally(previews["roster_patterns"], planned, key,
                       {"active": row["active"]}, i)

    planned = {(db_staff_key(o.staff_member), o.date): {
        "is_off": o.is_off, "start_time": o.start_time,
        "end_time": o.end_time}
        for o in ShiftOverride.objects.select_related(
            "staff_member__salon")}
    for i, row in enumerate(data["shift_overrides"]):
        staff = resolve(row)
        key = ((staff, _checked_date(row["date"], "shift_overrides"))
               if staff is not None else None)
        _preview_tally(previews["shift_overrides"], planned, key, {
            "is_off": row["is_off"],
            "start_time": shift_time(row, "start_time"),
            "end_time": shift_time(row, "end_time")}, i)

    planned = {(db_staff_key(r.staff_member), r.recorded_at,
                r.event_type): {"note": r.note}
               for r in AttendanceRecord.objects.select_related(
                   "staff_member__salon")}
    for i, row in enumerate(data["attendance_records"]):
        staff = resolve(row)
        key = ((staff, _checked_datetime(
            row["recorded_at"], "attendance_records recorded_at"),
            row["event_type"]) if staff is not None else None)
        _preview_tally(previews["attendance_records"], planned, key,
                       {"note": row.get("note", "")}, i)

    planned = {(db_staff_key(b.staff_member), b.start, b.end): {}
               for b in Break.objects.select_related(
                   "staff_member__salon")}
    for i, row in enumerate(data["breaks"]):
        staff = resolve(row)
        key = ((staff, _checked_datetime(row["start"], "breaks start"),
                _checked_datetime(row["end"], "breaks end"))
               if staff is not None else None)
        _preview_tally(previews["breaks"], planned, key, {}, i)
    return previews


def _build_slice5_previews(data):
    """Read-only preview twin for SLICE5_PREVIEW_SECTIONS only.

    Mirrors phase 2's identity rules and defaults for the sales
    family against planned state seeded from the database and
    folded in file order (the writer's order). Identities are
    comparable tuples, never DB objects. Reads only.

    Sales and payments each have two writer lookups: with
    ``created_at`` it anchors the lookup, without it the
    remaining lookup fields do (payments then carry empty
    defaults, so amount/status are identity, never updated).
    Planned sales/payments are seeded under BOTH lookup keys
    and each fold syncs the alias key. A sale's planned entity
    (its DB pk, or a fresh negative id for a file-only sale)
    keys every child section, mirroring the writer's file-local
    ``sale_id`` map. Refunds, cashups and receipts are
    ``get_or_create`` — creation-only defaults, tallied against
    empty defaults: existing rows are would-unchanged.
    """
    salon_name = {str(r["id"]): r["name"] for r in data["salons"]}
    cat_key = {str(r["id"]): (salon_name.get(str(r["salon_id"])),
                              r["name"])
               for r in data["service_categories"]}

    def client_key(salon, ext, first, last, email, phone):
        ext = _norm_id(ext) or ""
        return ((salon, "ext", ext) if ext else
                (salon, "name", first, last, email, phone))

    def service_key(row, cat):
        ext = _norm_id(row.get("external_id")) or ""
        return ("ext", ext) if ext else ("cat", cat, row["name"])

    def product_key(salon, ext, name, sku, barcode):
        ext = _norm_id(ext) or ""
        return (("ext", ext) if ext else
                (salon, "name", name, sku, barcode))

    def db_client_key(c):
        return client_key(c.salon.name, c.external_id, c.first_name,
                          c.last_name, c.email, c.phone)

    def db_service_key(svc):
        if svc is None:
            return None
        cat = (svc.category.salon.name, svc.category.name)
        return service_key(
            {"external_id": svc.external_id, "name": svc.name}, cat)

    def db_product_key(p):
        if p is None:
            return None
        return product_key(p.salon.name, p.external_id, p.name,
                           p.sku, p.barcode)

    file_client = {str(r["id"]): client_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["first_name"], r["last_name"], r.get("email", ""),
        r.get("phone", "")) for r in data["clients"]}
    file_svc = {str(r["id"]): service_key(
        r, cat_key.get(str(r["category_id"]))) for r in data["services"]}
    file_product = {str(r["id"]): product_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["name"], r.get("sku", ""), r.get("barcode", ""))
        for r in data["products"]}
    client_by_ext = {_norm_id(r["external_id"]): file_client[str(r["id"])]
                     for r in data["clients"] if r.get("external_id")}
    svc_by_ext = {_norm_id(r["external_id"]): file_svc[str(r["id"])]
                  for r in data["services"] if r.get("external_id")}
    product_by_ext = {
        _norm_id(r["external_id"]): file_product[str(r["id"])]
        for r in data["products"] if r.get("external_id")}

    def resolve(by_id, by_ext, row, id_field, ext_field):
        ext = _norm_id(row.get(ext_field))
        if ext and ext in by_ext:
            return by_ext[ext]
        return by_id.get(str(row.get(id_field)))

    def opt_dt(row, field, label):
        return (_checked_datetime(row[field], label)
                if row.get(field) is not None else None)

    def sale_keys(salon, client, created, status, completed, voided):
        return (("c", salon, client, created, completed, voided),
                ("n", salon, client, status, completed, voided))

    def sale_defaults(row, completed, voided):
        return {
            "status": row["status"],
            "discount_amount": (
                Decimal(str(row["discount_amount"]))
                if row.get("discount_amount") is not None
                else Decimal("0.00")),
            "tip_amount": (
                Decimal(str(row["tip_amount"]))
                if row.get("tip_amount") is not None
                else Decimal("0.00")),
            "completed_at": completed, "voided_at": voided,
            "void_reason": row.get("void_reason", "")}

    previews = {s: _preview_counter(len(data[s]))
                for s in SLICE5_PREVIEW_SECTIONS}

    planned = {}
    sale_index = {}
    for s in Sale.objects.select_related("salon", "client__salon"):
        client = db_client_key(s.client) if s.client_id else None
        key_c, key_n = sale_keys(s.salon.name, client, s.created_at,
                                 s.status, s.completed_at, s.voided_at)
        planned[key_c] = planned[key_n] = {
            "status": s.status, "discount_amount": s.discount_amount,
            "completed_at": s.completed_at, "voided_at": s.voided_at,
            "void_reason": s.void_reason, "_created": s.created_at}
        sale_index[key_c] = sale_index[key_n] = s.pk
    file_sale = {}
    next_entity = 0
    for i, row in enumerate(data["sales"]):
        salon = salon_name.get(str(row["salon_id"]))
        if (row.get("client_id") is None
                and not row.get("client_external_id")):
            client = None
        else:
            client = resolve(file_client, client_by_ext, row,
                             "client_id", "client_external_id")
        created = opt_dt(row, "created_at", "sales created_at")
        completed = opt_dt(row, "completed_at", "sales completed_at")
        voided = opt_dt(row, "voided_at", "sales voided_at")
        defaults = sale_defaults(row, completed, voided)
        key_c, key_n = sale_keys(salon, client, created,
                                 row["status"], completed, voided)
        key = key_c if created is not None else key_n
        if salon is None or (client is None and (
                row.get("client_id") is not None
                or row.get("client_external_id"))):
            key = None
        _preview_tally(previews["sales"], planned, key, defaults, i)
        if key is None:
            continue
        planned[key_n if key == key_c else key_c] = planned[key]
        entity = sale_index.get(key)
        if entity is None:
            next_entity -= 1
            entity = next_entity
        sale_index[key_c] = sale_index[key_n] = entity
        file_sale[str(row["id"])] = entity

    planned = {}
    line_links = _sale_item_links(data)

    def performer_key(salon, external, name):
        return (salon, "ext", external) if external else (salon, "name", name)

    file_staff = {row["id"]: performer_key(salon_name[str(row["salon_id"])],
                                          row.get("external_id"), row["display_name"])
                  for row in data["staff_members"]}
    staff_by_ext = {r["external_id"]: file_staff[r["id"]] for r in data["staff_members"]
                    if r.get("external_id")}
    file_appt = {}
    for r in data["appointments"]:
        file_appt[r["id"]] = r.get("external_id") or (
            resolve(file_client, client_by_ext, r, "client_id", "client_external_id"),
            resolve(file_staff, staff_by_ext, r, "staff_member_id", "staff_member_external_id"),
            _checked_datetime(r["start"], "appointments start"),
            _checked_datetime(r["end"], "appointments end"))
    for it in SaleItem.objects.prefetch_related(
            "service__category__salon", "product__salon", "performed_by__salon",
            "appointment__client__salon", "appointment__staff_member__salon"):
        appt = it.appointment
        visit = None
        if appt:
            member = appt.staff_member
            visit = appt.external_id or (
                db_client_key(appt.client),
                performer_key(member.salon.name, member.external_id, member.display_name),
                appt.start, appt.end)
        staff = it.performed_by
        performer = (performer_key(staff.salon.name, staff.external_id, staff.display_name)
                     if staff else None)
        planned[(it.sale_id, it.kind, db_service_key(it.service),
                 db_product_key(it.product), it.description, performer, visit)] = {
            "quantity": it.quantity, "unit_price": it.unit_price,
            "discount_amount": it.discount_amount,
            "performed_by_id": performer, "appointment_id": visit}
    incoming = []
    for row, (staff_id, appt_id) in zip(data["sale_items"], line_links):
        sale = file_sale.get(str(row["sale_id"]))
        if (row.get("service_id") is not None
                or row.get("service_external_id")):
            service = resolve(file_svc, svc_by_ext, row,
                              "service_id", "service_external_id")
            service_ok = service is not None
        else:
            service, service_ok = None, True
        if (row.get("product_id") is not None
                or row.get("product_external_id")):
            product = resolve(file_product, product_by_ext, row,
                              "product_id", "product_external_id")
            product_ok = product is not None
        else:
            product, product_ok = None, True
        key = ((sale, row["kind"], service, product, row.get("description", ""),
                file_staff.get(staff_id), file_appt.get(appt_id))
               if sale is not None and service_ok and product_ok
               else None)
        incoming.append((key, row, {
            "quantity": row.get("quantity", 1),
            "unit_price": Decimal(str(row["unit_price"])),
            "discount_amount": (
                Decimal(str(row["discount_amount"]))
                if row.get("discount_amount") is not None
                else Decimal("0.00"))}))
    for i, (key, defaults) in enumerate(_match_sale_lines(planned, incoming)):
        _preview_tally(previews["sale_items"], planned, key, defaults, i)

    planned = {}
    for p in Payment.objects.all():
        key_c = ("c", p.sale_id, p.method, p.created_at)
        key_n = ("n", p.sale_id, p.method, p.amount, p.status)
        planned[key_c] = planned[key_n] = {
            "amount": p.amount, "status": p.status,
            "_created": p.created_at}
    for i, row in enumerate(data["sale_payments"]):
        sale = file_sale.get(str(row["sale_id"]))
        created = opt_dt(row, "created_at",
                         "sale_payments created_at")
        amount = Decimal(str(row["amount"]))
        key_c = ("c", sale, row["method"], created)
        key_n = ("n", sale, row["method"], amount, row["status"])
        if created is not None:
            key, defaults = key_c, {"amount": amount,
                                    "status": row["status"]}
        else:
            key, defaults = key_n, {}
        if sale is None:
            key = None
        _preview_tally(previews["sale_payments"], planned, key,
                       defaults, i)
        if key is not None:
            planned[key_n if key == key_c else key_c] = planned[key]

    planned = {(r.sale_id, r.amount, r.reason, r.tender,
                r.created_at): {}
               for r in Refund.objects.all()}
    for i, row in enumerate(data["refunds"]):
        sale = file_sale.get(str(row["sale_id"]))
        key = ((sale, Decimal(str(row["amount"])),
                row.get("reason", ""), row["tender"],
                _checked_datetime(row["created_at"],
                                  "refunds created_at"))
               if sale is not None else None)
        _preview_tally(previews["refunds"], planned, key, {}, i)

    planned = {(c.salon.name, c.period_start, c.period_end,
                c.created_at): {}
               for c in Cashup.objects.select_related("salon")}
    for i, row in enumerate(data["cashups"]):
        salon = salon_name.get(str(row["salon_id"]))
        key = ((salon, _checked_datetime(
            row["period_start"], "cashups period_start"),
            _checked_datetime(row["period_end"], "cashups period_end"),
            _checked_datetime(row["created_at"], "cashups created_at"))
            if salon is not None else None)
        _preview_tally(previews["cashups"], planned, key, {}, i)

    planned = {(r.sale_id,): {} for r in Receipt.objects.all()}
    for i, row in enumerate(data["receipts"]):
        sale = file_sale.get(str(row["sale_id"]))
        key = (sale,) if sale is not None else None
        _preview_tally(previews["receipts"], planned, key, {}, i)
    return previews


def _build_slice6_previews(data):
    """Read-only preview twin for SLICE6_PREVIEW_SECTIONS only.

    Mirrors phase 2's identity rules against planned state
    seeded from the database and folded in file order (the
    writer's order). Identities are comparable tuples, never
    DB objects. Reads only. Stock movements mirror payments:
    seeded under both lookup keys, folds sync the alias, and
    empty defaults mean existing rows are would-unchanged.
    Price changes, reminder sends and campaign sends are
    ``get_or_create`` (empty-default tallies). A campaign's
    planned entity (DB pk, or a fresh negative id) keys
    campaign sends, like the writer's file-local map.
    Campaigns and staff notifications are ``update_or_create``.
    """
    salon_name = {str(r["id"]): r["name"] for r in data["salons"]}
    cat_key = {str(r["id"]): (salon_name.get(str(r["salon_id"])),
                              r["name"])
               for r in data["service_categories"]}
    level_key = {str(r["id"]): (salon_name.get(str(r["salon_id"])),
                                r["name"])
                 for r in data["staff_levels"]}

    def client_key(salon, ext, first, last, email, phone):
        ext = _norm_id(ext) or ""
        return ((salon, "ext", ext) if ext else
                (salon, "name", first, last, email, phone))

    def staff_key(salon, ext, display_name):
        ext = _norm_id(ext) or ""
        return ((salon, "ext", ext) if ext else
                (salon, "name", display_name))

    def service_key(row, cat):
        ext = _norm_id(row.get("external_id")) or ""
        return ("ext", ext) if ext else ("cat", cat, row["name"])

    def product_key(salon, ext, name, sku, barcode):
        ext = _norm_id(ext) or ""
        return (("ext", ext) if ext else
                (salon, "name", name, sku, barcode))

    def appt_key(ext, client, staff, start, end):
        ext = _norm_id(ext) or ""
        return (("ext", ext) if ext else
                ("appt", client, staff, start, end))

    def db_client_key(c):
        return client_key(c.salon.name, c.external_id, c.first_name,
                          c.last_name, c.email, c.phone)

    def db_staff_key(m):
        return staff_key(m.salon.name, m.external_id, m.display_name)

    def db_service_key(svc):
        if svc is None:
            return None
        cat = (svc.category.salon.name, svc.category.name)
        return service_key(
            {"external_id": svc.external_id, "name": svc.name}, cat)

    def db_product_key(p):
        return product_key(p.salon.name, p.external_id, p.name,
                           p.sku, p.barcode)

    def db_appt_key(a):
        return appt_key(a.external_id, db_client_key(a.client),
                        db_staff_key(a.staff_member), a.start, a.end)

    file_client = {str(r["id"]): client_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["first_name"], r["last_name"], r.get("email", ""),
        r.get("phone", "")) for r in data["clients"]}
    file_staff = {str(r["id"]): staff_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["display_name"]) for r in data["staff_members"]}
    file_svc = {str(r["id"]): service_key(
        r, cat_key.get(str(r["category_id"]))) for r in data["services"]}
    file_product = {str(r["id"]): product_key(
        salon_name.get(str(r["salon_id"])), r.get("external_id"),
        r["name"], r.get("sku", ""), r.get("barcode", ""))
        for r in data["products"]}
    file_price = {str(r["id"]): (
        file_svc.get(str(r["service_id"])),
        level_key.get(str(r["staff_level_id"])))
        for r in data["service_prices"] if r.get("id") is not None}
    file_price_pairs = set(file_price.values())
    client_by_ext = {_norm_id(r["external_id"]): file_client[str(r["id"])]
                     for r in data["clients"] if r.get("external_id")}
    staff_by_ext = {_norm_id(r["external_id"]): file_staff[str(r["id"])]
                    for r in data["staff_members"]
                    if r.get("external_id")}
    svc_by_ext = {_norm_id(r["external_id"]): file_svc[str(r["id"])]
                  for r in data["services"] if r.get("external_id")}
    product_by_ext = {
        _norm_id(r["external_id"]): file_product[str(r["id"])]
        for r in data["products"] if r.get("external_id")}

    def resolve(by_id, by_ext, row, id_field, ext_field):
        ext = _norm_id(row.get(ext_field))
        if ext and ext in by_ext:
            return by_ext[ext]
        return by_id.get(str(row.get(id_field)))

    file_appt = {}
    for r in data["appointments"]:
        client = resolve(file_client, client_by_ext, r,
                         "client_id", "client_external_id")
        staff = resolve(file_staff, staff_by_ext, r,
                        "staff_member_id", "staff_member_external_id")
        file_appt[str(r["id"])] = (
            appt_key(r.get("external_id"), client, staff,
                     _checked_datetime(r["start"], "appointments start"),
                     _checked_datetime(r["end"], "appointments end"))
            if client is not None and staff is not None else None)
    appt_by_ext = {_norm_id(r["external_id"]): file_appt[str(r["id"])]
                   for r in data["appointments"]
                   if r.get("external_id")}

    def opt_dt(row, field, label):
        return (_checked_datetime(row[field], label)
                if row.get(field) is not None else None)

    previews = {s: _preview_counter(len(data[s]))
                for s in SLICE6_PREVIEW_SECTIONS}

    planned = {}
    for m in StockMovement.objects.select_related("product__salon"):
        key_c = ("c", db_product_key(m.product), m.kind,
                 m.quantity_delta, m.note, m.created_at)
        key_n = ("n", db_product_key(m.product), m.kind,
                 m.quantity_delta, m.note)
        planned[key_c] = planned[key_n] = {}
    for i, row in enumerate(data["stock_movements"]):
        product = resolve(file_product, product_by_ext, row,
                          "product_id", "product_external_id")
        created = (_checked_datetime(
            row["created_at"], "stock_movements created_at")
            if row.get("created_at") else None)
        key_c = ("c", product, row["kind"], row["quantity_delta"],
                 row.get("note", ""), created)
        key_n = ("n", product, row["kind"], row["quantity_delta"],
                 row.get("note", ""))
        key = key_c if created is not None else key_n
        if product is None:
            key = None
        _preview_tally(previews["stock_movements"], planned, key,
                       {}, i)
        if key is not None:
            planned[key_n if key == key_c else key_c] = planned[key]

    db_price = {p.pk: (db_service_key(p.service), (
        p.staff_level.salon.name, p.staff_level.name))
        for p in ServicePrice.objects.select_related(
            "service__category__salon", "staff_level__salon")}
    planned = {(db_price.get(pc.service_price_id), pc.changed_at,
                pc.old_amount, pc.new_amount, pc.changed_by,
                pc.note): {}
               for pc in PriceChange.objects.all()}
    for i, row in enumerate(data["price_changes"]):
        ext = _norm_id(row.get("service_external_id"))
        svc = svc_by_ext.get(ext) if ext else None
        lvl = level_key.get(str(row.get("staff_level_id")))
        if (svc is not None and lvl is not None
                and (svc, lvl) in file_price_pairs):
            price = (svc, lvl)
        else:
            price = file_price.get(str(row.get("service_price_id")))
        key = ((price, _checked_datetime(
            row["changed_at"], "price_changes changed_at"),
            Decimal(str(row["old_amount"]))
            if row.get("old_amount") is not None else None,
            Decimal(str(row["new_amount"])),
            row.get("changed_by", ""), row.get("note", ""))
            if price is not None else None)
        _preview_tally(previews["price_changes"], planned, key, {}, i)

    planned = {(db_appt_key(s.appointment), db_client_key(s.client),
                s.channel, s.sent_at): {}
               for s in ReminderSend.objects.select_related(
                   "appointment__client__salon",
                   "appointment__staff_member__salon",
                   "appointment__service__category__salon",
                   "client__salon")}
    for i, row in enumerate(data["reminder_sends"]):
        appt = file_appt.get(str(row["appointment_id"]))
        client = file_client.get(str(row["client_id"]))
        key = ((appt, client, row["channel"], _checked_datetime(
            row["sent_at"], "reminder_sends sent_at"))
            if appt is not None and client is not None else None)
        _preview_tally(previews["reminder_sends"], planned, key,
                       {}, i)

    planned = {}
    campaign_index = {}
    for c in Campaign.objects.select_related("salon"):
        key = (c.salon.name, c.name, c.channel, c.created_at)
        planned[key] = {"subject": c.subject, "body": c.body,
                        "status": c.status, "sent_at": c.sent_at}
        campaign_index[key] = c.pk
    file_campaign = {}
    next_entity = 0
    for i, row in enumerate(data["campaigns"]):
        salon = salon_name.get(str(row["salon_id"]))
        created = _checked_datetime(row["created_at"],
                                    "campaigns created_at")
        key = ((salon, row["name"], row["channel"], created)
               if salon is not None else None)
        _preview_tally(previews["campaigns"], planned, key, {
            "subject": row.get("subject", ""),
            "body": row.get("body", ""),
            "status": row.get("status", Campaign.Status.DRAFT),
            "sent_at": opt_dt(row, "sent_at", "campaigns sent_at")}, i)
        if key is None:
            continue
        entity = campaign_index.get(key)
        if entity is None:
            next_entity -= 1
            entity = next_entity
        campaign_index[key] = entity
        file_campaign[str(row["id"])] = entity

    planned = {(s.campaign_id, db_client_key(s.client)): {}
               for s in CampaignSend.objects.select_related(
                   "client__salon")}
    for i, row in enumerate(data["campaign_sends"]):
        campaign = file_campaign.get(str(row["campaign_id"]))
        client = file_client.get(str(row["client_id"]))
        key = ((campaign, client)
               if campaign is not None and client is not None
               else None)
        _preview_tally(previews["campaign_sends"], planned, key,
                       {}, i)

    planned = {(db_staff_key(n.staff_member), db_appt_key(n.appointment),
                n.kind, n.created_at): {"seen_at": n.seen_at}
               for n in StaffNotification.objects.select_related(
                   "staff_member__salon",
                   "appointment__client__salon",
                   "appointment__staff_member__salon",
                   "appointment__service__category__salon")}
    for i, row in enumerate(data["staff_notifications"]):
        staff = resolve(file_staff, staff_by_ext, row,
                        "staff_member_id", "staff_member_external_id")
        appt = resolve(file_appt, appt_by_ext, row,
                       "appointment_id", "appointment_external_id")
        key = ((staff, appt, row["kind"], _checked_datetime(
            row["created_at"], "staff_notifications created_at"))
            if staff is not None and appt is not None else None)
        _preview_tally(previews["staff_notifications"], planned, key, {
            "seen_at": opt_dt(row, "seen_at",
                               "staff_notifications seen_at")}, i)
    return previews


class Command(BaseCommand):
    help = "Import salon core data from an export_salon_data JSON file."

    def add_arguments(self, parser):
        parser.add_argument("path", help="Path of the export JSON file to load.")
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Print a per-section JSON dry-run report "
                 "(saloncore.dry_run) for the source file — with "
                 "read-only import_preview counts on the slice-1 "
                 "salon/price-book, slice-2 client/team, "
                 "slice-3 bookings/catalog, slice-4 "
                 "roster/attendance, slice-5 sales-family and "
                 "slice-6 final sections — and write nothing.")

    @transaction.atomic
    def handle(self, *args, **options):
        data = _load(options["path"])
        # Phase 1: validate everything before writing anything.
        _validate(data)

        if options.get("dry_run"):
            # Zero writes: report per section and return before
            # phase 2. Mapped keys per section are KNOWN_KEYS —
            # every key this importer consumes in that section.
            record_sets = {
                section: (data[section], KNOWN_KEYS[section])
                for section in SECTIONS if section in data
            }
            reports = build_dry_run_reports(record_sets)
            # Slices 1–6: preview counts attach to every
            # section's report.
            previews = _build_slice1_previews(data)
            previews.update(_build_slice2_previews(data))
            previews.update(_build_slice3_previews(data))
            previews.update(_build_slice4_previews(data))
            previews.update(_build_slice5_previews(data))
            previews.update(_build_slice6_previews(data))
            for section, preview in previews.items():
                reports[section]["import_preview"] = preview
            self.stdout.write(json.dumps(reports, sort_keys=True))
            return

        # Phase 2: write (all references/required data already proven).
        #
        # The write follows the import_clients pattern: each
        # section preloads its stored rows once into a _Partition,
        # judges every file row against it in memory, writes new
        # rows in one bulk batch at the end of the section, and
        # keeps the per-row write only for changed rows (the
        # get_or_create sections never update, exactly as before).
        # The created_at re-stamps keep their per-row calls — the
        # helpers issue no query when the stored value already
        # matches — except on just-created rows, whose stamp is
        # applied right after the section's flush (a pending row
        # has no pk to stamp) with the same helpers.
        bulk_ok = connection.features.can_return_rows_from_bulk_insert

        def tick(seen, total, noun):
            if total >= 1000 and seen % 500 == 0:
                self.stdout.write(
                    f"  ... {seen} / {total} {noun} processed")

        salon_part = _Partition()
        for salon in Salon.objects.all():
            salon_part.seed(salon.name, salon, {
                "timezone": salon.timezone, "currency": salon.currency,
                "payroll_commission_rate": str(
                    salon.payroll_commission_rate),
                "payroll_fallback_hourly_rate": str(
                    salon.payroll_fallback_hourly_rate),
                "turn_rotation_enabled": salon.turn_rotation_enabled,
                "tagline": salon.tagline, "logo_url": salon.logo_url,
                "primary_color": salon.primary_color,
                "accent_color": salon.accent_color})
        salons = {}
        restores = []
        total = len(data["salons"])
        for seen, row in enumerate(data["salons"], 1):
            tick(seen, total, "salons")
            defaults = {
                "timezone": row.get("timezone", "UTC"),
                "currency": row.get("currency", "USD"),
                "payroll_commission_rate": row.get(
                    "payroll_commission_rate", "0.4300"),
                "payroll_fallback_hourly_rate": row.get(
                    "payroll_fallback_hourly_rate", "15.00"),
                "turn_rotation_enabled": row.get(
                    "turn_rotation_enabled", False),
                "tagline": row.get("tagline", ""),
                "logo_url": row.get("logo_url", ""),
                "primary_color": row.get("primary_color", ""),
                "accent_color": row.get("accent_color", ""),
            }
            obj, created = salon_part.apply(
                row["name"], Salon(name=row["name"], **defaults),
                defaults)
            if created:
                restores.append((obj, row.get("created_at")))
            else:
                _restore_created_at(obj, row.get("created_at"))
            salons[row["id"]] = obj
        _flush_creates(Salon, salon_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        cat_part = _Partition()
        for category in ServiceCategory.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            cat_part.seed((category.salon_id, category.name), category, {
                "sort_order": category.sort_order,
                "active": category.active})
        categories = {}
        total = len(data["service_categories"])
        for seen, row in enumerate(data["service_categories"], 1):
            tick(seen, total, "service_categories")
            salon = _ref(salons, row["salon_id"], "salon")
            defaults = {
                "sort_order": row.get("sort_order", 0),
                "active": row["active"],
            }
            obj, _created = cat_part.apply(
                (salon.pk, row["name"]),
                ServiceCategory(salon=salon, name=row["name"], **defaults),
                defaults)
            categories[row["id"]] = obj
        _flush_creates(ServiceCategory, cat_part.pending, bulk_ok)

        level_part = _Partition()
        for level in StaffLevel.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            level_part.seed((level.salon_id, level.name), level, {
                "sort_order": level.sort_order, "active": level.active})
        levels = {}
        total = len(data["staff_levels"])
        for seen, row in enumerate(data["staff_levels"], 1):
            tick(seen, total, "staff_levels")
            salon = _ref(salons, row["salon_id"], "salon")
            defaults = {
                "sort_order": row.get("sort_order", 0),
                "active": row["active"],
            }
            obj, _created = level_part.apply(
                (salon.pk, row["name"]),
                StaffLevel(salon=salon, name=row["name"], **defaults),
                defaults)
            levels[row["id"]] = obj
        _flush_creates(StaffLevel, level_part.pending, bulk_ok)

        svc_part = _Partition()
        for svc in Service.objects.filter(
                Q(external_id__gt="")
                | Q(category_id__in=[c.pk for c in categories.values()])
                ).select_related("category"):
            state = {
                "name": svc.name, "category": svc.category,
                "description": svc.description,
                "service_minutes": svc.service_minutes,
                "apply_minutes": svc.apply_minutes,
                "processing_minutes": svc.processing_minutes,
                "finishing_minutes": svc.finishing_minutes,
                "active": svc.active, "payload": svc.payload,
                "requires_patch_test": svc.requires_patch_test}
            if svc.external_id:
                svc_part.seed(("ext", svc.external_id), svc, state)
            svc_part.seed(("cat", svc.category_id, svc.name), svc, state)
        services = {}
        total = len(data["services"])
        for seen, row in enumerate(data["services"], 1):
            tick(seen, total, "services")
            defaults = {
                "name": row["name"],
                "category": _ref(categories, row["category_id"], "category"),
                "description": row.get("description", ""),
                "service_minutes": row["service_minutes"],
                "apply_minutes": row.get("apply_minutes", 0),
                "processing_minutes": row.get("processing_minutes", 0),
                "finishing_minutes": row.get("finishing_minutes", 0),
                "active": row["active"],
                "requires_patch_test": row.get("requires_patch_test", False),
            }
            if "payload" in row:
                defaults["payload"] = row["payload"]
            external_id = _norm_id(row.get("external_id")) or ""
            if external_id:
                obj, _created = svc_part.apply(
                    ("ext", external_id),
                    Service(external_id=external_id, **defaults), defaults)
            else:
                obj, _created = svc_part.apply(
                    ("cat", defaults["category"].pk, row["name"]),
                    Service(**defaults), defaults)
            svc_part.alias(
                ("cat", defaults["category"].pk, row["name"]), obj)
            if external_id:
                svc_part.alias(("ext", external_id), obj)
            services[row["id"]] = obj
        _flush_creates(Service, svc_part.pending, bulk_ok)

        price_part = _Partition()
        for price in ServicePrice.objects.filter(
                service_id__in=[s.pk for s in services.values()]):
            price_part.seed(
                (price.service_id, price.staff_level_id), price, {
                    "amount": price.amount, "is_from": price.is_from,
                    "apply_minutes": price.apply_minutes,
                    "processing_minutes": price.processing_minutes,
                    "finishing_minutes": price.finishing_minutes,
                    "active": price.active})
        prices = {}
        prices_by_pair = {}
        total = len(data["service_prices"])
        for seen, row in enumerate(data["service_prices"], 1):
            tick(seen, total, "service_prices")
            try:
                amount = Decimal(str(row["amount"]))
            except (InvalidOperation, ValueError, KeyError) as exc:
                raise CommandError(
                    f"Bad service_prices amount: {row.get('amount')!r}."
                ) from exc
            service = _ref(services, row["service_id"], "service")
            level = _ref(levels, row["staff_level_id"], "staff_level")
            defaults = {
                "amount": amount,
                "is_from": row["is_from"],
                "apply_minutes": row.get("apply_minutes"),
                "processing_minutes": row.get("processing_minutes"),
                "finishing_minutes": row.get("finishing_minutes"),
                "active": row["active"],
            }
            price_obj, _created = price_part.apply(
                (service.pk, level.pk),
                ServicePrice(service=service, staff_level=level,
                             **defaults),
                defaults)
            if row.get("id") is not None:
                prices[row["id"]] = price_obj
            prices_by_pair[
                (price_obj.service_id, price_obj.staff_level_id)
            ] = price_obj
        _flush_creates(ServicePrice, price_part.pending, bulk_ok)

        location_part = _Partition()
        for loc in Location.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            location_part.seed(
                (loc.salon_id, loc.name), loc, {
                    "address_line1": loc.address_line1,
                    "address_line2": loc.address_line2,
                    "city": loc.city, "region": loc.region,
                    "postal_code": loc.postal_code,
                    "phone": loc.phone, "timezone": loc.timezone,
                    "is_active": loc.is_active})
        locations = {}
        total = len(data["locations"])
        for seen, row in enumerate(data["locations"], 1):
            tick(seen, total, "locations")
            salon = _ref(salons, row["salon_id"], "salon")
            defaults = {
                "address_line1": row.get("address_line1", ""),
                "address_line2": row.get("address_line2", ""),
                "city": row.get("city", ""),
                "region": row.get("region", ""),
                "postal_code": row.get("postal_code", ""),
                "phone": row.get("phone", ""),
                "timezone": row.get("timezone", "UTC"),
                "is_active": row["is_active"],
            }
            obj, _created = location_part.apply(
                (salon.pk, row["name"]),
                Location(salon=salon, name=row["name"], **defaults),
                defaults)
            locations[row["id"]] = obj
        _flush_creates(Location, location_part.pending, bulk_ok)

        resource_part = _Partition()
        for resource in Resource.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            resource_part.seed(
                (resource.salon_id, resource.name), resource, {
                    "kind": resource.kind,
                    "capacity": resource.capacity,
                    "active": resource.active,
                    "location_id": resource.location_id})
        resources = {}
        total = len(data["resources"])
        for seen, row in enumerate(data["resources"], 1):
            tick(seen, total, "resources")
            salon = _ref(salons, row["salon_id"], "salon")
            defaults = {
                "kind": row.get("kind", "chair"),
                "capacity": row.get("capacity", 1),
                "active": row["active"],
                "location_id": (
                    _ref(locations, row["location_id"], "location").pk
                    if row.get("location_id") is not None else None),
            }
            obj, _created = resource_part.apply(
                (salon.pk, row["name"]),
                Resource(salon=salon, name=row["name"], **defaults),
                defaults)
            resources[row["id"]] = obj
        _flush_creates(Resource, resource_part.pending, bulk_ok)

        requirement_part = _Partition()
        for req in ServiceResourceRequirement.objects.filter(
                service_id__in=[s.pk for s in services.values()]):
            requirement_part.seed(
                (req.service_id, req.resource_id), req,
                {"quantity": req.quantity})
        total = len(data["service_resource_requirements"])
        for seen, row in enumerate(data["service_resource_requirements"], 1):
            tick(seen, total, "service_resource_requirements")
            service = _ref(services, row["service_id"], "service")
            resource = _ref(resources, row["resource_id"], "resource")
            defaults = {"quantity": row["quantity"]}
            requirement_part.apply(
                (service.pk, resource.pk),
                ServiceResourceRequirement(
                    service=service, resource=resource, **defaults),
                defaults)
        _flush_creates(
            ServiceResourceRequirement, requirement_part.pending, bulk_ok)

        client_part = _Partition()
        for client in Client.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            state = {
                "first_name": client.first_name,
                "last_name": client.last_name, "email": client.email,
                "phone": client.phone, "sms_opt_in": client.sms_opt_in,
                "email_opt_in": client.email_opt_in,
                "active": client.active, "payload": client.payload}
            if client.external_id:
                client_part.seed(
                    (client.salon_id, "ext", client.external_id),
                    client, state)
            client_part.seed(
                (client.salon_id, "name", client.first_name,
                 client.last_name, client.email, client.phone),
                client, state)
        clients = {}
        restores = []
        total = len(data["clients"])
        for seen, row in enumerate(data["clients"], 1):
            tick(seen, total, "clients")
            defaults = {
                "first_name": row["first_name"],
                "last_name": row["last_name"],
                "email": row.get("email", ""),
                "phone": row.get("phone", ""),
                "sms_opt_in": row.get("sms_opt_in", False),
                "email_opt_in": row.get("email_opt_in", False),
                "active": row["active"],
            }
            if "payload" in row:
                defaults["payload"] = row["payload"]
            salon = _ref(salons, row["salon_id"], "salon")
            external_id = _norm_id(row.get("external_id")) or ""
            if external_id:
                obj, created = client_part.apply(
                    (salon.pk, "ext", external_id),
                    Client(salon=salon, external_id=external_id,
                           **defaults),
                    defaults)
            else:
                obj, created = client_part.apply(
                    (salon.pk, "name", row["first_name"],
                     row["last_name"], defaults["email"],
                     defaults["phone"]),
                    Client(salon=salon, **defaults), defaults)
            client_part.alias(
                (salon.pk, "name", row["first_name"], row["last_name"],
                 defaults["email"], defaults["phone"]), obj)
            if external_id:
                client_part.alias((salon.pk, "ext", external_id), obj)
            if created:
                restores.append((obj, row.get("created_at")))
            else:
                _restore_created_at(obj, row.get("created_at"))
            clients[row["id"]] = obj
        _flush_creates(Client, client_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        note_part = _Partition()
        for note in ClientNote.objects.filter(
                client_id__in=[c.pk for c in clients.values()]):
            note_part.seed(
                (note.client_id, note.body, note.author_name), note, {})
        restores = []
        total = len(data["client_notes"])
        for seen, row in enumerate(data["client_notes"], 1):
            tick(seen, total, "client_notes")
            client = _ref(clients, row["client_id"], "client")
            obj, created = note_part.apply(
                (client.pk, row["body"], row.get("author_name", "")),
                ClientNote(client=client, body=row["body"],
                           author_name=row.get("author_name", "")),
                {})
            if created:
                restores.append((obj, row.get("created_at")))
            else:
                _restore_created_at(obj, row.get("created_at"))
        _flush_creates(ClientNote, note_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        staff_part = _Partition()
        for member in StaffMember.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]
                ).select_related("staff_level"):
            state = {
                "display_name": member.display_name,
                "staff_level": member.staff_level,
                "online_bookable": member.online_bookable,
                "active": member.active, "pin": member.pin,
                "email": member.email}
            if member.external_id:
                staff_part.seed(
                    (member.salon_id, "ext", member.external_id),
                    member, state)
            staff_part.seed(
                (member.salon_id, "name", member.display_name),
                member, state)
        staff_members = {}
        total = len(data["staff_members"])
        for seen, row in enumerate(data["staff_members"], 1):
            tick(seen, total, "staff_members")
            defaults = {
                "display_name": row["display_name"],
                "staff_level": (
                    _ref(levels, row["staff_level_id"], "staff_level")
                    if row.get("staff_level_id") is not None else None
                ),
                "online_bookable": row["online_bookable"],
                "active": row["active"],
                "pin": row.get("pin", ""),
                "email": row.get("email", ""),
                "daily_service_goal": row.get(
                    "daily_service_goal", "300.00"),
                "payroll_commission_rate": row.get(
                    "payroll_commission_rate"),
                "payroll_fallback_hourly_rate": row.get(
                    "payroll_fallback_hourly_rate"),
            }
            salon = _ref(salons, row["salon_id"], "salon")
            external_id = _norm_id(row.get("external_id")) or ""
            if external_id:
                obj, _created = staff_part.apply(
                    (salon.pk, "ext", external_id),
                    StaffMember(salon=salon, external_id=external_id,
                                **defaults),
                    defaults)
            else:
                obj, _created = staff_part.apply(
                    (salon.pk, "name", row["display_name"]),
                    StaffMember(salon=salon, **defaults), defaults)
            staff_part.alias(
                (salon.pk, "name", row["display_name"]), obj)
            if external_id:
                staff_part.alias((salon.pk, "ext", external_id), obj)
            staff_members[row["id"]] = obj
        _flush_creates(StaffMember, staff_part.pending, bulk_ok)

        clients_by_ext = _by_external(data["clients"], clients)
        staff_by_ext = _by_external(data["staff_members"], staff_members)
        services_by_ext = _by_external(data["services"], services)

        link_part = _Partition()
        for link in StaffService.objects.filter(
                staff_member_id__in=[m.pk for m in staff_members.values()]):
            link_part.seed(
                (link.staff_member_id, link.service_id), link,
                {"enabled": link.enabled})
        total = len(data["staff_services"])
        for seen, row in enumerate(data["staff_services"], 1):
            tick(seen, total, "staff_services")
            staff_member = _resolve_appt_ref(
                staff_members, staff_by_ext, row,
                "staff_member_id", "staff_member_external_id",
                "staff_member")
            service = _resolve_appt_ref(
                services, services_by_ext, row,
                "service_id", "service_external_id", "service")
            defaults = {"enabled": row["enabled"]}
            link_part.apply(
                (staff_member.pk, service.pk),
                StaffService(staff_member=staff_member, service=service,
                             **defaults),
                defaults)
        _flush_creates(StaffService, link_part.pending, bulk_ok)

        appt_part = _Partition()
        for appt in Appointment.objects.filter(
                Q(external_id__gt="")
                | Q(client_id__in=[c.pk for c in clients.values()])
                ).select_related("client", "staff_member", "service"):
            state = {
                "client": appt.client, "staff_member": appt.staff_member,
                "service": appt.service,
                "service_name": appt.service_name, "start": appt.start,
                "end": appt.end, "status": appt.status,
                "origin": appt.origin,
                "price_override": appt.price_override,
                "deposit_due_amount": appt.deposit_due_amount,
                "deposit_state": appt.deposit_state,
                "recovery_promise": appt.recovery_promise,
                "payload": appt.payload}
            if appt.external_id:
                appt_part.seed(("ext", appt.external_id), appt, state)
            appt_part.seed(
                ("appt", appt.client_id, appt.staff_member_id,
                 appt.start, appt.end),
                appt, state)
        appointments = {}
        restores = []
        total = len(data["appointments"])
        for seen, row in enumerate(data["appointments"], 1):
            tick(seen, total, "appointments")
            client = _resolve_appt_ref(
                clients, clients_by_ext, row,
                "client_id", "client_external_id", "client")
            staff_member = _resolve_appt_ref(
                staff_members, staff_by_ext, row,
                "staff_member_id", "staff_member_external_id",
                "staff_member")
            if (row.get("service_id") is None
                    and not row.get("service_external_id")):
                service = None
            else:
                service = _resolve_appt_ref(
                    services, services_by_ext, row,
                    "service_id", "service_external_id", "service")
            defaults = {
                "client": client, "staff_member": staff_member,
                "service": service,
                "service_name": row.get("service_name", ""),
                "start": _checked_datetime(
                    row["start"], "appointments start"),
                "end": _checked_datetime(row["end"], "appointments end"),
                "status": row.get("status", Appointment.Status.BOOKED),
                "origin": row.get("origin", Appointment.Origin.UNKNOWN),
                "price_override": (
                    Decimal(str(row["price_override"]))
                    if row.get("price_override") is not None else None
                ),
                "deposit_due_amount": (
                    Decimal(str(row["deposit_due_amount"]))
                    if row.get("deposit_due_amount") is not None
                    else Decimal("0.00")
                ),
                "deposit_state": row.get(
                    "deposit_state", Appointment.DepositState.NONE
                ),
                "recovery_promise": row.get("recovery_promise", ""),
            }
            if "payload" in row:
                defaults["payload"] = row["payload"]
            external_id = _norm_id(row.get("external_id")) or ""
            if external_id:
                obj, created = appt_part.apply(
                    ("ext", external_id),
                    Appointment(external_id=external_id, **defaults),
                    defaults)
            else:
                obj, created = appt_part.apply(
                    ("appt", client.pk, staff_member.pk,
                     defaults["start"], defaults["end"]),
                    Appointment(**defaults), defaults)
            appt_part.alias(
                ("appt", client.pk, staff_member.pk, defaults["start"],
                 defaults["end"]), obj)
            if external_id:
                appt_part.alias(("ext", external_id), obj)
            if created:
                restores.append((obj, row.get("created_at")))
            else:
                _restore_created_at(obj, row.get("created_at"))
            appointments[row["id"]] = obj
        _flush_creates(Appointment, appt_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        # SR-1 corrective links resolve in a second pass: the
        # original appointment may appear later in the file than
        # the corrective visit that links back to it.
        appointments_by_ext = _by_external(
            data["appointments"], appointments)
        for row in data["appointments"]:
            obj = appointments[row["id"]]
            if (row.get("corrective_of_id") is None
                    and not row.get("corrective_of_external_id")):
                target = None
            else:
                target = _resolve_appt_ref(
                    appointments, appointments_by_ext, row,
                    "corrective_of_id", "corrective_of_external_id",
                    "corrective_of appointment")
            target_id = target.pk if target is not None else None
            if obj.corrective_of_id != target_id:
                obj.corrective_of = target
                obj.save(update_fields=["corrective_of"])

        appt_note_part = _Partition()
        for note in AppointmentNote.objects.filter(
                appointment_id__in=[a.pk for a in appointments.values()]):
            appt_note_part.seed(
                (note.appointment_id, note.body, note.author_name),
                note, {})
        restores = []
        total = len(data["appointment_notes"])
        for seen, row in enumerate(data["appointment_notes"], 1):
            tick(seen, total, "appointment_notes")
            appointment = _ref(
                appointments, row["appointment_id"], "appointment")
            obj, created = appt_note_part.apply(
                (appointment.pk, row["body"],
                 row.get("author_name", "")),
                AppointmentNote(appointment=appointment, body=row["body"],
                                author_name=row.get("author_name", "")),
                {})
            if created:
                restores.append((obj, row.get("created_at")))
            else:
                _restore_created_at(obj, row.get("created_at"))
        _flush_creates(AppointmentNote, appt_note_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        roster_part = _Partition()
        for pattern in RosterPattern.objects.filter(
                staff_member_id__in=[m.pk for m in staff_members.values()]):
            roster_part.seed(
                (pattern.staff_member_id, pattern.weekday,
                 pattern.start_time, pattern.end_time),
                pattern, {"active": pattern.active})
        total = len(data["roster_patterns"])
        for seen, row in enumerate(data["roster_patterns"], 1):
            tick(seen, total, "roster_patterns")
            staff_member = _resolve_appt_ref(
                staff_members, staff_by_ext, row,
                "staff_member_id", "staff_member_external_id",
                "staff_member")
            defaults = {"active": row["active"]}
            roster_part.apply(
                (staff_member.pk, row["weekday"],
                 parse_time(row["start_time"]),
                 parse_time(row["end_time"])),
                RosterPattern(
                    staff_member=staff_member, weekday=row["weekday"],
                    start_time=parse_time(row["start_time"]),
                    end_time=parse_time(row["end_time"]), **defaults),
                defaults)
        _flush_creates(RosterPattern, roster_part.pending, bulk_ok)

        shift_part = _Partition()
        for override in ShiftOverride.objects.filter(
                staff_member_id__in=[m.pk for m in staff_members.values()]):
            shift_part.seed(
                (override.staff_member_id, override.date), override, {
                    "is_off": override.is_off,
                    "start_time": override.start_time,
                    "end_time": override.end_time})
        total = len(data["shift_overrides"])
        for seen, row in enumerate(data["shift_overrides"], 1):
            tick(seen, total, "shift_overrides")
            staff_member = _resolve_appt_ref(
                staff_members, staff_by_ext, row,
                "staff_member_id", "staff_member_external_id",
                "staff_member")
            defaults = {
                "is_off": row["is_off"],
                "start_time": (
                    parse_time(row["start_time"])
                    if row.get("start_time") is not None else None
                ),
                "end_time": (
                    parse_time(row["end_time"])
                    if row.get("end_time") is not None else None
                ),
            }
            shift_part.apply(
                (staff_member.pk, parse_date(row["date"])),
                ShiftOverride(staff_member=staff_member,
                              date=parse_date(row["date"]), **defaults),
                defaults)
        _flush_creates(ShiftOverride, shift_part.pending, bulk_ok)

        product_part = _Partition()
        for product in Product.objects.filter(
                Q(external_id__gt="")
                | Q(salon_id__in=[s.pk for s in salons.values()])
                ).select_related("salon"):
            state = {
                "salon": product.salon, "name": product.name,
                "sku": product.sku, "barcode": product.barcode,
                "price": product.price, "cost_price": product.cost_price,
                "active": product.active,
                "brand_name": product.brand_name,
                "category_name": product.category_name,
                "product_type": product.product_type,
                "payload": product.payload}
            if product.external_id:
                product_part.seed(("ext", product.external_id),
                                  product, state)
            product_part.seed(
                (product.salon_id, "name", product.name, product.sku,
                 product.barcode),
                product, state)
        products = {}
        total = len(data["products"])
        for seen, row in enumerate(data["products"], 1):
            tick(seen, total, "products")
            defaults = {
                "name": row["name"],
                "sku": row.get("sku", ""),
                "barcode": row.get("barcode", ""),
                "price": Decimal(str(row["price"])),
                "cost_price": (
                    Decimal(str(row["cost_price"]))
                    if row.get("cost_price") is not None else None
                ),
                "active": row["active"],
                "brand_name": row.get("brand_name", ""),
                "category_name": row.get("category_name", ""),
                "product_type": row.get("product_type", ""),
            }
            if "payload" in row:
                defaults["payload"] = row["payload"]
            salon = _ref(salons, row["salon_id"], "salon")
            fields = {**defaults, "salon": salon}
            external_id = _norm_id(row.get("external_id")) or ""
            if external_id:
                obj, _created = product_part.apply(
                    ("ext", external_id),
                    Product(external_id=external_id, **fields), fields)
            else:
                obj, _created = product_part.apply(
                    (salon.pk, "name", row["name"], defaults["sku"],
                     defaults["barcode"]),
                    Product(**fields), fields)
            product_part.alias(
                (salon.pk, "name", row["name"], defaults["sku"],
                 defaults["barcode"]), obj)
            if external_id:
                product_part.alias(("ext", external_id), obj)
            products[row["id"]] = obj
        _flush_creates(Product, product_part.pending, bulk_ok)

        products_by_ext = _by_external(data["products"], products)

        sale_part = _Partition()
        for sale in Sale.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            state = {
                "status": sale.status,
                "discount_amount": sale.discount_amount,
                "completed_at": sale.completed_at,
                "voided_at": sale.voided_at,
                "void_reason": sale.void_reason}
            sale_part.seed(
                ("c", sale.salon_id, sale.client_id, sale.created_at,
                 sale.completed_at, sale.voided_at), sale, state)
            sale_part.seed(
                ("n", sale.salon_id, sale.client_id, sale.status,
                 sale.completed_at, sale.voided_at), sale, state)
        sales = {}
        restores = []
        total = len(data["sales"])
        for seen, row in enumerate(data["sales"], 1):
            tick(seen, total, "sales")
            if (row.get("client_id") is None
                    and not row.get("client_external_id")):
                client = None
            else:
                client = _resolve_appt_ref(
                    clients, clients_by_ext, row,
                    "client_id", "client_external_id", "client")
            completed_at = (
                _checked_datetime(row["completed_at"],
                                    "sales completed_at")
                if row.get("completed_at") is not None else None)
            voided_at = (
                _checked_datetime(row["voided_at"], "sales voided_at")
                if row.get("voided_at") is not None else None)
            # created_at is the identity anchor: parse it for the
            # lookup before _restore_created_at fixes the stored row.
            created_raw = row.get("created_at")
            lookup_created = (
                _checked_datetime(created_raw, "sales created_at")
                if created_raw else None)
            defaults = {
                "status": row["status"],
                "discount_amount": (
                    Decimal(str(row["discount_amount"]))
                    if row.get("discount_amount") is not None
                    else Decimal("0.00")),
                "tip_amount": (
                    Decimal(str(row["tip_amount"]))
                    if row.get("tip_amount") is not None
                    else Decimal("0.00")),
                "completed_at": completed_at,
                "voided_at": voided_at,
                "void_reason": row.get("void_reason", ""),
            }
            salon = _ref(salons, row["salon_id"], "salon")
            client_id = client.pk if client is not None else None
            key_c = ("c", salon.pk, client_id, lookup_created,
                     completed_at, voided_at)
            key_n = ("n", salon.pk, client_id, row["status"],
                     completed_at, voided_at)
            if lookup_created is not None:
                obj, created = sale_part.apply(
                    key_c, Sale(salon=salon, client=client, **defaults),
                    defaults)
                sale_part.alias(key_n, obj)
            else:
                obj, created = sale_part.apply(
                    key_n, Sale(salon=salon, client=client, **defaults),
                    defaults)
            if created:
                restores.append((obj, created_raw))
            else:
                _restore_created_at(obj, created_raw)
            sales[row["id"]] = obj
        _flush_creates(Sale, sale_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        line_links = _sale_item_links(data)
        item_part = _Partition()
        for item in SaleItem.objects.filter(
                sale_id__in=[s.pk for s in sales.values()]):
            item_part.seed(
                (item.sale_id, item.kind, item.service_id,
                 item.product_id, item.description, item.performed_by_id, item.appointment_id),
                item, {
                    "quantity": item.quantity,
                    "unit_price": item.unit_price,
                    "discount_amount": item.discount_amount,
                    "performed_by_id": item.performed_by_id,
                    "appointment_id": item.appointment_id})
        incoming = []
        items = []
        total = len(data["sale_items"])
        for seen, row in enumerate(data["sale_items"], 1):
            tick(seen, total, "sale_items")
            service = None
            if (row.get("service_id") is not None
                    or row.get("service_external_id")):
                service = _resolve_appt_ref(
                    services, services_by_ext, row,
                    "service_id", "service_external_id", "service")
            product = None
            if (row.get("product_id") is not None
                    or row.get("product_external_id")):
                product = _resolve_appt_ref(
                    products, products_by_ext, row,
                    "product_id", "product_external_id", "product")
            sale = _ref(sales, row["sale_id"], "sale")
            defaults = {
                "quantity": row.get("quantity", 1),
                "unit_price": Decimal(str(row["unit_price"])),
                "discount_amount": (
                    Decimal(str(row["discount_amount"]))
                    if row.get("discount_amount") is not None
                    else Decimal("0.00")),
            }
            staff_id, appt_id = line_links[seen - 1]
            performer = staff_members.get(staff_id)
            visit = appointments.get(appt_id)
            key = (sale.pk, row["kind"], service.pk if service else None,
                   product.pk if product else None, row.get("description", ""),
                   performer.pk if performer else None, visit.pk if visit else None)
            incoming.append((key, row, defaults))
            items.append(SaleItem(
                sale=sale, kind=row["kind"], service=service, product=product,
                performed_by=performer, appointment=visit,
                description=row.get("description", ""), **defaults))
        matches = _match_sale_lines(item_part.by_key, incoming)
        for item, (key, defaults) in zip(items, matches):
            item_part.apply(key, item, defaults)
        _flush_creates(SaleItem, item_part.pending, bulk_ok)

        payment_part = _Partition()
        for payment in Payment.objects.filter(
                sale_id__in=[s.pk for s in sales.values()]):
            state = {"amount": payment.amount, "status": payment.status}
            payment_part.seed(
                ("c", payment.sale_id, payment.method,
                 payment.created_at), payment, state)
            payment_part.seed(
                ("n", payment.sale_id, payment.method, payment.amount,
                 payment.status), payment, state)
        restores = []
        total = len(data["sale_payments"])
        for seen, row in enumerate(data["sale_payments"], 1):
            tick(seen, total, "sale_payments")
            created_raw = row.get("created_at")
            lookup_created = (
                _checked_datetime(created_raw,
                                  "sale_payments created_at")
                if created_raw else None)
            defaults = {
                "amount": Decimal(str(row["amount"])),
                "status": row["status"],
            }
            sale = _ref(sales, row["sale_id"], "sale")
            key_c = ("c", sale.pk, row["method"], lookup_created)
            key_n = ("n", sale.pk, row["method"], defaults["amount"],
                     row["status"])
            if lookup_created is not None:
                obj, created = payment_part.apply(
                    key_c,
                    Payment(sale=sale, method=row["method"], **defaults),
                    defaults)
                payment_part.alias(key_n, obj)
            else:
                obj, created = payment_part.apply(
                    key_n,
                    Payment(sale=sale, method=row["method"], **defaults),
                    {})
            if created:
                restores.append((obj, created_raw))
            else:
                _restore_created_at(obj, created_raw)
        _flush_creates(Payment, payment_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        movement_part = _Partition()
        for movement in StockMovement.objects.filter(
                product_id__in=[p.pk for p in products.values()]):
            movement_part.seed(
                ("c", movement.product_id, movement.kind,
                 movement.quantity_delta, movement.note,
                 movement.created_at), movement, {})
            movement_part.seed(
                ("n", movement.product_id, movement.kind,
                 movement.quantity_delta, movement.note), movement, {})
        restores = []
        total = len(data["stock_movements"])
        for seen, row in enumerate(data["stock_movements"], 1):
            tick(seen, total, "stock_movements")
            product = _resolve_appt_ref(
                products, products_by_ext, row,
                "product_id", "product_external_id", "product")
            created_raw = row.get("created_at")
            lookup_created = (
                _checked_datetime(created_raw,
                                  "stock_movements created_at")
                if created_raw else None)
            key_c = ("c", product.pk, row["kind"],
                     row["quantity_delta"], row.get("note", ""),
                     lookup_created)
            key_n = ("n", product.pk, row["kind"],
                     row["quantity_delta"], row.get("note", ""))
            if lookup_created is not None:
                obj, created = movement_part.apply(
                    key_c,
                    StockMovement(product=product, kind=row["kind"],
                                  quantity_delta=row["quantity_delta"],
                                  note=row.get("note", "")),
                    {})
                movement_part.alias(key_n, obj)
            else:
                obj, created = movement_part.apply(
                    key_n,
                    StockMovement(product=product, kind=row["kind"],
                                  quantity_delta=row["quantity_delta"],
                                  note=row.get("note", "")),
                    {})
            if created:
                restores.append((obj, created_raw))
            else:
                _restore_created_at(obj, created_raw)
        _flush_creates(StockMovement, movement_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        attendance_part = _Partition()
        for record in AttendanceRecord.objects.filter(
                staff_member_id__in=[m.pk for m in staff_members.values()]):
            attendance_part.seed(
                (record.staff_member_id, record.recorded_at,
                 record.event_type), record, {"note": record.note})
        total = len(data["attendance_records"])
        for seen, row in enumerate(data["attendance_records"], 1):
            tick(seen, total, "attendance_records")
            staff_member = _resolve_appt_ref(
                staff_members, staff_by_ext, row,
                "staff_member_id", "staff_member_external_id",
                "staff_member")
            defaults = {"note": row.get("note", "")}
            attendance_part.apply(
                (staff_member.pk,
                 _checked_datetime(row["recorded_at"],
                                   "attendance_records recorded_at"),
                 row["event_type"]),
                AttendanceRecord(
                    staff_member=staff_member,
                    recorded_at=_checked_datetime(
                        row["recorded_at"],
                        "attendance_records recorded_at"),
                    event_type=row["event_type"], **defaults),
                defaults)
        _flush_creates(AttendanceRecord, attendance_part.pending, bulk_ok)

        change_part = _Partition()
        for change in PriceChange.objects.filter(
                service_price_id__in=[
                    p.pk for p in prices_by_pair.values()]):
            change_part.seed(
                (change.service_price_id, change.changed_at,
                 change.old_amount, change.new_amount,
                 change.changed_by, change.note), change, {})
        restamps = []
        total = len(data["price_changes"])
        for seen, row in enumerate(data["price_changes"], 1):
            tick(seen, total, "price_changes")
            price = _resolve_price_ref(
                prices, prices_by_pair, levels, services_by_ext, row)
            changed_at = _checked_datetime(
                row["changed_at"], "price_changes changed_at")
            # Append-only history: the natural key — an
            # already-restored change is returned untouched,
            # never updated and never duplicated.
            change, created = change_part.apply(
                (price.pk, changed_at,
                 Decimal(str(row["old_amount"]))
                 if row.get("old_amount") is not None else None,
                 Decimal(str(row["new_amount"])),
                 row.get("changed_by", ""), row.get("note", "")),
                PriceChange(
                    service_price=price,
                    changed_at=changed_at,
                    old_amount=(
                        Decimal(str(row["old_amount"]))
                        if row.get("old_amount") is not None else None),
                    new_amount=Decimal(str(row["new_amount"])),
                    changed_by=row.get("changed_by", ""),
                    note=row.get("note", "")),
                {}, update=False)
            if created:
                restamps.append((change, changed_at))
        _flush_creates(PriceChange, change_part.pending, bulk_ok)
        for change, changed_at in restamps:
            if change.changed_at != changed_at:
                # Creation stamped auto_now_add; re-stamp the
                # exported instant once, at creation only, via a
                # plain queryset (PriceChangeQuerySet.update is
                # blocked by design — see the module docstring).
                PlainQuerySet(
                    model=PriceChange, using="default").filter(
                        pk=change.pk).update(changed_at=changed_at)
                change.changed_at = changed_at

        refund_part = _Partition()
        for refund in Refund.objects.filter(
                sale_id__in=[s.pk for s in sales.values()]):
            refund_part.seed(
                (refund.sale_id, refund.amount, refund.reason,
                 refund.tender, refund.created_at), refund, {})
        restores = []
        total = len(data["refunds"])
        for seen, row in enumerate(data["refunds"], 1):
            tick(seen, total, "refunds")
            created_at = _checked_datetime(
                row["created_at"], "refunds created_at")
            # Append-only: the natural key — an already-restored
            # refund is returned untouched, never updated and
            # never duplicated.
            sale = _ref(sales, row["sale_id"], "sale")
            refund, created = refund_part.apply(
                (sale.pk, Decimal(str(row["amount"])),
                 row.get("reason", ""), row["tender"], created_at),
                Refund(sale=sale, amount=Decimal(str(row["amount"])),
                       reason=row.get("reason", ""),
                       tender=row["tender"], created_at=created_at),
                {}, update=False)
            if created:
                # Creation stamped auto_now_add; re-stamp the
                # exported instant once, at creation only.
                restores.append((refund, row.get("created_at")))
        _flush_creates(Refund, refund_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        break_part = _Partition()
        for brk in Break.objects.filter(
                staff_member_id__in=[m.pk for m in staff_members.values()]):
            break_part.seed(
                (brk.staff_member_id, brk.start, brk.end), brk, {})
        total = len(data["breaks"])
        for seen, row in enumerate(data["breaks"], 1):
            tick(seen, total, "breaks")
            staff_member = _resolve_appt_ref(
                staff_members, staff_by_ext, row,
                "staff_member_id", "staff_member_external_id",
                "staff_member")
            break_part.apply(
                (staff_member.pk,
                 _checked_datetime(row["start"], "breaks start"),
                 _checked_datetime(row["end"], "breaks end")),
                Break(staff_member=staff_member,
                      start=_checked_datetime(row["start"],
                                              "breaks start"),
                      end=_checked_datetime(row["end"], "breaks end"),
                      paid=row["paid"]),
                {}, update=False)
        _flush_creates(Break, break_part.pending, bulk_ok)

        cashup_part = _Partition()
        for cashup in Cashup.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            cashup_part.seed(
                (cashup.salon_id, cashup.period_start,
                 cashup.period_end, cashup.created_at), cashup, {})
        restores = []
        total = len(data["cashups"])
        for seen, row in enumerate(data["cashups"], 1):
            tick(seen, total, "cashups")
            period_start = _checked_datetime(
                row["period_start"], "cashups period_start")
            period_end = _checked_datetime(
                row["period_end"], "cashups period_end")
            created_at = _checked_datetime(
                row["created_at"], "cashups created_at")
            # Snapshot: the natural key — an already-restored
            # cashup is returned untouched, never updated and
            # never duplicated.
            salon = _ref(salons, row["salon_id"], "salon")
            cashup, created = cashup_part.apply(
                (salon.pk, period_start, period_end, created_at),
                Cashup(salon=salon, period_start=period_start,
                       period_end=period_end, created_at=created_at,
                       tender_totals=row.get("tender_totals", {}),
                       total=Decimal(str(row["total"])),
                       note=row.get("note", "")),
                {}, update=False)
            if created:
                restores.append((cashup, row.get("created_at")))
        _flush_creates(Cashup, cashup_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        receipt_part = _Partition()
        for receipt in Receipt.objects.filter(
                sale_id__in=[s.pk for s in sales.values()]):
            receipt_part.seed((receipt.sale_id,), receipt, {})
        restores = []
        total = len(data["receipts"])
        for seen, row in enumerate(data["receipts"], 1):
            tick(seen, total, "receipts")
            sent_at = (
                _checked_datetime(row["sent_at"], "receipts sent_at")
                if row.get("sent_at") is not None else None)
            # Immutable snapshot, OneToOne on sale: the sale
            # alone — an already-restored receipt is returned
            # untouched, never updated/duplicated.
            sale = _ref(sales, row["sale_id"], "sale")
            receipt, created = receipt_part.apply(
                (sale.pk,),
                Receipt(sale=sale,
                        salon_name=row.get("salon_name", ""),
                        lines=row.get("lines", []),
                        total=Decimal(str(row["total"])),
                        tender=row.get("tender", []),
                        recipient_email=row.get("recipient_email", ""),
                        sent_at=sent_at),
                {}, update=False)
            if created:
                restores.append((receipt, row.get("issued_at")))
        _flush_creates(Receipt, receipt_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_issued_at(obj, raw)

        send_part = _Partition()
        for send in ReminderSend.objects.filter(
                appointment_id__in=[a.pk for a in appointments.values()]):
            send_part.seed(
                (send.appointment_id, send.client_id, send.channel,
                 send.sent_at), send, {})
        restores = []
        total = len(data["reminder_sends"])
        for seen, row in enumerate(data["reminder_sends"], 1):
            tick(seen, total, "reminder_sends")
            sent_at = _checked_datetime(
                row["sent_at"], "reminder_sends sent_at")
            # Send log: the natural key — a send already restored
            # is returned untouched, never updated and never
            # duplicated.
            appointment = _ref(
                appointments, row["appointment_id"], "appointment")
            client = _ref(clients, row["client_id"], "client")
            send, created = send_part.apply(
                (appointment.pk, client.pk, row["channel"], sent_at),
                ReminderSend(
                    appointment=appointment, client=client,
                    channel=row["channel"], sent_at=sent_at,
                    status=row.get("status", ReminderSend.Status.SENT),
                    detail=row.get("detail", "")),
                {}, update=False)
            if created:
                restores.append((send, row.get("sent_at")))
        _flush_creates(ReminderSend, send_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_sent_at(obj, raw)

        campaign_part = _Partition()
        for campaign in Campaign.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            campaign_part.seed(
                (campaign.salon_id, campaign.name, campaign.channel,
                 campaign.created_at), campaign, {
                    "subject": campaign.subject, "body": campaign.body,
                    "status": campaign.status,
                    "sent_at": campaign.sent_at})
        campaigns = {}
        restores = []
        total = len(data["campaigns"])
        for seen, row in enumerate(data["campaigns"], 1):
            tick(seen, total, "campaigns")
            created_at = _checked_datetime(
                row["created_at"], "campaigns created_at")
            # Phase 1 already enforced sent_at agrees with
            # status; parse it here for the write (None for a
            # draft, an aware datetime for a sent campaign).
            sent_at = (
                _checked_datetime(row["sent_at"], "campaigns sent_at")
                if row.get("sent_at") is not None else None)
            # Mutable record: the natural key — an
            # already-restored campaign is updated in place,
            # never duplicated (sales pattern: created_at parsed
            # for the lookup, then re-stamped below).
            salon = _ref(salons, row["salon_id"], "salon")
            defaults = {
                "subject": row.get("subject", ""),
                "body": row.get("body", ""),
                "status": row.get(
                    "status", Campaign.Status.DRAFT),
                "sent_at": sent_at,
            }
            campaign, created = campaign_part.apply(
                (salon.pk, row["name"], row["channel"], created_at),
                Campaign(salon=salon, name=row["name"],
                         channel=row["channel"], **defaults),
                defaults)
            if created:
                restores.append((campaign, row.get("created_at")))
            else:
                _restore_created_at(campaign, row.get("created_at"))
            campaigns[row["id"]] = campaign
        _flush_creates(Campaign, campaign_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        csend_part = _Partition()
        for send in CampaignSend.objects.filter(
                campaign_id__in=[c.pk for c in campaigns.values()]):
            csend_part.seed((send.campaign_id, send.client_id), send, {})
        restores = []
        total = len(data["campaign_sends"])
        for seen, row in enumerate(data["campaign_sends"], 1):
            tick(seen, total, "campaign_sends")
            sent_at = _checked_datetime(
                row["sent_at"], "campaign_sends sent_at")
            # Send log: the natural key — the model's (campaign,
            # client) unique constraint. A send already restored
            # is returned untouched, never updated and never
            # duplicated.
            campaign = _ref(campaigns, row["campaign_id"], "campaign")
            client = _ref(clients, row["client_id"], "client")
            send, created = csend_part.apply(
                (campaign.pk, client.pk),
                CampaignSend(
                    campaign=campaign, client=client,
                    channel=row["channel"],
                    status=row.get("status", CampaignSend.Status.SENT),
                    sent_at=sent_at, detail=row.get("detail", "")),
                {}, update=False)
            if created:
                restores.append((send, row.get("sent_at")))
        _flush_creates(CampaignSend, csend_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_sent_at(obj, raw)

        rr_part = _Partition()
        for rr in ReviewRequest.objects.filter(
                sale_id__in=[v.pk for v in sales.values()]):
            rr_part.seed((rr.sale_id, rr.channel), rr, {})
        restores = []
        total = len(data["review_requests"])
        for seen, row in enumerate(data["review_requests"], 1):
            tick(seen, total, "review_requests")
            sent_at = (
                _checked_datetime(row["sent_at"], "review_requests sent_at")
                if row.get("sent_at") is not None else None)
            # Tracking log: the natural key is the model's
            # (sale, channel) unique constraint — a row already
            # restored is returned untouched, never duplicated.
            sale = _ref(sales, row["sale_id"], "sale")
            client = _ref(clients, row["client_id"], "client")
            appointment = (
                _ref(appointments, row["appointment_id"], "appointment")
                if row.get("appointment_id") is not None else None)
            rr, created = rr_part.apply(
                (sale.pk, row["channel"]),
                ReviewRequest(
                    sale=sale, client=client, appointment=appointment,
                    channel=row["channel"],
                    status=row.get("status", ReviewRequest.Status.QUEUED),
                    sent_at=sent_at, detail=row.get("detail", ""),
                    review_url=row.get("review_url", ""),
                    review_rating=row.get("review_rating")),
                {}, update=False)
            if created:
                restores.append((rr, row.get("sent_at"),
                                 row.get("created_at")))
        _flush_creates(ReviewRequest, rr_part.pending, bulk_ok)
        for obj, raw_sent, raw_created in restores:
            _restore_sent_at(obj, raw_sent)
            _restore_created_at(obj, raw_created)

        appointments_by_ext = _by_external(data["appointments"],
                                           appointments)
        notification_part = _Partition()
        for note in StaffNotification.objects.filter(
                staff_member_id__in=[
                    m.pk for m in staff_members.values()]):
            notification_part.seed(
                (note.staff_member_id, note.appointment_id, note.kind,
                 note.created_at), note, {"seen_at": note.seen_at})
        restores = []
        total = len(data["staff_notifications"])
        for seen, row in enumerate(data["staff_notifications"], 1):
            tick(seen, total, "staff_notifications")
            staff_member = _resolve_appt_ref(
                staff_members, staff_by_ext, row,
                "staff_member_id", "staff_member_external_id",
                "staff_member")
            appointment = _resolve_appt_ref(
                appointments, appointments_by_ext, row,
                "appointment_id", "appointment_external_id",
                "appointment")
            created_at = _checked_datetime(
                row["created_at"], "staff_notifications created_at")
            seen_at = (
                _checked_datetime(
                    row["seen_at"], "staff_notifications seen_at")
                if row.get("seen_at") is not None else None)
            # Mutable inbox state: the natural key — a ping
            # already restored is updated in place (seen_at
            # follows the export), never duplicated (sales
            # pattern for created_at below).
            defaults = {"seen_at": seen_at}
            note, created = notification_part.apply(
                (staff_member.pk, appointment.pk, row["kind"],
                 created_at),
                StaffNotification(staff_member=staff_member,
                                  appointment=appointment,
                                  kind=row["kind"], **defaults),
                defaults)
            if created:
                restores.append((note, row.get("created_at")))
            else:
                _restore_created_at(note, row.get("created_at"))
        _flush_creates(
            StaffNotification, notification_part.pending, bulk_ok)
        for obj, raw in restores:
            _restore_created_at(obj, raw)

        package_part = _Partition()
        for package in Package.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            package_part.seed(
                (package.salon_id, package.name, package.service_id),
                package, {
                    "sessions": package.sessions, "price": package.price,
                    "active": package.active})
        packages = {}
        total = len(data["packages"])
        for seen, row in enumerate(data["packages"], 1):
            tick(seen, total, "packages")
            salon = _ref(salons, row["salon_id"], "salon")
            service = _resolve_appt_ref(
                services, services_by_ext, row,
                "service_id", "service_external_id", "service")
            defaults = {
                "sessions": row["sessions"],
                "price": Decimal(str(row["price"])),
                "active": row["active"],
            }
            package, _created = package_part.apply(
                (salon.pk, row["name"], service.pk),
                Package(salon=salon, name=row["name"], service=service,
                        **defaults),
                defaults)
            packages[row["id"]] = package
        _flush_creates(Package, package_part.pending, bulk_ok)

        client_package_part = _Partition()
        for bundle in ClientPackage.objects.filter(
                client_id__in=[c.pk for c in clients.values()]):
            client_package_part.seed(
                (bundle.client_id, bundle.package_id, bundle.sale_id,
                 bundle.purchased_at), bundle, {})
        client_packages = {}
        total = len(data["client_packages"])
        for seen, row in enumerate(data["client_packages"], 1):
            tick(seen, total, "client_packages")
            purchased_at = _checked_datetime(
                row["purchased_at"], "client_packages purchased_at")
            # Held value, append-only: the natural key — an
            # already-restored bundle is returned untouched,
            # never updated and never duplicated.
            client = _resolve_appt_ref(
                clients, clients_by_ext, row,
                "client_id", "client_external_id", "client")
            package = _ref(packages, row["package_id"], "package")
            sale = (
                _ref(sales, row["sale_id"], "sale")
                if row.get("sale_id") is not None else None)
            bundle, _created = client_package_part.apply(
                (client.pk, package.pk,
                 sale.pk if sale is not None else None, purchased_at),
                ClientPackage(
                    client=client, package=package, sale=sale,
                    sessions_total=row["sessions_total"],
                    purchased_at=purchased_at, status=row["status"]),
                {}, update=False)
            client_packages[row["id"]] = bundle
        _flush_creates(
            ClientPackage, client_package_part.pending, bulk_ok)

        redemption_part = _Partition()
        for redemption in PackageRedemption.objects.filter(
                client_package_id__in=[
                    b.pk for b in client_packages.values()]):
            redemption_part.seed(
                (redemption.client_package_id, redemption.sale_id,
                 redemption.appointment_id, redemption.redeemed_at),
                redemption, {})
        total = len(data["package_redemptions"])
        for seen, row in enumerate(data["package_redemptions"], 1):
            tick(seen, total, "package_redemptions")
            redeemed_at = _checked_datetime(
                row["redeemed_at"], "package_redemptions redeemed_at")
            # Ledger row, append-only: the natural key — an
            # already-restored redemption is returned untouched.
            bundle = _ref(
                client_packages, row["client_package_id"],
                "client_package")
            sale = (
                _ref(sales, row["sale_id"], "sale")
                if row.get("sale_id") is not None else None)
            appointment = (
                _resolve_appt_ref(
                    appointments, appointments_by_ext, row,
                    "appointment_id", "appointment_external_id",
                    "appointment")
                if (row.get("appointment_id") is not None
                    or row.get("appointment_external_id")) else None)
            redemption_part.apply(
                (bundle.pk, sale.pk if sale is not None else None,
                 appointment.pk if appointment is not None else None,
                 redeemed_at),
                PackageRedemption(
                    client_package=bundle, sale=sale,
                    appointment=appointment, redeemed_at=redeemed_at),
                {}, update=False)
        _flush_creates(
            PackageRedemption, redemption_part.pending, bulk_ok)

        template_part = _Partition()
        for template in MembershipTemplate.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            template_part.seed(
                (template.salon_id, template.name), template, {
                    "price": template.price,
                    "duration_days": template.duration_days,
                    "discount_percent": template.discount_percent,
                    "active": template.active})
        membership_templates = {}
        template_services = []
        total = len(data["membership_templates"])
        for seen, row in enumerate(data["membership_templates"], 1):
            tick(seen, total, "membership_templates")
            salon = _ref(salons, row["salon_id"], "salon")
            defaults = {
                "price": Decimal(str(row["price"])),
                "duration_days": row["duration_days"],
                "discount_percent": Decimal(
                    str(row["discount_percent"])),
                "active": row["active"],
            }
            template, _created = template_part.apply(
                (salon.pk, row["name"]),
                MembershipTemplate(salon=salon, name=row["name"],
                                   **defaults),
                defaults)
            membership_templates[row["id"]] = template
            chosen = [
                _resolve_appt_ref(
                    services, services_by_ext,
                    {"service_id": old_id,
                     "service_external_id": external_id},
                    "service_id", "service_external_id", "service")
                for old_id, external_id in zip(
                    row.get("service_ids") or [],
                    row.get("service_external_ids") or [])
            ]
            template_services.append((template, chosen))
        _flush_creates(
            MembershipTemplate, template_part.pending, bulk_ok)
        for template, chosen in template_services:
            template.services.set(chosen)

        membership_part = _Partition()
        for membership in ClientMembership.objects.filter(
                client_id__in=[c.pk for c in clients.values()]):
            membership_part.seed(
                (membership.client_id, membership.template_id,
                 membership.sale_id, membership.starts_at),
                membership, {})
        total = len(data["client_memberships"])
        for seen, row in enumerate(data["client_memberships"], 1):
            tick(seen, total, "client_memberships")
            starts_at = _checked_datetime(
                row["starts_at"], "client_memberships starts_at")
            ends_at = _checked_datetime(
                row["ends_at"], "client_memberships ends_at")
            # Held term, append-only: the natural key — an
            # already-restored membership is returned untouched.
            client = _resolve_appt_ref(
                clients, clients_by_ext, row,
                "client_id", "client_external_id", "client")
            template = _ref(
                membership_templates, row["template_id"],
                "membership_template")
            sale = (
                _ref(sales, row["sale_id"], "sale")
                if row.get("sale_id") is not None else None)
            membership_part.apply(
                (client.pk, template.pk,
                 sale.pk if sale is not None else None, starts_at),
                ClientMembership(
                    client=client, template=template, sale=sale,
                    starts_at=starts_at, ends_at=ends_at,
                    cancelled=row["cancelled"]),
                {}, update=False)
        _flush_creates(
            ClientMembership, membership_part.pending, bulk_ok)

        form_template_part = _Partition()
        for template in FormTemplate.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            form_template_part.seed(
                (template.salon_id, template.name), template,
                {"fields": template.fields, "active": template.active})
        form_templates = {}
        total = len(data["form_templates"])
        for seen, row in enumerate(data["form_templates"], 1):
            tick(seen, total, "form_templates")
            salon = _ref(salons, row["salon_id"], "salon")
            defaults = {
                "fields": row.get("fields") or [],
                "active": row["active"],
            }
            template, _created = form_template_part.apply(
                (salon.pk, row["name"]),
                FormTemplate(salon=salon, name=row["name"], **defaults),
                defaults)
            form_templates[row["id"]] = template
        _flush_creates(
            FormTemplate, form_template_part.pending, bulk_ok)

        submission_part = _Partition()
        for sub in FormSubmission.objects.filter(
                client_id__in=[c.pk for c in clients.values()]):
            submission_part.seed(
                (sub.client_id, sub.template_id, sub.submitted_at),
                sub, {})
        submission_restores = []
        total = len(data["form_submissions"])
        for seen, row in enumerate(data["form_submissions"], 1):
            tick(seen, total, "form_submissions")
            submitted_at = _checked_datetime(
                row["submitted_at"], "form_submissions submitted_at")
            client = _resolve_appt_ref(
                clients, clients_by_ext, row,
                "client_id", "client_external_id", "client")
            template = _ref(
                form_templates, row["template_id"], "form_template")
            sub, created = submission_part.apply(
                (client.pk, template.pk, submitted_at),
                FormSubmission(
                    client=client, template=template,
                    answers=row.get("answers") or {}),
                {}, update=False)
            if created:
                submission_restores.append((sub, row["submitted_at"]))
        _flush_creates(
            FormSubmission, submission_part.pending, bulk_ok)
        for sub, raw in submission_restores:
            parsed = _checked_datetime(raw, "FormSubmission submitted_at")
            if sub.submitted_at != parsed:
                FormSubmission.objects.filter(pk=sub.pk).update(
                    submitted_at=parsed)
                sub.submitted_at = parsed

        patch_part = _Partition()
        for record in PatchTestRecord.objects.filter(
                client_id__in=[c.pk for c in clients.values()]):
            patch_part.seed(
                (record.client_id, record.performed_on), record,
                {"result": record.result,
                 "expires_on": record.expires_on})
        total = len(data["patch_test_records"])
        for seen, row in enumerate(data["patch_test_records"], 1):
            tick(seen, total, "patch_test_records")
            client = _resolve_appt_ref(
                clients, clients_by_ext, row,
                "client_id", "client_external_id", "client")
            defaults = {
                "result": row["result"],
                "expires_on": _checked_date(
                    row["expires_on"], "patch_test_records"),
            }
            patch_part.apply(
                (client.pk, _checked_date(
                    row["performed_on"], "patch_test_records")),
                PatchTestRecord(
                    client=client,
                    performed_on=_checked_date(
                        row["performed_on"], "patch_test_records"),
                    **defaults),
                defaults)
        _flush_creates(
            PatchTestRecord, patch_part.pending, bulk_ok)

        series_part = _Partition()
        for series in StandingSeries.objects.filter(
                client_id__in=[c.pk for c in clients.values()]):
            series_part.seed(
                (series.client_id, series.staff_member_id,
                 series.service_id, series.weekday, series.start_time,
                 series.start_date), series, {
                    "cadence": series.cadence,
                    "interval_weeks": series.interval_weeks,
                    "end_date": series.end_date,
                    "occurrence_count": series.occurrence_count,
                    "active": series.active,
                    "skipped_dates": list(series.skipped_dates or []),
                    "cancelled_on": series.cancelled_on})
        total = len(data["standing_series"])
        for seen, row in enumerate(data["standing_series"], 1):
            tick(seen, total, "standing_series")
            client = _resolve_appt_ref(
                clients, clients_by_ext, row,
                "client_id", "client_external_id", "client")
            staff_member = _resolve_appt_ref(
                staff_members, staff_by_ext, row, "staff_member_id",
                "staff_member_external_id", "staff_member")
            service = None
            if (row.get("service_id") is not None
                    or row.get("service_external_id")):
                service = _resolve_appt_ref(
                    services, services_by_ext, row,
                    "service_id", "service_external_id", "service")
            defaults = {
                "cadence": row["cadence"],
                "interval_weeks": row.get("interval_weeks") or 1,
                "end_date": (
                    _checked_date(row["end_date"], "standing_series")
                    if row.get("end_date") is not None else None),
                "occurrence_count": row.get("occurrence_count"),
                "active": row["active"],
                "skipped_dates": list(row.get("skipped_dates") or []),
                "cancelled_on": (
                    _checked_date(row["cancelled_on"], "standing_series")
                    if row.get("cancelled_on") is not None else None),
            }
            series_part.apply(
                (client.pk, staff_member.pk,
                 service.pk if service else None, row["weekday"],
                 _checked_time(row["start_time"], "standing_series"),
                 _checked_date(row["start_date"], "standing_series")),
                StandingSeries(
                    client=client, staff_member=staff_member,
                    service=service, weekday=row["weekday"],
                    start_time=_checked_time(
                        row["start_time"], "standing_series"),
                    start_date=_checked_date(
                        row["start_date"], "standing_series"),
                    **defaults),
                defaults)
        _flush_creates(
            StandingSeries, series_part.pending, bulk_ok)

        policy_part = _Partition()
        for pol in NoShowFeePolicy.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            policy_part.seed(pol.salon_id, pol, {
                "no_show_enabled": pol.no_show_enabled,
                "no_show_kind": pol.no_show_kind,
                "no_show_value": str(pol.no_show_value),
                "late_cancel_enabled": pol.late_cancel_enabled,
                "late_cancel_kind": pol.late_cancel_kind,
                "late_cancel_value": str(pol.late_cancel_value),
                "late_cancel_cutoff_hours": pol.late_cancel_cutoff_hours})
        for row in data["noshow_fee_policies"]:
            salon = _ref(salons, row["salon_id"], "salon")
            defaults = {
                "no_show_enabled": row["no_show_enabled"],
                "no_show_kind": row["no_show_kind"],
                "no_show_value": row["no_show_value"],
                "late_cancel_enabled": row["late_cancel_enabled"],
                "late_cancel_kind": row["late_cancel_kind"],
                "late_cancel_value": row["late_cancel_value"],
                "late_cancel_cutoff_hours": row["late_cancel_cutoff_hours"]}
            policy_part.apply(
                salon.pk,
                NoShowFeePolicy(salon=salon, **{
                    **defaults,
                    "no_show_value": Decimal(row["no_show_value"]),
                    "late_cancel_value": Decimal(
                        row["late_cancel_value"])}),
                defaults)
        _flush_creates(NoShowFeePolicy, policy_part.pending, bulk_ok)

        fee_part = _Partition()
        for entry in FeeReviewEntry.objects.filter(
                salon_id__in=[s.pk for s in salons.values()]):
            fee_part.seed(
                (entry.appointment_id, entry.fee_type, entry.status),
                entry, {
                    "service_total": str(entry.service_total),
                    "proposed_amount": str(entry.proposed_amount),
                    "final_amount": (str(entry.final_amount)
                                     if entry.final_amount is not None
                                     else None),
                    "decided_by": entry.decided_by,
                    "decided_at": entry.decided_at})
        for row in data["fee_review_entries"]:
            salon = _ref(salons, row["salon_id"], "salon")
            client = _resolve_appt_ref(
                clients, clients_by_ext, row,
                "client_id", "client_external_id", "client")
            appt = _resolve_appt_ref(
                appointments, appointments_by_ext, row,
                "appointment_id", "appointment_external_id", "appointment")
            decided_at = (
                _checked_datetime(row["decided_at"], "fee decided_at")
                if row.get("decided_at") is not None else None)
            defaults = {
                "service_total": row["service_total"],
                "proposed_amount": row["proposed_amount"],
                "final_amount": row.get("final_amount"),
                "decided_by": row.get("decided_by", ""),
                "decided_at": decided_at}
            fee_part.apply(
                (appt.pk, row["fee_type"], row["status"]),
                FeeReviewEntry(
                    salon=salon, client=client, appointment=appt,
                    fee_type=row["fee_type"], status=row["status"],
                    service_total=Decimal(row["service_total"]),
                    proposed_amount=Decimal(row["proposed_amount"]),
                    final_amount=(Decimal(row["final_amount"])
                                  if row.get("final_amount") is not None
                                  else None),
                    decided_by=row.get("decided_by", ""),
                    decided_at=decided_at),
                defaults)
        _flush_creates(FeeReviewEntry, fee_part.pending, bulk_ok)

        self.stdout.write("IMPORT_SUMMARY " + json.dumps(
            {section: len(data[section]) for section in SECTIONS},
            sort_keys=True))
        unknown_sections, unknown_keys = _unknown_drops(data)
        self.stdout.write(
            "IMPORT_DROPPED "
            f"unknown_sections={','.join(unknown_sections) or 'none'} "
            f"unknown_keys={','.join(unknown_keys) or 'none'}")
        self.stdout.write(f"Imported {options['path']}")
