import datetime
from decimal import Decimal

from django.test import TestCase

from bookings.models import Appointment, Break
from bookings.payroll_report import payroll_report
from checkout.models import Sale, SaleItem
from clients.models import Client
from saloncore.models import Salon, Service, ServiceCategory
from team.models import AttendanceRecord, StaffMember
from team.update_staff_member import update_staff_member

MON = datetime.date(2026, 11, 2)  # Monday
SUN = datetime.date(2026, 11, 8)
UTC = datetime.timezone.utc


def at(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=UTC)


def day(offset):
    return MON + datetime.timedelta(days=offset)


class PayrollReportTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")
        category = ServiceCategory.objects.create(salon=self.salon, name="Hair")
        self.cut = Service.objects.create(
            category=category, name="Haircut", service_minutes=45)
        self.client = Client.objects.create(
            salon=self.salon, first_name="Guest", last_name="One")
        self.dawn = StaffMember.objects.create(
            salon=self.salon, display_name="Dawn Davalos")

    def _session(self, staff, when, start=(9, 0), end=(17, 0)):
        AttendanceRecord.objects.create(
            staff_member=staff, event_type="check_in",
            recorded_at=at(when, *start))
        if end is not None:
            AttendanceRecord.objects.create(
                staff_member=staff, event_type="check_out",
                recorded_at=at(when, *end))

    def _week(self, staff, days=5):
        for offset in range(days):
            self._session(staff, day(offset))

    def _break(self, staff, start, minutes, paid):
        Break.objects.create(
            staff_member=staff, start=start,
            end=start + datetime.timedelta(minutes=minutes), paid=paid)

    def _sale(self, staff, when, amount, client=None):
        client = client or self.client
        start = at(when, 10)
        Appointment.objects.create(
            client=client, staff_member=staff, service=self.cut,
            start=start, end=start + datetime.timedelta(minutes=45),
            status=Appointment.Status.BOOKED)
        sale = Sale.objects.create(
            salon=self.salon, client=client, status=Sale.Status.COMPLETED)
        stamp = at(when, 12)
        Sale.objects.filter(pk=sale.pk).update(
            created_at=stamp, completed_at=stamp)
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, quantity=1,
            unit_price=Decimal(amount), service=self.cut)
        return sale

    def _row(self, report, staff):
        for row in report.by_staff:
            if row.staff_member_id == staff.pk:
                return row
        self.fail(f"no row for {staff.display_name}")

    def test_goal_exactly_met_pays_commission(self):
        self._week(self.dawn)
        self._sale(self.dawn, day(2), "1200.00")
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, self.dawn)
        self.assertEqual(row.daily_service_goal, Decimal("300.00"))
        self.assertEqual(row.days_worked, 5)
        # Period goal = daily goal x min(days worked, 4):
        # $300 x 4 = $1,200 (the cap; see module docstring).
        self.assertEqual(row.period_goal, Decimal("1200.00"))
        self.assertEqual(row.service_revenue, Decimal("1200.00"))
        self.assertIs(row.goal_met, True)
        self.assertEqual(row.basis, "commission")
        self.assertEqual(row.pay_amount, Decimal("516.00"))  # 43%
        self.assertEqual(row.flags, ())
        self.assertEqual(r.total_pay, Decimal("516.00"))
        self.assertEqual(r.commission_rate, Decimal("0.4300"))
        self.assertEqual(r.fallback_hourly_rate, Decimal("15.00"))

    def test_shared_ticket_counts_toward_each_performers_own_goal(self):
        second = StaffMember.objects.create(salon=self.salon, display_name="Second")
        for staff in (self.dawn, second):
            self._session(staff, MON)
        sale = self._sale(self.dawn, MON, "300.00")
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, performed_by=second,
            unit_price=Decimal("65.00"), service=self.cut,
        )
        report = payroll_report(self.salon, MON, SUN)
        dawn, other = self._row(report, self.dawn), self._row(report, second)
        self.assertEqual(report.total_service_revenue, Decimal("365.00"))
        self.assertEqual((dawn.service_revenue, dawn.basis),
                         (Decimal("300.00"), "commission"))
        self.assertEqual((other.service_revenue, other.basis),
                         (Decimal("65.00"), "hourly"))

    def test_goal_missed_by_one_dollar_pays_hourly(self):
        self._week(self.dawn)
        self._sale(self.dawn, day(2), "1199.00")
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, self.dawn)
        self.assertEqual(row.period_goal, Decimal("1200.00"))
        self.assertIs(row.goal_met, False)
        self.assertEqual(row.basis, "hourly")
        self.assertEqual(row.paid_work_minutes, 5 * 480)
        self.assertEqual(row.pay_amount, Decimal("600.00"))  # 40h x $15

    def test_period_goal_at_four_days(self):
        # Four worked days reach the cap exactly: 4 x $300.
        self._week(self.dawn, days=4)
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, self.dawn)
        self.assertEqual(row.days_worked, 4)
        self.assertEqual(row.period_goal, Decimal("1200.00"))

    def test_period_goal_capped_at_five_and_six_days(self):
        # Mark's settled rule (2026-11-30): the period goal caps
        # at four days' worth, so 5- and 6-day stylists both
        # face the flat $1,200 goal at the $300 default.
        six = StaffMember.objects.create(
            salon=self.salon, display_name="Six Day")
        self._week(self.dawn)        # 5 days
        self._week(six, days=6)      # 6 days
        r = payroll_report(self.salon, MON, SUN)
        dawn = self._row(r, self.dawn)
        self.assertEqual(dawn.days_worked, 5)
        self.assertEqual(dawn.period_goal, Decimal("1200.00"))
        six_row = self._row(r, six)
        self.assertEqual(six_row.days_worked, 6)
        self.assertEqual(six_row.period_goal, Decimal("1200.00"))

    def test_period_goal_prorated_at_three_days(self):
        # Below the cap the goal pro-rates at the daily goal:
        # 3 days x $300 = $900 (2 days -> $600 is pinned by
        # test_days_worked_counts_distinct_tracked_days).
        self._week(self.dawn, days=3)
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, self.dawn)
        self.assertEqual(row.days_worked, 3)
        self.assertEqual(row.period_goal, Decimal("900.00"))

    def test_custom_daily_goal_under_the_cap(self):
        # The cap scales with the daily goal: $500/day over a
        # 5-day week is a $2,000 period goal, not $2,500.
        update_staff_member(self.salon, self.dawn, daily_service_goal="500")
        self._week(self.dawn)
        self._sale(self.dawn, day(2), "2000.00")
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, self.dawn)
        self.assertEqual(row.daily_service_goal, Decimal("500.00"))
        self.assertEqual(row.period_goal, Decimal("2000.00"))
        self.assertIs(row.goal_met, True)
        self.assertEqual(row.pay_amount, Decimal("860.00"))  # 43% of $2,000

    def test_days_worked_counts_distinct_tracked_days(self):
        two = StaffMember.objects.create(
            salon=self.salon, display_name="Two A Day")
        self._session(two, day(0), (9, 0), (12, 0))
        self._session(two, day(0), (13, 0), (17, 0))
        self._session(two, day(1))
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, two)
        self.assertEqual(row.days_worked, 2)
        self.assertEqual(row.period_goal, Decimal("600.00"))

    def test_unpaid_breaks_excluded_from_paid_hours(self):
        self._session(self.dawn, day(0))
        self._break(self.dawn, at(day(0), 12), 60, paid=False)
        self._break(self.dawn, at(day(0), 15), 30, paid=True)
        self._sale(self.dawn, day(0), "100.00")  # below the $300 goal
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, self.dawn)
        self.assertIs(row.goal_met, False)
        self.assertEqual(row.actual_minutes, 480)
        self.assertEqual(row.unpaid_break_minutes, 60)
        # 480 clocked - 60 unpaid = 420 paid; the paid break stays paid.
        self.assertEqual(row.paid_work_minutes, 420)
        self.assertEqual(row.paid_hours, Decimal("7.00"))
        self.assertEqual(row.pay_amount, Decimal("105.00"))  # 7h x $15

    def test_revenue_without_tracked_days_is_flagged(self):
        ghost = StaffMember.objects.create(
            salon=self.salon, display_name="Ghost Stylist", active=False)
        self._sale(ghost, day(1), "500.00")
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, ghost)
        self.assertEqual(row.days_worked, 0)
        self.assertEqual(row.service_revenue, Decimal("500.00"))
        self.assertIsNone(row.goal_met)
        self.assertEqual(row.basis, "hourly")
        self.assertEqual(row.pay_amount, Decimal("0.00"))
        self.assertIn("no_tracked_days", row.flags)
        self.assertIn("revenue_without_tracked_time", row.flags)

    def test_rates_come_from_salon_configuration(self):
        self.salon.payroll_commission_rate = Decimal("0.5000")
        self.salon.payroll_fallback_hourly_rate = Decimal("20.00")
        self.salon.save()
        self._week(self.dawn)
        self._sale(self.dawn, day(2), "1500.00")
        hourly = StaffMember.objects.create(
            salon=self.salon, display_name="Hourly One")
        self._session(hourly, day(0))
        self._sale(hourly, day(0), "100.00")
        r = payroll_report(self.salon, MON, SUN)
        self.assertEqual(self._row(r, self.dawn).pay_amount,
                         Decimal("750.00"))  # 50% of $1,500
        self.assertEqual(self._row(r, hourly).pay_amount,
                         Decimal("160.00"))  # 8h x $20

    def test_stylist_rate_overrides_beat_salon_defaults(self):
        # Mark (2026-11-30): rates are per-stylist when set on
        # the member's record; the salon rates are the fallback.
        update_staff_member(self.salon, self.dawn,
                            payroll_commission_rate="0.5000")
        hourly = StaffMember.objects.create(
            salon=self.salon, display_name="Hourly One")
        update_staff_member(self.salon, hourly,
                            payroll_fallback_hourly_rate="20.00")
        self._week(self.dawn)
        self._sale(self.dawn, day(2), "1500.00")  # over the $1,200 goal
        self._session(hourly, day(0))
        self._sale(hourly, day(0), "100.00")  # below the $300 goal
        r = payroll_report(self.salon, MON, SUN)
        dawn = self._row(r, self.dawn)
        self.assertEqual(dawn.commission_rate, Decimal("0.5000"))
        self.assertEqual(dawn.fallback_hourly_rate, Decimal("15.00"))
        self.assertEqual(dawn.pay_amount, Decimal("750.00"))  # 50%
        other = self._row(r, hourly)
        self.assertEqual(other.commission_rate, Decimal("0.4300"))
        self.assertEqual(other.fallback_hourly_rate, Decimal("20.00"))
        self.assertEqual(other.pay_amount, Decimal("160.00"))  # 8h x $20
        # The report header still carries the salon-wide rates.
        self.assertEqual(r.commission_rate, Decimal("0.4300"))
        self.assertEqual(r.fallback_hourly_rate, Decimal("15.00"))

    def test_custom_daily_goal_and_unattributed_revenue(self):
        update_staff_member(self.salon, self.dawn, daily_service_goal="250")
        self._session(self.dawn, day(0))
        self._session(self.dawn, day(1))
        self._sale(self.dawn, day(1), "500.00")
        stranger = Client.objects.create(
            salon=self.salon, first_name="No", last_name="Appointment")
        sale = Sale.objects.create(
            salon=self.salon, client=stranger, status=Sale.Status.COMPLETED)
        stamp = at(day(3), 12)
        Sale.objects.filter(pk=sale.pk).update(
            created_at=stamp, completed_at=stamp)
        SaleItem.objects.create(
            sale=sale, kind=SaleItem.Kind.SERVICE, quantity=1,
            unit_price=Decimal("75.00"), service=self.cut)
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, self.dawn)
        self.assertEqual(row.daily_service_goal, Decimal("250.00"))
        self.assertEqual(row.period_goal, Decimal("500.00"))
        self.assertIs(row.goal_met, True)
        self.assertEqual(row.pay_amount, Decimal("215.00"))  # 43% of $500
        self.assertEqual(r.unattributed_service_revenue, Decimal("75.00"))

    def test_open_session_flagged_and_scoping(self):
        self._session(self.dawn, day(0), (9, 0), None)
        r = payroll_report(self.salon, MON, SUN)
        row = self._row(r, self.dawn)
        self.assertEqual(row.days_worked, 0)
        self.assertIn("open_session", row.flags)
        only = payroll_report(self.salon, MON, SUN, staff_member=self.dawn)
        self.assertEqual([r.staff_member_id for r in only.by_staff],
                         [self.dawn.pk])

    def test_empty_reversed_and_none(self):
        self.assertEqual(payroll_report(None, MON).by_staff, ())
        self.assertEqual(payroll_report(self.salon, SUN, MON).by_staff, ())
        empty = payroll_report(self.salon, MON, SUN)
        row = self._row(empty, self.dawn)
        self.assertEqual((row.days_worked, row.pay_amount), (0, Decimal("0.00")))
        self.assertEqual(row.as_dict()["flags"], ["no_tracked_days"])
