"""Minimal in-memory stand-in for the Motor API subset used by lib.purchase_inventory.

Only for unit tests. It mirrors the unique indexes created in lib.db.ensure_purchase_indexes
so duplicate-key behaviour is exercised too. Every operation yields to the event loop
(await asyncio.sleep(0)) so asyncio.gather() really interleaves concurrent requests.
"""
import asyncio
import copy


class DuplicateKeyError(Exception):
    pass


def _match_value(actual, cond):
    """Equality / $in / $ne with MongoDB's array semantics (a scalar matches an array that contains it)."""
    has = lambda v: (v in actual) if isinstance(actual, list) else (actual == v)  # noqa: E731
    if isinstance(cond, dict) and any(k.startswith("$") for k in cond):
        for op, val in cond.items():
            if op == "$in" and not any(has(v) for v in val):
                return False
            if op == "$ne" and has(val):
                return False
            if op not in ("$in", "$ne"):
                raise NotImplementedError(op)
        return True
    return has(cond)


def _matches(doc, flt):
    return all(_match_value(doc.get(k), v) for k, v in flt.items())


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, key, direction=1):
        self.docs.sort(key=lambda d: d.get(key) or "", reverse=direction == -1)
        return self

    async def to_list(self, n):
        return self.docs[:n]


class _Result:
    def __init__(self, matched=0, deleted=0):
        self.matched_count = matched
        self.modified_count = matched
        self.deleted_count = deleted


class FakeCollection:
    def __init__(self, name, uniques):
        self.name = name
        self.docs = []
        self.uniques = uniques  # list of (fields, predicate)
        self.fail_inserts = False

    async def insert_one(self, doc):
        await asyncio.sleep(0)
        if self.fail_inserts:
            raise RuntimeError(f"simulated failure inserting into {self.name}")
        for fields, pred in self.uniques:
            if not pred(doc):
                continue
            key = tuple(doc.get(f) for f in fields)
            for other in self.docs:
                if pred(other) and tuple(other.get(f) for f in fields) == key:
                    raise DuplicateKeyError(f"{self.name} {fields}")
        self.docs.append(copy.deepcopy(doc))

    async def find_one(self, flt, proj=None):
        await asyncio.sleep(0)
        for d in self.docs:
            if _matches(d, flt):
                out = copy.deepcopy(d)
                out.pop("_id", None)
                return out
        return None

    def find(self, flt, proj=None):
        docs = [copy.deepcopy(d) for d in self.docs if _matches(d, flt)]
        return _Cursor(docs)

    async def count_documents(self, flt):
        await asyncio.sleep(0)
        return sum(1 for d in self.docs if _matches(d, flt))

    async def update_one(self, flt, update):
        await asyncio.sleep(0)
        for d in self.docs:
            if _matches(d, flt):
                for k, v in update.get("$set", {}).items():
                    d[k] = v
                for k, v in update.get("$inc", {}).items():
                    d[k] = d.get(k, 0) + v
                for k in update.get("$unset", {}):
                    d.pop(k, None)
                for k, v in update.get("$push", {}).items():
                    d.setdefault(k, []).append(v)
                for k, v in update.get("$pull", {}).items():
                    d[k] = [x for x in d.get(k, []) if x != v]
                return _Result(matched=1)
        return _Result()

    async def find_one_and_update(self, flt, update, upsert=False, return_document=False):
        """Atomic (no await between match and write), like the real server operation."""
        await asyncio.sleep(0)
        target = next((d for d in self.docs if _matches(d, flt)), None)
        if target is None:
            if not upsert:
                return None
            target = {k: v for k, v in flt.items() if not isinstance(v, dict)}
            for fields, pred in self.uniques:
                if pred(target) and any(pred(o) and all(o.get(f) == target.get(f) for f in fields) for o in self.docs):
                    raise DuplicateKeyError(f"{self.name} {fields}")
            self.docs.append(target)
        before = copy.deepcopy(target)
        for k, v in update.get("$set", {}).items():
            target[k] = v
        for k, v in update.get("$inc", {}).items():
            target[k] = target.get(k, 0) + v
        out = copy.deepcopy(target if return_document else before)
        out.pop("_id", None)
        return out

    async def delete_one(self, flt):
        await asyncio.sleep(0)
        for i, d in enumerate(self.docs):
            if _matches(d, flt):
                del self.docs[i]
                return _Result(deleted=1)
        return _Result()

    async def delete_many(self, flt):
        await asyncio.sleep(0)
        before = len(self.docs)
        self.docs = [d for d in self.docs if not _matches(d, flt)]
        return _Result(deleted=before - len(self.docs))


def _has(field):
    return lambda d: isinstance(d.get(field), str)


class FakeDB:
    def __init__(self):
        specs = {
            "purchases": [(("user_id", "file_sha256"), _has("file_sha256")),
                          (("user_id", "invoice_key"), _has("invoice_key"))],
            "purchase_lines": [(("user_id", "id"), lambda d: True),
                               (("user_id", "client_ref"), _has("client_ref"))],
            "barcode_registry": [(("user_id", "barcode"), lambda d: True)],
            "barcode_counters": [(("user_id", "kind"), lambda d: True)],
            "product_batches": [(("purchase_line_id",), lambda d: True)],
            "inventory_transactions": [(("purchase_line_id",), lambda d: d.get("type") == "IN_PURCHASE")],
        }
        for name in ["purchases", "purchase_lines", "purchase_files", "product_batches",
                     "inventory_transactions", "products", "barcode_registry", "barcode_counters", "verification_events", "supplier_corrections"]:
            setattr(self, name, FakeCollection(name, specs.get(name, [])))
