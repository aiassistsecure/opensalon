from decimal import Decimal

from django.test import TestCase

from saloncore.models import Salon
from team.add_staff_member import add_staff_member, validate_add_staff_member
from team.models import StaffMember
from team.update_staff_member import (
    update_staff_member, validate_update_staff_member)


class DailyServiceGoalTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Mint", timezone="UTC")

    def test_default_goal_is_300(self):
        member = StaffMember.objects.create(
            salon=self.salon, display_name="Plain")
        self.assertEqual(member.daily_service_goal, Decimal("300.00"))
        added = add_staff_member(self.salon, "Added")
        self.assertEqual(added.daily_service_goal, Decimal("300.00"))

    def test_add_with_explicit_goal(self):
        member = add_staff_member(
            self.salon, "Dawn Davalos", daily_service_goal="350.50")
        self.assertEqual(member.daily_service_goal, Decimal("350.50"))
        cleaned = validate_add_staff_member(
            self.salon, "Dry Run", daily_service_goal=275)
        self.assertEqual(cleaned["daily_service_goal"], Decimal("275.00"))
        self.assertFalse(
            StaffMember.objects.filter(display_name="Dry Run").exists())

    def test_add_rejects_bad_goals(self):
        for bad in ("-1", "abc", True, Decimal("NaN")):
            with self.assertRaises(ValueError):
                add_staff_member(self.salon, "Bad", daily_service_goal=bad)
        self.assertFalse(
            StaffMember.objects.filter(display_name="Bad").exists())

    def test_update_sets_goal(self):
        member = add_staff_member(self.salon, "Dawn Davalos")
        update_staff_member(self.salon, member, daily_service_goal="425")
        member.refresh_from_db()
        self.assertEqual(member.daily_service_goal, Decimal("425.00"))
        cleaned = validate_update_staff_member(
            self.salon, member, daily_service_goal="10.005")
        self.assertEqual(cleaned["daily_service_goal"], Decimal("10.01"))

    def test_update_rejects_negative_goal(self):
        member = add_staff_member(self.salon, "Dawn Davalos")
        with self.assertRaises(ValueError):
            update_staff_member(
                self.salon, member, daily_service_goal="-0.01")
        member.refresh_from_db()
        self.assertEqual(member.daily_service_goal, Decimal("300.00"))
