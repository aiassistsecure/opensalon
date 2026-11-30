"""import_deposits: held deposits from the previous system's extract.

The fixture's first two records are verbatim from Mint's real
2026-11-30 deposit extract (same ids, amounts, dates, wording) —
the shape is the contract. Around them sit the edge records:
a duplicate, an unmatched appointment, an unmatched client, a
client/appointment mismatch, a record with no transaction id,
a non-positive amount, and an unparseable purchase date.
"""
import datetime
import json
import tempfile
from decimal import Decimal
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from bookings.models import Appointment
from checkout.models import Deposit
from clients.models import Client
from saloncore.models import Salon
from team.models import StaffMember

RECORD_KARI = {
    "appointmentDate": "2026-12-02",
    "startTime": "17:00:00.000",
    "clientName": "Kari Zahorik",
    "staffName": "Marisa Evans",
    "serviceName": "Women's Haircut",
    "appointmentPrice": 75.0,
    "depositAmount": 30.0,
    "depositPurchasedDate": "2026-11-17",
    "purchaseType": "SALE",
    "description": "Online Booking Deposit (Women's Haircut)",
    "appointmentId": "cG8737LipQHr10HeqryiNg",
    "transactionId": "aNuXWxQNIPmlXKnYBUIavA",
    "clientId": "6wo6AtZaoUboCzVYuBvjBg",
}

RECORD_ELIZABETH = {
    "appointmentDate": "2027-01-11",
    "startTime": "16:25:00.000",
    "clientName": "Elizabeth Doten",
    "staffName": "Marisa Evans",
    "serviceName": "Women's Haircut",
    "appointmentPrice": 75.0,
    "depositAmount": 22.73,
    "depositPurchasedDate": "2026-10-21",
    "purchaseType": "SALE",
    "description": "Appointment Deposit (Women's Haircut)",
    "appointmentId": "CY7ALl79nef5ikX64xFFDw",
    "transactionId": "X7H6eVjEv7lt_2qpCom0RQ",
    "clientId": "nVn3c6sJtd5j8enuDDo1ug",
}


def _record(**overrides):
    record = dict(RECORD_KARI)
    record.update(overrides)
    return record


class ImportDepositsTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(
            name="Mint On The Avenue", timezone="America/New_York"
        )
        self.staff = StaffMember.objects.create(
            salon=self.salon, display_name="Marisa Evans"
        )
        self.kari = Client.objects.create(
            salon=self.salon, first_name="Kari", last_name="Zahorik",
            external_id="6wo6AtZaoUboCzVYuBvjBg",
        )
        self.elizabeth = Client.objects.create(
            salon=self.salon, first_name="Elizabeth", last_name="Doten",
            external_id="nVn3c6sJtd5j8enuDDo1ug",
        )
        start = timezone.make_aware(datetime.datetime(2026, 12, 2, 17, 0))
        self.appt_kari = Appointment.objects.create(
            client=self.kari, staff_member=self.staff,
            start=start, end=start + datetime.timedelta(hours=1),
            status="confirmed", external_id="cG8737LipQHr10HeqryiNg",
        )
        start = timezone.make_aware(datetime.datetime(2027, 1, 11, 16, 25))
        self.appt_elizabeth = Appointment.objects.create(
            client=self.elizabeth, staff_member=self.staff,
            start=start, end=start + datetime.timedelta(hours=1),
            status="confirmed", external_id="CY7ALl79nef5ikX64xFFDw",
        )

    def _write(self, records):
        handle = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        )
        with handle:
            json.dump(records, handle)
        return handle.name

    def _run(self, records, *extra_args):
        out, err = StringIO(), StringIO()
        call_command(
            "import_deposits", self._write(records),
            *extra_args, stdout=out, stderr=err,
        )
        lines = out.getvalue().splitlines()
        summary = json.loads(
            next(l[len("IMPORT_SUMMARY "):] for l in lines
                 if l.startswith("IMPORT_SUMMARY "))
        )
        skipped = json.loads(
            next(l[len("IMPORT_SKIPPED "):] for l in lines
                 if l.startswith("IMPORT_SKIPPED "))
        )
        return summary, skipped

    def _full_extract(self):
        return [
            RECORD_KARI,
            RECORD_ELIZABETH,
            dict(RECORD_KARI),  # the same deposit twice in one file
            _record(appointmentId="no-such-appt", transactionId="txn-x1"),
            _record(clientId="no-such-client", transactionId="txn-x2"),
            _record(
                appointmentId="CY7ALl79nef5ikX64xFFDw",
                transactionId="txn-x3",
            ),  # Kari's id on Elizabeth's appointment: mismatch
            _record(transactionId=""),
            _record(transactionId="txn-x4", depositAmount=-5),
            _record(
                transactionId="txn-x5", depositAmount=10,
                depositPurchasedDate="not-a-date",
            ),
            # Kari's transaction id again, but toward Elizabeth's
            # appointment: one taking sale can hold deposits for
            # several appointments (7 of the real extract's 20
            # records share a transaction id with a sibling), so
            # this is a new deposit, not an existing one.
            _record(
                appointmentId="CY7ALl79nef5ikX64xFFDw",
                clientId="nVn3c6sJtd5j8enuDDo1ug",
                depositAmount=12.50,
            ),
        ]

    def test_import_creates_deposits_keyed_on_transaction_id(self):
        summary, skipped = self._run(self._full_extract())
        self.assertEqual(summary["records"], 10)
        self.assertEqual(summary["deposits_created"], 4)
        self.assertEqual(summary["deposits_existing"], 1)
        self.assertEqual(summary["amount_created"], "75.23")
        self.assertEqual(summary["purchase_dates_unparsed"], 1)
        self.assertEqual(skipped["unmatched_appointment"], 1)
        self.assertEqual(skipped["unmatched_client"], 1)
        self.assertEqual(skipped["client_mismatch"], 1)
        self.assertEqual(skipped["records_without_id"], 1)
        self.assertEqual(skipped["invalid_amount"], 1)
        self.assertEqual(skipped["failed"], 0)

        self.assertEqual(Deposit.objects.count(), 4)
        sibling = Deposit.objects.get(
            external_reference="aNuXWxQNIPmlXKnYBUIavA",
            appointment=self.appt_elizabeth,
        )
        self.assertEqual(sibling.amount, Decimal("12.50"))
        self.assertEqual(sibling.client, self.elizabeth)
        kari = Deposit.objects.get(
            external_reference="aNuXWxQNIPmlXKnYBUIavA",
            appointment=self.appt_kari,
        )
        self.assertEqual(kari.amount, Decimal("30.00"))
        self.assertEqual(kari.appointment, self.appt_kari)
        self.assertEqual(kari.client, self.kari)
        self.assertEqual(kari.status, Deposit.Status.HELD)
        self.assertEqual(
            kari.description, "Online Booking Deposit (Women's Haircut)"
        )
        local = kari.purchased_at.astimezone(ZoneInfo("America/New_York"))
        self.assertEqual(local.date(), datetime.date(2026, 11, 17))
        self.assertEqual((local.hour, local.minute), (0, 0))
        elizabeth = Deposit.objects.get(
            external_reference="X7H6eVjEv7lt_2qpCom0RQ"
        )
        self.assertEqual(elizabeth.amount, Decimal("22.73"))
        undated = Deposit.objects.get(external_reference="txn-x5")
        self.assertIsNone(undated.purchased_at)
        self.assertEqual(undated.amount, Decimal("10.00"))
        total = sum(d.amount for d in Deposit.objects.all())
        self.assertEqual(total, Decimal("75.23"))

    def test_rerun_creates_nothing_twice(self):
        self._run(self._full_extract())
        summary, skipped = self._run(self._full_extract())
        self.assertEqual(summary["deposits_created"], 0)
        self.assertEqual(summary["deposits_existing"], 5)
        self.assertEqual(summary["amount_created"], "0")
        self.assertEqual(Deposit.objects.count(), 4)
        self.assertEqual(skipped["unmatched_appointment"], 1)
        self.assertEqual(skipped["client_mismatch"], 1)

    def test_dry_run_writes_nothing(self):
        summary, _skipped = self._run(self._full_extract(), "--dry-run")
        self.assertEqual(summary["deposits_created"], 4)
        self.assertEqual(Deposit.objects.count(), 0)

    def test_salon_can_be_named(self):
        summary, _skipped = self._run(
            [RECORD_KARI], "--salon", "Mint On The Avenue"
        )
        self.assertEqual(summary["deposits_created"], 1)
        self.assertEqual(summary["salon"], "Mint On The Avenue")

    def test_real_extract_shape_all_records(self):
        """Every record of the real extract's shape, against a book
        carrying all twenty appointments and clients, imports —
        the full $615.75, to the cent."""
        source = (
            Path.home()
            / "workspace/your_files/mint-full-export"
            / "future-deposits-fresh-2026-11-30.json"
        )
        if not source.exists():
            self.skipTest("real extract not present on this machine")
        records = json.loads(source.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 20)
        clients = {
            self.kari.external_id: self.kari,
            self.elizabeth.external_id: self.elizabeth,
        }
        appointments = {
            self.appt_kari.external_id: self.appt_kari,
            self.appt_elizabeth.external_id: self.appt_elizabeth,
        }
        start = timezone.make_aware(datetime.datetime(2026, 12, 1, 9, 0))
        for record in records:
            client = clients.get(record["clientId"])
            if client is None:
                client = Client.objects.create(
                    salon=self.salon, first_name=record["clientName"],
                    external_id=record["clientId"],
                )
                clients[record["clientId"]] = client
            if record["appointmentId"] not in appointments:
                appointments[record["appointmentId"]] = (
                    Appointment.objects.create(
                        client=client, staff_member=self.staff,
                        start=start, end=start + datetime.timedelta(hours=1),
                        status="confirmed",
                        external_id=record["appointmentId"],
                    )
                )
        summary, skipped = self._run(records)
        self.assertEqual(summary["deposits_created"], 20)
        self.assertEqual(summary["amount_created"], "615.75")
        self.assertEqual(skipped["unmatched_appointment"], 0)
        self.assertEqual(skipped["unmatched_client"], 0)
        self.assertEqual(skipped["client_mismatch"], 0)
        total = sum(d.amount for d in Deposit.objects.all())
        self.assertEqual(total, Decimal("615.75"))
