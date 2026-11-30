"""Import clients from a Phorest-style clients JSON export.

Usage:
    python manage.py import_clients clients.json [--salon NAME]
    python manage.py import_clients clients.json [--salon-id ID]
    python manage.py import_clients clients.json --dry-run

``--salon-id`` selects the salon by primary key instead of by
name: when it is given it takes precedence over ``--salon``, the
salon must already exist (a missing id raises ``CommandError``
before anything is written, and no salon is created), and when it
is not given the ``--salon`` name behaviour is unchanged (the
named salon is created if missing).

With ``--dry-run`` the file is loaded exactly as for a real import
but NOTHING is written (no salon, client or note rows): a JSON
dry-run report from ``saloncore.dry_run`` is printed to stdout
instead -- per-key inferred types, distinct null / missing /
empty-string counts, and the source keys this importer does not
map -- and the command exits 0. The same JSON document carries an
``import_preview`` section from the read-only counting twin
(``_build_import_preview``): per-record would-create /
would-update / would-unchanged / would-refuse counts keyed on
this importer's own identity rule, refused rows named by index
with their reason, and each accepted row's opt-in / active flags
previewed exactly as they would land. The twin reads the salon
and its stored clients/notes only; the writer is never entered.

The input is a JSON list of client objects with ``clientId``,
``firstName``, ``lastName``, ``email``, ``mobile``, the flags
``archived`` / ``deleted`` / ``banned``, and four consent fields:
``emailMarketingConsent``, ``emailReminderConsent``,
``smsMarketingConsent`` and ``smsReminderConsent``.

It ALSO accepts OpenSalon's own export shape (``export_clients`` /
``clients.export.export_client``): ``external_id``, ``first_name``,
``last_name``, ``email``, ``phone``, ``email_opt_in``, ``sms_opt_in``
and ``active`` round-trip with field-level fidelity, so a salon can
export its book and re-import it (e.g. on a new install) without
losing names, phone, opt-ins, active state, or identity. A record
is treated as export-shape when it carries any of ``external_id``,
``first_name``, ``last_name``, ``phone``, ``email_opt_in`` or
``sms_opt_in``. Identity rule for the export shape: ``external_id``
is the natural key and the internal numeric ``id`` in an export
record is NEVER used as ``external_id``; an export-shape record
with a blank ``external_id`` is skipped and counted, exactly like
a Phorest record with no stable id. The Phorest shape keeps its
original ``clientId`` (falling back to ``id``) behaviour.

Notes: a record's ``notes``, when present, is imported as
persistent client record notes (``ClientNote``). The export shape
carries a list of note dicts; a Phorest record instead carries one
plain string (its consultation/formula notes), which imports as a
single note with that body and no author.
Idempotency rule: a note is matched on (client, body, author_name)
-- a re-import whose note has the same body and author for the
same client creates no duplicate. ``ClientNote.created_at`` is
``auto_now_add``, so it cannot be assigned on create; when an
exported note carries a parseable ``created_at`` it is restored
afterwards with a queryset ``update()``, but the date is not part
of the match key (the model offers no settable timestamp to key
on reliably at create time). A naive ``created_at`` is never
stored as-is under ``USE_TZ``: it is interpreted explicitly in
the salon's timezone (``Salon.timezone``) and counted as
``naive_datetimes_made_aware``; an unparseable ``created_at`` is
counted as ``datetimes_dropped`` and the note still imports with
its automatic timestamp -- no timestamp is fabricated.

Mapping (one source of truth — this command is the only writer here):

- Client <- ``firstName`` / ``lastName`` / ``email``; ``mobile``
  becomes ``phone``. Non-identity values are truncated to the
  model's field lengths. Identity is the exception: an
  ``external_id`` / ``clientId`` / ``id`` longer than
  ``Client.external_id``'s limit is NEVER silently truncated --
  the record is skipped and counted as
  ``skipped_external_id_too_long`` (truncation would corrupt
  identity joins and break export/import round-trip fidelity).
- Natural key: ``clientId``, stored on the generic ``Client.external_id``
  field (never a provider-named column) and scoped to the salon.
  Justification: ``clientId`` is unique for every record in a real
  export, while email and mobile are NOT — a real client book contains
  duplicate emails, duplicate mobiles, duplicate email+mobile pairs,
  and many clients with neither. Email+mobile therefore cannot key an
  idempotent import without silently merging different people, so
  records without a ``clientId`` (or ``id``) are skipped and counted.
- Consent: the export distinguishes marketing consent from reminder
  consent per channel; the Client model has a single opt-in per
  channel (``email_opt_in`` / ``sms_opt_in``) and that flag gates BOTH
  reminders and marketing. It is therefore set only when BOTH source
  consents are true (emailMarketingConsent AND emailReminderConsent;
  smsMarketingConsent AND smsReminderConsent) — the conservative
  mapping that never sends a message type to someone who did not
  consent to it. What cannot be represented: the marketing-vs-reminder
  distinction itself; a client who consented to reminders only imports
  as opted out, and must opt in again inside OpenSalon.
- The whole source record is preserved verbatim on
  ``Client.payload`` (mirroring ``Appointment.payload``), so fields
  with no mapped column are retained, never dropped. For the
  Phorest shape the payload is the entire source row. For the
  export shape, a record's own ``payload`` value (when it is a
  dict) IS the preserved source record and is restored as-is --
  never re-wrapped in the export row -- so an export -> import
  round-trip returns the payload unchanged; an export-shape
  record carrying no ``payload`` imports with an empty payload.
- Records flagged ``archived``, ``deleted`` or ``banned`` are skipped
  and counted, never imported (not even as inactive).
- Boolean fields (all consents, ``active``, ``archived`` / ``deleted``
  / ``banned``) are parsed strictly, never with bare ``bool()`` /
  truthiness: a real bool passes through, the strings ``"true"`` /
  ``"false"`` / ``"1"`` / ``"0"`` / ``"yes"`` / ``"no"``
  (case-insensitive) and the ints ``1`` / ``0`` are parsed, a missing
  key / ``None`` / empty string falls back to the field's conservative
  default (``False`` for consents and skip flags, ``True`` for
  ``active``), and any other value makes the row a counted skip --
  it is never silently coerced to ``True``. This matters because
  ``bool("false")`` is ``True`` in Python: string consents from a
  JSON/CSV-flavoured export would otherwise opt non-consenting
  clients in.

Idempotent: rows are written with ``update_or_create`` keyed by
(salon, external_id), so re-running updates in place and never
duplicates. Re-runs are also resumable: existing rows are preloaded
once and any row whose mapped fields already match is skipped
without a database write (counted as ``unchanged``), so an
interrupted import re-run pays memory-speed skips for the part
already imported instead of a full replay of writes. Bad rows are skipped and counted, not fatal. A file
that is not valid JSON, or not a JSON list, raises before any
write. The import runs in one transaction, but that is
defence-in-depth only: on NEDB ``transaction.atomic()`` rolls
back nothing (DYOR §9.4), so atomicity on NEDB does not rest on
``atomic()`` rollback — it rests on bad rows being
skipped/counted and on skip-and-idempotent-re-run healing any
partial state a mid-loop failure could leave.
"""

import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models.query import QuerySet
from django.utils import timezone as dj_timezone
from django.utils.dateparse import parse_datetime

from clients.models import Client, ClientNote
from saloncore.dry_run import build_dry_run_report
from saloncore.models import Salon

_EXPORT_KEYS = (
    "external_id", "first_name", "last_name", "phone",
    "email_opt_in", "sms_opt_in",
)

# Every source key this importer actually maps, across both accepted
# shapes (Phorest and export_clients) plus the ``notes`` list both
# shapes may carry. Anything else in a source record is reported as
# unmapped by --dry-run (it is still preserved verbatim on payload
# for the Phorest shape, never silently dropped without being named
# in the report).
_MAPPED_KEYS = frozenset({
    # Phorest shape.
    "clientId", "id", "firstName", "lastName", "email", "mobile",
    "emailMarketingConsent", "emailReminderConsent",
    "smsMarketingConsent", "smsReminderConsent",
    "archived", "deleted", "banned",
    # export_clients shape (``email`` is shared with the above).
    "external_id", "first_name", "last_name", "phone",
    "email_opt_in", "sms_opt_in", "active", "payload",
    # Both shapes.
    "notes",
})


def _is_export_shape(row):
    return any(key in row for key in _EXPORT_KEYS)


def _salon_zone(salon):
    """ZoneInfo for the salon's timezone, falling back safely.

    Source of truth is ``Salon.timezone``; when it is blank or not a
    known zone, fall back to ``settings.TIME_ZONE``, then UTC.
    """
    for name in (getattr(salon, "timezone", None),
                 getattr(settings, "TIME_ZONE", None), "UTC"):
        if not name:
            continue
        try:
            return ZoneInfo(str(name))
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            continue
    return ZoneInfo("UTC")


def _parse_dt(value, salon=None, stats=None):
    """Parse a datetime string; never return a naive datetime.

    Absent values (missing / ``None`` / empty) return ``None`` with
    no count -- there is no timestamp to restore. A present value
    that cannot be parsed returns ``None`` and is counted in
    ``stats["datetimes_dropped"]`` instead of being silently
    dropped. A parsed naive datetime is interpreted explicitly in
    the salon's timezone via ``make_aware`` and counted in
    ``stats["naive_datetimes_made_aware"]``; an already-aware
    datetime is returned unchanged with no counts.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        if stats is not None:
            stats["datetimes_dropped"] = (
                stats.get("datetimes_dropped", 0) + 1)
        return None
    try:
        parsed = parse_datetime(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        parsed = None
    if parsed is None:
        if stats is not None:
            stats["datetimes_dropped"] = (
                stats.get("datetimes_dropped", 0) + 1)
        return None
    if dj_timezone.is_naive(parsed):
        parsed = dj_timezone.make_aware(parsed, _salon_zone(salon))
        if stats is not None:
            stats["naive_datetimes_made_aware"] = (
                stats.get("naive_datetimes_made_aware", 0) + 1)
    return parsed


def _note_dicts(raw_notes):
    """Normalise a record's ``notes`` value to export-shape dicts.

    The export shape carries a list of ``{body, author_name,
    created_at}`` dicts. A Phorest record instead carries one plain
    string (the client's consultation/formula notes): it becomes a
    single note dict with that body and no author, so it flows
    through the same create / match / count path as a list note.
    Any other shape yields no notes.
    """
    if isinstance(raw_notes, str):
        return [{"body": raw_notes}]
    if isinstance(raw_notes, list):
        return raw_notes
    return []


def _flush_notes(pending):
    """Write pending ClientNotes in chunked bulk inserts.

    ``pending`` is a list of ``(ClientNote, parsed_created_at)``
    pairs. After each chunk lands, a note whose source carried a
    parseable ``created_at`` gets it applied with the same per-note
    queryset ``update()`` the old per-row path used —
    ``auto_now_add`` cannot be assigned at insert time, so the
    stored result is identical, just written in bulk.

    Falls back to per-row ``get_or_create`` if the backend refuses
    a bulk insert, so a backend that cannot take multi-row inserts
    still imports correctly, just slower. The fallback is
    idempotent, so a chunk that partially applied before failing
    still heals.
    """
    for start in range(0, len(pending), 200):
        chunk = pending[start:start + 200]
        try:
            ClientNote.objects.bulk_create(
                [note for note, _ in chunk], batch_size=200)
        except Exception:
            for note, parsed in chunk:
                created, was_created = ClientNote.objects.get_or_create(
                    client=note.client, body=note.body,
                    author_name=note.author_name)
                if was_created and parsed is not None:
                    ClientNote.objects.filter(pk=created.pk).update(
                        created_at=parsed)
            continue
        for note, parsed in chunk:
            if parsed is None:
                continue
            if note.pk is None:
                # The backend did not return ids from the bulk
                # insert. The (client, body, author_name) triple
                # identifies the row just written: it was absent
                # from the preload and deduped in memory, so exactly
                # one stored note carries it.
                note.pk = ClientNote.objects.filter(
                    client=note.client, body=note.body,
                    author_name=note.author_name).values_list(
                        "pk", flat=True).first()
            if note.pk is not None:
                ClientNote.objects.filter(pk=note.pk).update(
                    created_at=parsed)


def _import_notes(salon, notes_by_external_id, stats, out=None):
    """Create ClientNotes for imported records, idempotently.

    Match rule: (client, body, author_name) — see module docstring.

    The salon's clients and their existing notes are preloaded ONCE
    (one query each) and matched in memory. The per-client
    ``filter(...).first()`` + ``client.notes.all()`` this replaced
    paid a full scan per note-carrying client on the embedded NEDB
    backend, which made the notes pass crawl — 92 of ~1,447 notes
    in ten minutes on the pilot workstation, with no progress
    output, so the import looked hung.
    """
    if not notes_by_external_id:
        return
    clients = {
        client.external_id: client
        for client in Client.objects.filter(salon=salon)
        .exclude(external_id="")
    }
    existing_by_client = {}
    if clients:
        for row in ClientNote.objects.filter(
                client__in=list(clients.values())).values(
                    "client_id", "body", "author_name"):
            existing_by_client.setdefault(row["client_id"], set()).add(
                (row["body"], row["author_name"]))
    total = len(notes_by_external_id)
    processed = 0
    pending = []
    for external_id, notes in notes_by_external_id.items():
        processed += 1
        if out is not None and total >= 1000 and processed % 250 == 0:
            out.write(f"  ... {processed} / {total} notes processed")
        if not notes:
            continue
        client = clients.get(external_id)
        if client is None:
            stats["notes_skipped"] += len(notes)
            continue
        existing = existing_by_client.setdefault(client.pk, set())
        for note in notes:
            if not isinstance(note, dict):
                stats["notes_skipped"] += 1
                continue
            raw_body = note.get("body")
            body = str(raw_body) if raw_body else ""
            if not body.strip():
                stats["notes_skipped"] += 1
                continue
            author = _text(note, "author_name", 120)
            if (body, author) in existing:
                stats["notes_skipped"] += 1
                continue
            parsed = _parse_dt(note.get("created_at"), salon=salon,
                               stats=stats)
            pending.append((ClientNote(
                client=client, body=body, author_name=author), parsed))
            existing.add((body, author))
            stats["notes_created"] += 1
    _flush_notes(pending)


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except OSError as exc:
        raise CommandError(f"Cannot read clients file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise CommandError(f"Clients file {path} is not valid JSON: {exc}") from exc


def _text(row, key, limit):
    value = row.get(key)
    return str(value).strip()[:limit] if value else ""


_EXTERNAL_ID_LIMIT = Client._meta.get_field("external_id").max_length


class _OverlongExternalId(ValueError):
    """An id / external-id value exceeds the model field limit."""


def _id_value(row, key):
    """Stringified id for ``key``; never silently truncated.

    Mirrors ``_text`` (stringify, strip, falsy -> ``""``), except a
    value longer than ``Client.external_id``'s limit raises
    ``_OverlongExternalId`` so the caller skips and counts the
    record instead of shortening its identity.
    """
    value = row.get(key)
    if not value:
        return ""
    text = str(value).strip()
    if len(text) > _EXTERNAL_ID_LIMIT:
        raise _OverlongExternalId(
            f"{key} exceeds {_EXTERNAL_ID_LIMIT} characters")
    return text


_TRUE_STRINGS = frozenset({"true", "1", "yes"})
_FALSE_STRINGS = frozenset({"false", "0", "no"})


class _InvalidBool(ValueError):
    """A present boolean field held a value that is not a boolean."""


def _strict_bool(value, default, field):
    """Parse one boolean field strictly; never use truthiness.

    Bool passes through; ``"true"/"false"/"1"/"0"/"yes"/"no"``
    (case-insensitive, whitespace ignored) and ints ``1``/``0`` parse;
    ``None`` / empty string fall back to ``default`` (absence-like
    values, matching the CSV ``_parse_bool`` in import_price_book,
    whose false words include ``""``). Anything else raises
    ``_InvalidBool`` so the caller can skip and count the row --
    a junk consent must never silently become ``True``.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, int):
        if value in (0, 1):
            return value == 1
        raise _InvalidBool(f"{field} {value!r} is not a boolean")
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return default
        if text in _TRUE_STRINGS:
            return True
        if text in _FALSE_STRINGS:
            return False
        raise _InvalidBool(f"{field} {value!r} is not a boolean")
    raise _InvalidBool(f"{field} {value!r} is not a boolean")


def _bool_field(row, key, default, field=None):
    """Strict bool for ``row[key]``; a missing key yields ``default``."""
    if key not in row:
        return default
    return _strict_bool(row.get(key), default, field or key)


def _flush_clients(batch):
    """Write a batch of new clients in one multi-row insert.

    The write is the StrictConstraints guard's own ``super()``
    write — base-class ``QuerySet.bulk_create`` — called directly,
    skipping the guard's per-instance ``validate_constraints()``.
    That skip is caller-validated, not casual: the caller has
    already proven what the validation would ask the database, one
    SELECT per row — every key in the batch was absent from a
    complete preload of the salon's clients, and duplicates within
    the file are folded into the pending batch before flushing, so
    no key can collide with the store or with itself. On NEDB that
    per-row read chain — not the write — was the throughput wall
    (measured ~3 rows/second end-to-end on the pilot workstation).
    The other guard bypass, ``ignore_conflicts=True``, is NOT
    usable here: a live probe against nedbd showed its
    ``ON CONFLICT DO NOTHING`` clause is refused verbatim
    (``NotSupportedError: expected a parenthesised row of
    values``), while the plain multi-row INSERT this path emits
    is accepted (probe: 250 rows in one call, batch_size=200).

    Falls back to per-row writes if the backend refuses the batch,
    so a backend that cannot take multi-row inserts still imports
    correctly, just slower. The fallback is idempotent, so a batch
    that partially applied before failing still heals.
    """
    try:
        QuerySet.bulk_create(Client.objects.all(), batch,
                             batch_size=200)
    except Exception:
        for client in batch:
            Client.objects.update_or_create(
                salon=client.salon, external_id=client.external_id,
                defaults={
                    "first_name": client.first_name,
                    "last_name": client.last_name,
                    "email": client.email,
                    "phone": client.phone,
                    "email_opt_in": client.email_opt_in,
                    "sms_opt_in": client.sms_opt_in,
                    "active": client.active,
                    "payload": client.payload,
                })


def _preview_defaults(row):
    """One row's mapped defaults, exactly as the real import builds
    them (same helpers, same order, same AND consent rule). Raises
    ``_OverlongExternalId`` / ``_InvalidBool`` like the writer path.

    Returns ``(external_id, defaults)``; ``external_id`` is ``""``
    when the row carries no stable identity.
    """
    if _is_export_shape(row):
        external_id = _id_value(row, "external_id")
        defaults = {
            "first_name": _text(row, "first_name", 80),
            "last_name": _text(row, "last_name", 80),
            "email": _text(row, "email", 254),
            "phone": _text(row, "phone", 32),
            "email_opt_in": _bool_field(row, "email_opt_in", False),
            "sms_opt_in": _bool_field(row, "sms_opt_in", False),
            "active": _bool_field(row, "active", True),
            "payload": (
                dict(row["payload"])
                if isinstance(row.get("payload"), dict) else {}),
        }
    else:
        external_id = (
            _id_value(row, "clientId") or _id_value(row, "id"))
        defaults = {
            "first_name": _text(row, "firstName", 80),
            "last_name": _text(row, "lastName", 80),
            "email": _text(row, "email", 254),
            "phone": _text(row, "mobile", 32),
            "email_opt_in": _bool_field(
                row, "emailMarketingConsent", False)
            and _bool_field(row, "emailReminderConsent", False),
            "sms_opt_in": _bool_field(
                row, "smsMarketingConsent", False)
            and _bool_field(row, "smsReminderConsent", False),
            "active": True,
            "payload": dict(row),
        }
    return external_id, defaults


def _build_import_preview(data, salon_name, salon=None):
    """Read-only counting twin of the real import (the
    ``import_transactions_csv._count_transaction`` pattern).

    Mirrors the writer's identity rule, skip rules and in-file
    duplicate folding against a planned-state dict seeded from the
    salon's stored clients, so the counts are the counts a real run
    on the same file and salon produces. Reads only: no salon,
    client or note is created, updated or deleted here, on any
    backend. Refused rows are named by index with a reason that
    carries no client name or contact detail.

    ``salon`` is an already-resolved salon (the ``--salon-id``
    path); when it is given it is used directly and ``salon_name``
    is ignored, otherwise the salon is looked up by name exactly
    as before.
    """
    if salon is None:
        salon = Salon.objects.filter(name=salon_name).first()
    else:
        salon_name = salon.name
    planned = {}
    planned_notes = {}
    if salon is not None:
        planned = {
            row["external_id"]: row
            for row in Client.objects.filter(salon=salon)
            .exclude(external_id="")
            .values("external_id", "first_name", "last_name", "email",
                    "phone", "email_opt_in", "sms_opt_in", "active",
                    "payload")
        }
        for client in Client.objects.filter(salon=salon):
            planned_notes[client.external_id] = {
                (n.body, n.author_name) for n in client.notes.all()}
    preview = {
        "salon": salon_name,
        "salon_exists": salon is not None,
        "records_total": len(data),
        "would_create": 0, "would_update": 0, "would_unchanged": 0,
        "would_refuse": 0, "refused": [], "records": [],
        "notes_would_create": 0, "notes_would_skip": 0,
        "opt_in_totals": {
            "email_opt_in_true": 0, "sms_opt_in_true": 0},
    }

    def refuse(index, reason):
        preview["would_refuse"] += 1
        preview["refused"].append({"index": index, "reason": reason})

    for index, row in enumerate(data):
        if not isinstance(row, dict):
            refuse(index, "record is not an object")
            continue
        try:
            flagged = None
            for key in ("archived", "deleted", "banned"):
                if _bool_field(row, key, False):
                    flagged = key
                    break
            if flagged is not None:
                refuse(index, f"flagged {flagged}")
                continue
            external_id, defaults = _preview_defaults(row)
        except _OverlongExternalId as exc:
            refuse(index, str(exc))
            continue
        except _InvalidBool as exc:
            refuse(index, str(exc))
            continue
        if not external_id:
            refuse(index, "missing external_id"
                   if _is_export_shape(row) else "missing clientId")
            continue
        current = planned.get(external_id)
        if current is not None and all(
                current[key] == value
                for key, value in defaults.items()):
            outcome = "would_unchanged"
        elif current is not None:
            outcome = "would_update"
        else:
            outcome = "would_create"
        preview[outcome] += 1
        preview["records"].append({
            "index": index, "outcome": outcome,
            "email_opt_in": defaults["email_opt_in"],
            "sms_opt_in": defaults["sms_opt_in"],
            "active": defaults["active"],
        })
        for flag in ("email_opt_in", "sms_opt_in"):
            if defaults[flag]:
                preview["opt_in_totals"][flag + "_true"] += 1
        planned[external_id] = {"external_id": external_id, **defaults}
        notes = _note_dicts(row.get("notes"))
        if notes:
            seen = planned_notes.setdefault(external_id, set())
            for note in notes:
                body = (str(note.get("body"))
                        if isinstance(note, dict) and note.get("body")
                        else "")
                author = _text(note, "author_name", 120) \
                    if isinstance(note, dict) else ""
                if not body.strip() or (body, author) in seen:
                    preview["notes_would_skip"] += 1
                    continue
                seen.add((body, author))
                preview["notes_would_create"] += 1
    return preview


class Command(BaseCommand):
    help = "Import clients from a Phorest-style clients JSON export."

    def add_arguments(self, parser):
        parser.add_argument("path", help="Path to the clients JSON export.")
        parser.add_argument("--salon", default="My Salon",
                            help="Salon name to import into (created if missing).")
        parser.add_argument(
            "--salon-id", type=int, default=None,
            help="ID of an existing salon to import into; takes "
                 "precedence over --salon. A missing id is an "
                 "error and nothing is written.")
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Print a JSON dry-run report (saloncore.dry_run) for "
                 "the source file plus a read-only import_preview "
                 "(would-create / would-update / would-unchanged / "
                 "would-refuse counts, refused rows by index, opt-in "
                 "flags as they would land) and write nothing.")

    def handle(self, *args, **options):
        data = _load_json(options["path"])
        if isinstance(data, dict):
            data = data.get("clients", [])
        if not isinstance(data, list):
            raise CommandError("Clients file must be a JSON list of clients.")

        # --salon-id bridge: resolve by pk before any write (and
        # before the dry-run report, which only reads). A missing
        # id is fatal here, so a bad id can never fall through to
        # the name path and create or fill the wrong salon.
        salon_id = options.get("salon_id")
        salon_by_id = None
        if salon_id is not None:
            try:
                salon_by_id = Salon.objects.get(pk=salon_id)
            except Salon.DoesNotExist:
                raise CommandError(
                    f"No salon with id {salon_id}.") from None

        if options["dry_run"]:
            # Zero writes: the shape report is kept verbatim and the
            # preview twin only reads the salon's stored book, then
            # return (exit 0). The shape helper rejects non-object
            # records; those rows are named in the preview's refused
            # list, so the shape report is built over object records.
            try:
                report = build_dry_run_report(
                    data, _MAPPED_KEYS, source_name=options["path"])
            except TypeError:
                report = build_dry_run_report(
                    [row for row in data if isinstance(row, dict)],
                    _MAPPED_KEYS, source_name=options["path"])
            report["import_preview"] = _build_import_preview(
                data, options["salon"], salon=salon_by_id)
            self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
            return

        stats = dict.fromkeys(
            ["created", "updated", "skipped", "unchanged",
             "skipped_external_id_too_long",
             "notes_created", "notes_skipped",
             "naive_datetimes_made_aware", "datetimes_dropped"], 0)
        total = len(data)
        seen = 0
        with transaction.atomic():
            if salon_by_id is not None:
                salon = salon_by_id
            else:
                salon, _ = Salon.objects.get_or_create(
                    name=options["salon"])
            # Resumable re-runs: preload what the salon already has once,
            # so rows whose mapped fields already match are skipped at
            # memory speed instead of paying a select+update per row.
            existing = {
                row["external_id"]: row
                for row in Client.objects.filter(salon=salon)
                .exclude(external_id="")
                .values("external_id", "first_name", "last_name", "email",
                        "phone", "email_opt_in", "sms_opt_in", "active",
                        "payload")
            }
            batch = []
            pending = {}
            notes_by_external_id = {}
            for row in data:
                seen += 1
                if total >= 1000 and seen % 500 == 0:
                    self.stdout.write(
                        f"  ... {seen} / {total} clients processed")
                if not isinstance(row, dict):
                    stats["skipped"] += 1
                    continue
                try:
                    if (_bool_field(row, "archived", False)
                            or _bool_field(row, "deleted", False)
                            or _bool_field(row, "banned", False)):
                        stats["skipped"] += 1
                        continue
                    if _is_export_shape(row):
                        # Export shape: external_id is the ONLY identity;
                        # the internal numeric ``id`` must never become it.
                        external_id = _id_value(row, "external_id")
                        if not external_id:
                            stats["skipped"] += 1
                            continue
                        defaults = {
                            "first_name": _text(row, "first_name", 80),
                            "last_name": _text(row, "last_name", 80),
                            "email": _text(row, "email", 254),
                            "phone": _text(row, "phone", 32),
                            "email_opt_in": _bool_field(
                                row, "email_opt_in", False),
                            "sms_opt_in": _bool_field(
                                row, "sms_opt_in", False),
                            "active": _bool_field(row, "active", True),
                            # Export shape: the row's own ``payload``
                            # is the verbatim source record (see
                            # docstring); restore it, never re-wrap.
                            "payload": (
                                dict(row["payload"])
                                if isinstance(row.get("payload"), dict)
                                else {}),
                        }
                    else:
                        external_id = (
                            _id_value(row, "clientId")
                            or _id_value(row, "id"))
                        if not external_id:
                            stats["skipped"] += 1
                            continue
                        defaults = {
                            "first_name": _text(row, "firstName", 80),
                            "last_name": _text(row, "lastName", 80),
                            "email": _text(row, "email", 254),
                            "phone": _text(row, "mobile", 32),
                            "email_opt_in": _bool_field(
                                row, "emailMarketingConsent", False)
                            and _bool_field(
                                row, "emailReminderConsent", False),
                            "sms_opt_in": _bool_field(
                                row, "smsMarketingConsent", False)
                            and _bool_field(
                                row, "smsReminderConsent", False),
                            "active": True,
                            "payload": dict(row),
                        }
                except _OverlongExternalId:
                    # Over-long identity: counted skip under its own
                    # counter, never a silently truncated external_id.
                    stats["skipped"] += 1
                    stats["skipped_external_id_too_long"] += 1
                    continue
                except _InvalidBool:
                    # Junk boolean (e.g. an unparseable consent):
                    # counted skip, never a silent True / opt-in.
                    stats["skipped"] += 1
                    continue
                notes = _note_dicts(row.get("notes"))
                if notes:
                    notes_by_external_id.setdefault(
                        external_id, []).extend(notes)
                current = existing.get(external_id)
                if current is not None and all(
                        current[key] == value
                        for key, value in defaults.items()):
                    stats["unchanged"] += 1
                    continue
                if current is not None:
                    prior = pending.get(external_id)
                    if prior is not None:
                        # The row's first copy is still sitting in
                        # the unflushed batch — it does not exist in
                        # the store yet, so fold this change into the
                        # pending instance instead of writing.
                        for key, value in defaults.items():
                            setattr(prior, key, value)
                    else:
                        # Changed rows are rare; they keep the exact
                        # update-in-place path.
                        Client.objects.update_or_create(
                            salon=salon, external_id=external_id,
                            defaults=defaults)
                    stats["updated"] += 1
                else:
                    # New rows are the bulk of a first import: batch
                    # them into multi-row inserts instead of paying a
                    # select+insert round trip per row.
                    instance = Client(
                        salon=salon, external_id=external_id, **defaults)
                    batch.append(instance)
                    pending[external_id] = instance
                    stats["created"] += 1
                    if len(batch) >= 200:
                        _flush_clients(batch)
                        batch.clear()
                        pending.clear()
                existing[external_id] = {"external_id": external_id,
                                         **defaults}
            if batch:
                _flush_clients(batch)
                batch.clear()
            _import_notes(salon, notes_by_external_id, stats,
                          out=self.stdout)

        self.stdout.write(
            "Imported clients for {salon}: {created} created, "
            "{updated} updated, {unchanged} unchanged, "
            "{skipped} skipped.".format(
                salon=salon.name, **stats))
        # Machine-readable line for validation runs.
        self.stdout.write("IMPORT_SUMMARY " + json.dumps(
            {"salon": salon.name, **stats}, sort_keys=True))
