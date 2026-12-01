"""Export a salon's core data to a single JSON or CSV file.

Usage:
    python manage.py export_salon_data OUTPUT [--salon NAME]
        [--salon-id ID] [--format json|csv]
    python manage.py export_salon_data --output OUTPUT
        [--salon NAME] [--salon-id ID] [--format json|csv]

The output path may be given either as the positional ``OUTPUT``
argument or via ``--output`` (the form every other export command
uses). If both are given, the explicit ``--output`` value takes
precedence. If neither is given, the command raises
``CommandError`` before writing anything.

``--salon-id`` selects the salon by primary key instead of by
name: when given it takes precedence over ``--salon``, the salon
must already exist (a missing id raises ``CommandError`` and
writes nothing), and no salon is created. Without it, ``--salon``
behaves exactly as before.

``--format json`` (the default) writes the bundle exactly as
before, byte-identical. ``--format csv`` renders the SAME
in-memory bundle as CSV: for each top-level section, in bundle
order, a ``# section: <name>`` header line followed by that
section's rows as CSV (columns are the row dict keys, in the
JSON rows' order), sections separated by one blank line. A
nested dict/list cell value (``payload``, a cashup's
``tender_totals``, a receipt's ``lines`` / ``tender``) is
JSON-encoded into its cell, following the
``bookings.export_appointments`` / price-book CSV precedent,
so nothing is dropped and the two formats can never disagree
-- one source of truth. An empty section renders as its
``# section:`` header line alone (it has no rows to take
columns from). ``counts`` -- the one top-level value that is
a flat dict rather than a list of rows -- renders as a
single-row block whose columns are its keys. The founding
rule holds in both formats: Payment's ``provider_reference``
is NEVER exported.

Exit Principle (founding rule): anything a salon can enter, it can
fully export. This is part 1 of that test — the core records only:

- saloncore: Salon, ServiceCategory, Service, StaffLevel, ServicePrice
  (StaffLevel is included because ServicePrice rows reference it;
  without levels an exported price cannot be interpreted.)
- saloncore: Resource and ServiceResourceRequirement (RES-1:
  bookable chairs/rooms/equipment and what each service needs).
  Requirement rows carry the service reference as both the
  internal ``service_id`` and the service's ``service_external_id``,
  plus the resource's internal ``resource_id`` and its
  ``resource_name`` (resources have no external id; the name is
  their identity within their salon).
- clients: Client (including the ``sms_opt_in`` / ``email_opt_in``
  flags) and ClientNote (persistent client record notes).
- team: StaffMember (including the ``online_bookable`` toggle
  and the time-clock ``pin``, in plaintext — Mark's 2026-11-01
  decision: full export/import completeness wins for staff PINs).
- team: StaffService (the capability matrix: whether one staff
  member performs one service, scoped through its staff member's
  salon). Rows carry the staff and service references as both the
  internal ``staff_member_id`` / ``service_id`` and the related
  records' ``staff_member_external_id`` / ``service_external_id``,
  like appointments, plus ``enabled`` as a real boolean — a
  ``False`` row is part of the truth and is exported verbatim.
- bookings: Appointment and AppointmentNote (appointment-only
  notes; a separate model from ClientNote — the two kinds never
  blur). Appointment rows carry their own ``external_id`` plus the
  ``client`` / ``staff_member`` / ``service`` references as both the
  internal ``*_id`` (following the other sections) and the related
  record's ``*_external_id`` where that model carries one.
- team: RosterPattern and ShiftOverride (the roster: recurring
  weekly patterns and one-date overrides, scoped through their
  staff member's salon). Both rows carry the staff reference as
  both the internal ``staff_member_id`` and the member's
  ``staff_member_external_id``, like appointments.
- checkout: Sale, SaleItem (sale lines) and Payment (sale payments),
  scoped through the sale's salon. Sale rows carry the client
  reference as both ``client_id`` and ``client_external_id``; line
  rows carry service/product references the same way. Sale and
  line rows each carry their recorded ``discount_amount`` as an
  exact string (money never floats). FOUNDING
  RULE: Payment's ``provider_reference`` is NEVER exported — it is
  a payment-provider identifier and provider-agnostic core carries
  no provider identifiers, SDK fields, or provider names.
- catalog: Product (retail products, scoped by salon like clients
  and staff). Stock is NOT exported as a field: it is derived from
  StockMovement rows, never stored on Product, so there is no
  stock field to emit — money fields (``price``, ``cost_price``)
  are emitted exactly as stored, as strings.
- catalog: StockMovement (the stock event log, scoped through
  its product's salon). Rows carry the product reference as both
  the internal ``product_id`` and the product's
  ``product_external_id``, like sale lines. ``quantity_delta`` is
  emitted as the exact stored integer, never a float.
- team: AttendanceRecord (the time-clock event log, scoped
  through its staff member's salon). Rows carry the staff
  reference as both the internal ``staff_member_id`` and the
  member's ``staff_member_external_id``, like roster rows;
  ``recorded_at`` is emitted as ISO-8601 with its timezone.
- saloncore: PriceChange (the append-only price audit trail,
  scoped through its service price's service -> category ->
  salon chain). Rows carry the price reference as the internal
  ``service_price_id`` plus the price's ``service_id`` /
  ``service_external_id`` and ``staff_level_id`` so a restore
  can re-anchor the change on the restored price; ``old_amount``
  / ``new_amount`` are emitted as exact strings (money never
  floats; ``old_amount`` is ``None`` when the change has none)
  and ``changed_at`` as ISO-8601 with its timezone.
- checkout: Refund (the append-only record of money returned
  against a sale, scoped through its sale's salon). Rows carry
  the sale reference as the internal ``sale_id``, like sale
  items and payments; ``amount`` is emitted as an exact string
  (money never floats), ``tender`` is a core ``Payment.Method``
  slug (no provider concept), and ``created_at`` as ISO-8601
  with its timezone.
- bookings: Break (a stylist's blocked-off time, scoped through
  its staff member's salon). Rows carry the staff reference as
  both the internal ``staff_member_id`` and the member's
  ``staff_member_external_id``, like attendance records;
  ``start`` / ``end`` are emitted as ISO-8601 with timezone
  via ``_dt`` and ``paid`` as a real boolean.
- checkout: Cashup (a close-out snapshot of a period's takings,
  scoped directly by its salon). Rows carry the salon reference
  as the internal ``salon_id``; ``period_start`` /
  ``period_end`` / ``created_at`` as ISO-8601 with timezone,
  ``tender_totals`` verbatim (method slug -> total as string),
  and ``total`` as an exact string (money never floats).
- checkout: Receipt (an immutable snapshot of a sale, scoped
  through its sale's salon). Rows carry the sale reference as
  the internal ``sale_id``, like refunds; ``lines`` / ``tender``
  verbatim (money inside them stored as strings), ``total`` as
  an exact string (money never floats), and ``issued_at`` /
  ``sent_at`` as ISO-8601 with timezone via ``_dt``
  (``sent_at`` is ``None`` when unsent).
- messaging: ReminderSend (the log of dispatched appointment
  reminders, scoped through its appointment — appointments are
  themselves scoped through their client's salon). Rows carry
  the appointment and client references as the internal
  ``appointment_id`` / ``client_id``, like refunds carry their
  ``sale_id``; ``detail`` is free-form send detail exported
  verbatim, and ``sent_at`` as ISO-8601 with timezone via
  ``_dt``.
- messaging: Campaign (a salon's marketing campaigns, draft
  or sent, scoped directly by its salon). Rows carry the salon
  reference as the internal ``salon_id``; ``subject`` / ``body``
  are exported verbatim (``subject`` may be blank, e.g. for
  SMS), and ``sent_at`` / ``created_at`` / ``updated_at`` as
  ISO-8601 with timezone via ``_dt`` (``sent_at`` is null for
  a draft).
- messaging: CampaignSend (the per-recipient campaign send
  log, scoped through its campaign's salon — CampaignSend
  carries no salon link of its own). Rows carry the campaign
  and client references as the internal ``campaign_id`` /
  ``client_id``, like reminder sends carry their appointment
  and client; ``detail`` is free-form send detail exported
  verbatim, and ``sent_at`` as ISO-8601 with timezone via
  ``_dt``.
- messaging: ReviewRequest (the post-checkout review request
  tracking log, scoped through its sale's salon). Rows carry
  the sale / appointment / client references as the internal
  ``sale_id`` / ``appointment_id`` / ``client_id``;
  ``review_url`` / ``review_rating`` are exported verbatim
  (null/blank until a response is recorded), and ``sent_at``
  / ``created_at`` as ISO-8601 with timezone via ``_dt``
  (``sent_at`` is ``None`` unless the request was sent).
- team: StaffNotification (a ping in one staff member's
  account inbox, e.g. a check-in arrival notice, scoped
  through its staff member's salon). Rows carry the staff
  and appointment references as both the internal
  ``staff_member_id`` / ``appointment_id`` and the related
  records' ``staff_member_external_id`` /
  ``appointment_external_id``, like staff services carry
  their links; ``created_at`` / ``seen_at`` are emitted as
  ISO-8601 with timezone via ``_dt`` (``seen_at`` is ``None``
  when the ping has not been seen yet).

The ``payload`` (whole source record, stored verbatim) is emitted
for every section whose model carries one — clients, services,
appointments and products — so a salon_data restore preserves it
exactly. StaffMember carries no ``payload`` field, so its section
emits none.

No new models and no provider concepts: plain querysets turned into
plain dicts, Decimals as strings and datetimes as ISO-8601 so the file
round-trips losslessly through ``json.load``. Without ``--salon`` every
salon in the database is exported; with it, only that salon's records
(clients/staff scoped by salon, categories/services/prices/levels
scoped through their salon/category/service chain).
"""

import csv
import io
import json

from django.core.management.base import BaseCommand, CommandError

from bookings.models import (
    Appointment, AppointmentNote, Break, StandingSeries,
)
from checkout.models import (
    Cashup,
    ClientMembership,
    ClientPackage,
    FeeReviewEntry,
    MembershipTemplate,
    NoShowFeePolicy,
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


def _dt(value):
    return value.isoformat() if value is not None else None


_FORMATS = ("json", "csv")


def _csv_cell(value):
    if isinstance(value, (dict, list, tuple, set)):
        return json.dumps(value, sort_keys=isinstance(value, dict))
    return value


def _bundle_to_csv(data):
    """Render the salon_data bundle dict as CSV text.

    Built from the same in-memory ``data`` the JSON path
    serialises, section by section in bundle order; see the
    module docstring for the block shape.
    """
    blocks = []
    for name, section in data.items():
        rows = [section] if isinstance(section, dict) else section
        buffer = io.StringIO()
        buffer.write(f"# section: {name}\n")
        if rows:
            fieldnames = []
            for row in rows:
                for key in row:
                    if key not in fieldnames:
                        fieldnames.append(key)
            writer = csv.DictWriter(
                buffer, fieldnames=fieldnames, lineterminator="\n")
            writer.writeheader()
            for row in rows:
                writer.writerow(
                    {key: _csv_cell(row.get(key)) for key in fieldnames})
        blocks.append(buffer.getvalue())
    return "\n".join(blocks)


class Command(BaseCommand):
    help = "Export salon core data (price book, clients, staff, staff services, appointments, products, sales, stock movements, attendance, price changes, refunds, breaks, cashups, receipts, reminder sends, campaigns, campaign sends, staff notifications) to one JSON or CSV file. The output path is the positional argument or --output (explicit --output wins if both are given)."

    def add_arguments(self, parser):
        parser.add_argument(
            "output", nargs="?", default=None,
            help="Path of the file to write (or use --output).",
        )
        # --output cannot share the positional's dest: argparse
        # resolves an optional positional after optionals, so a
        # shared dest would clobber a lone --output with the
        # positional's default. It therefore lands in
        # ``output_option`` and handle() folds it into ``output``
        # with --output taking precedence.
        parser.add_argument(
            "--output", dest="output_option", default=None,
            metavar="OUTPUT",
            help="Path of the file to write; alternative to the "
                 "positional output (takes precedence if both "
                 "are given).",
        )
        parser.add_argument(
            "--salon", default=None,
            help="Only export the salon with this exact name.",
        )
        parser.add_argument(
            "--salon-id", type=int, default=None,
            help="Only export the salon with this id (must already "
                 "exist; takes precedence over --salon).",
        )
        parser.add_argument(
            "--format", dest="format", default="json", choices=_FORMATS,
            help="Export format: json (default) or csv.",
        )

    def handle(self, *args, **options):
        if options.get("output_option") is not None:
            options["output"] = options["output_option"]
        if not options.get("output"):
            raise CommandError(
                "An output path is required "
                "(positional output or --output).")
        fmt = options.get("format") or "json"
        if fmt not in _FORMATS:
            raise CommandError(
                f"Invalid format {fmt!r}; expected 'json' or 'csv'.")
        salons = Salon.objects.all()
        if options.get("salon_id") is not None:
            salons = salons.filter(pk=options["salon_id"])
            if not salons.exists():
                raise CommandError(
                    f"No salon with id {options['salon_id']}.")
        elif options["salon"]:
            salons = salons.filter(name=options["salon"])
            if not salons.exists():
                raise CommandError(f"No salon named {options['salon']!r}.")
        salon_ids = list(salons.values_list("id", flat=True))
        locations = Location.objects.filter(salon_id__in=salon_ids)

        categories = ServiceCategory.objects.filter(salon_id__in=salon_ids)
        category_ids = list(categories.values_list("id", flat=True))
        services = Service.objects.filter(category_id__in=category_ids)
        service_ids = list(services.values_list("id", flat=True))
        levels = StaffLevel.objects.filter(salon_id__in=salon_ids)
        prices = ServicePrice.objects.filter(service_id__in=service_ids)
        resources = Resource.objects.filter(salon_id__in=salon_ids)
        resource_requirements = ServiceResourceRequirement.objects.filter(
            service_id__in=service_ids).select_related("resource", "service")
        price_ids = list(prices.values_list("id", flat=True))
        price_changes = PriceChange.objects.filter(
            service_price_id__in=price_ids).select_related(
                "service_price", "service_price__service").order_by(
                    "changed_at", "id")
        clients = Client.objects.filter(salon_id__in=salon_ids)
        client_ids = list(clients.values_list("id", flat=True))
        notes = ClientNote.objects.filter(client_id__in=client_ids)
        staff = StaffMember.objects.filter(salon_id__in=salon_ids)
        staff_ids = list(staff.values_list("id", flat=True))
        staff_services = StaffService.objects.filter(
            staff_member_id__in=staff_ids
        ).select_related("staff_member", "service")
        roster_patterns = RosterPattern.objects.filter(
            staff_member_id__in=staff_ids
        ).select_related("staff_member")
        shift_overrides = ShiftOverride.objects.filter(
            staff_member_id__in=staff_ids
        ).select_related("staff_member")
        appointments = Appointment.objects.filter(
            client_id__in=client_ids
        ).select_related("client", "staff_member", "service",
                         "corrective_of")
        appointment_ids = list(appointments.values_list("id", flat=True))
        appointment_notes = AppointmentNote.objects.filter(
            appointment_id__in=appointment_ids
        )
        products = Product.objects.filter(salon_id__in=salon_ids)
        product_ids = list(products.values_list("id", flat=True))
        stock_movements = StockMovement.objects.filter(
            product_id__in=product_ids).select_related("product")
        sales = Sale.objects.filter(
            salon_id__in=salon_ids).select_related("client")
        sale_ids = list(sales.values_list("id", flat=True))
        sale_items = SaleItem.objects.filter(
            sale_id__in=sale_ids).prefetch_related(
                "service", "product", "performed_by", "appointment")
        sale_payments = Payment.objects.filter(sale_id__in=sale_ids)
        refunds = Refund.objects.filter(sale_id__in=sale_ids)
        attendance_records = AttendanceRecord.objects.filter(
            staff_member_id__in=staff_ids).select_related("staff_member")
        breaks = Break.objects.filter(
            staff_member_id__in=staff_ids).select_related("staff_member")
        cashups = Cashup.objects.filter(salon_id__in=salon_ids)
        receipts = Receipt.objects.filter(sale__salon_id__in=salon_ids)
        reminder_sends = ReminderSend.objects.filter(
            appointment_id__in=appointment_ids)
        campaigns = Campaign.objects.filter(salon_id__in=salon_ids)
        campaign_sends = CampaignSend.objects.filter(
            campaign__salon_id__in=salon_ids)
        review_requests = ReviewRequest.objects.filter(
            sale__salon_id__in=salon_ids)
        staff_notifications = StaffNotification.objects.filter(
            staff_member_id__in=staff_ids
        ).select_related("staff_member", "appointment")
        packages = Package.objects.filter(
            salon_id__in=salon_ids).select_related("service")
        client_packages = ClientPackage.objects.filter(
            client_id__in=client_ids
        ).select_related("client", "package")
        client_package_ids = list(
            client_packages.values_list("id", flat=True))
        package_redemptions = PackageRedemption.objects.filter(
            client_package_id__in=client_package_ids
        ).select_related("appointment")
        membership_templates = MembershipTemplate.objects.filter(
            salon_id__in=salon_ids).prefetch_related("services")
        client_memberships = ClientMembership.objects.filter(
            client_id__in=client_ids
        ).select_related("client", "template")
        form_templates = FormTemplate.objects.filter(
            salon_id__in=salon_ids)
        form_template_ids = list(
            form_templates.values_list("id", flat=True))
        form_submissions = FormSubmission.objects.filter(
            template_id__in=form_template_ids
        ).select_related("client", "template")
        patch_test_records = PatchTestRecord.objects.filter(
            client_id__in=client_ids).select_related("client")
        standing_series = StandingSeries.objects.filter(
            client_id__in=client_ids).select_related(
                "client", "staff_member", "service")
        noshow_fee_policies = NoShowFeePolicy.objects.filter(
            salon_id__in=salon_ids)
        fee_review_entries = FeeReviewEntry.objects.filter(
            salon_id__in=salon_ids).select_related("client", "appointment")

        data = {
            "salons": [
                {
                    "id": s.id, "name": s.name, "timezone": s.timezone,
                    "currency": s.currency,
                    "payroll_commission_rate": str(s.payroll_commission_rate),
                    "payroll_fallback_hourly_rate": str(
                        s.payroll_fallback_hourly_rate),
                    "turn_rotation_enabled": s.turn_rotation_enabled,
                    "tagline": s.tagline,
                    "logo_url": s.logo_url,
                    "primary_color": s.primary_color,
                    "accent_color": s.accent_color,
                    "created_at": _dt(s.created_at),
                    "updated_at": _dt(s.updated_at),
                }
                for s in salons
            ],
            "locations": [
                {
                    "id": loc.id, "salon_id": loc.salon_id,
                    "name": loc.name,
                    "address_line1": loc.address_line1,
                    "address_line2": loc.address_line2,
                    "city": loc.city, "region": loc.region,
                    "postal_code": loc.postal_code,
                    "phone": loc.phone, "timezone": loc.timezone,
                    "is_active": loc.is_active,
                    "created_at": _dt(loc.created_at),
                    "updated_at": _dt(loc.updated_at),
                }
                for loc in locations
            ],
            "service_categories": [
                {
                    "id": c.id, "salon_id": c.salon_id, "name": c.name,
                    "sort_order": c.sort_order, "active": c.active,
                }
                for c in categories
            ],
            "services": [
                {
                    "id": s.id, "category_id": s.category_id,
                    "external_id": s.external_id, "name": s.name,
                    "description": s.description,
                    "service_minutes": s.service_minutes,
                    "apply_minutes": s.apply_minutes,
                    "processing_minutes": s.processing_minutes,
                    "finishing_minutes": s.finishing_minutes,
                    "active": s.active, "payload": s.payload,
                    "requires_patch_test": s.requires_patch_test,
                }
                for s in services
            ],
            "staff_levels": [
                {
                    "id": lvl.id, "salon_id": lvl.salon_id, "name": lvl.name,
                    "sort_order": lvl.sort_order, "active": lvl.active,
                }
                for lvl in levels
            ],
            "service_prices": [
                {
                    "id": p.id, "service_id": p.service_id,
                    "staff_level_id": p.staff_level_id,
                    "amount": str(p.amount), "is_from": p.is_from,
                    "apply_minutes": p.apply_minutes,
                    "processing_minutes": p.processing_minutes,
                    "finishing_minutes": p.finishing_minutes,
                    "active": p.active,
                }
                for p in prices
            ],
            "resources": [
                {
                    "id": r.id, "salon_id": r.salon_id, "name": r.name,
                    "location_id": r.location_id,
                    "kind": r.kind, "capacity": r.capacity,
                    "active": r.active,
                }
                for r in resources
            ],
            "service_resource_requirements": [
                {
                    "id": req.id, "service_id": req.service_id,
                    "service_external_id": req.service.external_id,
                    "resource_id": req.resource_id,
                    "resource_name": req.resource.name,
                    "quantity": req.quantity,
                }
                for req in resource_requirements
            ],
            "clients": [
                {
                    "id": c.id, "salon_id": c.salon_id,
                    "external_id": c.external_id,
                    "first_name": c.first_name, "last_name": c.last_name,
                    "email": c.email, "phone": c.phone,
                    "sms_opt_in": c.sms_opt_in,
                    "email_opt_in": c.email_opt_in,
                    "active": c.active, "created_at": _dt(c.created_at),
                    "payload": c.payload,
                }
                for c in clients
            ],
            "client_notes": [
                {
                    "id": n.id, "client_id": n.client_id, "body": n.body,
                    "author_name": n.author_name,
                    "created_at": _dt(n.created_at),
                }
                for n in notes
            ],
            "staff_members": [
                {
                    "id": m.id, "salon_id": m.salon_id,
                    "external_id": m.external_id,
                    "display_name": m.display_name,
                    "staff_level_id": m.staff_level_id,
                    "online_bookable": m.online_bookable,
                    "active": m.active, "pin": m.pin,
                    "email": m.email,
                    "daily_service_goal": str(m.daily_service_goal),
                    "payroll_commission_rate": (
                        str(m.payroll_commission_rate)
                        if m.payroll_commission_rate is not None
                        else None),
                    "payroll_fallback_hourly_rate": (
                        str(m.payroll_fallback_hourly_rate)
                        if m.payroll_fallback_hourly_rate is not None
                        else None),
                }
                for m in staff
            ],
            "staff_services": [
                {
                    "id": link.id,
                    "staff_member_id": link.staff_member_id,
                    "staff_member_external_id": link.staff_member.external_id,
                    "service_id": link.service_id,
                    "service_external_id": link.service.external_id,
                    "enabled": link.enabled,
                }
                for link in staff_services
            ],
            "roster_patterns": [
                {
                    "id": r.id,
                    "staff_member_id": r.staff_member_id,
                    "staff_member_external_id": r.staff_member.external_id,
                    "weekday": r.weekday,
                    "start_time": _dt(r.start_time),
                    "end_time": _dt(r.end_time),
                    "active": r.active,
                }
                for r in roster_patterns
            ],
            "shift_overrides": [
                {
                    "id": o.id,
                    "staff_member_id": o.staff_member_id,
                    "staff_member_external_id": o.staff_member.external_id,
                    "date": _dt(o.date),
                    "is_off": o.is_off,
                    "start_time": _dt(o.start_time),
                    "end_time": _dt(o.end_time),
                }
                for o in shift_overrides
            ],
            "appointments": [
                {
                    "id": a.id,
                    "external_id": a.external_id,
                    "client_id": a.client_id,
                    "client_external_id": a.client.external_id,
                    "staff_member_id": a.staff_member_id,
                    "staff_member_external_id": a.staff_member.external_id,
                    "service_id": a.service_id,
                    "service_external_id": (
                        a.service.external_id if a.service else None
                    ),
                    "service_name": a.service_name,
                    "start": _dt(a.start), "end": _dt(a.end),
                    "status": a.status, "origin": a.origin,
                    "price_override": (
                        str(a.price_override)
                        if a.price_override is not None else None
                    ),
                    "deposit_due_amount": str(a.deposit_due_amount),
                    "deposit_state": a.deposit_state,
                    "corrective_of_id": a.corrective_of_id,
                    "corrective_of_external_id": (
                        a.corrective_of.external_id
                        if a.corrective_of_id else None
                    ),
                    "recovery_promise": a.recovery_promise,
                    "created_at": _dt(a.created_at),
                    "updated_at": _dt(a.updated_at),
                    "payload": a.payload,
                }
                for a in appointments
            ],
            "appointment_notes": [
                {
                    "id": n.id, "appointment_id": n.appointment_id,
                    "body": n.body, "author_name": n.author_name,
                    "created_at": _dt(n.created_at),
                }
                for n in appointment_notes
            ],
            "products": [
                {
                    "id": p.id, "salon_id": p.salon_id,
                    "external_id": p.external_id, "name": p.name,
                    "sku": p.sku, "barcode": p.barcode,
                    "price": str(p.price),
                    "cost_price": (
                        str(p.cost_price)
                        if p.cost_price is not None else None
                    ),
                    "active": p.active,
                    "brand_name": p.brand_name,
                    "category_name": p.category_name,
                    "product_type": p.product_type,
                    "payload": p.payload,
                }
                for p in products
            ],
            "sales": [
                {
                    "id": s.id, "salon_id": s.salon_id,
                    "client_id": s.client_id,
                    "client_external_id": (
                        s.client.external_id if s.client else None),
                    "status": s.status,
                    "discount_amount": str(s.discount_amount),
                    "tip_amount": str(s.tip),
                    "created_at": _dt(s.created_at),
                    "completed_at": _dt(s.completed_at),
                    "voided_at": _dt(s.voided_at),
                    "void_reason": s.void_reason,
                }
                for s in sales
            ],
            "sale_items": [
                {
                    "id": i.id, "sale_id": i.sale_id, "kind": i.kind,
                    "service_id": i.service_id,
                    "service_external_id": (
                        i.service.external_id if i.service else None),
                    "product_id": i.product_id,
                    "product_external_id": (
                        i.product.external_id if i.product else None),
                    "description": i.description,
                    "quantity": i.quantity,
                    "unit_price": str(i.unit_price),
                    "discount_amount": str(i.discount_amount),
                    "appointment_id": i.appointment_id,
                    "appointment_external_id": (
                        i.appointment.external_id if i.appointment_id else None),
                    "performed_by_id": i.performed_by_id,
                    "performed_by_external_id": (
                        i.performed_by.external_id if i.performed_by_id else None),
                }
                for i in sale_items
            ],
            "sale_payments": [
                {
                    # provider_reference deliberately omitted:
                    # provider-agnostic core exports no provider ids.
                    "id": pay.id, "sale_id": pay.sale_id,
                    "method": pay.method, "amount": str(pay.amount),
                    "status": pay.status,
                    "created_at": _dt(pay.created_at),
                    "updated_at": _dt(pay.updated_at),
                }
                for pay in sale_payments
            ],
            "attendance_records": [
                {
                    "id": r.id,
                    "staff_member_id": r.staff_member_id,
                    "staff_member_external_id": r.staff_member.external_id,
                    "event_type": r.event_type,
                    "recorded_at": _dt(r.recorded_at),
                    "note": r.note,
                }
                for r in attendance_records
            ],
            "stock_movements": [
                {
                    "id": m.id, "product_id": m.product_id,
                    "product_external_id": m.product.external_id,
                    "kind": m.kind,
                    "quantity_delta": m.quantity_delta,
                    "note": m.note,
                    "created_at": _dt(m.created_at),
                }
                for m in stock_movements
            ],
            "price_changes": [
                {
                    "id": c.id,
                    "service_price_id": c.service_price_id,
                    "service_id": c.service_price.service_id,
                    "service_external_id": (
                        c.service_price.service.external_id),
                    "staff_level_id": c.service_price.staff_level_id,
                    "old_amount": (
                        str(c.old_amount)
                        if c.old_amount is not None else None
                    ),
                    "new_amount": str(c.new_amount),
                    "changed_by": c.changed_by,
                    "changed_at": _dt(c.changed_at),
                    "note": c.note,
                }
                for c in price_changes
            ],
            "refunds": [
                {
                    "id": r.id, "sale_id": r.sale_id,
                    "amount": str(r.amount), "reason": r.reason,
                    "tender": r.tender,
                    "created_at": _dt(r.created_at),
                }
                for r in refunds
            ],
            "breaks": [
                {
                    "id": b.id,
                    "staff_member_id": b.staff_member_id,
                    "staff_member_external_id": b.staff_member.external_id,
                    "start": _dt(b.start), "end": _dt(b.end),
                    "paid": b.paid,
                }
                for b in breaks
            ],
            "cashups": [
                {
                    "id": c.id, "salon_id": c.salon_id,
                    "period_start": _dt(c.period_start),
                    "period_end": _dt(c.period_end),
                    "tender_totals": c.tender_totals,
                    "total": str(c.total), "note": c.note,
                    "created_at": _dt(c.created_at),
                }
                for c in cashups
            ],
            "receipts": [
                {
                    "id": r.id, "sale_id": r.sale_id,
                    "salon_name": r.salon_name, "lines": r.lines,
                    "total": str(r.total), "tender": r.tender,
                    "recipient_email": r.recipient_email,
                    "issued_at": _dt(r.issued_at),
                    "sent_at": _dt(r.sent_at),
                }
                for r in receipts
            ],
            "reminder_sends": [
                {
                    "id": r.id, "appointment_id": r.appointment_id,
                    "client_id": r.client_id, "channel": r.channel,
                    "status": r.status, "sent_at": _dt(r.sent_at),
                    "detail": r.detail,
                }
                for r in reminder_sends
            ],
            "campaigns": [
                {
                    "id": c.id, "salon_id": c.salon_id,
                    "name": c.name, "channel": c.channel,
                    "subject": c.subject, "body": c.body,
                    "status": c.status,
                    "sent_at": _dt(c.sent_at),
                    "created_at": _dt(c.created_at),
                    "updated_at": _dt(c.updated_at),
                }
                for c in campaigns
            ],
            "campaign_sends": [
                {
                    "id": s.id, "campaign_id": s.campaign_id,
                    "client_id": s.client_id, "channel": s.channel,
                    "status": s.status, "sent_at": _dt(s.sent_at),
                    "detail": s.detail,
                }
                for s in campaign_sends
            ],
            "review_requests": [
                {
                    "id": r.id, "sale_id": r.sale_id,
                    "appointment_id": r.appointment_id,
                    "client_id": r.client_id, "channel": r.channel,
                    "status": r.status, "sent_at": _dt(r.sent_at),
                    "detail": r.detail, "review_url": r.review_url,
                    "review_rating": r.review_rating,
                    "created_at": _dt(r.created_at),
                }
                for r in review_requests
            ],
            "staff_notifications": [
                {
                    "id": n.id,
                    "staff_member_id": n.staff_member_id,
                    "staff_member_external_id": n.staff_member.external_id,
                    "appointment_id": n.appointment_id,
                    "appointment_external_id": n.appointment.external_id,
                    "kind": n.kind,
                    "created_at": _dt(n.created_at),
                    "seen_at": _dt(n.seen_at),
                }
                for n in staff_notifications
            ],
            "packages": [
                {
                    "id": p.id, "salon_id": p.salon_id, "name": p.name,
                    "service_id": p.service_id,
                    "service_external_id": p.service.external_id,
                    "sessions": p.sessions, "price": str(p.price),
                    "active": p.active,
                }
                for p in packages
            ],
            "client_packages": [
                {
                    "id": cp.id, "client_id": cp.client_id,
                    "client_external_id": cp.client.external_id,
                    "package_id": cp.package_id, "sale_id": cp.sale_id,
                    "sessions_total": cp.sessions_total,
                    "purchased_at": _dt(cp.purchased_at),
                    "status": cp.status,
                }
                for cp in client_packages
            ],
            "package_redemptions": [
                {
                    "id": r.id, "client_package_id": r.client_package_id,
                    "sale_id": r.sale_id,
                    "appointment_id": r.appointment_id,
                    "appointment_external_id": (
                        r.appointment.external_id if r.appointment else None
                    ),
                    "redeemed_at": _dt(r.redeemed_at),
                }
                for r in package_redemptions
            ],
            "membership_templates": [
                {
                    "id": t.id, "salon_id": t.salon_id, "name": t.name,
                    "price": str(t.price),
                    "duration_days": t.duration_days,
                    "discount_percent": str(t.discount_percent),
                    "service_ids": [s.id for s in t.services.all()],
                    "service_external_ids": [
                        s.external_id for s in t.services.all()],
                    "active": t.active,
                }
                for t in membership_templates
            ],
            "client_memberships": [
                {
                    "id": m.id, "client_id": m.client_id,
                    "client_external_id": m.client.external_id,
                    "template_id": m.template_id, "sale_id": m.sale_id,
                    "starts_at": _dt(m.starts_at),
                    "ends_at": _dt(m.ends_at),
                    "cancelled": m.cancelled,
                }
                for m in client_memberships
            ],
            "form_templates": [
                {
                    "id": t.id, "salon_id": t.salon_id, "name": t.name,
                    "fields": t.fields, "active": t.active,
                    "created_at": _dt(t.created_at),
                    "updated_at": _dt(t.updated_at),
                }
                for t in form_templates
            ],
            "form_submissions": [
                {
                    "id": s.id, "client_id": s.client_id,
                    "client_external_id": s.client.external_id,
                    "template_id": s.template_id,
                    "answers": s.answers,
                    "submitted_at": _dt(s.submitted_at),
                }
                for s in form_submissions
            ],
            "standing_series": [
                {
                    "id": r.id, "client_id": r.client_id,
                    "client_external_id": r.client.external_id,
                    "staff_member_id": r.staff_member_id,
                    "staff_member_external_id": r.staff_member.external_id,
                    "service_id": r.service_id,
                    "service_external_id": (
                        r.service.external_id if r.service else None),
                    "cadence": r.cadence,
                    "interval_weeks": r.interval_weeks,
                    "weekday": r.weekday,
                    "start_time": _dt(r.start_time),
                    "start_date": _dt(r.start_date),
                    "end_date": _dt(r.end_date),
                    "occurrence_count": r.occurrence_count,
                    "active": r.active,
                    "skipped_dates": list(r.skipped_dates or []),
                    "cancelled_on": _dt(r.cancelled_on),
                    "created_at": _dt(r.created_at),
                    "updated_at": _dt(r.updated_at),
                }
                for r in standing_series
            ],
            "noshow_fee_policies": [
                {
                    "id": p.id, "salon_id": p.salon_id,
                    "no_show_enabled": p.no_show_enabled,
                    "no_show_kind": p.no_show_kind,
                    "no_show_value": str(p.no_show_value),
                    "late_cancel_enabled": p.late_cancel_enabled,
                    "late_cancel_kind": p.late_cancel_kind,
                    "late_cancel_value": str(p.late_cancel_value),
                    "late_cancel_cutoff_hours": p.late_cancel_cutoff_hours,
                }
                for p in noshow_fee_policies
            ],
            "fee_review_entries": [
                {
                    "id": e.id, "salon_id": e.salon_id,
                    "client_id": e.client_id,
                    "client_external_id": e.client.external_id,
                    "appointment_id": e.appointment_id,
                    "appointment_external_id": e.appointment.external_id,
                    "fee_type": e.fee_type,
                    "service_total": str(e.service_total),
                    "proposed_amount": str(e.proposed_amount),
                    "final_amount": (str(e.final_amount)
                                     if e.final_amount is not None else None),
                    "status": e.status, "decided_by": e.decided_by,
                    "decided_at": _dt(e.decided_at),
                    "created_at": _dt(e.created_at),
                }
                for e in fee_review_entries
            ],
            "patch_test_records": [
                {
                    "id": r.id, "client_id": r.client_id,
                    "client_external_id": r.client.external_id,
                    "performed_on": _dt(r.performed_on),
                    "result": r.result,
                    "expires_on": _dt(r.expires_on),
                    "created_at": _dt(r.created_at),
                }
                for r in patch_test_records
            ],
        }
        data["counts"] = {
            key: len(value) for key, value in data.items()
        }

        try:
            if fmt == "csv":
                with open(options["output"], "w", encoding="utf-8",
                          newline="") as fh:
                    fh.write(_bundle_to_csv(data))
            else:
                with open(options["output"], "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2, sort_keys=False)
                    fh.write("\n")
        except OSError as exc:
            raise CommandError(
                f"Cannot write export file {options['output']}: {exc}"
            ) from exc

        summary = ", ".join(
            f"{key}={count}" for key, count in data["counts"].items()
        )
        self.stdout.write(f"EXPORT_SUMMARY {summary}")
        self.stdout.write(f"Wrote {options['output']}")
