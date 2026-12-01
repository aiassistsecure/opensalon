"""Per-stylist service credit: who performed the service work.

Backend only — no views, templates, or UI. Nothing here is stored:
each figure is computed from the ``Sale`` / ``SaleItem`` rows that
own the fact, as in :mod:`insights.staff_revenue`.

Definition (the contract of this module)
----------------------------------------
* Only ``SaleItem.Kind.SERVICE`` lines on completed sales count
  (open and voided sales never count). A sale belongs to the day
  of its ``completed_at`` when set, otherwise its ``created_at``,
  judged in the salon's timezone; the range is inclusive at both
  ends — exactly the window rule of
  :func:`insights.staff_revenue.revenue_by_staff`.
* A service line with a recorded performer (``performed_by``,
  landed in PR #940) credits that staff member with the line's
  ``line_total`` (line discounts included, as in staff revenue).
* A legacy service line without ``performed_by`` follows the
  existing staff-revenue fallback rule — the sale-level
  appointment attribution in
  :mod:`insights.staff_revenue` (reused here, never re-invented
  and never guessed). When that rule names no staff member the
  line is *uncredited*, not attributed by invention.
* Product, series, gift-card, package and membership lines are
  not service credit and never enter any figure here.

Reconciliation
--------------
``settled_service_subtotal`` is the sum of ``line_total`` over
every qualifying service line. By construction::

    sum(row.credit for row in by_staff) + uncredited_service_total
        == settled_service_subtotal

and :attr:`ServiceCreditReport.reconciles` states it, so a caller
can check the credit view against the settled book in one line.

Credit is not pay
-----------------
A credit is the gross service amount a stylist performed. It is
NOT commission and NOT a tip: commission is derived from credit
only by the payroll consumer (``bookings.payroll_report``, which
reads staff revenue — this module deliberately computes no
commission rate or pay amount), and tips are a separate
ticket-level fact that this module never reads, splits, or
attributes. The three figures stay separate, always.

Export note: this module adds no salon-entered data — it is a
read-only computation over ``SaleItem.performed_by``, which
``salon_data`` already exports/imports (PR #940) — so there is
nothing new for the export to carry.
"""
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Q

from checkout.models import Sale, SaleItem
from team.models import StaffMember

from .services import ZERO, _as_date, _salon_tz
from .staff_revenue import (
    UNATTRIBUTED_NAME,
    _appointment_candidates_by_client_day,
    _attribute_staff,
)

__all__ = [
    "UNATTRIBUTED_NAME",
    "ServiceCreditReport",
    "StaffServiceCredit",
    "credit_by_staff",
    "service_credit",
    "service_credit_by_staff",
]


@dataclass(frozen=True)
class StaffServiceCredit:
    """Service credit for one staff member in a window.

    ``credit`` is the gross performed service total (``performed``
    lines credited by ``performed_by`` plus ``fallback`` legacy
    lines credited by the staff-revenue fallback rule).
    ``sale_count`` counts distinct contributing sales once each.
    """

    staff: StaffMember | None
    display_name: str
    credit: Decimal
    performed_by_credit: Decimal
    fallback_credit: Decimal
    line_count: int
    sale_count: int

    @property
    def staff_member(self):
        return self.staff

    @property
    def total(self):
        return self.credit

    @property
    def service_credit(self):
        return self.credit

    @property
    def service_revenue(self):
        return self.credit


@dataclass(frozen=True)
class ServiceCreditReport:
    """Per-stylist service credit plus its reconciliation figure."""

    by_staff: tuple = ()
    uncredited_service_total: Decimal = ZERO
    settled_service_subtotal: Decimal = ZERO
    start_date: object = None
    end_date: object = None

    @property
    def credits(self):
        return self.by_staff

    @property
    def total_credit(self):
        return sum((row.credit for row in self.by_staff), ZERO)

    @property
    def credited_service_total(self):
        return self.total_credit

    @property
    def uncredited(self):
        return self.uncredited_service_total

    @property
    def unattributed_service_total(self):
        return self.uncredited_service_total

    @property
    def reconciles(self):
        return (
            self.total_credit + self.uncredited_service_total
            == self.settled_service_subtotal
        )


def service_credit(salon, start=None, end=None, *,
                   start_date=None, end_date=None,
                   since=None, until=None):
    """Return a :class:`ServiceCreditReport` for ``salon``.

    ``start`` / ``end`` are inclusive bounds (``date`` objects, or
    ``datetime`` objects judged by their date in the salon's
    timezone); ``start_date`` / ``end_date`` and ``since`` /
    ``until`` are keyword aliases, as in sibling insights modules.
    A reversed window returns a zero report (``reconciles`` true).
    Money is Decimal throughout, never None.
    """
    if start is None:
        start = start_date if start_date is not None else since
    if end is None:
        end = end_date if end_date is not None else until
    if salon is None or start is None or end is None:
        raise TypeError("service_credit requires a salon, start and end")
    tz = _salon_tz(salon)
    first = _as_date(start, tz)
    last = _as_date(end, tz)
    if last < first:
        return ServiceCreditReport(start_date=first, end_date=last)
    start_dt = datetime.combine(first, time.min, tzinfo=tz)
    end_dt = datetime.combine(last + timedelta(days=1), time.min, tzinfo=tz)

    items = (
        SaleItem.objects.filter(
            sale__salon=salon, sale__status=Sale.Status.COMPLETED,
            kind=SaleItem.Kind.SERVICE,
        )
        .filter(
            Q(sale__completed_at__gte=start_dt,
              sale__completed_at__lt=end_dt)
            | Q(sale__completed_at__isnull=True,
                sale__created_at__gte=start_dt,
                sale__created_at__lt=end_dt)
        )
        .select_related("sale", "sale__client")
        .order_by("sale_id", "id")
    )
    by_sale = {}
    for item in items:
        by_sale.setdefault(item.sale_id, (item.sale, []))[1].append(item)

    # The fallback is needed only for legacy (uncredited-at-entry)
    # lines on sales that have a client — staff_revenue's own test.
    needs_fallback = any(
        sale.client_id is not None
        and any(item.performed_by_id is None for item in lines)
        for sale, lines in by_sale.values()
    )
    candidates_by_key = (
        _appointment_candidates_by_client_day(salon, start_dt, end_dt, tz)
        if needs_fallback else {}
    )
    performer_ids = {
        item.performed_by_id for _, lines in by_sale.values()
        for item in lines if item.performed_by_id is not None
    }
    performers = StaffMember.objects.filter(salon=salon).in_bulk(performer_ids)

    # key: staff pk or None -> [staff, credit, performed, fallback,
    #                           line_count, {sale ids}]
    buckets = {}
    settled = ZERO
    for sale, lines in by_sale.values():
        fallback = None
        if any(item.performed_by_id is None for item in lines):
            fallback = _attribute_staff(
                sale, lines, tz=tz, candidates_by_key=candidates_by_key)
        for item in lines:
            settled += item.line_total
            if item.performed_by_id is not None:
                # Mirrors staff_revenue: a performer outside this
                # salon resolves to no credit, never the fallback.
                staff = performers.get(item.performed_by_id)
                via_performer = True
            else:
                staff = fallback
                via_performer = False
            key = staff.pk if staff is not None else None
            bucket = buckets.setdefault(
                key, [staff, ZERO, ZERO, ZERO, 0, set()])
            bucket[1] += item.line_total
            if key is not None:
                if via_performer:
                    bucket[2] += item.line_total
                else:
                    bucket[3] += item.line_total
            bucket[4] += 1
            bucket[5].add(item.sale_id)

    rows = []
    uncredited = ZERO
    for staff, credit, performed, fallback_amt, lines_n, sale_ids in (
            buckets.values()):
        if staff is None:
            uncredited = credit
            continue
        rows.append(StaffServiceCredit(
            staff=staff, display_name=staff.display_name, credit=credit,
            performed_by_credit=performed, fallback_credit=fallback_amt,
            line_count=lines_n, sale_count=len(sale_ids),
        ))
    rows.sort(key=lambda row: (-row.credit, row.display_name))
    return ServiceCreditReport(
        by_staff=tuple(rows), uncredited_service_total=uncredited,
        settled_service_subtotal=settled, start_date=first, end_date=last)


def credit_by_staff(salon, start=None, end=None, **kwargs):
    """Return only the per-stylist rows of :func:`service_credit`."""
    return list(service_credit(salon, start, end, **kwargs).by_staff)


service_credit_by_staff = credit_by_staff
