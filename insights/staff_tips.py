"""Per-staff tips: completed sales' tips attributed to staff.

Backend only — no views, templates, or UI. Nothing here is
stored: each figure is computed from the rows that own the
fact — ``Sale.tip_amount`` and the sale's ``SaleItem`` rows.

Tips are pass-through money (Mark's payroll rule, 2026-11-30):
the guest's money for the stylists, never salon revenue and
never part of the commission base or the goal test. This
module only answers "whose tip is it", for payroll.

Attribution rule
----------------
* A sale counts only when it is completed and its effective
  date falls in the window — the same rule as
  :mod:`insights.staff_revenue` (``completed_at`` when set,
  otherwise ``created_at``, judged in the salon's timezone).
  Only sales with a recorded tip count at all.
* A sale's tip follows its service work. Each stylist's share
  is their service credit on that sale — SERVICE line totals,
  credited to the line's recorded performer, or to the
  sale-level fallback stylist (staff_revenue's appointment
  rule) for lines without one — over the sale's total service
  credit. Shares are cents-exact: each share is floored to
  the cent and the remaining cents go one each to the largest
  fractional remainders (ties by staff id, the unattributed
  bucket last), so shares always sum to the recorded tip.
* A sale with no service credit at all (e.g. retail-only)
  gives its whole tip to the fallback stylist when the
  sale-level rule finds one.
* Anything else — no client, no candidate appointment — is
  bucketed as unattributed, never guessed.
"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import ROUND_FLOOR, Decimal

from django.db.models import Q

from checkout.models import Sale, SaleItem
from team.models import StaffMember

from .services import ZERO, _as_date, _salon_tz
from .staff_revenue import (
    UNATTRIBUTED_NAME,
    _appointment_candidates_by_client_day,
    _attribute_staff,
)

_CENT = Decimal("0.01")


@dataclass(frozen=True)
class StaffTips:
    """Tips attributed to one staff member in a window.

    ``staff`` is the ``StaffMember`` (``None`` for the
    unattributed bucket, whose ``display_name`` is
    ``"Unattributed"``).
    """

    staff: StaffMember | None
    display_name: str
    tips: Decimal


def _split_tip(tip, credits):
    """Split ``tip`` across ``{key: credit}`` pro-rata.

    Cents-exact: shares are floored to the cent and the
    leftover cents go one each to the largest fractional
    remainders, so the shares sum to ``tip`` exactly.
    """
    total = sum(credits.values(), ZERO)
    if total <= 0 or tip <= 0:
        return {}
    cents = int((tip * 100).to_integral_value(rounding=ROUND_FLOOR))
    shares, remainders, allocated = {}, [], 0
    for key, credit in credits.items():
        exact = Decimal(cents) * credit / total
        whole = int(exact.to_integral_value(rounding=ROUND_FLOOR))
        shares[key] = whole
        allocated += whole
        remainders.append((exact - whole, key))
    remainders.sort(key=lambda rk: (-rk[0], rk[1] is None, rk[1] or 0))
    for _frac, key in remainders[: cents - allocated]:
        shares[key] += 1
    return {
        key: (Decimal(value) / 100).quantize(_CENT)
        for key, value in shares.items()
        if value
    }


def tips_by_staff(salon, start, end):
    """Return per-staff tips for ``salon`` in a date window.

    ``start`` / ``end`` are inclusive bounds, as in
    :func:`insights.staff_revenue.revenue_by_staff`. Returns a
    list of :class:`StaffTips` rows ordered by tips descending
    then name; an unattributed row (``staff=None``) is included
    only when its total is non-zero. A reversed window returns
    an empty list. Money is Decimal throughout, never None.
    """
    tz = _salon_tz(salon)
    start_date = _as_date(start, tz)
    end_date = _as_date(end, tz)
    if end_date < start_date:
        return []
    start_dt = datetime.combine(start_date, time.min, tzinfo=tz)
    end_dt = datetime.combine(
        end_date + timedelta(days=1), time.min, tzinfo=tz
    )

    sales = (
        Sale.objects.filter(
            salon=salon, status=Sale.Status.COMPLETED, tip_amount__gt=0
        )
        .filter(
            Q(completed_at__gte=start_dt, completed_at__lt=end_dt)
            | Q(
                completed_at__isnull=True,
                created_at__gte=start_dt,
                created_at__lt=end_dt,
            )
        )
        .select_related("client")
        .order_by("id")
    )
    sales = list(sales)
    if not sales:
        return []
    items = (
        SaleItem.objects.filter(sale__in=sales)
        .order_by("sale_id", "id")
    )
    by_sale = {}
    for item in items:
        by_sale.setdefault(item.sale_id, []).append(item)

    candidates_by_key = _appointment_candidates_by_client_day(
        salon, start_dt, end_dt, tz
    )
    performer_ids = {
        item.performed_by_id
        for lines in by_sale.values()
        for item in lines
        if item.kind == SaleItem.Kind.SERVICE
        and item.performed_by_id is not None
    }
    performers = StaffMember.objects.filter(salon=salon).in_bulk(performer_ids)

    totals = {}
    staff_by_key = {}
    for sale in sales:
        lines = by_sale.get(sale.pk, [])
        fallback = _attribute_staff(
            sale, lines, tz=tz, candidates_by_key=candidates_by_key
        )
        credits = {}
        for item in lines:
            if item.kind != SaleItem.Kind.SERVICE:
                continue
            staff = fallback
            if item.performed_by_id is not None:
                staff = performers.get(item.performed_by_id)
            key = staff.pk if staff is not None else None
            if staff is not None:
                staff_by_key[key] = staff
            credits[key] = credits.get(key, ZERO) + item.line_total
        tip = sale.tip
        if sum(credits.values(), ZERO) > 0:
            shares = _split_tip(tip, credits)
        elif fallback is not None:
            shares = {fallback.pk: tip}
            staff_by_key[fallback.pk] = fallback
        else:
            shares = {None: tip}
        for key, amount in shares.items():
            totals[key] = totals.get(key, ZERO) + amount

    rows = []
    for key, amount in totals.items():
        if amount == ZERO:
            continue
        staff = staff_by_key.get(key)
        rows.append(
            StaffTips(
                staff=staff,
                display_name=(
                    staff.display_name
                    if staff is not None
                    else UNATTRIBUTED_NAME
                ),
                tips=amount,
            )
        )
    rows.sort(key=lambda row: (-row.tips, row.display_name))
    return rows
