from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import Workbook, load_workbook


PROJECT = Path(__file__).resolve().parents[1]
generate_push = run_path(str(PROJECT / "推送文件" / "001.py"))["generate_push_file"]


class BatchPushTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.output = Path(folder.name) / "push.xlsx"
        self.template = Path(folder.name) / "template.xlsx"
        template = Workbook()
        sheet = template.active
        sheet.title = "SKU导入模板"
        sheet.append(["测试用模板"])
        sheet.append([
            "母SKU", "电商平台SKU", "HSCode", "申报品名", "英文品名", "申报要素", "境内货源地",
            "成交单位", "毛重（kg）", "净重（kg）", "每套PCS数", "模式", "商品条码（FNSKU）",
            "电商企业", "单价", "币种", "站点",
        ])
        template.save(self.template)
        template.close()
        self.item = {
            "SKU": "TEST-Black-S", "name": "连衣裙", "workmanship": "针织",
            "material": "100%涤纶", "weight": "0.5", "weight_m": "0.52",
            "cost": "4.63", "FNSKU": "FNSKU-TEST", "total": 5,
        }
        self.group = {
            "serial": 1, "mother_sku": "TEST", "product_name": "连衣裙", "workmanship": "针织",
            "material": "100%涤纶", "unit_price_usd": "4.63", "total_units": 5,
        }

    def generate(self, items, sites):
        with patch.dict(generate_push.__globals__, {"enrich_shipment_items": lambda data, index_path: data}):
            generate_push(items, template_path=self.template, output_path=self.output, declaration_sites=sites)

    def test_both_codes_follow_the_current_document(self):
        for code in ("6104430000", "6104490000"):
            with self.subTest(code=code):
                group = {**self.group, "hs_code": code}
                self.generate([self.item], {"TEST-Black-S": (group, {"units": 5, "fnsku": "FNSKU-TEST"})})
                book = load_workbook(self.output, data_only=True)
                try:
                    row = next(book["SKU导入模板"].iter_rows(min_row=3, values_only=True))
                    self.assertEqual(row[2], code)
                    self.assertIn(f"HSCode\n{code}\n申报品名", row[5])
                finally:
                    book.close()

    def test_other_skus_duplicates_or_wrong_units_leave_previous_output_intact(self):
        group = {**self.group, "hs_code": "6104490000"}
        sites = {"TEST-Black-S": (group, {"units": 5, "fnsku": "FNSKU-TEST"})}
        self.output.write_bytes(b"previous")
        for items in ([{**self.item, "SKU": "OTHER"}], [self.item, self.item],
                      [{**self.item, "total": 4}], [{**self.item, "FNSKU": "OTHER"}]):
            with self.subTest(items=items), self.assertRaises(ValueError):
                self.generate(items, sites)
            self.assertEqual(self.output.read_bytes(), b"previous")
