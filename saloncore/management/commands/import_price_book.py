"""Import a price book (categories, services, staff levels, prices).

Usage:
    python manage.py import_price_book services.json [--salon NAME]
        [--salon-id ID] [--staff staff.json] [--base-level NAME]
    python manage.py import_price_book price-book.csv [--salon NAME]
        [--salon-id ID]

``--salon-id`` selects the target salon by primary key instead of
by name: when given it takes precedence over ``--salon``, the salon
must already exist (a missing id raises ``CommandError`` and writes
nothing), and no salon is created. Without it, ``--salon`` behaves
exactly as before (named salon, created if missing).

Two input shapes are accepted, detected by file extension and by
content (a ``.csv`` path, or a file whose first line is the
price-book CSV header). The JSON shape below is the original one
and is unchanged. The CSV shape is the ``export_price_book``
output — the canonical round-trip: a salon can export its price
book and re-import that exact file. CSV rows are grouped by
service (one row per service/level price, plus one price-less row
for an unpriced service); ``service_name`` / ``category_name`` /
``description`` / ``external_id`` / the three minutes fields /
``service_active`` map back onto the service, and ``amount`` /
``is_from`` / ``price_active`` / ``staff_level_name`` map back
onto the price at that level. Source-system row ids in the CSV
(``salon_id``, ``service_id``, ``staff_level_id`` …) are ignored:
identity is ``external_id`` when present, else (category, name),
and levels are keyed by name within the target salon.

The input shape is the services export of the salon's previous system:
a JSON list of service objects with ``name``, ``categoryName``,
``duration`` (minutes), ``gapTime``, ``price`` (the base price),
``archived``, ``internetDescription`` and optionally
``staffCategories: {"prices": [{"id": ..., "price": ...}]}`` — per-level
prices keyed by staff-category id — plus per-person ``userPrices``.

Mapping (one source of truth — this command is the only writer here):

- Category  <- ``categoryName`` (fallback: ``categoryId``, then
  "Uncategorized"), scoped to the salon.
- Service   <- one row per (category, name); ``duration`` becomes
  ``service_minutes``, ``gapTime`` becomes ``processing_minutes``,
  ``internetDescription`` becomes ``description``, ``archived``
  becomes ``active=False``. A source ``serviceId`` (fallback: ``id``)
  is stored on the generic ``Service.external_id`` field: when a
  record carries an id, the import keys on it (falling back to
  (category, name) so a row first imported without an id gains it in
  place); when it carries none, the existing (category, name) key is
  used and ``external_id`` is left untouched — a blank source id never
  clobbers a stored one.
- StaffLevel <- each distinct ``staffCategories.prices`` id. With
  ``--staff`` (a staff export in the same system's shape), ids that are
  staff *category* ids resolve to their category names (e.g.
  "Artist Level 6"); ids that belong to an individual staff member are
  NOT level prices and are skipped (counted in the summary). Without
  ``--staff`` every id becomes a level named by that id.
- ServicePrice <- the base ``price`` attaches to a level named by
  ``--base-level`` (default "Base"); each staff-category price attaches
  to its level. Per-person ``userPrices`` are skipped and counted —
  ServicePrice is per level by design, never per person.
- Ids are never silently truncated (TF-6, mirroring import_clients /
  import_appointments): a service id (``serviceId`` / ``id`` in JSON,
  ``external_id`` in CSV) longer than ``Service.external_id``'s limit
  raises ``CommandError`` naming the row in phase 1 and writes
  nothing — truncating it would silently turn it into a DIFFERENT
  id and corrupt the identity join. Staff-file ids
  (``staffCategoryId``, ``userId`` / ``staffId``) and staff-category
  price ids are normalised to ``str`` before any lookup, so a
  numeric id in one file matches its string form in the other; a
  resolved level name longer than ``StaffLevel.name``'s limit
  likewise raises ``CommandError`` naming the row.

Idempotent: every row is keyed by its natural identity above, so
re-running updates in place and never duplicates. When a re-import
changes an existing price amount, a PriceChange audit row is
appended (changed_by="import_price_book").

Write path (the ``import_clients`` pattern): phase 2 preloads the
salon's stored book once and partitions every plan against it in
memory. New rows are written in bulk batches; changed rows keep
the exact per-row writes (a changed price goes through
``saloncore.pricing.set_price``, so its audit row is written
exactly as the admin path writes it); unchanged rows are not
written at all. A price with no stored row lands with exactly the
values ``set_price`` would create it with, and ``set_price``
appends no audit row on a creation, so the audit trail is
unchanged.

Verbatim retention (TF-10): the source record for each service is
stored whole in ``Service.payload`` (mirroring ``Client.payload``)
on create and on update, so fields with no mapped column are never
dropped. For the JSON shape the payload is the entire source row.
For the CSV (export) shape, a record's own ``payload`` column value
(a JSON object written by ``export_price_book``) is restored as-is,
never re-wrapped; a CSV carrying no payload imports with an empty
payload. The import summary counts a service whose only change is
its payload as ``services_updated``; a service whose mapped fields
and payload both already match counts as ``services_unchanged``.

Two-phase, validate-before-write (N-M20a, following N-M19): phase 1
validates and normalises the ENTIRE services file — every
``duration``/``gapTime`` parsed to int, ``staffCategories`` verified
as an object, every ``staffCategories.prices`` entry verified as an
object with a parseable amount, and the staff-level plan pre-resolved
(including the ``--staff`` category/user id mapping) — before phase 2
writes a single row. A bad file raises ``CommandError`` naming the
row index and changes nothing on ANY backend. This must not rely on
``transaction.atomic`` rollback: on NEDB ``atomic()`` rolls back
nothing (DYOR §9.4 — NEDB's atomicity unit is the CAS batch /
``if_seq`` transaction, not SQL savepoints; the strictness lives in
this command layer, DYOR §9.3), so the atomicity guarantee lives
here. ``transaction.atomic`` is kept only as defence-in-depth on
backends that do support transactions.
"""

import csv
import json
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models.query import QuerySet

from saloncore.dry_run import build_dry_run_reports
from saloncore.models import (
    PriceChange,
    Salon,
    Service,
    ServiceCategory,
    ServicePrice,
    StaffLevel,
)
from saloncore.pricing import set_price as _set_price

BASE_LEVEL_DEFAULT = "Base"

#: Source keys this importer maps, per input shape (TF-12 dry run).
JSON_MAPPED_KEYS = {
    "serviceId", "id", "name", "categoryName", "categoryId",
    "duration", "gapTime", "price", "archived",
    "internetDescription", "description", "staffCategories",
    "userPrices",
}
CSV_MAPPED_KEYS = {
    "service_name", "category_name", "description", "external_id",
    "service_minutes", "processing_minutes", "finishing_minutes",
    "service_active", "staff_level_name", "amount", "is_from",
    "price_active", "payload",
}
STAFF_MAPPED_KEYS = {
    "staffCategoryName", "staffCategoryId", "userId", "staffId",
}

_EXTERNAL_ID_LIMIT = Service._meta.get_field("external_id").max_length
_LEVEL_NAME_LIMIT = StaffLevel._meta.get_field("name").max_length


def _external_id(value, index, field):
    """Service external id for a row: stringified, never truncated.

    An id longer than ``Service.external_id``'s limit raises
    CommandError naming the row (TF-6) — phase 1 raises before any
    write, so the row (and the whole file) writes nothing, instead
    of a silently shortened id becoming a different identity.
    """
    if not value:
        return ""
    text = str(value).strip()
    if len(text) > _EXTERNAL_ID_LIMIT:
        raise CommandError(
            f"Row {index}: {field} {text!r} exceeds "
            f"{_EXTERNAL_ID_LIMIT} characters; refusing to truncate "
            f"an id (truncation would create a different id).")
    return text


def _str_id(value):
    """Lookup id normalised to ``str`` (TF-6): stripped string form,
    or "" for an absent/falsy value. Staff-file ids and price-entry
    ids pass through here so numeric and string spellings of the
    same id match in the level-resolution maps."""
    if not value:
        return ""
    return str(value).strip()


def _decimal(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _load_json(path, what):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except OSError as exc:
        raise CommandError(f"Cannot read {what} file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise CommandError(f"{what} file {path} is not valid JSON: {exc}") from exc


#: Header columns an export_price_book CSV must carry to be
#: recognised as the round-trip shape.
_CSV_REQUIRED_FIELDS = {"service_name", "category_name", "amount"}

_TRUE_WORDS = {"true", "1", "yes", "t", "y"}
_FALSE_WORDS = {"false", "0", "no", "f", "n", ""}


def _is_csv_import(path):
    """Whether ``path`` holds the export_price_book CSV shape.

    True for a ``.csv`` extension, or when the first line is the
    price-book CSV header (content sniff, so an extensionless
    export still round-trips). JSON inputs start with ``{``/``[``
    and never match.
    """
    if str(path).lower().endswith(".csv"):
        return True
    try:
        with open(path, encoding="utf-8-sig") as fh:
            first_line = fh.readline()
    except OSError:
        return False  # _load_json raises the proper read error.
    return "service_name" in first_line and "," in first_line


def _load_csv_rows(path):
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None:
                raise CommandError(
                    f"services file {path} is not valid CSV: "
                    f"missing header row.")
            missing = _CSV_REQUIRED_FIELDS - {
                (name or "").strip() for name in reader.fieldnames}
            if missing:
                raise CommandError(
                    f"services file {path} is not a price-book CSV: "
                    f"missing columns {sorted(missing)}.")
            return list(reader)
    except OSError as exc:
        raise CommandError(f"Cannot read services file {path}: {exc}") from exc
    except csv.Error as exc:
        raise CommandError(
            f"services file {path} is not valid CSV: {exc}") from exc


def _parse_bool(value, index, field):
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    raise CommandError(f"Row {index}: {field} {value!r} is not a boolean.")


_STRICT_TRUE_WORDS = {"true", "1", "yes"}
_STRICT_FALSE_WORDS = {"false", "0", "no"}


def _parse_archived(row, index):
    """Strict ``archived`` parse for the JSON shape (TF-2).

    A missing key means not archived (False). A present value must be
    a real bool, the int 1/0, or one of the strings
    "true"/"false"/"1"/"0"/"yes"/"no" (case-insensitive) — anything
    else (junk strings, null, empty string, other numbers) raises
    CommandError in phase 1, so it is never silently guessed the way
    ``not row.get("archived")`` guessed (string "false" is truthy).
    """
    if "archived" not in row:
        return False
    value = row["archived"]
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _STRICT_TRUE_WORDS:
            return True
        if text in _STRICT_FALSE_WORDS:
            return False
    raise CommandError(
        f"Row {index}: archived {value!r} is not a boolean.")


def _parse_csv_minutes(row, index, field):
    raw = row.get(field)
    try:
        return int(str(raw).strip() or 0)
    except (ValueError, TypeError, OverflowError) as exc:
        raise CommandError(
            f"Row {index}: {field} {raw!r} is not a valid number "
            f"of minutes.") from exc


def _parse_csv_payload(row, index):
    """The CSV shape's ``payload`` cell: a JSON object, or None.

    ``export_price_book`` writes the service's verbatim source
    record as a JSON string in this column (only on books that
    carry payloads). It is restored as-is — never re-wrapped in
    the CSV row. An absent column or empty cell means no payload.
    Anything else malformed raises CommandError in phase 1.
    """
    raw = row.get("payload")
    if raw is None or not str(raw).strip():
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise CommandError(
            f"Row {index}: payload {raw!r} is not valid JSON.") from exc
    if not isinstance(payload, dict):
        raise CommandError(
            f"Row {index}: payload must be a JSON object.")
    return payload


def _normalise_csv_rows(rows):
    """Phase 1 for the CSV shape: group rows into service plans.

    Returns ``(plans, skipped_services)`` in the same plan shape
    :func:`_normalise_row` produces (plus ``finishing_minutes``
    and per-price ``is_from``/``price_active``). Conflicting
    service fields or prices within one service raise
    CommandError before anything is written.
    """
    plans, by_key, skipped = [], {}, 0
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not (row.get("service_name") or "").strip():
            skipped += 1
            continue
        service_fields = {
            # Verbatim, never stripped: service names must round-trip
            # byte-for-byte through export -> import (real names carry
            # trailing spaces). The blank-row skip above judges
            # emptiness with strip(); the stored name does not.
            "name": row["service_name"],
            "cat_name": (row.get("category_name") or "").strip()
                        or "Uncategorized",
            "external_id": _external_id(
                row.get("external_id"), index, "external_id"),
            "description": row.get("description") or "",
            "service_minutes": _parse_csv_minutes(
                row, index, "service_minutes"),
            "processing_minutes": _parse_csv_minutes(
                row, index, "processing_minutes"),
            "finishing_minutes": _parse_csv_minutes(
                row, index, "finishing_minutes"),
            "active": _parse_bool(row.get("service_active"), index,
                                  "service_active"),
        }
        key = (service_fields["external_id"] or
               (service_fields["cat_name"], service_fields["name"]))
        plan = by_key.get(key)
        if plan is None:
            plan = {**service_fields, "base_amount": None,
                    "level_prices": [], "user_prices_count": 0,
                    "payload": None}
            by_key[key] = plan
            plans.append(plan)
        elif any(plan[field] != value
                 for field, value in service_fields.items()):
            raise CommandError(
                f"Row {index}: conflicting service fields for "
                f"{service_fields['name']!r} in the CSV import.")

        row_payload = _parse_csv_payload(row, index)
        if row_payload is not None:
            if plan["payload"] is None:
                plan["payload"] = row_payload
            elif plan["payload"] != row_payload:
                raise CommandError(
                    f"Row {index}: conflicting payloads for "
                    f"{service_fields['name']!r} in the CSV import.")

        level_name = (row.get("staff_level_name") or "").strip()
        if len(level_name) > _LEVEL_NAME_LIMIT:
            raise CommandError(
                f"Row {index}: staff_level_name {level_name!r} exceeds "
                f"{_LEVEL_NAME_LIMIT} characters; refusing to truncate "
                f"a level name.")
        amount_raw = (row.get("amount") or "").strip()
        if not level_name and not amount_raw:
            continue  # The one price-less row of an unpriced service.
        if not level_name or not amount_raw:
            raise CommandError(
                f"Row {index}: staff_level_name and amount must "
                f"appear together.")
        amount = _decimal(amount_raw)
        if amount is None:
            raise CommandError(
                f"Row {index}: amount {amount_raw!r} is not a "
                f"valid price.")
        price = {"level_name": level_name, "amount": amount,
                 "is_from": _parse_bool(row.get("is_from"), index,
                                        "is_from"),
                 "price_active": _parse_bool(row.get("price_active"),
                                             index, "price_active")}
        prior = next((p for p in plan["level_prices"]
                      if p["level_name"] == level_name), None)
        if prior is not None and prior != price:
            raise CommandError(
                f"Row {index}: conflicting prices for level "
                f"{level_name!r} on {service_fields['name']!r}.")
        if prior is None:
            plan["level_prices"].append(price)
    for plan in plans:
        if plan["payload"] is None:
            plan["payload"] = {}
    return plans, skipped


def _parse_minutes(row, index, field):
    raw = row.get(field)
    try:
        return int(raw or 0)
    except (ValueError, TypeError, OverflowError) as exc:
        raise CommandError(
            f"Row {index}: {field} {raw!r} is not a valid number "
            f"of minutes.") from exc


def _resolve_level_name(level_id, category_names, user_category, index):
    """Level name for a staff-category id, or None when the id belongs
    to an individual (not a level) and the staff mapping is known.

    ``level_id`` and both maps' keys are ``str``-normalised (TF-6),
    so numeric and string spellings of the same id match. A resolved
    name longer than ``StaffLevel.name``'s limit raises CommandError
    naming the row instead of being stored truncated or failing
    unnamed at the database."""
    if isinstance(level_id, (list, dict)):
        raise CommandError(
            f"Row {index}: staff category id {level_id!r} is not a "
            f"valid identifier.")
    level_id = _str_id(level_id)
    if level_id in category_names:
        name = category_names[level_id]
    elif level_id in user_category or category_names:
        return None
    else:
        name = level_id
    if isinstance(name, (list, dict)):
        raise CommandError(
            f"Row {index}: staff category id {level_id!r} does not "
            f"resolve to a level name.")
    name = str(name)
    if len(name) > _LEVEL_NAME_LIMIT:
        raise CommandError(
            f"Row {index}: staff level name {name!r} for id "
            f"{level_id!r} exceeds {_LEVEL_NAME_LIMIT} characters; "
            f"refusing to truncate a level name.")
    return name


def _normalise_row(row, index, category_names, user_category):
    """Phase 1 for one row: validate + normalise, write nothing.

    Returns a write plan for phase 2, or None for a row phase 2 skips
    (not an object, or no name — the command's long-standing skip).
    Any other malformed content raises CommandError with the row
    index, so a bad row anywhere aborts the import before any write.
    """
    if not isinstance(row, dict) or not row.get("name"):
        return None
    if isinstance(row["name"], (list, dict)):
        raise CommandError(f"Row {index}: name must be a string.")
    cat_name = (row.get("categoryName") or row.get("categoryId")
                or "Uncategorized")
    if isinstance(cat_name, (list, dict)):
        raise CommandError(
            f"Row {index}: category name must be a string.")
    # A categoryId fallback is an id: normalise it to str (TF-6) so
    # a numeric category id keys the same category as its string form.
    cat_name = str(cat_name)

    raw_categories = row.get("staffCategories")
    if not raw_categories:
        staff_categories = {}
    elif isinstance(raw_categories, dict):
        staff_categories = raw_categories
    else:
        raise CommandError(
            f"Row {index}: staffCategories must be an object, got "
            f"{type(raw_categories).__name__}.")
    raw_prices = staff_categories.get("prices")
    if not raw_prices:
        price_entries = []
    elif isinstance(raw_prices, list):
        price_entries = raw_prices
    else:
        raise CommandError(
            f"Row {index}: staffCategories.prices must be a list, got "
            f"{type(raw_prices).__name__}.")

    level_prices = []
    for entry_index, entry in enumerate(price_entries):
        if not isinstance(entry, dict):
            raise CommandError(
                f"Row {index}: staffCategories.prices entry "
                f"{entry_index} must be an object, got "
                f"{type(entry).__name__}.")
        amount = _decimal(entry.get("price"))
        if amount is None:
            raise CommandError(
                f"Row {index}: staffCategories.prices entry "
                f"{entry_index} has an unparseable price "
                f"{entry.get('price')!r}.")
        entry_id = entry.get("id")
        level_name = (
            _resolve_level_name(entry_id, category_names, user_category,
                                index)
            if entry_id else None)
        level_prices.append({"level_name": level_name, "amount": amount,
                             "is_from": None, "price_active": None})

    try:
        user_prices_count = len(row.get("userPrices") or [])
    except TypeError as exc:
        raise CommandError(
            f"Row {index}: userPrices must be a list.") from exc

    return {
        "name": row["name"],
        "cat_name": cat_name,
        "external_id": _external_id(
            row.get("serviceId") or row.get("id"), index,
            "serviceId" if row.get("serviceId") else "id"),
        "description": row.get("internetDescription")
                       or row.get("description") or "",
        "service_minutes": _parse_minutes(row, index, "duration"),
        "processing_minutes": _parse_minutes(row, index, "gapTime"),
        # The JSON shape carries no finishing segment: None means
        # phase 2 leaves the stored value (model default on create).
        "finishing_minutes": None,
        "active": not _parse_archived(row, index),
        "base_amount": _decimal(row.get("price")),
        "level_prices": level_prices,
        "user_prices_count": user_prices_count,
        # Verbatim source record (TF-10): the whole row, as loaded.
        "payload": dict(row),
    }


def _flush_creates(model, batch, bulk_ok):
    """Write a batch of new rows in one multi-row insert.

    The write is base-class ``QuerySet.bulk_create`` — the
    StrictConstraints guard's own ``super()`` write — called
    directly, skipping the guard's per-instance
    ``validate_constraints()``. That skip is caller-validated,
    not casual (the ``import_clients`` pattern): the caller has
    already proven every key in the batch absent from a complete
    preload of the salon's book, so the validation's per-row
    SELECTs would only re-ask what the preload already answered.
    On NEDB that per-row read chain — not the write — is the
    throughput wall. Falls back to per-row saves if the backend
    refuses the batch, or up front when the backend cannot
    return the new rows' ids (later batches key off them), so
    such a backend still imports correctly, just slower.
    """
    if not batch:
        return
    if bulk_ok:
        try:
            # A savepoint around the attempt: a refused batch must
            # roll back cleanly so the per-row fallback can run in
            # the caller's transaction (on backends without
            # savepoints the nested atomic is a pass-through and a
            # refused statement poisons nothing).
            with transaction.atomic():
                QuerySet.bulk_create(model.objects.all(), batch,
                                     batch_size=200)
            return
        except Exception:
            pass
    for obj in batch:
        obj.save()


def _preview_price_entries(plan, base_level_name):
    """Price entries a plan would set, in writer order: the base
    price (at ``base_level_name``) then each resolved level price.
    Entries whose level resolved to None are per-person prices the
    writer skips — they never affect the preview counts."""
    entries = []
    if plan["base_amount"] is not None:
        entries.append({"level_name": base_level_name,
                        "amount": plan["base_amount"],
                        "is_from": None, "price_active": None})
    for entry in plan["level_prices"]:
        if entry["level_name"] is not None:
            entries.append(entry)
    return entries


def _effective_price(entry, current):
    """The stored price state after the writer's ``set_price`` for
    one entry: amount always lands; ``price_active=None`` means
    active; ``is_from=None`` leaves a stored flag (model default
    False on create). Mirrors ``saloncore.pricing.set_price``."""
    return {
        "amount": entry["amount"],
        "is_from": (current["is_from"] if current is not None
                    and entry.get("is_from") is None
                    else bool(entry.get("is_from"))),
        "active": (True if entry.get("price_active") is None
                   else entry["price_active"]),
    }


def _stored_service_state(service):
    """Simulated state for one stored service, shaped for plan
    comparison: its mapped fields plus prices by level name."""
    return {
        "external_id": service.external_id,
        "cat_name": service.category.name, "name": service.name,
        "description": service.description,
        "service_minutes": service.service_minutes,
        "processing_minutes": service.processing_minutes,
        "finishing_minutes": service.finishing_minutes,
        "active": service.active, "payload": service.payload,
        "prices": {
            price.staff_level.name: {
                "amount": price.amount, "is_from": price.is_from,
                "active": price.active}
            for price in service.prices.all()},
    }


def _build_import_preview(plans, refused, salon_name, base_level_name):
    """Read-only preview counts for --dry-run (counts only, not a
    per-row twin). Each validated plan is judged as one unit — the
    service plus the prices it would set — against a SIMULATED
    state seeded from stored services, so a repeated service in
    one file is judged against what earlier rows would have
    landed, exactly as the writer sees it. Identity mirrors the
    writer: ``external_id`` when present (with its legacy attach
    of an id-less (category, name) row), else (category, name).
    Rows the writer skips or whose validation raises arrive here
    pre-counted in ``refused``. Reads only: no salon, category,
    level, service or price is created or updated here."""
    salon = Salon.objects.filter(name=salon_name).first()
    preview = {
        "salon": salon_name, "salon_found": salon is not None,
        "total": len(plans) + refused,
        "would_create": 0, "would_update": 0, "would_unchanged": 0,
        "would_refuse": refused,
    }
    by_external, by_key = {}, {}
    if salon is not None:
        stored = list(Service.objects.filter(category__salon=salon))
        stored += list(Service.objects.exclude(
            category__salon=salon).exclude(external_id=""))
        for service in stored:
            state = _stored_service_state(service)
            by_key[(state["cat_name"], state["name"])] = state
            if state["external_id"]:
                by_external[state["external_id"]] = state
    for plan in plans:
        entries = _preview_price_entries(plan, base_level_name)
        state = None
        if plan["external_id"]:
            state = by_external.get(plan["external_id"])
            if state is None:
                legacy = by_key.get((plan["cat_name"], plan["name"]))
                if legacy is not None and not legacy["external_id"]:
                    state = legacy
        else:
            state = by_key.get((plan["cat_name"], plan["name"]))
        if state is None:
            preview["would_create"] += 1
            state = {
                "external_id": plan["external_id"],
                "finishing_minutes": 0, "prices": {},
            }
        else:
            changed = any([
                state["cat_name"] != plan["cat_name"],
                state["name"] != plan["name"],
                bool(plan["external_id"]) and
                state["external_id"] != plan["external_id"],
                state["description"] != plan["description"],
                state["service_minutes"] != plan["service_minutes"],
                state["processing_minutes"]
                != plan["processing_minutes"],
                plan["finishing_minutes"] is not None and
                state["finishing_minutes"]
                != plan["finishing_minutes"],
                state["active"] != plan["active"],
                state["payload"] != plan["payload"],
            ])
            for entry in entries:
                current = state["prices"].get(entry["level_name"])
                if current is None or _effective_price(
                        entry, current) != current:
                    changed = True
            preview["would_update" if changed
                    else "would_unchanged"] += 1
        # Fold the plan into the simulated state, as the writer
        # would land it, for any later row naming the same service.
        state.update({
            "cat_name": plan["cat_name"], "name": plan["name"],
            "description": plan["description"],
            "service_minutes": plan["service_minutes"],
            "processing_minutes": plan["processing_minutes"],
            "active": plan["active"], "payload": plan["payload"],
        })
        if plan["external_id"]:
            state["external_id"] = plan["external_id"]
        if plan["finishing_minutes"] is not None:
            state["finishing_minutes"] = plan["finishing_minutes"]
        for entry in entries:
            state["prices"][entry["level_name"]] = _effective_price(
                entry, state["prices"].get(entry["level_name"]))
        by_key[(state["cat_name"], state["name"])] = state
        if state["external_id"]:
            by_external[state["external_id"]] = state
    return preview


def _preview_json(data, category_names, user_category, salon_name,
                  base_level_name):
    """Preview counts for the JSON shape: phase 1 per row via the
    writer's own ``_normalise_row`` — a row it returns None for
    (skipped) or raises CommandError for counts as would-refuse,
    instead of aborting the preview the way a real import aborts."""
    plans, refused = [], 0
    for index, row in enumerate(data):
        try:
            plan = _normalise_row(row, index, category_names,
                                  user_category)
        except CommandError:
            refused += 1
            continue
        if plan is None:
            refused += 1
        else:
            plans.append(plan)
    return _build_import_preview(plans, refused, salon_name,
                                 base_level_name)


def _preview_csv(csv_rows, salon_name, base_level_name):
    """Preview counts for the CSV shape via the writer's own
    ``_normalise_csv_rows``. Its validation is whole-file: a
    CommandError refuses the whole file in the writer, so every
    row counts as would-refuse here."""
    try:
        plans, skipped = _normalise_csv_rows(csv_rows)
    except CommandError:
        return _build_import_preview([], len(csv_rows), salon_name,
                                     base_level_name)
    return _build_import_preview(plans, skipped, salon_name,
                                 base_level_name)


class Command(BaseCommand):
    help = "Import service categories, services, staff levels and prices from a JSON or price-book CSV export."

    def add_arguments(self, parser):
        parser.add_argument("path", help="Path to the services JSON export, or an export_price_book CSV.")
        parser.add_argument("--salon", default="My Salon",
                            help="Salon name to import into (created if missing).")
        parser.add_argument("--salon-id", type=int, default=None,
                            help="Salon id to import into (must already "
                                 "exist; takes precedence over --salon).")
        parser.add_argument("--staff", default=None,
                            help="Optional staff JSON export, used to resolve "
                                 "staff-category ids to level names.")
        parser.add_argument("--base-level", default=BASE_LEVEL_DEFAULT,
                            help="Staff level name the base price attaches to.")
        parser.add_argument("--dry-run", action="store_true",
                            help="Report per-file field types, null / "
                                 "missing / empty-string counts and "
                                 "unmapped keys as JSON, plus read-only "
                                 "import_preview counts (would-create / "
                                 "would-update / would-unchanged / "
                                 "would-refuse) in the services report; "
                                 "write nothing.")

    def handle(self, *args, **options):
        # --salon-id bridge: resolve the target salon by pk before
        # anything is read or written. A missing id raises
        # CommandError and writes nothing; when given, the
        # id-selected salon takes precedence over --salon.
        salon_obj = None
        salon_name = options["salon"]
        if options.get("salon_id") is not None:
            try:
                salon_obj = Salon.objects.get(pk=options["salon_id"])
            except Salon.DoesNotExist:
                raise CommandError(
                    f"No salon with id {options['salon_id']}.") from None
            salon_name = salon_obj.name
        # Phase 1: validate + normalise the whole file, pre-resolving
        # the level plan. Nothing has been written yet; any failure
        # here raises CommandError and changes nothing on any backend.
        pre_skipped = 0
        if _is_csv_import(options["path"]):
            csv_rows = _load_csv_rows(options["path"])
            if options["dry_run"]:
                # Shape report verbatim, plus read-only preview
                # counts; the write phase is never entered.
                reports = build_dry_run_reports(
                    {options["path"]: (csv_rows, CSV_MAPPED_KEYS)})
                reports[options["path"]]["import_preview"] = (
                    _preview_csv(csv_rows, salon_name,
                                 options["base_level"]))
                self.stdout.write(json.dumps(reports, sort_keys=True))
                return
            plans, pre_skipped = _normalise_csv_rows(csv_rows)
        else:
            data = _load_json(options["path"], "services")
            if isinstance(data, dict):
                data = data.get("services", [])
            if not isinstance(data, list):
                raise CommandError(
                    "Services file must be a JSON list of services.")

            staff = None
            if options["staff"]:
                staff = _load_json(options["staff"], "staff")
            if options["dry_run"]:
                record_sets = {
                    options["path"]: (data, JSON_MAPPED_KEYS)}
                if options["staff"]:
                    record_sets[options["staff"]] = (
                        staff if isinstance(staff, list) else [],
                        STAFF_MAPPED_KEYS)
                # Shape reports verbatim, plus read-only preview
                # counts in the services report. The level plan is
                # pre-resolved exactly as phase 1 below resolves it;
                # the write phase is never entered.
                reports = build_dry_run_reports(record_sets)
                category_names, user_category = {}, {}
                if options["staff"]:
                    for row in staff if isinstance(staff, list) else []:
                        if not isinstance(row, dict):
                            continue
                        name = row.get("staffCategoryName")
                        cid = _str_id(row.get("staffCategoryId"))
                        if cid and name:
                            category_names[cid] = name
                        uid = _str_id(row.get("userId")
                                      or row.get("staffId"))
                        if uid and name:
                            user_category[uid] = name
                reports[options["path"]]["import_preview"] = (
                    _preview_json(data, category_names, user_category,
                                  salon_name,
                                  options["base_level"]))
                self.stdout.write(json.dumps(reports, sort_keys=True))
                return

            category_names, user_category = {}, {}
            if options["staff"]:
                for row in staff if isinstance(staff, list) else []:
                    if not isinstance(row, dict):
                        continue
                    name = row.get("staffCategoryName")
                    # Staff-file ids are normalised to str (TF-6):
                    # a numeric staffCategoryId / userId / staffId
                    # must key the same map entry as the string id
                    # a services row carries (and vice versa).
                    cid = _str_id(row.get("staffCategoryId"))
                    if cid and name:
                        category_names[cid] = name
                    uid = _str_id(row.get("userId") or row.get("staffId"))
                    if uid and name:
                        user_category[uid] = name

            plans = [
                _normalise_row(row, index, category_names, user_category)
                for index, row in enumerate(data)
            ]

        stats = dict.fromkeys(
            ["services", "services_updated", "services_unchanged",
             "categories", "levels", "prices",
             "skipped_services", "skipped_individual_prices"], 0)
        stats["skipped_services"] = pre_skipped

        # Phase 2: write the pre-validated plans. atomic() is kept
        # only as defence-in-depth (see module docstring).
        #
        # The write follows the import_clients pattern: the salon's
        # stored book is preloaded once, every plan is partitioned
        # against it in memory (new / changed / unchanged), new
        # rows are written in bulk batches at the end, and only
        # changed rows pay a per-row write — a changed service its
        # save, a changed price the saloncore.pricing.set_price
        # path with its PriceChange audit. Unchanged rows are not
        # written at all, so a re-import is memory-speed skips
        # instead of a select+update per row.
        with transaction.atomic():
            if salon_obj is not None:
                salon = salon_obj
            else:
                salon, _ = Salon.objects.get_or_create(name=salon_name)
            bulk_ok = connection.features.can_return_rows_from_bulk_insert

            categories = {}
            for category in ServiceCategory.objects.filter(salon=salon):
                categories.setdefault(category.name, category)
            levels = {}
            for level in StaffLevel.objects.filter(salon=salon):
                levels.setdefault(level.name, level)

            stored_services = list(
                Service.objects.filter(category__salon=salon)
                .select_related("category"))
            stored_services += list(
                Service.objects.exclude(category__salon=salon)
                .exclude(external_id="")
                .select_related("category"))
            services_by_ext = {}
            services_by_catname = {}
            service_state = {}
            for service in stored_services:
                service_state[id(service)] = {
                    "category": service.category,
                    "name": service.name,
                    "external_id": service.external_id,
                    "description": service.description,
                    "service_minutes": service.service_minutes,
                    "processing_minutes": service.processing_minutes,
                    "finishing_minutes": service.finishing_minutes,
                    "active": service.active,
                    "payload": service.payload,
                }
                if service.external_id:
                    services_by_ext.setdefault(
                        service.external_id, service)
                services_by_catname.setdefault(
                    (service.category_id, service.name), service)
            def svc_key(service):
                # Stored services key by pk; one created by this run
                # has no pk yet, so it keys by identity.
                if service.pk is not None:
                    return service.pk
                return f"new:{id(service)}"

            price_state = {}
            for price in ServicePrice.objects.filter(
                    service__in=stored_services):
                # Keyed by level ROW, not level name: a price is
                # identified by (service, staff_level), and another
                # salon's same-named level is a different row — a
                # service adopted across salons by external_id gets
                # fresh prices on this salon's levels, exactly as
                # the per-row set_price path landed them.
                price_state[(price.service_id, price.staff_level_id)] = {
                    "amount": price.amount, "is_from": price.is_from,
                    "active": price.active}

            new_categories = []
            new_levels = []
            new_services = []
            new_prices = []
            pending_prices = {}
            pending_price_audits = []

            def category_for(cat_name):
                """ServiceCategory for a plan's category name."""
                if cat_name in categories:
                    return categories[cat_name]
                category = ServiceCategory(salon=salon, name=cat_name)
                categories[cat_name] = category
                new_categories.append(category)
                stats["categories"] += 1
                return category

            def level_for(level_name):
                """StaffLevel for a pre-resolved level name."""
                if level_name in levels:
                    return levels[level_name]
                level = StaffLevel(salon=salon, name=level_name)
                levels[level_name] = level
                new_levels.append(level)
                stats["levels"] += 1
                return level

            def catname_key(category, name):
                # Stored categories key by pk; a category created
                # by this run has no pk yet, so it keys by identity
                # — it can have no stored services either way.
                if category.pk is not None:
                    return (category.pk, name)
                return (f"new:{id(category)}", name)

            def same_category(stored, target):
                return stored is target or (
                    stored.pk is not None and target.pk is not None
                    and stored.pk == target.pk)

            # Pre-pass: resolve every category and level the
            # plans name, then flush them, so the per-row writes
            # below (a changed service's save, set_price on a
            # changed price) always reference parents that
            # already have pks — a save against a still-pending
            # category is prohibited, and the old per-row
            # get_or_create had always landed the parent first.
            for plan in plans:
                if plan is None:
                    continue
                category_for(plan["cat_name"])
                if plan["base_amount"] is not None:
                    level_for(options["base_level"])
                for level_price in plan["level_prices"]:
                    if level_price["level_name"] is not None:
                        level_for(level_price["level_name"])
            _flush_creates(ServiceCategory, new_categories, bulk_ok)
            _flush_creates(StaffLevel, new_levels, bulk_ok)

            total = len(plans)
            seen = 0
            for plan in plans:
                seen += 1
                if total >= 1000 and seen % 500 == 0:
                    self.stdout.write(
                        f"  ... {seen} / {total} services processed")
                if plan is None:
                    stats["skipped_services"] += 1
                    continue
                category = category_for(plan["cat_name"])
                external_id = plan["external_id"]
                defaults = {
                    "description": plan["description"],
                    "service_minutes": plan["service_minutes"],
                    "processing_minutes": plan["processing_minutes"],
                    "active": plan["active"],
                    "payload": plan["payload"],
                }
                if plan.get("finishing_minutes") is not None:
                    defaults["finishing_minutes"] = plan["finishing_minutes"]
                if external_id:
                    # Attach the id to a row first imported without one,
                    # so the external_id lookup below finds and updates
                    # it instead of duplicating the (category, name) row.
                    legacy = services_by_catname.get(
                        catname_key(category, plan["name"]))
                    if (legacy is not None
                            and service_state[id(legacy)]["external_id"] == ""
                            and external_id not in services_by_ext):
                        legacy.external_id = external_id
                        legacy.save(update_fields=["external_id"])
                        service_state[id(legacy)]["external_id"] = (
                            external_id)
                        services_by_ext[external_id] = legacy
                    service = services_by_ext.get(external_id)
                else:
                    # No source id: keep the natural key and leave any
                    # stored external_id untouched (never clobber with
                    # blank).
                    service = services_by_catname.get(
                        catname_key(category, plan["name"]))
                if service is None:
                    create_defaults = dict(defaults)
                    if "finishing_minutes" not in create_defaults:
                        # Absent on create the model default applies,
                        # exactly as update_or_create landed it.
                        create_defaults["finishing_minutes"] = 0
                    service = Service(
                        category=category, name=plan["name"],
                        external_id=external_id, **create_defaults)
                    new_services.append(service)
                    service_state[id(service)] = {
                        "category": category, "name": plan["name"],
                        "external_id": external_id, **create_defaults}
                    if external_id:
                        services_by_ext[external_id] = service
                    services_by_catname[
                        catname_key(category, plan["name"])] = service
                    stats["services"] += 1
                else:
                    state = service_state[id(service)]
                    new_values = {
                        "category": category, "name": plan["name"],
                        **defaults}
                    if external_id:
                        new_values["external_id"] = external_id
                    changed = any(
                        not same_category(state[key], value)
                        if key == "category" else state[key] != value
                        for key, value in new_values.items())
                    if not changed:
                        stats["services_unchanged"] += 1
                    elif service.pk is None:
                        # Created earlier in this same run and not
                        # yet flushed: fold the change into the
                        # pending instance (the clients pattern).
                        for key, value in new_values.items():
                            setattr(service, key, value)
                        state.update(new_values)
                        stats["services_updated"] += 1
                    else:
                        # A payload-only difference counts as an
                        # update; a fully identical re-run counts
                        # as unchanged (handled above).
                        for key, value in new_values.items():
                            setattr(service, key, value)
                        service.save()
                        state.update(new_values)
                        stats["services_updated"] += 1

                entries = []
                if plan["base_amount"] is not None:
                    entries.append({
                        "level_name": options["base_level"],
                        "amount": plan["base_amount"],
                        "is_from": None, "price_active": None})
                for level_price in plan["level_prices"]:
                    if level_price["level_name"] is None:
                        stats["skipped_individual_prices"] += 1
                        continue
                    entries.append(level_price)
                # Per-person prices are not level prices; count and skip.
                stats["skipped_individual_prices"] += plan["user_prices_count"]
                for entry in entries:
                    level = level_for(entry["level_name"])
                    key = (svc_key(service), level.pk)
                    current = price_state.get(key)
                    effective = _effective_price(entry, current)
                    if current is None:
                        price = ServicePrice(
                            service=service, staff_level=level,
                            amount=effective["amount"],
                            is_from=effective["is_from"],
                            active=effective["active"])
                        new_prices.append(price)
                        pending_prices[key] = price
                        price_state[key] = effective
                        stats["prices"] += 1
                    elif effective != current:
                        pending_price = pending_prices.get(key)
                        if pending_price is not None:
                            # Created earlier in this same run and
                            # not yet flushed: fold the change into
                            # the pending row, and collect the
                            # PriceChange audit set_price would have
                            # appended for the amount change — it is
                            # written once the price exists.
                            if effective["amount"] != pending_price.amount:
                                pending_price_audits.append((
                                    pending_price, pending_price.amount,
                                    effective["amount"]))
                            pending_price.amount = effective["amount"]
                            pending_price.is_from = effective["is_from"]
                            pending_price.active = effective["active"]
                            price_state[key] = effective
                        else:
                            # The write itself is the
                            # saloncore.pricing service; the importer
                            # only names itself as the audit caller
                            # and counts creates.
                            result = _set_price(
                                service, level, entry["amount"],
                                is_from=entry.get("is_from"),
                                changed_by="import_price_book",
                                note="Price book import",
                                price_active=entry.get("price_active"))
                            stats["prices"] += int(result.created)
                            price_state[key] = effective
                    # An identical price is not written at all.

            _flush_creates(Service, new_services, bulk_ok)
            _flush_creates(ServicePrice, new_prices, bulk_ok)
            for price, old_amount, new_amount in pending_price_audits:
                PriceChange.objects.create(
                    service_price=price, changed_by="import_price_book",
                    old_amount=old_amount, new_amount=new_amount,
                    note="Price book import")

        self.stdout.write(
            "Imported price book for {salon}: {services} services, "
            "{categories} categories, {levels} staff levels, {prices} prices "
            "created; {skipped_services} services skipped, "
            "{skipped_individual_prices} per-person prices skipped.".format(
                salon=salon_name, **stats))
        # Machine-readable line for validation runs.
        self.stdout.write("IMPORT_SUMMARY " + json.dumps(
            {"salon": salon_name, **stats}, sort_keys=True))
