"""Reconcile GoDaddy Tap to Pay charges against awaiting tickets.

Usage:
    python manage.py reconcile_godaddy --salon-id ID
        [--format text|json]

Polls the salon's GoDaddy Transactions API (the salon's own
credentials, from the ``OPENSALON_GODADDY_*`` settings) and runs
:func:`checkout.godaddy.reconcile_godaddy`: each completed charge
that matches an awaiting GoDaddy ticket — exact amount, inside
the match window — settles that ticket with the real transaction
id. Charges no ticket claims are printed as unallocated (they are
also on the ``GoDaddyTransaction`` ledger for the cashup
unallocated report); they are never dropped silently.

With ``--format json`` the command prints exactly one JSON object
carrying the same facts as the text output (money as strings,
never floats). An unknown salon or missing GoDaddy configuration
raises ``CommandError``.
"""
import json

from django.core.management.base import BaseCommand, CommandError

from checkout.godaddy import GoDaddyNotConfigured, reconcile_godaddy
from saloncore.models import Salon


class Command(BaseCommand):
    help = "Match GoDaddy Tap to Pay charges to awaiting checkout tickets."

    def add_arguments(self, parser):
        parser.add_argument(
            "--salon-id", type=int, required=True,
            help="Id of the salon whose GoDaddy charges to reconcile.",
        )
        parser.add_argument(
            "--format", dest="format", choices=["text", "json"],
            default="text",
            help="Output format: text (default) or json.",
        )

    def handle(self, *args, **options):
        try:
            salon = Salon.objects.get(pk=options["salon_id"])
        except Salon.DoesNotExist as exc:
            raise CommandError(
                f"No salon with id {options['salon_id']}."
            ) from exc
        try:
            report = reconcile_godaddy(salon)
        except GoDaddyNotConfigured as exc:
            raise CommandError(str(exc)) from exc
        matched = [
            {
                "payment_id": payment.pk,
                "sale_id": payment.sale_id,
                "amount": str(payment.amount),
                "transaction_id": ledger.transaction_id,
            }
            for payment, ledger in report.matched
        ]
        unallocated = [
            {
                "transaction_id": row.transaction_id,
                "amount": str(row.amount),
                "occurred_at": row.occurred_at.isoformat(),
                "entry_method": row.entry_method,
            }
            for row in report.unallocated
        ]
        if options.get("format") == "json":
            self.stdout.write(json.dumps({
                "salon_id": salon.pk,
                "salon": str(salon),
                "matched": matched,
                "unallocated": unallocated,
            }))
            return
        self.stdout.write(
            f"GoDaddy reconciliation for salon {salon.pk} ({salon})"
        )
        if matched:
            for row in matched:
                self.stdout.write(
                    f"Settled: sale #{row['sale_id']} — {row['amount']} "
                    f"via transaction {row['transaction_id']}"
                )
        else:
            self.stdout.write("Settled: none")
        if unallocated:
            self.stdout.write("Unallocated GoDaddy transactions:")
            for row in unallocated:
                self.stdout.write(
                    f"  {row['transaction_id']} — {row['amount']} "
                    f"at {row['occurred_at']}"
                )
        else:
            self.stdout.write("Unallocated: none")
