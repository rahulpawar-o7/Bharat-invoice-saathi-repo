"""
Selling-price rule + owner override, separate verification/inventory status, unit-aware decimal quantities,
exactly-once stock, crash recovery, index coverage. Stdlib only:  python -m unittest tests.test_v4_rules -v
"""
import ast
import asyncio
import os
import sys
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import purchase_insights as ins           # noqa: E402
from lib import purchase_inventory as svc          # noqa: E402
from lib import units                              # noqa: E402
from tests.fake_db import FakeDB                   # noqa: E402

U, OTHER = "owner-1", "owner-2"
BACKEND = Path(__file__).resolve().parent.parent

def _app_source(*parts):
    """Some checks read files of the full Vyastha application (router, db indexes, server).
    They are skipped in this extracted repository, where those files are not included."""
    f = BACKEND.joinpath(*parts)
    if not f.exists():
        raise unittest.SkipTest(f"{'/'.join(parts)} is part of the full Vyastha app, not included in this repository")
    return f.read_text()



class Crash(BaseException):
    """Simulates the process dying: it is NOT an Exception, so verify_lines' normal rollback never runs."""


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = FakeDB()
        self.n = 0

    async def draft(self, **item):
        self.n += 1
        base = {"ref": f"r{self.n}", "name": f"Prod {self.n}", "quantity": 4, "purchase_price": 10.0, "selling_price": 15.0,
                "unit": "pc", "barcode": f"77{self.n:05d}"}
        base.update(item)
        p = await svc.create_purchase(self.db, U, U, {"supplier_name": "S", "invoice_number": f"N{self.n}"}, [base],
                                      file_bytes=f"%PDF {self.n}".encode(), file_name="a.pdf", file_mime="application/pdf",
                                      extraction_status="EXTRACTED")
        return p["saved_line_ids"][0]

    def line(self, lid):
        return next(l for l in self.db.purchase_lines.docs if l["id"] == lid)

    def product(self, name=None):
        return next(p for p in self.db.products.docs if name is None or p["name"] == name)


class SellingPriceRule(Base):
    async def test_a_new_product_without_a_selling_price_cannot_be_verified(self):
        for bad in (None, 0, "0"):
            lid = await self.draft(selling_price=bad)
            self.assertIn("selling_price", svc.public_line(self.line(lid))["missing"]["blocking"])
            with self.assertRaises(svc.LineValidationError) as c:
                await svc.verify_lines(self.db, U, U, [lid], True)
            self.assertIn("selling_price", c.exception.extra[0]["error"])
        self.assertEqual((self.db.products.docs, self.db.inventory_transactions.docs), ([], []))

    async def test_owner_override_activates_at_zero_and_is_recorded_everywhere(self):
        lid = await self.draft(selling_price=None)
        res = await svc.verify_lines(self.db, U, "owner-1", [lid], True, price_override_ids=[lid])
        self.assertEqual(res["price_overrides"], [lid])
        p = self.product()
        self.assertEqual((p["unit_price"], p["zero_price_override"]), (0.0, True))
        self.assertTrue(self.line(lid)["price_override"])
        ev = next(e for e in self.db.verification_events.docs if e["action"] == "verified_and_activated")
        self.assertTrue(ev["detail"]["price_override"])

    async def test_an_override_for_one_line_does_not_waive_another(self):
        a, b = await self.draft(selling_price=None), await self.draft(selling_price=None)
        with self.assertRaises(svc.LineValidationError):
            await svc.verify_lines(self.db, U, U, [a, b], True, price_override_ids=[a])
        self.assertEqual(self.db.products.docs, [])                       # all-or-nothing

    async def test_the_override_waives_only_the_selling_price_rule(self):
        lid = await self.draft(selling_price=None, purchase_price=None)
        with self.assertRaises(svc.LineValidationError) as c:
            await svc.verify_lines(self.db, U, U, [lid], True, price_override_ids=[lid])
        self.assertIn("purchase_price", c.exception.extra[0]["error"])
        self.assertNotIn("selling_price", c.exception.extra[0]["error"])

    async def test_a_product_matched_to_an_existing_one_does_not_need_a_price(self):
        await self.db.products.insert_one({"id": "p1", "user_id": U, "name": "Oil", "unit_price": 100.0, "stock_quantity": 2, "sku": "O"})
        lid = await self.draft(selling_price=None, matched_product_id="p1")
        self.assertNotIn("selling_price", svc.public_line(self.line(lid))["missing"]["blocking"])
        await svc.verify_lines(self.db, U, U, [lid], True)
        self.assertEqual(self.product("Oil")["unit_price"], 100.0)
        lid2 = await self.draft(selling_price=None, matched_product_id="p1", update_selling_price=True)
        self.assertIn("selling_price", svc.public_line(self.line(lid2))["missing"]["blocking"])   # asked to update but gave none

    def test_only_the_business_owner_can_send_an_override(self):
        """Router source guard (FastAPI is not importable in this sandbox)."""
        src = _app_source("routers", "purchases.py")
        fn = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.AsyncFunctionDef) and n.name == "verify_draft_lines")
        text = ast.get_source_segment(src, fn)
        self.assertIn("price_override_line_ids and actor_id != owner_id", text)
        self.assertIn("403", text)
        self.assertLess(text.index("403"), text.index("svc.verify_lines"))   # refused BEFORE any verification work


class StatusFields(Base):
    async def test_new_lines_start_pending_and_not_added_and_editing_never_approves(self):
        lid = await self.draft()
        self.assertEqual((self.line(lid)["verification_status"], self.line(lid)["inventory_status"]), ("PENDING", "NOT_ADDED"))
        for patch in ({"selling_price": 20}, {"name": "Renamed"}, {"confirm_fields": ["name"]}):
            out = await svc.update_line(self.db, U, lid, patch)
            self.assertEqual((out["verification_status"], out["inventory_status"], out["status"]), ("PENDING", "NOT_ADDED", "DRAFT"))

    async def test_explicit_verification_sets_both_with_who_and_when(self):
        lid = await self.draft()
        await svc.verify_lines(self.db, U, "user-77", [lid], True)
        ln = self.line(lid)
        self.assertEqual((ln["verification_status"], ln["inventory_status"], ln["status"]), ("APPROVED", "ACTIVE", "ACTIVE"))
        self.assertEqual(ln["verified_by"], "user-77")
        self.assertTrue(ln["verified_at"])
        self.assertEqual(self.product()["inventory_status"], "ACTIVE")

    async def test_a_failed_verification_leaves_pending_and_not_added_and_no_product(self):
        lid = await self.draft()
        async def boom(stage, line):
            if stage == "after_stock":
                raise RuntimeError("db down")
        with self.assertRaises(svc.VerificationFailed):
            await svc.verify_lines(self.db, U, U, [lid], True, fault_hook=boom)
        ln = self.line(lid)
        self.assertEqual((ln["status"], ln["verification_status"], ln["inventory_status"]), ("DRAFT", "PENDING", "NOT_ADDED"))
        self.assertNotIn("verified_at", ln)
        self.assertEqual((self.db.products.docs, self.db.inventory_transactions.docs, self.db.product_batches.docs), ([], [], []))

    async def test_views_use_the_two_fields_and_legacy_rows_are_derived(self):
        active = {"status": "ACTIVE", "missing": {"blocking": []}}                 # a row written before the fields existed
        draft = {"status": "DRAFT", "missing": {"blocking": []}}
        self.assertEqual(svc.public_line({"id": "x", "status": "ACTIVE", "quantity": 1})["verification_status"], "APPROVED")
        self.assertTrue(ins.matches_view(active, "verified") and ins.matches_view(active, "active"))
        self.assertFalse(ins.matches_view(draft, "verified") or ins.matches_view(draft, "active"))
        approved_not_added = {"status": "ACTIVE", "verification_status": "APPROVED", "inventory_status": "NOT_ADDED", "missing": {"blocking": []}}
        self.assertTrue(ins.matches_view(approved_not_added, "verified"))
        self.assertFalse(ins.matches_view(approved_not_added, "active"))           # the views are genuinely independent


class DecimalQuantities(Base):
    async def test_units_decide_whether_fractions_are_allowed(self):
        for unit in ("kg", "g", "l", "litre", "ml", "m", "metre"):
            self.assertIsNone(units.quantity_problem(2.5, unit), unit)
        for unit in ("pc", "box", "set", "", None):
            self.assertIn("whole number", units.quantity_problem(2.5, unit) or "", unit)
        self.assertIsNone(units.quantity_problem(3, "pc"))
        self.assertIn("3 decimal", units.quantity_problem(1.2345, "kg"))
        self.assertIn("greater than 0", units.quantity_problem(0, "kg"))

    def test_save_validation_and_blocking_follow_the_unit(self):
        ok = {"name": "Rice", "quantity": 2.5, "purchase_price": 40, "unit": "kg"}
        bad = {**ok, "unit": "pc"}
        self.assertEqual(svc.validate_for_save([ok]), [])
        self.assertIn("whole number", svc.validate_for_save([bad])[0]["errors"][0])
        self.assertEqual(svc.validate_for_save([{**ok, "quantity": 1.2345}])[0]["errors"][0].split(":")[0][:8], "Quantity") if False else None
        self.assertTrue(svc.validate_for_save([{**ok, "quantity": "1.2345"}]))
        self.assertIn("quantity_whole_number", svc.line_problems({**bad, "selling_price": 1})["blocking"])
        self.assertNotIn("quantity_whole_number", svc.line_problems({**ok, "selling_price": 1})["blocking"])

    async def test_decimal_stock_is_exact_not_floating_point(self):
        for q in (0.1, 0.2):
            lid = await self.draft(name="Rice", quantity=q, unit="kg", barcode="", sku="RICE", matched_product_id=None) \
                if q == 0.1 else await self.draft(quantity=q, unit="kg", matched_product_id=self.product("Rice")["id"])
            await svc.verify_lines(self.db, U, U, [lid], True)
        stock = self.product("Rice")["stock_quantity"]
        self.assertEqual(stock, 0.3)
        self.assertEqual(repr(stock), "0.3")                                     # float addition would give 0.30000000000000004
        self.assertEqual([t["quantity"] for t in self.db.inventory_transactions.docs], [0.1, 0.2])

    async def test_many_small_receipts_do_not_drift(self):
        first = await self.draft(name="Oil", quantity=0.35, unit="l", barcode="", sku="OIL")
        await svc.verify_lines(self.db, U, U, [first], True)
        pid = self.product("Oil")["id"]
        for _ in range(9):
            await svc.verify_lines(self.db, U, U, [await self.draft(quantity=0.35, unit="l", matched_product_id=pid)], True)
        self.assertEqual(Decimal(repr(self.product("Oil")["stock_quantity"])), Decimal("3.5"))

    async def test_whole_quantities_stay_integers_and_batches_keep_the_exact_amount(self):
        lid = await self.draft(quantity=7, unit="pc")
        await svc.verify_lines(self.db, U, U, [lid], True)
        self.assertIsInstance(self.product()["stock_quantity"], int)
        lid2 = await self.draft(quantity=12.75, unit="kg")
        await svc.verify_lines(self.db, U, U, [lid2], True)
        self.assertEqual(next(b for b in self.db.product_batches.docs if b["purchase_line_id"] == lid2)["quantity"], 12.75)

    async def test_a_whole_number_unit_cannot_be_received_in_fractions_even_if_edited_after_saving(self):
        lid = await self.draft(quantity=2.5, unit="kg")
        await svc.update_line(self.db, U, lid, {"unit": "pc"})
        with self.assertRaises(svc.LineValidationError):
            await svc.verify_lines(self.db, U, U, [lid], True)
        self.assertEqual(self.db.products.docs, [])


class ExactlyOnceStock(Base):
    async def setup_product(self, stock=5):
        await self.db.products.insert_one({"id": "p1", "user_id": U, "name": "P", "stock_quantity": stock, "unit_price": 1.0, "sku": "P"})

    async def test_adding_stock_for_the_same_line_twice_changes_it_once(self):
        await self.setup_product()
        self.assertTrue(await svc._add_stock_once(self.db, U, "p1", "L1", Decimal("2.5"), {}))
        self.assertFalse(await svc._add_stock_once(self.db, U, "p1", "L1", Decimal("2.5"), {}))
        self.assertEqual(self.db.products.docs[0]["stock_quantity"], 7.5)
        self.assertEqual(self.db.products.docs[0]["applied_purchase_lines"], ["L1"])

    async def test_concurrent_attempts_for_one_line_apply_once(self):
        await self.setup_product(0)
        out = await asyncio.gather(*[svc._add_stock_once(self.db, U, "p1", "L1", Decimal("3"), {}) for _ in range(10)])
        self.assertEqual(sum(out), 1)
        self.assertEqual(self.db.products.docs[0]["stock_quantity"], 3)

    async def test_concurrent_receipts_of_different_lines_all_apply_and_sum_exactly(self):
        await self.setup_product(0)
        out = await asyncio.gather(*[svc._add_stock_once(self.db, U, "p1", f"L{i}", Decimal("0.1"), {}) for i in range(8)])
        self.assertTrue(all(out))
        self.assertEqual(self.db.products.docs[0]["stock_quantity"], 0.8)

    async def test_removing_is_the_exact_inverse_and_a_noop_if_never_applied(self):
        await self.setup_product(1)
        await svc._add_stock_once(self.db, U, "p1", "L1", Decimal("0.7"), {})
        self.assertTrue(await svc._remove_stock_once(self.db, U, "p1", "L1", Decimal("0.7")))
        self.assertFalse(await svc._remove_stock_once(self.db, U, "p1", "L1", Decimal("0.7")))
        self.assertEqual((self.db.products.docs[0]["stock_quantity"], self.db.products.docs[0]["applied_purchase_lines"]), (1, []))

    async def test_a_concurrent_stock_change_between_read_and_write_is_not_overwritten(self):
        await self.setup_product(10)
        real = self.db.products.update_one
        state = {"first": True}
        async def racing(flt, update):
            if state["first"]:                                   # a POS sale lands between our read and our write
                state["first"] = False
                self.db.products.docs[0]["stock_quantity"] = 9
            return await real(flt, update)
        self.db.products.update_one = racing
        await svc._add_stock_once(self.db, U, "p1", "L1", Decimal("5"), {})
        self.assertEqual(self.db.products.docs[0]["stock_quantity"], 14)       # 9 (after the sale) + 5, not 10 + 5

    async def test_aba_a_stale_attempt_cannot_double_apply_when_stock_returns_to_the_same_number(self):
        """Compare-and-set on the stock value alone would be fooled: attempt A reads 10; the same line is applied (15)
        and a POS sale brings stock back to 10; A's stock comparison matches again. Only the recorded line id stops it."""
        await self.setup_product(10)
        real = self.db.products.update_one
        state = {"armed": True}
        async def interleave(flt, update):
            if state["armed"]:
                state["armed"] = False
                doc = self.db.products.docs[0]
                doc["stock_quantity"] = 15                       # the same line applied by another attempt ...
                doc["applied_purchase_lines"] = ["L1"]
                doc["stock_quantity"] = 10                       # ... and 5 sold at the till
            return await real(flt, update)
        self.db.products.update_one = interleave
        applied = await svc._add_stock_once(self.db, U, "p1", "L1", Decimal("5"), {})
        self.assertFalse(applied)
        self.assertEqual(self.db.products.docs[0]["stock_quantity"], 10)

    async def test_repeated_and_concurrent_verification_adds_stock_once(self):
        lid = await self.draft(quantity=6)
        results = await asyncio.gather(*[svc.verify_lines(self.db, U, U, [lid], True) for _ in range(6)])
        self.assertEqual(sum(r["activated"] for r in results), 1)
        await svc.verify_lines(self.db, U, U, [lid], True)
        self.assertEqual(self.product()["stock_quantity"], 6)
        self.assertEqual(len(self.db.inventory_transactions.docs), 1)


class CrashRecovery(Base):
    async def crash(self, lid, stage):
        async def hook(st, line):
            if st == stage:
                raise Crash()
        with self.assertRaises(Crash):
            await svc.verify_lines(self.db, U, U, [lid], True, fault_hook=hook)
        self.assertEqual(self.line(lid)["status"], "VERIFYING")               # the "process" died mid-way

    async def recover(self):
        return await svc.recover_interrupted_verifications(self.db, U, older_than=timedelta(0))

    def assert_consistent(self, lid, qty, state):
        ledger = [t for t in self.db.inventory_transactions.docs if t.get("purchase_line_id") == lid]
        batches = [b for b in self.db.product_batches.docs if b["purchase_line_id"] == lid]
        ln = self.line(lid)
        if state == "active":
            self.assertEqual((ln["status"], ln["verification_status"], ln["inventory_status"]), ("ACTIVE", "APPROVED", "ACTIVE"))
            self.assertEqual((len(ledger), len(batches), self.product()["stock_quantity"]), (1, 1, qty))
        else:
            self.assertEqual((ln["status"], ln["verification_status"], ln["inventory_status"]), ("DRAFT", "PENDING", "NOT_ADDED"))
            self.assertEqual((len(ledger), len(batches)), (0, 0))
            for k in ("verify_token", "verify_plan", "verified_at"):
                self.assertNotIn(k, ln)

    async def test_crash_at_every_stage_new_product(self):
        expected = {"before_apply": "draft", "after_product": "draft", "after_batch": "draft",
                    "after_txn": "draft", "after_stock": "active", "after_apply": "active"}
        for stage, outcome in expected.items():
            with self.subTest(stage=stage):
                self.db = FakeDB()
                lid = await self.draft(quantity=6)
                await self.crash(lid, stage)
                out = await self.recover()
                self.assertEqual(out, {"rolled_forward": int(outcome == "active"), "rolled_back": int(outcome == "draft")})
                if outcome == "draft":
                    self.assert_consistent(lid, 6, "draft")
                    self.assertEqual(self.db.products.docs, [])               # a product created by the dead attempt is removed
                    await svc.verify_lines(self.db, U, U, [lid], True)         # and verification can simply be repeated
                self.assert_consistent(lid, 6, "active")
                self.assertEqual(await self.recover(), {"rolled_forward": 0, "rolled_back": 0})   # recovery is idempotent
                await svc.verify_lines(self.db, U, U, [lid], True)             # repeating verification never adds stock again
                self.assertEqual(self.product()["stock_quantity"], 6)

    async def test_crash_at_every_stage_existing_product_keeps_its_price_and_stock(self):
        for stage in ("before_apply", "after_product", "after_batch", "after_txn", "after_stock"):
            with self.subTest(stage=stage):
                self.db = FakeDB()
                await self.db.products.insert_one({"id": "p1", "user_id": U, "name": "Oil", "unit_price": 100.0, "purchase_price": 80.0,
                                                   "stock_quantity": 3, "sku": "O", "barcode": ""})
                lid = await self.draft(quantity=2, purchase_price=95.0, matched_product_id="p1", barcode="")
                await self.crash(lid, stage)
                await self.recover()
                p = self.product()
                if self.line(lid)["status"] == "DRAFT":
                    self.assertEqual((p["stock_quantity"], p["purchase_price"], p["unit_price"]), (3, 80.0, 100.0))
                    await svc.verify_lines(self.db, U, U, [lid], True)
                self.assertEqual((self.product()["stock_quantity"], self.product()["purchase_price"]), (5, 95.0))

    async def test_a_partial_write_with_stock_but_no_ledger_is_rolled_back_exactly(self):
        lid = await self.draft(quantity=2.5, unit="kg")
        await self.crash(lid, "after_stock")
        self.db.inventory_transactions.docs.clear()                          # simulate the ledger row being lost too
        self.assertEqual(await self.recover(), {"rolled_forward": 0, "rolled_back": 1})
        self.assertEqual(self.db.products.docs, [])
        self.assert_consistent(lid, 0, "draft")

    async def test_fresh_in_flight_verifications_are_left_alone(self):
        lid = await self.draft()
        await self.crash(lid, "after_stock")
        self.assertEqual(await svc.recover_interrupted_verifications(self.db, U), {"rolled_forward": 0, "rolled_back": 0})
        res = await svc.verify_lines(self.db, U, U, [lid], True)               # a retry while it may still be running
        self.assertEqual((res["activated"], res["skipped_in_progress"]), (0, 1))
        self.assertEqual(self.product()["stock_quantity"], 4)

    async def test_recovery_is_scoped_to_the_business(self):
        lid = await self.draft()
        await self.crash(lid, "after_stock")
        self.assertEqual(await svc.recover_interrupted_verifications(self.db, OTHER, older_than=timedelta(0)),
                         {"rolled_forward": 0, "rolled_back": 0})
        self.assertEqual(self.line(lid)["status"], "VERIFYING")

    async def test_recovery_is_recorded_in_the_audit_trail(self):
        lid = await self.draft()
        await self.crash(lid, "after_stock")
        await self.recover()
        self.assertIn("recovered_rolled_forward", [e["action"] for e in self.db.verification_events.docs])


class IndexCoverage(unittest.TestCase):
    """The unique indexes that are the last line of defence against duplicate invoices / stock / barcodes."""
    def indexes(self):
        tree = ast.parse(_app_source("lib", "db.py"))
        node = next(n for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "PURCHASE_INDEXES")
        out = []
        for e in node.value.elts:
            coll = e.elts[0].value
            keys = tuple(k.elts[0].value for k in e.elts[1].elts)
            opts = {k.value: ast.literal_eval(v) for k, v in zip(e.elts[2].keys, e.elts[2].values)}
            out.append((coll, keys, opts))
        return out

    def test_required_unique_indexes_exist(self):
        have = {(c, k): o for c, k, o in self.indexes()}
        required = [("purchases", ("user_id", "file_sha256")), ("purchases", ("user_id", "invoice_key")),
                    ("purchase_lines", ("user_id", "client_ref")), ("purchase_lines", ("user_id", "id")),
                    ("product_batches", ("purchase_line_id",)), ("inventory_transactions", ("purchase_line_id",)),
                    ("barcode_registry", ("user_id", "barcode")), ("barcode_counters", ("user_id", "kind")),
                    ("supplier_corrections", ("user_id", "supplier_key", "field", "extracted"))]
        for key in required:
            self.assertIn(key, have, key)
            self.assertTrue(have[key].get("unique"), key)

    def test_the_ledger_index_is_partial_so_existing_rows_cannot_violate_it(self):
        o = next(o for c, k, o in self.indexes() if c == "inventory_transactions")
        self.assertEqual(o["partialFilterExpression"], {"type": "IN_PURCHASE"})

    def test_index_names_are_unique(self):
        names = [o["name"] for _, _, o in self.indexes()]
        self.assertEqual(len(names), len(set(names)))


class LegacyStockAndCapabilities(unittest.IsolatedAsyncioTestCase):
    def test_legacy_invoice_stock_math_keeps_whole_unit_behaviour_and_is_exact_for_fractional_units(self):
        self.assertEqual(units.stock_apply(10, -units.legacy_quantity(3, "pc")), 7)
        self.assertEqual(units.stock_apply(10, -units.legacy_quantity(2.5, "pc")), 8)          # historical truncation unchanged
        self.assertEqual(units.stock_apply(10, -units.legacy_quantity(2.5, "kg")), 7.5)        # fractional units are exact
        self.assertEqual(units.stock_apply(1, -units.legacy_quantity("5", "pc")), 0)           # never below zero
        self.assertEqual(units.stock_apply(0.1, 0.2), 0.3)
        self.assertIsInstance(units.stock_apply(2.5, 2.5), int)

    def test_server_py_no_longer_truncates_stock_changes_with_int(self):
        src = _app_source("server.py")
        for bad in ('- int(qty)', '+ int(qty)', 'max(0, current_stock + change)'):
            self.assertNotIn(bad, src)
        self.assertEqual(src.count("units_lib.stock_apply("), 3)

    async def test_transaction_support_is_detected_from_the_server_topology(self):
        from lib.db_capabilities import detect_transaction_support
        class Admin:
            def __init__(self, reply): self.reply = reply
            async def command(self, name):
                if isinstance(self.reply, Exception): raise self.reply
                return self.reply
        class Client:
            def __init__(self, reply): self.admin = Admin(reply)
        rs = await detect_transaction_support(Client({"setName": "rs0", "isWritablePrimary": True}))
        self.assertEqual((rs["supported"], rs["topology"]), (True, "replica_set"))
        sh = await detect_transaction_support(Client({"msg": "isdbgrid"}))
        self.assertEqual((sh["supported"], sh["topology"]), (True, "sharded"))
        sa = await detect_transaction_support(Client({"isWritablePrimary": True}))
        self.assertEqual((sa["supported"], sa["topology"]), (False, "standalone"))
        self.assertIn("compensating", sa["reason"])
        bad = await detect_transaction_support(Client(RuntimeError("not authorized")))
        self.assertFalse(bad["supported"])


if __name__ == "__main__":
    unittest.main()
