from decimal import Decimal
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


LOGISTICS = run_path(str(Path(__file__).resolve().parents[1] / "006物流下单.py"))


class LogisticsBoxRowsTests(unittest.TestCase):
    fba = "FBATEST001"
    box_id = f"{fba}U000001"
    sku_m = "TEST-A-M"
    sku_s = "TEST-A-S"
    specs = (Decimal("18.300"), (Decimal("40"), Decimal("41"), Decimal("58")))
    fields = {
        "mother_sku": "TEST-A",
        "product_name": "连衣裙",
        "hs_code": "6104490000",
        "unit_price_usd": "4.15",
        "material": "100%涤纶",
        "workmanship": "针织",
    }
    asins = {sku_m: "B000TEST01", sku_s: "B000TEST02"}

    def rows(self, quantities, overrides=None):
        items = [{"SKU": sku, "packing": {"1": quantity}} for sku, quantity in quantities.items()]
        box = SimpleNamespace(box_id=self.box_id, total=sum(quantities.values()))
        packing = SimpleNamespace(items=items, boxes={"1": box})
        sites = {
            sku: ({**self.fields, **((overrides or {}).get(sku, {}))}, {"asin": self.asins[sku]})
            for sku in quantities
        }
        return list(LOGISTICS["_detail_rows"](
            packing, self.fba, "TESTPO1", sites, LOGISTICS["_carton_contents"](items),
            {"1": self.specs}, True,
        ))

    def test_matching_products_share_one_carton_row(self):
        row, = self.rows({self.sku_m: 2, self.sku_s: 7})
        self.assertEqual((row["A"], row["D"], row["R"]), (self.box_id, 9, "TESTPO1"))
        self.assertEqual(tuple(row[key] for key in "GHIJ"), (self.specs[0], *self.specs[1]))
        self.assertEqual(row["T"], "TEST-A")
        self.assertEqual(row["P"], f"https://www.amazon.com/dp/{self.asins[self.sku_s]}")

    def test_mixed_carton_uses_first_declaration_and_counts_all_items(self):
        row, = self.rows(
            {self.sku_s: 7, self.sku_m: 2},
            {self.sku_s: {"product_name": "毛衣", "hs_code": "6110300090", "unit_price_usd": "4.25"}},
        )
        self.assertEqual((row["A"], row["D"], row["R"]), (self.box_id, 9, "TESTPO1"))
        self.assertEqual((row["C"], row["F"], row["K"], row["T"]),
                         ("连衣裙", Decimal("4.15"), 6104490000, self.sku_m))
        self.assertEqual(row["P"], f"https://www.amazon.com/dp/{self.asins[self.sku_m]}")
        self.assertEqual(tuple(row[k] for k in "GHIJ"), (self.specs[0], *self.specs[1]))

    def test_single_sku_preserves_its_identifier_and_link(self):
        row, = self.rows({self.sku_m: 2})
        self.assertEqual((row["T"], row["D"]), (self.sku_m, 2))
        self.assertEqual(row["P"], f"https://www.amazon.com/dp/{self.asins[self.sku_m]}")

    def test_logistics_index_does_not_require_customs_only_fields(self):
        sku = "91-123-Sample-L"
        fnsku = "X00TEST001"
        scan = [{"SKU": sku, "FNSKU": fnsku, "total": 2, "packing": {"1": 2}}]
        product = {"SKU": sku, "FNSKU": fnsku, "ASIN": "B0TEST0001", "cost": "8.85",
                   "name": "连衣裙", "material": "88%涤纶；12%氨纶", "weight": "", "weight_m": "", "workmanship": ""}
        with patch("shipment_product_index.load_product_index", return_value={sku: product}):
            group, item = LOGISTICS["_indexed_sites"](scan)[sku]
            self.assertEqual((group["mother_sku"], group["hs_code"], group["unit_price_usd"]),
                             ("91-123", "6104490000", Decimal("8.85")))
            self.assertEqual(item, {"fnsku": fnsku, "units": 2, "packing": {"1": 2}, "asin": "B0TEST0001"})
            product["FNSKU"] = "X00TEST002"
            with self.assertRaisesRegex(ValueError, "FNSKU 不一致"):
                LOGISTICS["_indexed_sites"](scan)


if __name__ == "__main__":
    unittest.main()
