from decimal import Decimal

from django.test import TestCase

from saloncore.models import Salon
from team.add_staff_member import add_staff_member, validate_add_staff_member
from team.models import StaffMember
from team.update_staff_member import (
    update_staff_member, validate_update_staff_member)


class PayrollRateOverrideTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")

    def test_default_is_null_inherit(self):
        member = StaffMember.objects.create(
            salon=self.salon, display_name="Plain")
        self.assertIsNone(member.payroll_commission_rate)
        self.assertIsNone(member.payroll_fallback_hourly_rate)
        added = add_staff_member(self.salon, "Added")
        self.assertIsNone(added.payroll_commission_rate)
        self.assertIsNone(added.payroll_fallback_hourly_rate)

    def test_add_with_explicit_rates(self):
        member = add_staff_member(
            self.salon, "Dawn Davalos", payroll_commission_rate="0.5",
            payroll_fallback_hourly_rate="18.5")
        self.assertEqual(member.payroll_commission_rate, Decimal("0.5000"))
        self.assertEqual(
            member.payroll_fallback_hourly_rate, Decimal("18.50"))
        cleaned = validate_add_staff_member(
            self.salon, "Dry Run", payroll_commission_rate=0.25)
        self.assertEqual(
            cleaned["payroll_commission_rate"], Decimal("0.2500"))
        self.assertFalse(
            StaffMember.objects.filter(display_name="Dry Run").exists())

    def test_add_rejects_bad_rates(self):
        for bad in ("-0.01", "1.01", "abc", True, Decimal("NaN")):
            with self.assertRaises(ValueError):
                add_staff_member(
                    self.salon, "Bad", payroll_commission_rate=bad)
        for bad in ("-1", "abc", True, Decimal("NaN")):
            with self.assertRaises(ValueError):
                add_staff_member(
                    self.salon, "Bad", payroll_fallback_hourly_rate=bad)
        self.assertFalse(
            StaffMember.objects.filter(display_name="Bad").exists())

    def test_update_sets_rates(self):
        member = add_staff_member(self.salon, "Dawn Davalos")
        update_staff_member(self.salon, member,
                            payroll_commission_rate="0.475",
                            payroll_fallback_hourly_rate="16")
        member.refresh_from_db()
        self.assertEqual(member.payroll_commission_rate, Decimal("0.4750"))
        self.assertEqual(
            member.payroll_fallback_hourly_rate, Decimal("16.00"))
        cleaned = validate_update_staff_member(
            self.salon, member, payroll_commission_rate="0.33333")
        self.assertEqual(
            cleaned["payroll_commission_rate"], Decimal("0.3333"))

    def test_update_rejects_bad_rates(self):
        member = add_staff_member(self.salon, "Dawn Davalos")
        with self.assertRaises(ValueError):
            update_staff_member(
                self.salon, member, payroll_commission_rate="2")
        with self.assertRaises(ValueError):
            update_staff_member(
                self.salon, member, payroll_fallback_hourly_rate="-0.01")
        member.refresh_from_db()
        self.assertIsNone(member.payroll_commission_rate)
        self.assertIsNone(member.payroll_fallback_hourly_rate)
