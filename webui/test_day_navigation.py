from datetime import date
from django.test import SimpleTestCase
from django.urls import reverse
from .views import _day_navigation
from .tests import WebuiTestBase


class CalendarStepTests(SimpleTestCase):
    def test_month_end_and_year_boundaries(self):
        self.assertEqual(_day_navigation(date(2028, 1, 31))[-1],
                         ("Month", date(2027, 12, 31), date(2028, 2, 29)))
        self.assertEqual(_day_navigation(date(2026, 12, 31))[-1],
                         ("Month", date(2026, 11, 30), date(2027, 1, 31)))


class DayNavigationTests(WebuiTestBase):
    def test_page_and_fragment_link_to_all_six_dates(self):
        for route in ("daybook", "daybook_fragment"):
            page = self.client.get(reverse("webui:" + route), {"date": "2026-03-31", "status": "booked"})
            for target in ("2026-03-30", "2026-04-01", "2026-03-24", "2026-04-07", "2026-02-28", "2026-04-30"):
                self.assertContains(page, "?date=" + target + "&amp;status=booked")
