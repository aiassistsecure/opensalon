"""Import held deposits from a previous system's deposit extract.

Usage:
    python manage.py import_deposits PATH [--salon NAME]
        [--salon-id ID] [--dry-run]

The book (clients, appointments) can be fully imported while the
money guests already paid toward future visits stays invisible —
and then checkout charges those guests twice. This command closes
that gap: it reads one JSON file in the deposit extract's own
shape (a list of records, one per deposit taken) and records each
as a :class:`checkout.Deposit` held against its imported
appointment and client, so the day book can show the money on
file and checkout applies it instead of taking it again.

The extract this shape comes from is derived from the previous
system's settled transactions: one record per deposit, carrying
the appointment and client ids in that system's own id space
(the same ids ``import_appointments`` / ``import_clients``
stored as ``external_id``), the deposit amount, the date the
money was taken, and the transaction id of the taking sale.

Mapping — only what the source truly carries:

* ``appointmentId`` -> the appointment, resolved by
  ``Appointment.external_id`` among this salon's book (via its
  clients, who are salon-scoped). ``clientId`` -> the client, by
  ``Client.external_id`` scoped to the salon. A record whose
  appointment does not resolve is skipped and counted under
  ``unmatched_appointment``; one whose client does not resolve,
  under ``unmatched_client``; one whose client resolves to a
  different client than the appointment's own, under
  ``client_mismatch`` — money is never hung on a guessed link.
* ``transactionId`` -> ``Deposit.external_reference``: the
  taking system's own id for the sale that took the money.
  One such transaction can hold deposits toward several
  appointments at once (a guest books two visits in a single
  online checkout — in Mint's extract, 7 of the 20 records
  share their transaction id with a sibling deposit), so the
  idempotency key is the transaction id together with the
  appointment id: a record whose pair is already on a deposit
  of this salon is counted under ``deposits_existing`` and
  never duplicated, while a sibling deposit toward another
  appointment imports as its own record. A record with no
  transaction id cannot be keyed, so it is skipped and
  counted under ``records_without_id``.
* ``depositAmount`` -> ``Deposit.amount``, read as ``Decimal``
  from the JSON value's own text (never through float
  arithmetic) and quantized to cents. A missing, unreadable,
  or non-positive amount skips the record under
  ``invalid_amount``.
* ``depositPurchasedDate`` (YYYY-MM-DD) -> ``purchased_at``,
  the start of that day in the salon's timezone. An unparseable
  date never loses the money: the deposit imports with no
  purchase moment and is counted under
  ``purchase_dates_unparsed``.
* ``description`` -> ``Deposit.description`` (truncated to the
  field's limit, as the source's own text can run long). The
  remaining keys (``appointmentPrice``, names, times,
  ``purchaseType``) are context the extract carries for humans;
  the appointment's own record already holds them, so they are
  named in ``MAPPED_KEYS``' complement by the dry-run report
  rather than stored twice.

The salon must already exist (by ``--salon-id``, else by
``--salon`` name, else the only salon): a deposit is meaningless
against a book that has not been imported, so this command never
creates one. Progress is printed to stderr as the import goes —
one READ line for the source file and an IMPORTING line every
50 records — so stdout keeps its contracts: one IMPORT_SUMMARY
line and one IMPORT_SKIPPED line accounting for everything not
imported (the ``import_transactions_csv`` precedent).

With ``--dry-run`` the file is parsed and classified exactly as
for a real import but NOTHING is written: a JSON dry-run report
from ``saloncore.dry_run`` is printed to stdout first, followed
by the same IMPORT_SUMMARY / IMPORT_SKIPPED lines a real run
would print, their counts read as would-create counts, and the
command exits 0.
"""
import json
from collections import defaultdict
from datetime import datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.management.base import BaseCommand, CommandError

from bookings.models import Appointment
from checkout.models import Deposit
from clients.models import Client
from saloncore.dry_run import build_dry_run_reports
from saloncore.models import Salon

# Every source key this importer actually maps. Anything else in a
# source record is reported as unmapped by --dry-run so nothing is
# silently dropped without being named first.
MAPPED_KEYS = frozenset({
    "appointmentId", "clientId", "transactionId", "depositAmount",
    "depositPurchasedDate", "description",
})

_CENT = Decimal("0.01")


def _money(value):
    """A deposit amount as Decimal, or None when unreadable.

    JSON numbers arrive as int/float; ``str`` of either is the
    shortest exact text (``22.73`` -> ``'22.73'``), so the Decimal
    is built from the value's own digits, never from float
    arithmetic. Booleans are not amounts.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, ValueError):
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def _salon_tz(salon):
    try:
        return ZoneInfo(salon.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _purchased_at(raw, tz):
    """The purchase date's start of day in the salon's timezone."""
    try:
        day = datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        return None
    return datetime.combine(day, time(0, 0), tzinfo=tz)


class Command(BaseCommand):
    help = (
        "Import held deposits from a JSON deposit extract "
        "(one record per deposit taken) into a salon whose "
        "clients and appointments are already imported."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "path",
            help="Path to the deposit extract JSON file "
                 "(a list of deposit records).",
        )
        parser.add_argument(
            "--salon",
            default=None,
            help="Salon name to import into (the salon must "
                 "already exist).",
        )
        parser.add_argument(
            "--salon-id",
            type=int,
            default=None,
            help="Salon id to import into; takes precedence over "
                 "--salon when both are given.",
        )
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Print a JSON dry-run report (saloncore.dry_run) "
                 "for the source file plus the IMPORT_SUMMARY / "
                 "IMPORT_SKIPPED counts a real run would produce, "
                 "and write nothing.")

    def _resolve_salon(self, options):
        salon_id = options.get("salon_id")
        if salon_id is not None:
            try:
                return Salon.objects.get(pk=salon_id)
            except Salon.DoesNotExist:
                raise CommandError(f"No salon with id {salon_id}.")
        name = options.get("salon")
        if name:
            try:
                return Salon.objects.get(name=name)
            except Salon.DoesNotExist:
                raise CommandError(f"No salon named {name!r}.")
            except Salon.MultipleObjectsReturned:
                raise CommandError(
                    f"More than one salon named {name!r}; "
                    "pass --salon-id."
                )
        salons = list(Salon.objects.order_by("pk"))
        if len(salons) == 1:
            return salons[0]
        if not salons:
            raise CommandError("No salon exists to import into.")
        raise CommandError(
            "More than one salon exists; pass --salon <name> or "
            f"--salon-id <id> ({' ,'.join(f'{s.pk}={s.name}' for s in salons)})."
        )

    def handle(self, *args, **options):
        salon = self._resolve_salon(options)
        path = Path(options["path"])
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise CommandError(f"Cannot read deposits file {path}: {exc}")
        except json.JSONDecodeError as exc:
            raise CommandError(f"Deposits file {path} is not valid JSON: {exc}")
        if not isinstance(records, list):
            raise CommandError(
                f"Deposits file {path} must hold a JSON list of records."
            )
        self.stderr.write(f"READ {path.name}: {len(records)} records")

        if options["dry_run"]:
            self.stdout.write(json.dumps(
                build_dry_run_reports({str(path): (records, MAPPED_KEYS)}),
                indent=2, sort_keys=True))

        tz = _salon_tz(salon)
        clients = {
            c.external_id: c
            for c in Client.objects.filter(salon=salon).exclude(external_id="")
        }
        appointments = {
            a.external_id: a
            for a in Appointment.objects.filter(
                client__salon=salon
            ).exclude(external_id="").select_related("client")
        }
        known_keys = set(
            Deposit.objects.filter(salon=salon)
            .exclude(external_reference="")
            .values_list("external_reference", "appointment__external_id")
        )

        stats = defaultdict(int)
        stats["amount_created"] = Decimal("0")
        for index, record in enumerate(records, start=1):
            if index % 50 == 0:
                self.stderr.write(
                    f"IMPORTING {index}/{len(records)} deposits "
                    f"— deposits_created={stats['deposits_created']} so far"
                )
            stats["records"] += 1
            if not isinstance(record, dict):
                stats["invalid_records"] += 1
                continue
            txn_id = str(record.get("transactionId") or "").strip()
            if not txn_id:
                stats["records_without_id"] += 1
                continue
            appt_ref = str(record.get("appointmentId") or "").strip()
            key = (txn_id, appt_ref)
            if key in known_keys:
                stats["deposits_existing"] += 1
                continue
            appointment = appointments.get(appt_ref)
            if appointment is None:
                stats["unmatched_appointment"] += 1
                continue
            client = clients.get(str(record.get("clientId") or "").strip())
            if client is None:
                stats["unmatched_client"] += 1
                continue
            if appointment.client_id != client.pk:
                stats["client_mismatch"] += 1
                continue
            amount = _money(record.get("depositAmount"))
            if amount is None:
                stats["invalid_amount"] += 1
                continue
            purchased_at = _purchased_at(
                record.get("depositPurchasedDate"), tz
            )
            if purchased_at is None:
                stats["purchase_dates_unparsed"] += 1
            if not options["dry_run"]:
                try:
                    Deposit.objects.create(
                        salon=salon,
                        client=client,
                        appointment=appointment,
                        amount=amount,
                        external_reference=txn_id,
                        description=str(
                            record.get("description") or ""
                        )[:200],
                        purchased_at=purchased_at,
                    )
                except Exception as exc:  # one bad record never
                    # aborts the import — it is counted, named,
                    # and left for a later re-run.
                    stats["failed"] += 1
                    self.stderr.write(
                        f"FAILED deposit {txn_id}: {exc}"
                    )
                    continue
            known_keys.add(key)
            stats["deposits_created"] += 1
            stats["amount_created"] += amount

        self.stdout.write("IMPORT_SUMMARY " + json.dumps(
            {
                "records": stats["records"],
                "deposits_created": stats["deposits_created"],
                "deposits_existing": stats["deposits_existing"],
                "amount_created": str(stats["amount_created"]),
                "purchase_dates_unparsed": stats["purchase_dates_unparsed"],
                "salon": salon.name,
            }, sort_keys=True))
        self.stdout.write("IMPORT_SKIPPED " + json.dumps(
            {
                "unmatched_appointment": stats["unmatched_appointment"],
                "unmatched_client": stats["unmatched_client"],
                "client_mismatch": stats["client_mismatch"],
                "records_without_id": stats["records_without_id"],
                "invalid_amount": stats["invalid_amount"],
                "invalid_records": stats["invalid_records"],
                "failed": stats["failed"],
            }, sort_keys=True))
        if options["dry_run"]:
            self.stdout.write(
                f"Dry run: no deposits were imported from {path}"
            )
        else:
            self.stdout.write(f"Imported deposits from {path}")
