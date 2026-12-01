"""Goal-gated payroll report: commission at goal, hourly below it.

Backend only, read-only. The pay rule (Mark, Mint, 2026-11-30):
each stylist has a daily service-revenue goal
(``StaffMember.daily_service_goal``, default $300). For a pay
period the goal scales by the days the stylist actually
worked — tracked time, not the roster — capped at four days'
worth: the period goal is ``daily goal x min(days worked,
4)``, so at the $300 default a stylist who works four or
more days faces a flat $1,200 period goal, and fewer days
pro-rate at the daily goal (3 days $900, 2 days $600).
Service revenue at or above the period goal earns commission
at the stylist's commission rate (default 43%) on that
service revenue. Below goal there is no commission: the
stylist is paid their fallback hourly rate (default $15)
per paid tracked hour instead. Rates are per-stylist, per
Mark's ruling (2026-11-30): a stylist's own
``StaffMember.payroll_commission_rate`` /
``payroll_fallback_hourly_rate`` override, when set on their
record, wins; when null, the salon-wide configuration
(``saloncore.Salon`` fields of the same names) applies.
Either way the rates a row was paid under are carried on
the row itself, for the record. Rates are never constants
here.

Ruling history: Mark first stated the rule with "$300/day"
and "a 5-day stylist needs $1,200" in the same breath, which
a plain daily-goal-x-days formula does not yield ($300 x 5 =
$1,500). Asked to settle it (2026-11-30), he ruled for the
flat $1,200 at five days, pro-rated at the daily goal below
five days — the four-day cap above is that settled rule.

Built on the existing feeds, re-querying none of their rows:
clocked minutes and the paid/unpaid break split come from
:func:`bookings.payroll_feed.payroll_feed`, days worked from
:func:`team.attendance_summary.attendance_summary` (distinct
local dates with at least one closed session), and service
revenue from :func:`insights.staff_revenue.revenue_by_staff`
(completed sales attributed to the stylist under that module's
rule; only its ``service_revenue`` counts toward the goal —
retail and series never do). Paid minutes are clocked minutes
minus unpaid break minutes, floored at zero: paid breaks stay
paid, as in the feed.

A stylist with revenue but no tracked days has no measurable
goal (the period goal would be $0): their row carries
``goal_met=None``, is paid on the hourly basis over zero paid
minutes, and is flagged ``revenue_without_tracked_time`` (plus
``no_tracked_days``) so a human reviews it — never silently
commissioned on a $0 goal. A stylist with a still-open session
is flagged ``open_session`` (that time is not yet counted).
Completed-sale revenue no stylist could be attributed is
reported separately as ``unattributed_service_revenue`` so it
is visible rather than dropped. Dates are inclusive local
dates in the salon timezone; ``None`` salon/date or a reversed
range returns an empty report, as in payroll_feed.

Tips ride along as their own column (Mark's rule: tips pass
through to the stylist and belong in every payroll run).
They come from :func:`insights.staff_tips.tips_by_staff` —
each completed sale's recorded tip split across the stylists
who performed its services, by their share of the sale's
service credit — and are added on top of the goal-gated pay
as ``total_due``. Tips never count toward the goal, the
commission base, or revenue: they are the guest's money for
the stylist, passed through whole. Tips no stylist could be
attributed are reported as ``unattributed_tips``.
"""
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP

from bookings.availability import _tz
from bookings.payroll_feed import payroll_feed
from insights.staff_revenue import revenue_by_staff
from insights.staff_tips import tips_by_staff
from saloncore.models import Salon
from team.attendance_summary import _as_date, attendance_summary
from team.models import StaffMember

__all__ = [
    "BASIS_COMMISSION",
    "BASIS_HOURLY",
    "PayrollReport",
    "StaffPayrollReportRow",
    "payroll_report",
]

BASIS_COMMISSION = "commission"
BASIS_HOURLY = "hourly"

FLAG_NO_TRACKED_DAYS = "no_tracked_days"
FLAG_OPEN_SESSION = "open_session"
FLAG_REVENUE_WITHOUT_TRACKED_TIME = "revenue_without_tracked_time"

_CENT = Decimal("0.01")
_ZERO = Decimal("0.00")


def _money(value):
    return Decimal(value).quantize(_CENT, rounding=ROUND_HALF_UP)


def _default(name):
    return Salon._meta.get_field(name).default


def _default_goal():
    return StaffMember._meta.get_field("daily_service_goal").default


def _member_goal(member):
    """The member's daily goal, a missing value read as the default.

    Rows written before ``daily_service_goal`` existed read
    back as None from schemaless NEDB — the same read-back law
    as ``checkout.models._recorded_discount``. A missing goal
    is the house default, never a crash in the goal test.
    """
    if member is not None and member.daily_service_goal is not None:
        return member.daily_service_goal
    return _default_goal()


@dataclass(frozen=True)
class StaffPayrollReportRow:
    staff_member_id: int = None
    staff_name: str = ""
    daily_service_goal: Decimal = _ZERO
    days_worked: int = 0
    period_goal: Decimal = _ZERO
    service_revenue: Decimal = _ZERO
    goal_met: object = None
    basis: str = BASIS_HOURLY
    actual_minutes: int = 0
    unpaid_break_minutes: int = 0
    paid_work_minutes: int = 0
    paid_hours: Decimal = _ZERO
    commission_rate: Decimal = Decimal("0.43")
    fallback_hourly_rate: Decimal = Decimal("15.00")
    pay_amount: Decimal = _ZERO
    tips: Decimal = _ZERO
    flags: tuple = ()

    @property
    def total_due(self):
        """Pay plus tips — what the stylist actually takes home."""
        return self.pay_amount + self.tips

    def as_dict(self):
        return {
            "staff_member_id": self.staff_member_id,
            "staff_name": self.staff_name,
            "daily_service_goal": str(self.daily_service_goal),
            "days_worked": self.days_worked,
            "period_goal": str(self.period_goal),
            "service_revenue": str(self.service_revenue),
            "goal_met": self.goal_met,
            "basis": self.basis,
            "actual_minutes": self.actual_minutes,
            "unpaid_break_minutes": self.unpaid_break_minutes,
            "paid_work_minutes": self.paid_work_minutes,
            "paid_hours": str(self.paid_hours),
            "commission_rate": str(self.commission_rate),
            "fallback_hourly_rate": str(self.fallback_hourly_rate),
            "pay_amount": str(self.pay_amount),
            "tips": str(self.tips),
            "total_due": str(self.total_due),
            "flags": list(self.flags),
        }


@dataclass(frozen=True)
class PayrollReport:
    salon: object = None
    start_date: object = None
    end_date: object = None
    commission_rate: Decimal = Decimal("0.43")
    fallback_hourly_rate: Decimal = Decimal("15.00")
    unattributed_service_revenue: Decimal = _ZERO
    unattributed_tips: Decimal = _ZERO
    by_staff: tuple = field(default_factory=tuple)

    unresolved_lines: tuple = field(default_factory=tuple)

    staff_count = property(lambda self: len(self.by_staff))
    total_pay = property(
        lambda self: sum((row.pay_amount for row in self.by_staff), _ZERO))
    total_tips = property(
        lambda self: sum((row.tips for row in self.by_staff), _ZERO))
    total_due = property(
        lambda self: sum((row.total_due for row in self.by_staff), _ZERO))
    total_service_revenue = property(
        lambda self: sum(
            (row.service_revenue for row in self.by_staff), _ZERO))

    def as_dict(self):
        return {
            "start_date": self.start_date.isoformat() if self.start_date else None,
            "end_date": self.end_date.isoformat() if self.end_date else None,
            "commission_rate": str(self.commission_rate),
            "fallback_hourly_rate": str(self.fallback_hourly_rate),
            "unattributed_service_revenue": str(
                self.unattributed_service_revenue),
            "unattributed_tips": str(self.unattributed_tips),
            "total_tips": str(self.total_tips),
            "total_due": str(self.total_due),
            "staff_count": self.staff_count,
            "total_service_revenue": str(self.total_service_revenue),
            "total_pay": str(self.total_pay),
            "by_staff": [row.as_dict() for row in self.by_staff],
        }


def payroll_report(salon, start_date, end_date=None, *, staff_member=None):
    """Return the goal-gated payroll report for ``salon`` over a range.

    Args:
        salon: ``saloncore.Salon``; ``None`` returns an empty report.
        start_date: first local date, inclusive.
        end_date: last local date, inclusive; defaults to ``start_date``.
        staff_member: optional ``team.StaffMember`` to scope to.
    """
    rates = {
        "commission_rate": _default("payroll_commission_rate"),
        "fallback_hourly_rate": _default("payroll_fallback_hourly_rate"),
    }
    if salon is None or start_date is None:
        return PayrollReport(salon=salon, **rates)
    # The salon row can predate the payroll fields too (same
    # NEDB read-back law): a missing salon rate reads as the
    # field default, exactly as the empty-report path above.
    rates = {
        "commission_rate": (
            salon.payroll_commission_rate
            if salon.payroll_commission_rate is not None
            else _default("payroll_commission_rate")),
        "fallback_hourly_rate": (
            salon.payroll_fallback_hourly_rate
            if salon.payroll_fallback_hourly_rate is not None
            else _default("payroll_fallback_hourly_rate")),
    }
    tz = _tz(salon)
    first = _as_date(start_date, tz)
    last = _as_date(end_date, tz) if end_date is not None else first
    if last < first:
        return PayrollReport(
            salon=salon, start_date=first, end_date=last, **rates)

    scope_pk = staff_member.pk if staff_member is not None else None

    feed = payroll_feed(salon, first, last, staff_member=staff_member)
    feed_by_pk = {row.staff_member_id: row for row in feed.by_staff}

    days_by_pk, open_by_pk, names = {}, {}, {}
    attendance = attendance_summary(salon, first, last)
    for entry in attendance.per_staff:
        if scope_pk is not None and entry.staff_member_id != scope_pk:
            continue
        names[entry.staff_member_id] = entry.display_name
        days_by_pk[entry.staff_member_id] = len(
            {s.day for s in entry.sessions if s.is_closed})
        open_by_pk[entry.staff_member_id] = entry.open_sessions

    revenue_by_pk, unattributed = {}, _ZERO
    unresolved_lines = []
    for row in revenue_by_staff(salon, first, last, unresolved_lines=unresolved_lines):
        if row.staff is None:
            if scope_pk is None:
                unattributed = row.service_revenue
            continue
        if scope_pk is not None and row.staff.pk != scope_pk:
            continue
        names.setdefault(row.staff.pk, row.display_name)
        revenue_by_pk[row.staff.pk] = row.service_revenue

    tips_by_pk, unattributed_tips = {}, _ZERO
    for tip_row in tips_by_staff(salon, first, last):
        if tip_row.staff is None:
            if scope_pk is None:
                unattributed_tips = tip_row.tips
            continue
        if scope_pk is not None and tip_row.staff.pk != scope_pk:
            continue
        names.setdefault(tip_row.staff.pk, tip_row.display_name)
        tips_by_pk[tip_row.staff.pk] = tip_row.tips

    pks = set(feed_by_pk) | set(days_by_pk) | set(revenue_by_pk) | set(tips_by_pk)
    if scope_pk is not None:
        pks &= {scope_pk}
    members = {
        m.pk: m for m in StaffMember.objects.filter(salon=salon, pk__in=pks)
    }
    for pk in pks:
        if pk in members:
            names[pk] = members[pk].display_name
        else:
            feed_row = feed_by_pk.get(pk)
            names.setdefault(pk, feed_row.staff_name if feed_row else "")

    rows = []
    for pk in sorted(pks, key=lambda pk: (names.get(pk, ""), pk)):
        member = members.get(pk)
        goal = _member_goal(member)
        feed_row = feed_by_pk.get(pk)
        actual = feed_row.actual_minutes if feed_row else 0
        unpaid = feed_row.unpaid_minutes if feed_row else 0
        paid_work_minutes = max(actual - unpaid, 0)
        days = days_by_pk.get(pk, 0)
        revenue = revenue_by_pk.get(pk, _ZERO)
        # Period goal: daily goal x days worked, capped at four
        # days' worth (Mark's ruling, 2026-11-30 — see docstring).
        period_goal = _money(goal * min(days, 4))
        flags = []
        if days == 0:
            goal_met = None
            basis = BASIS_HOURLY
            flags.append(FLAG_NO_TRACKED_DAYS)
            if revenue > 0:
                flags.append(FLAG_REVENUE_WITHOUT_TRACKED_TIME)
        elif revenue >= period_goal:
            goal_met, basis = True, BASIS_COMMISSION
        else:
            goal_met, basis = False, BASIS_HOURLY
        if open_by_pk.get(pk, 0):
            flags.append(FLAG_OPEN_SESSION)
        # Effective rates: the member's own override when set,
        # else the salon-wide rate (Mark, 2026-11-30).
        commission_rate = (
            member.payroll_commission_rate
            if member is not None
            and member.payroll_commission_rate is not None
            else rates["commission_rate"])
        fallback_rate = (
            member.payroll_fallback_hourly_rate
            if member is not None
            and member.payroll_fallback_hourly_rate is not None
            else rates["fallback_hourly_rate"])
        if basis == BASIS_COMMISSION:
            pay = _money(revenue * commission_rate)
        else:
            pay = _money(
                Decimal(paid_work_minutes) * fallback_rate / 60)
        rows.append(StaffPayrollReportRow(
            staff_member_id=pk, staff_name=names.get(pk, ""),
            daily_service_goal=_money(goal), days_worked=days,
            period_goal=period_goal, service_revenue=_money(revenue),
            goal_met=goal_met, basis=basis,
            actual_minutes=actual, unpaid_break_minutes=unpaid,
            paid_work_minutes=paid_work_minutes,
            paid_hours=_money(Decimal(paid_work_minutes) / 60),
            commission_rate=commission_rate,
            fallback_hourly_rate=fallback_rate,
            pay_amount=pay, tips=_money(tips_by_pk.get(pk, _ZERO)),
            flags=tuple(flags),
        ))
    return PayrollReport(
        salon=salon, start_date=first, end_date=last,
        unattributed_service_revenue=_money(unattributed),
        unattributed_tips=_money(unattributed_tips),
        unresolved_lines=tuple(unresolved_lines), by_staff=tuple(rows), **rates)
