import tempfile
import unittest
from pathlib import Path

import xlrd
import xlwt
from openpyxl import Workbook, load_workbook

from shipping_documents import (
    generate_customs_documents,
    generate_push_file,
    load_document_shipment_data,
    usd_num_to_chinese,
)


SAMPLE_ITEM = {
    "SKU": "STYLE-Black-M",
    "total": 3,
    "packing": {"1": 1, "2": 2},
    "weight": "0.5",
    "material": "97%涤；3%氨纶",
    "cost": "8.33",
    "gross_weight": "0.55",
    "name": "连衣裙",
    "workmanship": "针织",
}


def create_shipment_workbook(path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append([
        "图片",
        "SKU",
        "下单数",
        "到货数",
        "空派(计划)",
        "实际装箱",
        "箱子编号",
        "海派(计划)",
        "实际装箱",
        "箱子编号",
        "备注",
        "重量(KG)",
        "材质",
        "成本(USD)",
        "毛重",
        "品名",
        "工艺",
    ])
    sheet.append([
        None,
        SAMPLE_ITEM["SKU"],
        3,
        3,
        None,
        None,
        None,
        3,
        "1 2",
        "1 2",
        None,
        0.5,
        SAMPLE_ITEM["material"],
        8.33,
        0.55,
        SAMPLE_ITEM["name"],
        SAMPLE_ITEM["workmanship"],
    ])
    workbook.save(path)
    workbook.close()


def create_push_template(path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["模板说明"])
    sheet.append([
        "母SKU",
        "电商平台SKU",
        "HSCode",
        "申报品名",
        "英文品名",
        "申报要素",
        "境内货源地",
        "成交单位",
        "毛重（kg）",
        "净重（kg）",
        "每套PCS数",
        "模式",
        "商品条码（FNSKU）",
        "电商企业",
        "单价",
        "币种",
        "站点",
    ])
    sheet.append(["应被覆盖"] * 17)
    workbook.save(path)
    workbook.close()


def create_customs_template(path: Path) -> None:
    workbook = xlwt.Workbook()
    for name in ("报关单", "发票", "箱单", "合同"):
        sheet = workbook.add_sheet(name)
        sheet.write(0, 0, name)
        if name == "报关单":
            sheet.write(175, 56, "")
    workbook.save(str(path))


class ShippingDocumentTests(unittest.TestCase):
    def test_loads_selected_mode_with_document_fields(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "shipment.xlsx"
            create_shipment_workbook(path)
            items = load_document_shipment_data(path, "sea")

        self.assertEqual(1, len(items))
        self.assertEqual(SAMPLE_ITEM, items[0])

    def test_generates_push_file(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            template = directory / "push-template.xlsx"
            index = directory / "index.xlsx"
            output = directory / "push-output.xlsx"
            create_push_template(template)

            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["SKU", "FNSKU"])
            sheet.append(["UNRELATED-SKU", None])
            sheet.append([SAMPLE_ITEM["SKU"], "X000TEST"])
            workbook.save(index)
            workbook.close()

            result = generate_push_file([SAMPLE_ITEM], template, index, output)
            generated = load_workbook(output, read_only=True, data_only=True)
            try:
                sheet = generated.active
                self.assertEqual("STYLE", sheet["A3"].value)
                self.assertEqual(SAMPLE_ITEM["SKU"], sheet["B3"].value)
                self.assertEqual("X000TEST", sheet["M3"].value)
                self.assertEqual(8.33, sheet["O3"].value)
                self.assertIn("申报要素", sheet["F3"].value)
            finally:
                generated.close()

        self.assertEqual(1, result["sku_count"])

    def test_generates_four_sheet_customs_file(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            template = directory / "customs-template.xls"
            output = directory / "customs-output.xls"
            create_customs_template(template)

            result = generate_customs_documents([SAMPLE_ITEM], template, output)
            generated = xlrd.open_workbook(output, formatting_info=True)
            self.assertEqual(4, generated.nsheets)
            self.assertEqual(1, generated.sheet_by_index(0).cell_value(19, 0))
            self.assertEqual("2", generated.sheet_by_index(0).cell_value(11, 4))
            self.assertEqual(24.99, generated.sheet_by_index(1).cell_value(73, 7))
            self.assertEqual(SAMPLE_ITEM["SKU"], generated.sheet_by_index(2).cell_value(9, 1))

        self.assertEqual(3, result["units"])
        self.assertEqual(2, result["box_count"])

    def test_usd_amount_to_chinese(self):
        self.assertEqual("陆拾陆点陆玖元整", usd_num_to_chinese("66.69"))


if __name__ == "__main__":
    unittest.main()
