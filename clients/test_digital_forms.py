"""Tests for DF-1 digital forms foundation.

Synthetic in-test records only — no real salon/client data.
Covers FormTemplate / FormSubmission CRUD scoped by salon,
submissions stored on the client record, PatchTestRecord expiry
logic, and the salon_data export/import round-trip (founding
rule: anything a salon can enter, it can fully export).
"""
import io
import json
import tempfile
from datetime import date, timedelta

from django.core.management import call_command
from django.test import TestCase

from clients.models import (
    Client,
    FormSubmission,
    FormTemplate,
    PatchTestRecord,
)
from saloncore.models import Salon

FIELDS = [
    {"key": "allergies", "label": "Allergies", "type": "text",
     "required": True},
    {"key": "consent", "label": "Consent", "type": "boolean",
     "required": True},
]


class DigitalFormsTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Forms Salon")
        self.other = Salon.objects.create(name="Other Salon")
        self.client = Client.objects.create(
            salon=self.salon, external_id="cli-1",
            first_name="Ada", last_name="Example")
        self.other_client = Client.objects.create(
            salon=self.other, first_name="Bob", last_name="Other")
        self.template = FormTemplate.objects.create(
            salon=self.salon, name="Color Consultation", fields=FIELDS)

    def test_template_scoped_by_salon(self):
        FormTemplate.objects.create(
            salon=self.other, name="Other Form", fields=[])
        mine = FormTemplate.objects.filter(salon=self.salon)
        self.assertEqual([t.name for t in mine], ["Color Consultation"])
        self.assertEqual(self.template.fields, FIELDS)
        self.assertTrue(self.template.active)
        self.assertEqual(self.salon.form_templates.count(), 1)

    def test_submission_stored_on_client_record(self):
        sub = FormSubmission.objects.create(
            client=self.client, template=self.template,
            answers={"allergies": "none", "consent": True})
        self.assertIsNotNone(sub.submitted_at)
        self.assertEqual(
            list(self.client.form_submissions.all()), [sub])
        self.assertEqual(
            sub.answers, {"allergies": "none", "consent": True})
        self.assertEqual(self.template.submissions.count(), 1)
        self.assertEqual(self.other_client.form_submissions.count(), 0)

    def test_patch_test_current_before_expiry(self):
        record = PatchTestRecord.objects.create(
            client=self.client, performed_on=date(2026, 1, 1),
            result="negative", expires_on=date(2026, 7, 1))
        self.assertTrue(record.is_current(date(2026, 1, 1)))
        self.assertTrue(record.is_current(date(2026, 6, 30)))
        self.assertTrue(record.is_current(date(2026, 7, 1)))

    def test_patch_test_stale_after_expiry(self):
        record = PatchTestRecord.objects.create(
            client=self.client, performed_on=date(2026, 1, 1),
            result="negative", expires_on=date(2026, 7, 1))
        self.assertFalse(record.is_current(date(2026, 7, 2)))
        self.assertFalse(
            record.is_current(date(2026, 7, 1) + timedelta(days=30)))
        self.assertFalse(record.is_current(date(2025, 12, 31)))
        self.assertEqual(
            list(self.client.patch_tests.all()), [record])


class DigitalFormsRoundTripTests(TestCase):
    def setUp(self):
        self.salon = Salon.objects.create(name="Round Trip Salon")
        self.client = Client.objects.create(
            salon=self.salon, external_id="cli-9",
            first_name="Rae", last_name="Trip")
        self.template = FormTemplate.objects.create(
            salon=self.salon, name="Intake", fields=FIELDS)
        self.submission = FormSubmission.objects.create(
            client=self.client, template=self.template,
            answers={"allergies": "ppd", "consent": True})
        self.patch = PatchTestRecord.objects.create(
            client=self.client, performed_on=date(2026, 2, 1),
            result="negative", expires_on=date(2026, 8, 1))

    def test_export_import_round_trip(self):
        fh = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        fh.close()
        call_command(
            "export_salon_data", fh.name, stdout=io.StringIO())
        with open(fh.name, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data["form_templates"]), 1)
        self.assertEqual(data["form_templates"][0]["fields"], FIELDS)
        self.assertEqual(len(data["form_submissions"]), 1)
        self.assertEqual(
            data["form_submissions"][0]["answers"],
            {"allergies": "ppd", "consent": True})
        self.assertEqual(len(data["patch_test_records"]), 1)
        self.assertEqual(
            data["patch_test_records"][0]["expires_on"], "2026-08-01")

        Salon.objects.all().delete()
        self.assertEqual(FormTemplate.objects.count(), 0)
        call_command("import_salon_data", fh.name, stdout=io.StringIO())

        template = FormTemplate.objects.get(name="Intake")
        self.assertEqual(template.fields, FIELDS)
        self.assertTrue(template.active)
        sub = FormSubmission.objects.get()
        self.assertEqual(sub.template, template)
        self.assertEqual(sub.client.external_id, "cli-9")
        self.assertEqual(
            sub.answers, {"allergies": "ppd", "consent": True})
        self.assertEqual(
            sub.submitted_at, self.submission.submitted_at)
        patch = PatchTestRecord.objects.get()
        self.assertEqual(patch.result, "negative")
        self.assertEqual(patch.expires_on, date(2026, 8, 1))
        self.assertTrue(patch.is_current(date(2026, 5, 1)))
        self.assertFalse(patch.is_current(date(2026, 9, 1)))
