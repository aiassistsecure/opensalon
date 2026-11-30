"""Run a cashup (close-out) for a salon.

Usage:
    python manage.py run_cashup --salon-id ID
        --since ISO-DATETIME --until ISO-DATETIME
        [--note TEXT] [--dry-run] [--format text|json]

With ``--format json`` the command prints exactly one JSON
object to stdout carrying the same facts as the default text
output (money as strings, never floats); the default ``text``
output is unchanged.

With ``--dry-run`` nothing is created: the command prints the
tender totals a real run over the same period WOULD record --
computed by the read-only :func:`checkout.cashup.compute_tender_totals`
(the same function the service snapshots) and broken down
gross / refunds / voids / net by the read-only
:func:`checkout.cashup_detail.cashup_detail` service -- and
creates no ``Cashup``.

Thin wrapper around the existing
:func:`checkout.cashup.run_cashup` service: the salon is
resolved by id, the datetimes are parsed, and both are passed
to the service verbatim -- the created ``Cashup`` snapshot is
what the summary prints, so command and service can never
disagree -- one source of truth.

A cashup is a snapshot, not a lock: closing more than once a
day is fine, and this command locks nothing. Invalid input --
an unknown salon, an unparseable datetime, or a period the
service rejects -- raises ``CommandError``. Core stays
provider-agnostic -- no payment-provider SDK, field, or name
appears here.

One addition: when the GoDaddy reconciler's ledger holds charges
inside the period that no ticket claimed, they are printed (text)
or carried under ``unallocated_godaddy`` (json) as the cashup
unallocated report, so money a provider took that the till cannot
account for is named at close-out, never dropped. When there are
none, the output is exactly what it has always been.
"""
import datetime
import json
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.management.base import BaseCommand, CommandError

from checkout.cashup import compute_tender_totals, run_cashup
from checkout.cashup_detail import cashup_detail
from saloncore.models import Salon


def _unallocated(salon, since, until):
    """The period's unallocated GoDaddy charges (may be empty)."""
    from checkout.godaddy import unallocated_transactions

    return unallocated_transactions(salon, since, until)


def _unallocated_payload(rows):
    return [
        {
            "transaction_id": row.transaction_id,
            "amount": str(row.amount),
            "occurred_at": row.occurred_at.isoformat(),
            "entry_method": row.entry_method,
        }
        for row in rows
    ]


def _write_unallocated(stdout, rows):
    if not rows:
        return
    stdout.write("Unallocated GoDaddy transactions:")
    for row in rows:
        stdout.write(
            f"  {row.transaction_id}: {row.amount} "
            f"at {row.occurred_at.isoformat()}"
        )


def _tz_for(salon):
    try:
        return ZoneInfo(getattr(salon, "timezone", None) or "UTC")
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return ZoneInfo("UTC")


def _parse_datetime(value, salon, label):
    if isinstance(value, datetime.datetime):
        parsed = value
    else:
        text = str(value).strip()
        try:
            parsed = datetime.datetime.fromisoformat(
                text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise CommandError(
                f"Invalid {label} {value!r}; expected an ISO datetime."
            ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_tz_for(salon))
    return parsed


class Command(BaseCommand):
    help = "Run a cashup (close-out snapshot) for a salon."

    def add_arguments(self, parser):
        parser.add_argument(
            "--salon-id", type=int, required=True,
            help="Id of the salon to run the cashup for.",
        )
        parser.add_argument(
            "--since", required=True,
            help="Period start, ISO datetime (inclusive).",
        )
        parser.add_argument(
            "--until", required=True,
            help="Period end, ISO datetime (inclusive).",
        )
        parser.add_argument(
            "--note", default="",
            help="Optional note stored on the cashup.",
        )
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Preview only: print the tender totals a cashup "
                 "over this period would record and create no "
                 "Cashup.",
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
        since = _parse_datetime(options["since"], salon, "since")
        until = _parse_datetime(options["until"], salon, "until")
        if options.get("dry_run"):
            if until < since:
                raise CommandError(
                    "cashup period end must not be before its start")
            totals = compute_tender_totals(salon, since, until)
            try:
                detail = cashup_detail(salon, since, until)
            except (TypeError, ValueError) as exc:
                raise CommandError(str(exc)) from exc
            total = sum(totals.values(), Decimal("0.00"))
            unallocated = _unallocated(salon, since, until)
            if options.get("format") == "json":
                self.stdout.write(json.dumps({
                    "cashup_id": None,
                    "salon_id": salon.pk,
                    "salon": str(salon),
                    "period_start": since.isoformat(),
                    "period_end": until.isoformat(),
                    "business_date": since.date().isoformat(),
                    "tender_totals": {
                        method: str(amount)
                        for method, amount in sorted(totals.items())
                    },
                    "total": str(total),
                    "detail": {
                        "gross": str(detail.gross),
                        "refunds": str(detail.refunds),
                        "voids": str(detail.voids),
                        "net": str(detail.net),
                    },
                    "note": options["note"] or "",
                    "dry_run": True,
                    **({"unallocated_godaddy": _unallocated_payload(unallocated)}
                       if unallocated else {}),
                }))
                return
            self.stdout.write(
                f"Dry run: no cashup created for salon {salon.pk} "
                f"({salon}): {since.isoformat()} to {until.isoformat()}"
            )
            if totals:
                tenders = ", ".join(
                    f"{method}: {amount}"
                    for method, amount in sorted(totals.items())
                )
            else:
                tenders = "(none)"
            self.stdout.write(f"Tender totals: {tenders}")
            self.stdout.write(f"Total: {total}")
            self.stdout.write(
                f"Detail: gross {detail.gross}, refunds "
                f"{detail.refunds}, voids {detail.voids}, "
                f"net {detail.net}"
            )
            _write_unallocated(self.stdout, unallocated)
            if options["note"]:
                self.stdout.write(f"Note: {options['note']}")
            return
        try:
            cashup = run_cashup(
                salon, since, until, note=options["note"] or "")
        except (TypeError, ValueError) as exc:
            raise CommandError(str(exc)) from exc
        unallocated = _unallocated(salon, since, until)
        if options.get("format") == "json":
            self.stdout.write(json.dumps({
                "cashup_id": cashup.pk,
                "salon_id": salon.pk,
                "salon": str(salon),
                "period_start": cashup.period_start.isoformat(),
                "period_end": cashup.period_end.isoformat(),
                "business_date": cashup.period_start.date().isoformat(),
                "tender_totals": {
                    method: str(amount)
                    for method, amount in sorted(
                        cashup.tender_totals.items())
                },
                "total": str(cashup.total),
                "note": cashup.note or "",
                "dry_run": False,
                **({"unallocated_godaddy": _unallocated_payload(unallocated)}
                   if unallocated else {}),
            }))
            return
        self.stdout.write(
            f"Cashup #{cashup.pk} for salon {salon.pk} ({salon}): "
            f"{cashup.period_start.isoformat()} to "
            f"{cashup.period_end.isoformat()}"
        )
        if cashup.tender_totals:
            tenders = ", ".join(
                f"{method}: {amount}"
                for method, amount in sorted(
                    cashup.tender_totals.items())
            )
        else:
            tenders = "(none)"
        self.stdout.write(f"Tender totals: {tenders}")
        self.stdout.write(f"Total: {cashup.total}")
        _write_unallocated(self.stdout, unallocated)
        if cashup.note:
            self.stdout.write(f"Note: {cashup.note}")
