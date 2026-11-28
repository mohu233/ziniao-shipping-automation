from decimal import Decimal
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import Workbook

from lingxing_packing_list import PackingBox, PackingList


LOGISTICS = run_path(str(Path(__file__).resolve().parents[1] / "006物流下单.py"))


class LogisticsOrderTests(unittest.TestCase):
    def test_mixed_carton_keeps_each_sku_and_uses_measured_carton_dimensions(self):
        items = [{"SKU": f"TEST-A-{size}", "packing": {"1": qty}} for size, qty in (("S", 2), ("M", 1))]
        packing = PackingList(None, "FBATEST001", items, {
            "1": PackingBox(3, box_id="FBATEST001U000001"),
        })
        group = {"product_name": "连衣裙", "unit_price_usd": "4.15", "hs_code": "6104490000",
                 "material": "100%涤纶", "mother_sku": "TEST-A"}
        sites = {item["SKU"]: (group, {"asin": "B000TEST01"}) for item in items}
        original_contents = LOGISTICS["_carton_contents"](items)
        specs = {"1": (Decimal("18.3"), (Decimal("40"), Decimal("41"), Decimal("58")))}
        rows = list(LOGISTICS["_detail_rows"](
            packing, "FBATEST001", "TESTPO1", sites, original_contents, specs, True,
        ))
        self.assertEqual({row["A"] for row in rows}, {"FBATEST001U000001"})
        self.assertEqual({row["T"]: row["D"] for row in rows}, {"TEST-A-S": 2, "TEST-A-M": 1})
        self.assertTrue(all(tuple(row[key] for key in "GHIJ") == (Decimal("18.3"), 40, 41, 58) for row in rows))
        self.assertTrue(all(row["R"] == "TESTPO1" for row in rows))

    def test_reads_the_tracking_column_only_when_present(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "FBA.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.title = "FBA货件"
            sheet.append(["FBA号", "货件名称", "地址", "STA任务号"])
            sheet.append(["FBATEST001", "Example shipment", "Example address", "STA"])
            book.save(path)
            self.assertEqual(LOGISTICS["_reference_ids"](path), {})
            sheet["E1"], sheet["E2"] = "货件追踪编号", "TESTPO1"
            book.save(path)
            book.close()
            self.assertEqual(LOGISTICS["_reference_ids"](path), {"FBATEST001": "TESTPO1"})
