"""import_products: type-faithful mapping, verbatim payload,
opening stock as a movement, resumable re-runs."""
import json
import tempfile
from decimal import Decimal
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from catalog.models import Product, StockMovement
from saloncore.models import Salon

RECORDS = [
    {
        "productId": "p-1", "name": "Aveda Shampoo", "code": "11511",
        "barcode": "018084000001", "price": 38.0, "reorderCost": 19.5,
        "brandName": "Aveda", "categoryName": "Hair Care",
        "type": "RETAIL", "archived": False, "quantityInStock": 6,
        "parentProductId": "parent-9",
    },
    {
        "productId": "p-2", "name": "Colour Tube 7N", "code": "",
        "barcode": "", "price": 12.75, "reorderCost": None,
        "brandName": "Aveda", "categoryName": "Colour",
        "type": "COLOUR", "archived": False, "quantityInStock": 0,
    },
    {"productId": "", "name": "No Id", "price": 1.0},
]


class ImportProductsTests(TestCase):
    def _run(self, records=RECORDS):
        fh = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False
        )
        json.dump(records, fh)
        fh.close()
        out = StringIO()
        call_command(
            "import_products", fh.name, "--salon", "Test Salon", stdout=out
        )
        return out.getvalue()

    def test_import_maps_faithfully(self):
        out = self._run()
        self.assertIn("'created': 2", out)
        self.assertIn("'skipped': 1", out)
        shampoo = Product.objects.get(external_id="p-1")
        self.assertEqual(shampoo.price, Decimal("38.00"))
        self.assertEqual(shampoo.cost_price, Decimal("19.50"))
        self.assertEqual(shampoo.barcode, "018084000001")
        self.assertEqual(shampoo.sku, "11511")
        self.assertEqual(shampoo.product_type, "RETAIL")
        self.assertEqual(shampoo.payload["parentProductId"], "parent-9")
        self.assertEqual(shampoo.current_stock, 6)
        moves = StockMovement.objects.filter(product=shampoo)
        self.assertEqual(moves.count(), 1)
        self.assertEqual(moves.first().kind, StockMovement.Kind.RECEIVE)
        colour = Product.objects.get(external_id="p-2")
        self.assertIsNone(colour.cost_price)
        self.assertEqual(colour.current_stock, 0)
        salon = Salon.objects.get(name="Test Salon")
        self.assertEqual(salon.products.count(), 2)

    def test_rerun_is_unchanged_and_never_restocks(self):
        self._run()
        out = self._run()
        self.assertIn("'unchanged': 2", out)
        self.assertIn("'created': 0", out)
        shampoo = Product.objects.get(external_id="p-1")
        self.assertEqual(shampoo.current_stock, 6)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_archived_string_false_imports_active(self):
        # TF-2 regression: string "false" is truthy — the old
        # ``not record.get("archived")`` made this product inactive.
        self._run([{
            "productId": "p-str-false", "name": "Live Product",
            "price": 10.0, "archived": "false",
        }])
        self.assertTrue(
            Product.objects.get(external_id="p-str-false").active)

    def test_archived_string_true_imports_inactive(self):
        self._run([{
            "productId": "p-str-true", "name": "Dead Product",
            "price": 10.0, "archived": "true",
        }])
        self.assertFalse(
            Product.objects.get(external_id="p-str-true").active)

    def test_archived_string_variants(self):
        cases = [
            ("False", True), ("TRUE", False), ("0", True),
            ("1", False), ("no", True), ("yes", False),
            (0, True), (1, False),
        ]
        records = [{
            "productId": f"p-var-{i}", "name": f"Product {i}",
            "price": 10.0, "archived": value,
        } for i, (value, _e) in enumerate(cases)]
        self._run(records)
        for i, (_value, expected) in enumerate(cases):
            self.assertEqual(
                Product.objects.get(external_id=f"p-var-{i}").active,
                expected)

    def test_archived_junk_is_skipped_not_guessed(self):
        for junk in ("maybe", "", None, 2):
            with self.subTest(junk=junk):
                out = self._run([{
                    "productId": "p-junk", "name": "Junk Product",
                    "price": 10.0, "archived": junk,
                }])
                self.assertIn("'created': 0", out)
                self.assertIn("'skipped': 1", out)
                self.assertEqual(Product.objects.count(), 0)

    def test_int_ids_import_as_strings(self):
        # TF-5 regression: int productId/code/barcode sliced with
        # [:64] raised TypeError and aborted the whole import.
        out = self._run([{
            "productId": 101, "name": "Int Id Product",
            "code": 11511, "barcode": 123456789012,
            "price": 10.0, "archived": False,
        }])
        self.assertIn("'created': 1", out)
        self.assertIn("'skipped': 0", out)
        product = Product.objects.get(external_id="101")
        self.assertIsInstance(product.external_id, str)
        self.assertEqual(product.sku, "11511")
        self.assertIsInstance(product.sku, str)
        self.assertEqual(product.barcode, "123456789012")
        self.assertIsInstance(product.barcode, str)

    def test_dict_code_is_skipped_and_import_completes(self):
        # TF-5: a dict-valued code cannot be stringified as an id —
        # counted skipped, zero products, import completes.
        out = self._run([{
            "productId": "p-dict-code", "name": "Dict Code Product",
            "code": {"bad": 1}, "barcode": "123",
            "price": 10.0, "archived": False,
        }])
        self.assertIn("'created': 0", out)
        self.assertIn("'skipped': 1", out)
        self.assertEqual(Product.objects.count(), 0)

    def test_unstringifiable_id_fields_are_skipped(self):
        cases = [
            {"productId": {"bad": 1}, "name": "Dict Id"},
            {"productId": ["p-1"], "name": "List Id"},
            {"productId": "p-ok-1", "name": "Dict Barcode",
             "barcode": {"bad": 1}},
            {"productId": "p-ok-2", "name": "List Code",
             "code": ["11511"]},
        ]
        for record in cases:
            with self.subTest(record=record):
                record.setdefault("price", 10.0)
                out = self._run([record])
                self.assertIn("'created': 0", out)
                self.assertIn("'skipped': 1", out)
                self.assertEqual(Product.objects.count(), 0)

    def test_missing_price_is_skipped_never_zero(self):
        # TF-8: price is required (Product.price is not nullable).
        # Missing/empty/unparseable price = counted skip, reported
        # as skipped_missing_price — never imported as 0.00 while a
        # missing reorderCost imports as cost_price=None.
        variants = [
            {"productId": "p-np-1", "name": "No Price Key"},
            {"productId": "p-np-2", "name": "Null Price", "price": None},
            {"productId": "p-np-3", "name": "Empty Price", "price": ""},
            {"productId": "p-np-4", "name": "Bad Price", "price": "abc"},
        ]
        for record in variants:
            with self.subTest(record=record):
                out = self._run([record])
                self.assertIn("'created': 0", out)
                self.assertIn("'skipped': 1", out)
                self.assertIn("'skipped_missing_price': 1", out)
                self.assertEqual(Product.objects.count(), 0)

    def test_missing_price_skip_does_not_block_others(self):
        out = self._run([
            {"productId": "p-np", "name": "No Price"},
            {"productId": "p-ok", "name": "Priced", "price": 5.0,
             "reorderCost": None},
        ])
        self.assertIn("'created': 1", out)
        self.assertIn("'skipped_missing_price': 1", out)
        product = Product.objects.get(external_id="p-ok")
        self.assertEqual(product.price, Decimal("5.00"))
        # The nullable field keeps its distinct behaviour: a
        # missing cost is None, not 0.00 and not a skip.
        self.assertIsNone(product.cost_price)

    def test_explicit_zero_price_imports_as_zero(self):
        # A present 0 is a usable price, distinct from missing.
        out = self._run([{
            "productId": "p-free", "name": "Free Sample", "price": 0,
        }])
        self.assertIn("'created': 1", out)
        self.assertIn("'skipped_missing_price': 0", out)
        self.assertEqual(
            Product.objects.get(external_id="p-free").price,
            Decimal("0.00"))

    def test_fractional_quantity_is_skipped_not_truncated(self):
        # TF-8: int(2.9) silently became 2 under the old code.
        for value in (2.9, "2.9", 0.5, "lots", True, [6]):
            with self.subTest(value=value):
                out = self._run([{
                    "productId": "p-frac", "name": "Fractional",
                    "price": 10.0, "quantityInStock": value,
                }])
                self.assertIn("'created': 0", out)
                self.assertIn("'skipped': 1", out)
                self.assertEqual(Product.objects.count(), 0)
                self.assertEqual(StockMovement.objects.count(), 0)

    def test_integral_quantity_forms_import(self):
        cases = [(6, 6), (6.0, 6), ("6", 6), (0, 0), (None, 0)]
        records = [{
            "productId": f"p-qty-{i}", "name": f"Qty {i}",
            "price": 10.0, "quantityInStock": value,
        } for i, (value, _e) in enumerate(cases)]
        records.append({
            "productId": "p-qty-absent", "name": "Qty Absent",
            "price": 10.0,
        })
        out = self._run(records)
        self.assertIn("'created': 6", out)
        self.assertIn("'skipped': 0", out)
        for i, (_value, expected) in enumerate(cases):
            self.assertEqual(
                Product.objects.get(
                    external_id=f"p-qty-{i}").current_stock, expected)
        self.assertEqual(
            Product.objects.get(
                external_id="p-qty-absent").current_stock, 0)

    def test_money_parsing_matches_price_book_decimal(self):
        # TF-8: the same input must yield the same Decimal in both
        # importers — _money here mirrors import_price_book._decimal
        # (Decimal(str(value)), no local quantize).
        from saloncore.management.commands.import_price_book import (
            _decimal as price_book_decimal,
        )
        from saloncore.management.commands.import_products import _money

        samples = [38, 38.0, "38.0", 12.75, "10.005", "10.004",
                   "19.999", "0.10", "7", None, "", "not-money"]
        for value in samples:
            with self.subTest(value=value):
                mine, theirs = _money(value), price_book_decimal(value)
                self.assertEqual(mine, theirs)
                if mine is not None:
                    self.assertEqual(mine.as_tuple(), theirs.as_tuple())

    def test_external_id_unique_when_present(self):
        self._run()
        with self.assertRaises(Exception):
            Product.objects.create(
                salon=Salon.objects.get(name="Test Salon"),
                external_id="p-1", name="Dupe", price=Decimal("1.00"),
            )


class ImportProductsOverlongIdTests(TestCase):
    """TF-6: over-long id/code fields are skipped+counted under
    skipped_id_too_long, never silently truncated into a
    different id — mirroring import_clients / import_appointments.
    """

    AT_LIMIT = "x" * 64
    OVER_LIMIT = "x" * 65

    def _run(self, records):
        fh = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False)
        json.dump(records, fh)
        fh.close()
        out = StringIO()
        call_command("import_products", fh.name,
                     "--salon", "Test Salon", stdout=out)
        return out.getvalue()

    @staticmethod
    def _row(**overrides):
        row = {"productId": "p-tf6", "name": "TF6 Product",
               "code": "11511", "barcode": "018084000001",
               "price": 10.0, "archived": False}
        row.update(overrides)
        return row

    def test_overlong_product_id_skipped_and_counted(self):
        out = self._run([self._row(productId=self.OVER_LIMIT)])
        self.assertIn("'created': 0", out)
        self.assertIn("'skipped': 1", out)
        self.assertIn("'skipped_id_too_long': 1", out)
        self.assertEqual(Product.objects.count(), 0)
        self.assertFalse(
            Product.objects.filter(external_id=self.AT_LIMIT).exists())

    def test_overlong_code_skipped_and_counted(self):
        out = self._run([self._row(code=self.OVER_LIMIT)])
        self.assertIn("'created': 0", out)
        self.assertIn("'skipped_id_too_long': 1", out)
        self.assertEqual(Product.objects.count(), 0)
        self.assertFalse(
            Product.objects.filter(sku=self.AT_LIMIT).exists())

    def test_overlong_barcode_skipped_and_counted(self):
        out = self._run([self._row(barcode=self.OVER_LIMIT)])
        self.assertIn("'created': 0", out)
        self.assertIn("'skipped_id_too_long': 1", out)
        self.assertEqual(Product.objects.count(), 0)
        self.assertFalse(
            Product.objects.filter(barcode=self.AT_LIMIT).exists())

    def test_overlong_ids_sharing_prefix_do_not_collide(self):
        prefix = "y" * 64
        out = self._run([
            self._row(productId=prefix + "1"),
            self._row(productId=prefix + "2"),
        ])
        self.assertIn("'skipped_id_too_long': 2", out)
        self.assertEqual(Product.objects.count(), 0)

    def test_overlong_row_does_not_block_normal_row(self):
        out = self._run([
            self._row(productId=self.OVER_LIMIT),
            self._row(productId="p-normal"),
        ])
        self.assertIn("'created': 1", out)
        self.assertIn("'skipped_id_too_long': 1", out)
        self.assertTrue(
            Product.objects.filter(external_id="p-normal").exists())

    def test_at_limit_ids_import_exactly(self):
        out = self._run([self._row(
            productId=self.AT_LIMIT, code="c" * 64,
            barcode="b" * 64)])
        self.assertIn("'created': 1", out)
        self.assertIn("'skipped_id_too_long': 0", out)
        product = Product.objects.get(external_id=self.AT_LIMIT)
        self.assertEqual(product.sku, "c" * 64)
        self.assertEqual(product.barcode, "b" * 64)

    def test_normal_rows_import_identically(self):
        out = self._run([self._row()])
        self.assertIn("'created': 1", out)
        self.assertIn("'skipped_id_too_long': 0", out)
        product = Product.objects.get(external_id="p-tf6")
        self.assertEqual(product.sku, "11511")
        self.assertEqual(product.barcode, "018084000001")

    def test_tf5_int_coercion_unchanged(self):
        # TF-5 behaviour is built on, not redone: int ids still
        # coerce to strings and import.
        out = self._run([self._row(
            productId=101, code=11511, barcode=123456789012)])
        self.assertIn("'created': 1", out)
        self.assertIn("'skipped_id_too_long': 0", out)
        product = Product.objects.get(external_id="101")
        self.assertEqual(product.sku, "11511")
        self.assertEqual(product.barcode, "123456789012")

    def test_reimport_idempotent_for_at_limit_and_overlong(self):
        rows = [self._row(productId=self.AT_LIMIT),
                self._row(productId=self.OVER_LIMIT)]
        self._run(rows)
        out = self._run(rows)
        self.assertIn("'created': 0", out)
        self.assertIn("'unchanged': 1", out)
        self.assertIn("'skipped_id_too_long': 1", out)
        self.assertEqual(Product.objects.count(), 1)


class ImportProductsDryRunTests(TestCase):
    """TF-12: --dry-run reports via saloncore.dry_run, writes nothing."""

    FIXTURE = [
        {
            "productId": "p-dry-1", "name": "Dry Shampoo",
            "code": "11511", "barcode": "018084000001", "price": 38.0,
            "reorderCost": 19.5, "brandName": "Aveda",
            "categoryName": "Hair Care", "type": "RETAIL",
            "archived": False, "quantityInStock": 6,
            "parentProductId": "parent-9",
        },
    ]

    def _run(self, records, *extra):
        fh = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False)
        json.dump(records, fh)
        fh.close()
        out = StringIO()
        call_command("import_products", fh.name, "--salon", "Test Salon",
                     *extra, stdout=out)
        return out.getvalue()

    def _run_dry(self, records):
        return self._run(records, "--dry-run")

    def test_dry_run_creates_zero_products_and_writes_nothing(self):
        out = self._run_dry(self.FIXTURE)
        report = json.loads(out)
        self.assertEqual(report["record_count"], 1)
        self.assertEqual(Product.objects.count(), 0)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(Salon.objects.count(), 0)

    def test_dry_run_reports_unmapped_key(self):
        report = json.loads(self._run_dry(self.FIXTURE))
        self.assertIn("parentProductId", report["unmapped_keys"])
        self.assertNotIn("price", report["unmapped_keys"])
        self.assertIn("price", report["mapped_keys"])

    def test_dry_run_null_missing_empty_counts_are_distinct(self):
        records = [
            {"productId": "p-a", "name": "A", "price": 1.0,
             "brandName": None},
            {"productId": "p-b", "name": "B", "price": 1.0},
            {"productId": "p-c", "name": "C", "price": 1.0,
             "brandName": ""},
            {"productId": "p-d", "name": "D", "price": 1.0,
             "brandName": "Aveda"},
        ]
        report = json.loads(self._run_dry(records))
        field = report["fields"]["brandName"]
        self.assertEqual(field["null"], 1)
        self.assertEqual(field["missing"], 1)
        self.assertEqual(field["empty_string"], 1)
        self.assertEqual(field["present"], 3)
        self.assertEqual(field["valued"], 1)
        self.assertEqual(Product.objects.count(), 0)

    def test_normal_import_after_dry_run_still_works(self):
        self._run_dry(self.FIXTURE)
        self.assertEqual(Product.objects.count(), 0)
        out = self._run(self.FIXTURE)
        self.assertIn("'created': 1", out)
        product = Product.objects.get(external_id="p-dry-1")
        self.assertEqual(product.price, Decimal("38.00"))
        self.assertEqual(product.current_stock, 6)


class ImportProductsSalonIdTests(TestCase):
    """--salon-id bridge: id selects the salon, beats --salon,
    and a nonexistent id raises CommandError with no writes."""

    FIXTURE = [{
        "productId": "p-id-1", "name": "Id Shampoo", "code": "11511",
        "barcode": "018084000001", "price": 38.0, "reorderCost": 19.5,
        "brandName": "Aveda", "categoryName": "Hair Care",
        "type": "RETAIL", "archived": False, "quantityInStock": 6,
    }]

    def _write(self, records):
        fh = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False)
        json.dump(records, fh)
        fh.close()
        return fh.name

    def test_salon_id_selects_existing_salon(self):
        salon = Salon.objects.create(name="Id Salon")
        out = StringIO()
        # CLI form proves the --salon-id argument is wired.
        call_command("import_products", self._write(self.FIXTURE),
                     "--salon-id", str(salon.pk), stdout=out)
        self.assertIn("'created': 1", out.getvalue())
        self.assertEqual(Product.objects.get().salon, salon)
        self.assertEqual(StockMovement.objects.count(), 1)
        self.assertEqual(Salon.objects.count(), 1)
        self.assertFalse(Salon.objects.filter(name="My Salon").exists())

    def test_salon_id_nonexistent_raises_and_writes_nothing(self):
        out = StringIO()
        with self.assertRaises(CommandError):
            call_command("import_products", self._write(self.FIXTURE),
                         salon_id=999999, stdout=out)
        self.assertEqual(Product.objects.count(), 0)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(Salon.objects.count(), 0)

    def test_salon_id_takes_precedence_over_salon_name(self):
        salon = Salon.objects.create(name="Real Salon")
        out = StringIO()
        call_command("import_products", self._write(self.FIXTURE),
                     "--salon", "Other Name", salon_id=salon.pk,
                     stdout=out)
        self.assertIn("'created': 1", out.getvalue())
        self.assertEqual(Product.objects.get().salon, salon)
        self.assertFalse(Salon.objects.filter(name="Other Name").exists())

    def test_salon_id_dry_run_previews_that_salon_and_writes_nothing(self):
        salon = Salon.objects.create(name="Id Salon")
        Product.objects.create(
            salon=salon, external_id="p-id-1", name="Stored",
            price=Decimal("1.00"))
        out = StringIO()
        call_command("import_products", self._write(self.FIXTURE),
                     "--salon", "Other Name", salon_id=salon.pk,
                     dry_run=True, stdout=out)
        preview = json.loads(out.getvalue())["import_preview"]
        self.assertTrue(preview["salon_found"])
        self.assertEqual(preview["salon"], "Id Salon")
        self.assertEqual(preview["would_update"], 1)
        self.assertEqual(Product.objects.count(), 1)
        self.assertFalse(Salon.objects.filter(name="Other Name").exists())
class ImportProductsImportSummaryTests(TestCase):
    """IMPORT_SUMMARY line: additive JSON summary, legacy line kept."""

    def _run(self, records=RECORDS):
        fh = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False)
        json.dump(records, fh)
        fh.close()
        out = StringIO()
        call_command("import_products", fh.name,
                     "--salon", "Test Salon", stdout=out)
        return out.getvalue()

    @staticmethod
    def _summary(out):
        lines = [ln for ln in out.splitlines()
                 if ln.startswith("IMPORT_SUMMARY ")]
        assert len(lines) == 1, lines
        return json.loads(lines[0][len("IMPORT_SUMMARY "):])

    def test_import_summary_parses_with_correct_counts(self):
        out = self._run()
        self.assertEqual(self._summary(out), {
            "created": 2, "updated": 0, "unchanged": 0, "skipped": 1,
            "skipped_missing_price": 0, "skipped_id_too_long": 0,
            "opening_stock_movements": 1, "total": 3,
        })
        # Legacy line kept byte-identical alongside the new line.
        self.assertIn(
            "products: {'created': 2, 'updated': 0, 'unchanged': 0, "
            "'skipped': 1, 'skipped_missing_price': 0, "
            "'skipped_id_too_long': 0, 'opening_stock_movements': 1, "
            "'total': 3}", out.splitlines())

    def test_import_summary_rerun_counts_unchanged(self):
        self._run()
        summary = self._summary(self._run())
        self.assertEqual(summary["created"], 0)
        self.assertEqual(summary["unchanged"], 2)
        self.assertEqual(summary["opening_stock_movements"], 0)
        self.assertEqual(summary["total"], 3)

    def test_import_summary_counts_skip_reasons(self):
        out = self._run([
            {"productId": "p-np", "name": "No Price"},
            {"productId": "x" * 65, "name": "Too Long", "price": 1.0},
            {"productId": "p-ok", "name": "Priced", "price": 5.0},
        ])
        self.assertEqual(self._summary(out), {
            "created": 1, "updated": 0, "unchanged": 0, "skipped": 2,
            "skipped_missing_price": 1, "skipped_id_too_long": 1,
            "opening_stock_movements": 0, "total": 3,
        })


class ImportProductsBulkWriteTests(TestCase):
    """The bulk write path (preload + batched bulk_create, mirroring
    import_clients): batch boundaries, in-file duplicates folded
    into the pending batch, update-in-place for changed rows, and
    progress lines on long imports. Counters and stored results
    must match the old per-row writer exactly."""

    def _run(self, records, salon="Bulk Salon"):
        fh = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False)
        json.dump(records, fh)
        fh.close()
        out = StringIO()
        call_command(
            "import_products", fh.name, "--salon", salon, stdout=out)
        return out.getvalue()

    @staticmethod
    def _summary(out):
        lines = [ln for ln in out.splitlines()
                 if ln.startswith("IMPORT_SUMMARY ")]
        assert len(lines) == 1, lines
        return json.loads(lines[0][len("IMPORT_SUMMARY "):])

    @staticmethod
    def _row(pid, **overrides):
        row = {"productId": pid, "name": f"Product {pid}",
               "code": "", "barcode": "", "price": 10.0,
               "reorderCost": None, "brandName": "Aveda",
               "categoryName": "Hair Care", "type": "RETAIL",
               "archived": False, "quantityInStock": 0}
        row.update(overrides)
        return row

    def test_batch_boundary_creates_and_stocks(self):
        # 250 new products cross the 200-row flush boundary; every
        # third one carries opening stock.
        records = [
            self._row(f"p-{i}", quantityInStock=4 if i % 3 == 0 else 0)
            for i in range(250)
        ]
        summary = self._summary(self._run(records))
        self.assertEqual(summary["created"], 250)
        self.assertEqual(summary["opening_stock_movements"], 84)
        self.assertEqual(Product.objects.count(), 250)
        self.assertEqual(StockMovement.objects.count(), 84)
        stocked = Product.objects.get(external_id="p-3")
        self.assertEqual(stocked.current_stock, 4)
        # Re-run pays memory-speed skips: all unchanged, no restock.
        summary = self._summary(self._run(records))
        self.assertEqual(summary["created"], 0)
        self.assertEqual(summary["unchanged"], 250)
        self.assertEqual(summary["opening_stock_movements"], 0)
        self.assertEqual(StockMovement.objects.count(), 84)

    def test_duplicate_row_in_file_folds_into_pending(self):
        # The old writer created on row 1 and updated in place on
        # row 2, keeping row 1's opening movement. The fold into
        # the pending batch must land identically.
        out = self._run([
            self._row("p-dup", price=10.0, quantityInStock=6),
            self._row("p-dup", price=12.5, quantityInStock=9),
        ])
        summary = self._summary(out)
        self.assertEqual(summary["created"], 1)
        self.assertEqual(summary["updated"], 1)
        self.assertEqual(summary["opening_stock_movements"], 1)
        product = Product.objects.get(external_id="p-dup")
        self.assertEqual(product.price, Decimal("12.50"))
        self.assertEqual(product.current_stock, 6)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_duplicate_row_in_file_identical_counts_unchanged(self):
        out = self._run([
            self._row("p-same", quantityInStock=3),
            self._row("p-same", quantityInStock=3),
        ])
        summary = self._summary(out)
        self.assertEqual(summary["created"], 1)
        self.assertEqual(summary["unchanged"], 1)
        self.assertEqual(summary["opening_stock_movements"], 1)
        self.assertEqual(
            Product.objects.get(external_id="p-same").current_stock, 3)

    def test_changed_stored_product_updates_in_place(self):
        self._run([self._row("p-1", price=10.0, quantityInStock=6)])
        out = self._run([self._row("p-1", price=12.0, quantityInStock=6)])
        summary = self._summary(out)
        self.assertEqual(summary["created"], 0)
        self.assertEqual(summary["updated"], 1)
        self.assertEqual(summary["opening_stock_movements"], 0)
        self.assertEqual(Product.objects.count(), 1)
        product = Product.objects.get(external_id="p-1")
        self.assertEqual(product.price, Decimal("12.00"))
        self.assertEqual(product.current_stock, 6)

    def test_progress_lines_for_long_import(self):
        records = [self._row(f"p-{i}") for i in range(1001)]
        out = self._run(records)
        self.assertIn("  ... 500 / 1001 products processed", out)
        self.assertIn("  ... 1000 / 1001 products processed", out)
        self.assertEqual(self._summary(out)["created"], 1001)
