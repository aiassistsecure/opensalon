"""Import a Phorest product-catalog export into catalog.Product.

Type-faithful mapping (the importer's fidelity rules):

* money enters as ``Decimal(str(source))`` — never float arithmetic;
* ids, barcodes and codes stay strings, verbatim;
* brand / category / type labels are stored exactly as the source
  spells them (including the source's own inconsistencies);
* the whole source record is preserved verbatim in ``payload``;
* stock on hand becomes ONE opening StockMovement per newly created
  product (movements are the stock truth; a re-run never re-adds);
* ``price`` is REQUIRED: ``Product.price`` cannot hold null, so a
  record whose price is missing, empty or unparseable is a counted
  skip (reported separately as ``skipped_missing_price`` in the
  summary) — never silently imported as 0.00. That is the one
  behaviour for every such row; it differs from ``reorderCost``
  only because ``cost_price`` IS nullable, so a missing cost stays
  None there;
* ``quantityInStock`` must be an integer: a fractional or otherwise
  non-integer value is a counted skip, never truncated via
  ``int(...)`` (2.9 does not become 2);
* ids / codes are never silently truncated (TF-6, mirroring
  ``import_clients`` / ``import_appointments``): a ``productId``,
  ``code`` or ``barcode`` longer than its model field limit makes
  the record a counted skip under ``skipped_id_too_long`` — slicing
  it would turn it into a DIFFERENT id and corrupt identity joins.
  Non-identity labels (name / brand / category / type) keep the
  clients-importer behaviour and are truncated to field length;
* money parsing mirrors ``import_price_book._decimal`` exactly —
  ``Decimal(str(value))``, no local quantize — so the same input
  yields the same Decimal in both importers; cents rounding is
  left to the shared DecimalField(decimal_places=2) storage shape
  both models use.

Resumable like the other importers: a product whose mapped fields
already match is counted ``unchanged`` and left alone.

Write path (mirroring ``import_clients``): the salon's stored
products are preloaded once into an in-memory state map keyed by
``external_id``, rows are partitioned against that map at memory
speed, and NEW products are written in batches via base-class
``QuerySet.bulk_create`` (see ``_flush_products``) with their
opening StockMovements bulk-written against the read-back rows.
Changed rows keep the per-row save path. On NEDB the old per-row
select + insert/save chain — not the write itself — was the
throughput wall (~3 rows/second on the pilot workstation, and
silent: no progress output); a long import now prints
``... N / TOTAL products processed`` every 500 rows. The import
runs in one transaction, defence-in-depth only: on NEDB
``transaction.atomic()`` rolls back nothing (DYOR §9.4), so
correctness there rests on bad rows being skipped/counted and on
idempotent re-runs healing any partial state, exactly as before.

``--salon-id`` selects the target salon by primary key instead of
by name: when given it takes precedence over ``--salon``, the salon
must already exist (a missing id raises ``CommandError`` and writes
nothing), and no salon is created. Without it, ``--salon`` behaves
exactly as before (named salon, created if missing).

A real (non-dry-run) import emits two summary lines: the legacy
``products: {...}`` line (kept byte-identical for backward
compatibility) and an additive machine-readable
``IMPORT_SUMMARY `` + ``json.dumps(..., sort_keys=True)`` line
carrying the same counters (created, updated, unchanged, skipped,
skipped_missing_price, skipped_id_too_long,
opening_stock_movements, total), matching the sibling importers.
"""
import json
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models.query import QuerySet

from catalog.models import Product, StockMovement
from saloncore.dry_run import build_dry_run_report
from saloncore.models import Salon

# Source keys this importer actually maps (TF-12): every key read
# by ``_mapped``, ``_stock_quantity`` or the identity/skip checks
# in ``handle``. Any other source key (e.g. ``parentProductId``,
# preserved only verbatim in ``payload``) is reported as unmapped
# by --dry-run so nothing is silently dropped without being named.
MAPPED_KEYS = frozenset({
    "productId", "name", "code", "barcode", "price", "reorderCost",
    "brandName", "categoryName", "type", "archived",
    "quantityInStock",
})


def _money(value):
    """Decimal from a source money value, or None when absent/bad.

    Mirrors ``import_price_book._decimal`` exactly (TF-8):
    ``Decimal(str(value))`` with NO quantize here, so the same
    input yields the same Decimal in both importers.
    """
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


class _MissingPrice(ValueError):
    """The record has no usable price; counted as skipped_missing_price."""


def _stock_quantity(record):
    """Opening stock from ``quantityInStock`` as a strict int.

    Absent/None/empty means 0 (no opening movement), as before.
    An integral value (6, 6.0, "6") returns that int; anything
    fractional (2.9, "2.9") or non-numeric raises ValueError so
    the caller counts the record skipped — the old
    ``int(on_hand)`` silently truncated 2.9 to 2.
    """
    value = record.get("quantityInStock")
    if value is None or value == "":
        return 0
    if isinstance(value, bool) or isinstance(
            value, (dict, list, tuple, set)):
        raise ValueError(
            f"quantityInStock {value!r} is not an integer.")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(
            f"quantityInStock {value!r} is not an integer.") from None
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError(
            f"quantityInStock {value!r} is not an integer.")
    return int(number)


_STRICT_TRUE_WORDS = {"true", "1", "yes"}
_STRICT_FALSE_WORDS = {"false", "0", "no"}


def _parse_strict_bool(value):
    """Strict bool parse, mirroring import_price_book's CSV parser.

    Bool passthrough; int 1/0; or one of the strings
    "true"/"false"/"1"/"0"/"yes"/"no" (case-insensitive). Anything
    else raises ValueError — never guessed (string "false" is truthy,
    so ``not record.get("archived")`` silently inactivated live
    products).
    """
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
    raise ValueError(f"archived {value!r} is not a boolean.")


def _coerce_id_string(value):
    """String form of an id / code / barcode scalar.

    None/missing becomes "" (the caller's missing case). Ints and
    other scalars import as ``str(value)`` — slicing an int raised
    TypeError and aborted the whole import. A value that cannot be
    stringified as an id (dict/list/tuple/set, or a bool) raises
    ValueError so the caller counts the record as skipped — never
    crashed on, never guessed.
    """
    if value is None:
        return ""
    if isinstance(value, bool) or isinstance(
            value, (dict, list, tuple, set)):
        raise ValueError(
            f"id/code value {value!r} is not a stringifiable scalar.")
    return str(value)


_ID_LIMITS = {
    field: Product._meta.get_field(field).max_length
    for field in ("external_id", "sku", "barcode")
}


class _OverlongId(ValueError):
    """An id / code value exceeds its model field limit (TF-6)."""


def _checked_id_string(value, field):
    """TF-5 string coercion plus TF-6 length check for ``field``.

    Returns the coerced string unchanged when it fits; raises
    ``_OverlongId`` naming the field when it is longer than the
    field's limit, so the caller counts the record skipped under
    ``skipped_id_too_long`` instead of slicing it into a
    different id.
    """
    text = _coerce_id_string(value)
    limit = _ID_LIMITS[field]
    if len(text) > limit:
        raise _OverlongId(
            f"{field} value of {len(text)} characters exceeds "
            f"the {limit}-character limit")
    return text


def _mapped(record):
    """The mapped field set for one source product record."""
    price = _money(record.get("price"))
    if price is None:
        # Product.price is NOT nullable, so there is no honest
        # None to store — and the old fallback stored 0.00 while
        # a missing reorderCost stored None. One behaviour now:
        # counted skip (see the module docstring).
        raise _MissingPrice(
            f"product {record.get('productId')!r} has no usable price")
    # Missing "archived" means not archived; a present value must
    # parse strictly (raises ValueError, counted as skipped by the
    # caller) rather than being truthiness-guessed.
    archived = (
        _parse_strict_bool(record["archived"])
        if "archived" in record else False
    )
    return {
        "name": (record.get("name") or "")[:160],
        "sku": _checked_id_string(record.get("code"), "sku"),
        "barcode": _checked_id_string(
            record.get("barcode"), "barcode"),
        "price": price,
        "active": not archived,
        "brand_name": (record.get("brandName") or "")[:120],
        "category_name": (record.get("categoryName") or "")[:120],
        "product_type": (record.get("type") or "")[:32],
        "cost_price": _money(record.get("reorderCost")),
        "payload": record,
    }


def _stored_fields(product):
    """The mapped-field dict for a stored product, shaped like _mapped."""
    return {
        "name": product.name,
        "sku": product.sku,
        "barcode": product.barcode,
        "price": product.price,
        "active": product.active,
        "brand_name": product.brand_name,
        "category_name": product.category_name,
        "product_type": product.product_type,
        "cost_price": product.cost_price,
        "payload": product.payload,
    }


# The mapped field names — exactly the keys ``_mapped`` builds
# and ``_stored_fields`` reads back — used to rebuild a per-row
# fallback write from a pending instance.
_PRODUCT_FIELDS = (
    "name", "sku", "barcode", "price", "active", "brand_name",
    "category_name", "product_type", "cost_price", "payload",
)


def _flush_products(batch):
    """Write a batch of new products in one multi-row insert.

    The write is the StrictConstraints guard's own ``super()``
    write — base-class ``QuerySet.bulk_create`` — called directly,
    skipping the guard's per-instance ``validate_constraints()``.
    That skip is caller-validated, not casual (the
    ``import_clients._flush_clients`` rationale): the caller has
    already proven what the validation would ask the database, one
    SELECT per row — every key in the batch was absent from a
    complete preload of the salon's products, and duplicates within
    the file are folded into the pending batch before flushing, so
    no key can collide with the store or with itself. On NEDB that
    per-row read chain — not the write — was the throughput wall
    (measured ~3 rows/second end-to-end on the pilot workstation).
    ``ignore_conflicts=True`` is NOT usable here, for the reason
    recorded in ``import_clients``: nedbd refuses its
    ``ON CONFLICT DO NOTHING`` clause verbatim, while the plain
    multi-row INSERT this path emits is accepted.

    Falls back to per-row writes if the backend refuses the batch,
    so a backend that cannot take multi-row inserts still imports
    correctly, just slower. The fallback is idempotent, so a batch
    that partially applied before failing still heals.
    """
    try:
        QuerySet.bulk_create(Product.objects.all(), batch,
                             batch_size=200)
    except Exception:
        for product in batch:
            Product.objects.update_or_create(
                salon=product.salon, external_id=product.external_id,
                defaults={key: getattr(product, key)
                          for key in _PRODUCT_FIELDS})


def _flush_stock_movements(movements):
    """Write a batch of opening StockMovements in one insert.

    StockMovement carries no StrictConstraints guard, so the plain
    manager ``bulk_create`` is the multi-row insert; the per-row
    fallback keeps the import correct (just slower) on a backend
    that refuses it.
    """
    try:
        StockMovement.objects.bulk_create(movements, batch_size=200)
    except Exception:
        for movement in movements:
            StockMovement.objects.create(
                product=movement.product, kind=movement.kind,
                quantity_delta=movement.quantity_delta,
                note=movement.note)


def _preview_import(records, salon_name, salon=None):
    """Read-only preview twin of the import below (the
    ``import_transactions_csv._count_transaction`` pattern).

    Walks the records in file order applying the writer's exact
    validation (``_checked_id_string`` / ``_mapped`` /
    ``_stock_quantity``) and its exact identity rule — the salon's
    product with the same ``external_id`` — against a SIMULATED
    state seeded from the salon's stored products, so a repeated
    ``productId`` later in the file is judged against what the
    earlier rows would have landed, exactly as the writer sees it.
    Counts would-create / would-update / would-unchanged /
    would-skip (with the writer's own skip reasons, rows named by
    their 0-based index), previews price validation as the
    ``missing_price`` skips, and names barcode / SKU collisions —
    a non-blank code claimed by a DIFFERENT product, either
    earlier in the file or already stored in this salon — by row.
    Reads only: no salon is created, the writer is never entered,
    and nothing is written on any backend.
    """
    if salon is None:
        salon = Salon.objects.filter(name=salon_name).first()
    preview = {
        "salon": salon_name,
        "salon_found": salon is not None,
        "total": len(records),
        "would_create": 0,
        "would_update": 0,
        "would_unchanged": 0,
        "would_skip": 0,
        "skipped_missing_price": 0,
        "skipped_id_too_long": 0,
        "would_open_stock_movements": 0,
        "skipped_rows": [],
        "barcode_collisions": [],
        "sku_collisions": [],
    }
    state = {}       # external_id -> mapped fields (stored, then simulated)
    stored_code = {"barcode": {}, "sku": {}}  # code -> external_id, stored
    if salon is not None:
        for product in Product.objects.filter(salon=salon):
            state[product.external_id] = _stored_fields(product)
            for field in ("barcode", "sku"):
                code = getattr(product, field)
                if code:
                    stored_code[field].setdefault(code, product.external_id)
    file_code = {"barcode": {}, "sku": {}}  # code -> (row, external_id)

    def skip(row, reason):
        preview["would_skip"] += 1
        preview["skipped_rows"].append({"row": row, "reason": reason})

    for row, record in enumerate(records):
        if not isinstance(record, dict):
            skip(row, "not_a_record")
            continue
        try:
            external_id = _checked_id_string(
                record.get("productId"), "external_id")
        except _OverlongId:
            preview["skipped_id_too_long"] += 1
            skip(row, "id_too_long")
            continue
        except ValueError:
            skip(row, "invalid_id")
            continue
        if not external_id or not record.get("name"):
            skip(row, "missing_id_or_name")
            continue
        try:
            fields = _mapped(record)
            on_hand = _stock_quantity(record)
        except _MissingPrice:
            preview["skipped_missing_price"] += 1
            skip(row, "missing_price")
            continue
        except _OverlongId:
            preview["skipped_id_too_long"] += 1
            skip(row, "id_too_long")
            continue
        except ValueError:
            skip(row, "invalid_record")
            continue
        # Collision check on the codes this row would land, against
        # different products only (its own product re-claiming its
        # own code is an update, not a collision).
        for field, out_key in (("barcode", "barcode_collisions"),
                               ("sku", "sku_collisions")):
            code = fields[field]
            if not code:
                continue
            hit = {}
            seen = file_code[field].get(code)
            if seen is not None and seen[1] != external_id:
                hit["in_file_row"] = seen[0]
            owner = stored_code[field].get(code)
            if owner is not None and owner != external_id:
                hit["stored_external_id"] = owner
            if hit:
                preview[out_key].append({"row": row, "code": code, **hit})
            if code not in file_code[field]:
                file_code[field][code] = (row, external_id)
        existing = state.get(external_id)
        if existing is None:
            preview["would_create"] += 1
            if on_hand > 0:
                preview["would_open_stock_movements"] += 1
        elif all(existing[k] == v for k, v in fields.items()):
            preview["would_unchanged"] += 1
        else:
            preview["would_update"] += 1
        state[external_id] = fields
    return preview


class Command(BaseCommand):
    help = "Import a Phorest product catalog JSON export (verbatim)."

    def add_arguments(self, parser):
        parser.add_argument("path", help="Path to the products JSON export.")
        parser.add_argument("--salon", default="My Salon",
                            help="Salon name to import into.")
        parser.add_argument("--salon-id", type=int, default=None,
                            help="Salon id to import into (must already "
                                 "exist; takes precedence over --salon).")
        parser.add_argument(
            "--dry-run", dest="dry_run", action="store_true",
            default=False,
            help="Report the source file's schema (field types, "
                 "null/missing/empty counts, unmapped keys) as JSON, "
                 "plus a read-only import preview (would-create / "
                 "would-update / would-skip counts, skip reasons and "
                 "barcode/SKU collisions named by row), and write "
                 "nothing to the database.")

    def handle(self, *args, **options):
        # --salon-id bridge: resolve the target salon by pk before
        # anything is read or written. A missing id raises
        # CommandError and writes nothing; when given, the
        # id-selected salon takes precedence over --salon.
        salon_obj = None
        if options.get("salon_id") is not None:
            try:
                salon_obj = Salon.objects.get(pk=options["salon_id"])
            except Salon.DoesNotExist:
                raise CommandError(
                    f"No salon with id {options['salon_id']}.") from None
        try:
            with open(options["path"], encoding="utf-8") as fh:
                records = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise CommandError(f"cannot read products export: {exc}")
        if not isinstance(records, list):
            raise CommandError("products export must be a JSON list")

        if options.get("dry_run"):
            report = build_dry_run_report(
                records, MAPPED_KEYS, source_name=options["path"])
            report["import_preview"] = _preview_import(
                records,
                salon_obj.name if salon_obj is not None
                else options["salon"],
                salon=salon_obj)
            self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
            return

        created = updated = unchanged = skipped = stocked = 0
        missing_price = 0
        id_too_long = 0
        total = len(records)
        seen = 0
        with transaction.atomic():
            if salon_obj is not None:
                salon = salon_obj
            else:
                salon, _ = Salon.objects.get_or_create(
                    name=options["salon"])
            # Preload the salon's stored products once, keyed by
            # external_id: ``state`` is the simulated mapped-field
            # state (stored rows first, then what this file lands,
            # in file order — the writer's own view, exactly as
            # _preview_import simulates it) and ``stored`` keeps the
            # live instance behind each stored or just-flushed id
            # for the changed-row save path. Every per-row decision
            # below is then a memory-speed comparison instead of a
            # select per record.
            state = {}
            stored = {}
            for product in Product.objects.filter(salon=salon):
                state[product.external_id] = _stored_fields(product)
                stored[product.external_id] = product
            batch = []
            pending = {}
            pending_stock = {}

            def flush_batch():
                """Bulk-write the pending new products, then their
                opening stock movements; returns the movement count.

                Movements point at stored rows, so the just-written
                batch is read back in ONE query keyed by
                external_id — never trusting bulk_create to hand
                back pks on every backend — and the movements are
                bulk-written against those rows.
                """
                if not batch:
                    return 0
                _flush_products(batch)
                landed = {
                    product.external_id: product
                    for product in Product.objects.filter(
                        salon=salon,
                        external_id__in=[
                            product.external_id for product in batch])
                }
                stored.update(landed)
                movements = []
                for product in batch:
                    target = landed.get(product.external_id)
                    on_hand = pending_stock.get(product.external_id, 0)
                    if on_hand > 0 and target is not None:
                        movements.append(StockMovement(
                            product=target,
                            kind=StockMovement.Kind.RECEIVE,
                            quantity_delta=on_hand,
                            note="Opening stock from source import",
                        ))
                if movements:
                    _flush_stock_movements(movements)
                batch.clear()
                pending.clear()
                pending_stock.clear()
                return len(movements)

            for record in records:
                seen += 1
                if total >= 1000 and seen % 500 == 0:
                    self.stdout.write(
                        f"  ... {seen} / {total} products processed")
                if not isinstance(record, dict):
                    skipped += 1
                    continue
                try:
                    external_id = _checked_id_string(
                        record.get("productId"), "external_id")
                except _OverlongId:
                    # TF-6: over-long productId — counted skip naming
                    # the row via skipped_id_too_long, never a sliced
                    # (different) external_id.
                    skipped += 1
                    id_too_long += 1
                    continue
                except ValueError:
                    # Unstringifiable productId (e.g. dict/list):
                    # counted as skipped, never crashed on, never
                    # guessed.
                    skipped += 1
                    continue
                if not external_id or not record.get("name"):
                    skipped += 1
                    continue
                try:
                    fields = _mapped(record)
                    on_hand = _stock_quantity(record)
                except _MissingPrice:
                    # No usable price: counted as skipped (and in its
                    # own skipped_missing_price counter), never
                    # imported as 0.00.
                    skipped += 1
                    missing_price += 1
                    continue
                except _OverlongId:
                    # TF-6: over-long code/barcode — counted skip
                    # under skipped_id_too_long, never silently
                    # truncated.
                    skipped += 1
                    id_too_long += 1
                    continue
                except ValueError:
                    # Strict-bool failure (e.g. junk "archived"), an
                    # unstringifiable code/barcode, or a non-integer
                    # quantityInStock: counted as skipped, never
                    # guessed.
                    skipped += 1
                    continue
                current = state.get(external_id)
                if current is not None and all(
                        current[k] == v for k, v in fields.items()):
                    unchanged += 1
                    continue
                if current is not None:
                    prior = pending.get(external_id)
                    if prior is not None:
                        # The row's first copy is still sitting in
                        # the unflushed batch — it does not exist in
                        # the store yet, so fold this change into the
                        # pending instance instead of writing. Its
                        # opening stock stays the first row's,
                        # exactly as the old writer's already-created
                        # movement stood when a later row updated.
                        for key, value in fields.items():
                            setattr(prior, key, value)
                    elif external_id in stored:
                        # Changed rows are rare; they keep the exact
                        # update-in-place path.
                        existing = stored[external_id]
                        for key, value in fields.items():
                            setattr(existing, key, value)
                        existing.save()
                    else:
                        # Defensive: the state map knows the id but
                        # no live instance is at hand (the flush
                        # read-back missed it) — write through the
                        # keyed path instead of failing the import.
                        Product.objects.update_or_create(
                            salon=salon, external_id=external_id,
                            defaults=fields)
                    updated += 1
                else:
                    # New rows are the bulk of a first import: batch
                    # them into multi-row inserts instead of paying
                    # a select+insert round trip per row.
                    instance = Product(
                        salon=salon, external_id=external_id, **fields)
                    batch.append(instance)
                    pending[external_id] = instance
                    pending_stock[external_id] = on_hand
                    created += 1
                    if len(batch) >= 200:
                        stocked += flush_batch()
                state[external_id] = fields
            stocked += flush_batch()

        # Summary note: rows with no usable price are counted in
        # BOTH 'skipped' and 'skipped_missing_price' and are never
        # imported (Product.price cannot be null; no 0.00 fallback).
        self.stdout.write(
            f"products: {{'created': {created}, 'updated': {updated}, "
            f"'unchanged': {unchanged}, 'skipped': {skipped}, "
            f"'skipped_missing_price': {missing_price}, "
            f"'skipped_id_too_long': {id_too_long}, "
            f"'opening_stock_movements': {stocked}, "
            f"'total': {len(records)}}}"
        )
        # Machine-readable line for validation runs.
        self.stdout.write("IMPORT_SUMMARY " + json.dumps(
            {
                "created": created,
                "updated": updated,
                "unchanged": unchanged,
                "skipped": skipped,
                "skipped_missing_price": missing_price,
                "skipped_id_too_long": id_too_long,
                "opening_stock_movements": stocked,
                "total": len(records),
            }, sort_keys=True))
