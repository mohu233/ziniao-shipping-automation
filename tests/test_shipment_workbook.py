import contextlib
import io
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import Workbook

from ziniao_login import _amazon_box_details, _integer_tokens, _normalized_cell_text
from ziniao_login import choose_shipment_from_workbook, load_shipment_options
from ziniao_login import read_sta_workflow_id, save_confirmed_shipments, shipment_totals


HEADERS = [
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
]


@contextmanager
def shipment_workbook(rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(HEADERS)
    for sku, air_quantities, air_boxes, sea_quantities, sea_boxes in rows:
        sheet.append([
            None,
            sku,
            None,
            None,
            None,
            air_quantities,
            air_boxes,
            None,
            sea_quantities,
            sea_boxes,
        ])
    with tempfile.TemporaryDirectory() as temporary_directory:
        path = Path(temporary_directory) / "shipment.xlsx"
        workbook.save(path)
        workbook.close()
        yield path


@contextmanager
def scan_workbook(headers, rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "装箱单" if "总数量" in headers else "装箱计划"
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    with tempfile.TemporaryDirectory() as temporary_directory:
        path = Path(temporary_directory) / "scan.xlsx"
        workbook.save(path)
        workbook.close()
        yield path


class ShipmentWorkbookTests(unittest.TestCase):
    SAMPLE_ROWS = [
        ("T530967-Army-Green-S", "10", "1", "8", "1"),
        ("T530967-Army-Green-M\r\n", "44 15", "1 2", "12", "2"),
    ]

    def test_sku_line_breaks_are_removed(self):
        self.assertEqual(
            "T530967-Army-Green-M",
            _normalized_cell_text("T530967-Army-Green-M\r\n"),
        )

    def test_packing_line_breaks_separate_numbers(self):
        self.assertEqual([44, 15], _integer_tokens("44\r\n15", "F2"))

    def test_air_and_sea_data(self):
        with shipment_workbook(self.SAMPLE_ROWS) as path:
            options = load_shipment_options(path)

        self.assertEqual((69, 2), shipment_totals(options["air"]))
        self.assertEqual((20, 2), shipment_totals(options["sea"]))
        self.assertEqual(
            {
                "SKU": "T530967-Army-Green-S",
                "total": 10,
                "packing": {"1": 10},
            },
            options["air"][0],
        )
        self.assertEqual(
            {
                "SKU": "T530967-Army-Green-M",
                "total": 59,
                "packing": {"1": 44, "2": 15},
            },
            options["air"][1],
        )

    def test_air_choice_returns_parsed_data(self):
        output = io.StringIO()
        with shipment_workbook(self.SAMPLE_ROWS) as path:
            with patch("builtins.input", return_value="1"), contextlib.redirect_stdout(output):
                label, shipment_data = choose_shipment_from_workbook(path)

        self.assertEqual("空运", label)
        self.assertEqual((69, 2), shipment_totals(shipment_data))
        self.assertIn("2 个 SKU，69 件，2 箱", output.getvalue())

    def test_sea_choice_accepts_user_spelling(self):
        output = io.StringIO()
        with shipment_workbook(self.SAMPLE_ROWS) as path:
            with patch("builtins.input", return_value="还运"), contextlib.redirect_stdout(output):
                label, shipment_data = choose_shipment_from_workbook(path)

        self.assertEqual("海运", label)
        self.assertEqual((20, 2), shipment_totals(shipment_data))
        self.assertIn("2 个 SKU，20 件，2 箱", output.getvalue())

    def test_invalid_sea_data_does_not_block_air_choice(self):
        output = io.StringIO()
        rows = [("TEST-SKU", "10", "1", "5 5", "1")]
        with shipment_workbook(rows) as path:
            with patch("builtins.input", return_value="1"), contextlib.redirect_stdout(output):
                label, shipment_data = choose_shipment_from_workbook(path)

        self.assertEqual("空运", label)
        self.assertEqual((10, 1), shipment_totals(shipment_data))
        self.assertIn("海运：不可用", output.getvalue())

    def test_mismatched_quantities_and_box_numbers_are_rejected(self):
        rows = [("TEST-SKU", "5 5", "1", "10", "1")]
        with shipment_workbook(rows) as path:
            with self.assertRaisesRegex(ValueError, "2 个装箱数量.*1 个箱号"):
                load_shipment_options(path)

    def test_old_scanner_export_maps_custom_box_labels(self):
        headers = ["SKU", "FNSKU", "总数量", "装箱数量", "箱子编号", "时间戳"]
        rows = [("SKU-A", "X001", 5, "3 2", "BX009 BX014"), ("SKU-B", "X002", 1, 1, "BX014")]
        output = io.StringIO()
        with scan_workbook(headers, rows) as path, contextlib.redirect_stdout(output):
            label, items = choose_shipment_from_workbook(path, mode="sea")

        self.assertEqual("海运", label)
        self.assertEqual((6, 2), shipment_totals(items))
        self.assertEqual({"1": 3, "2": 2}, items[0]["packing"])
        self.assertEqual({"2": 1}, items[1]["packing"])
        self.assertIn("BX009 → 1，BX014 → 2", output.getvalue())

    def test_current_scan_headers_use_actual_quantities(self):
        headers = [
            "箱子编号", "重量之外的列", "装箱数量", "计划数量", "FNSKU", "SKU", "实际总数量",
            "箱重(kg)", "箱规(cm)", "封箱状态",
        ]
        rows = [
            ("9 2", None, "5 3", 7, "X001", "SKU-A", 8, "18 19", "40x40x60 40x40x60", "已封箱 已封箱"),
            (None, None, None, 7, "X002", "SKU-B", 0),
        ]
        with scan_workbook(headers, rows) as path:
            items = load_shipment_options(path)["air"]

        self.assertEqual([{"SKU": "SKU-A", "FNSKU": "X001", "total": 8, "packing": {"2": 5, "1": 3}}], items)
        self.assertEqual(
            {
                "1": {"weight": 41.89, "length": 15.75, "width": 15.75, "height": 23.62},
                "2": {"weight": 39.68, "length": 15.75, "width": 15.75, "height": 23.62},
            },
            _amazon_box_details(items, 2),
        )

    def test_scan_seals_allow_equivalent_values_for_the_same_original_box(self):
        headers = [
            "SKU", "FNSKU", "总数量", "装箱数量", "箱子编号", "箱重(KG)", "箱规(cm)", "封箱状态",
        ]
        rows = [
            ("SKU-A", "X001", 2, "1 1", "20 10", "18 19.000", "30x40x60 40x40x60", "已封箱 已封箱"),
            ("SKU-B", "X002", 1, 1, "10", 19, "40.0×40×60.00", "已封箱"),
        ]
        with scan_workbook(headers, rows) as path:
            items = load_shipment_options(path)["sea"]

        self.assertEqual([{"2": 1, "1": 1}, {"1": 1}], [item["packing"] for item in items])

    def test_scan_seals_reject_unsealed_missing_invalid_or_misaligned_values(self):
        headers = [
            "SKU", "FNSKU", "实际总数量", "装箱数量", "箱子编号", "箱重(kg)", "箱规(cm)", "封箱状态",
        ]
        for values, message in [
            (("18 -", "40x40x60 -", "已封箱 未封箱"), "箱号 '20'.*未封箱"),
            (("18", "40x40x60 40x40x60", "已封箱 已封箱"), "箱重.*有 1 项"),
            (("18 19", None, "已封箱 已封箱"), "箱规.*有 0 项"),
            (("18 19", "40x40x60 40x40x60", None), "封箱状态.*有 0 项"),
            (("18 0", "40x40x60 40x40x60", "已封箱 已封箱"), "箱号 '20'.*箱重.*大于 0"),
            (("18 NaN", "40x40x60 40x40x60", "已封箱 已封箱"), "箱号 '20'.*箱重.*有限数值"),
            (("18 19", "40x40x60 40x-1x60", "已封箱 已封箱"), "箱号 '20'.*箱规.*大于 0"),
            (("18 19", "40x40x60 40x60", "已封箱 已封箱"), "箱号 '20'.*长、宽、高"),
        ]:
            row = ("SKU-A", "X001", 2, "1 1", "10 20", *values)
            with self.subTest(values=values), scan_workbook(headers, [row]) as path:
                with self.assertRaisesRegex(ValueError, message):
                    load_shipment_options(path)

    def test_scan_seal_columns_cannot_be_partial_or_duplicated(self):
        base = ["SKU", "FNSKU", "实际总数量", "装箱数量", "箱子编号"]
        for additional in [
            ["箱重(kg)", "封箱状态"],
            ["箱重(kg)", "箱规(cm)", "箱规(CM)", "封箱状态"],
            ["封箱时间"],
        ]:
            with self.subTest(additional=additional), scan_workbook([*base, *additional], []) as path:
                with self.assertRaisesRegex(ValueError, "封箱列缺失或重复"):
                    load_shipment_options(path)

    def test_scan_seals_reject_conflicting_measurements_for_the_same_original_box(self):
        headers = [
            "SKU", "FNSKU", "实际总数量", "装箱数量", "箱子编号", "箱重(kg)", "箱规(cm)", "封箱状态",
        ]
        first = ("SKU-A", "X001", 2, "1 1", "10 20", "18 19", "40x40x60 40x40x60", "已封箱 已封箱")
        for weight, dimensions in [(20, "40x40x60"), (19, "30x40x60")]:
            rows = [first, ("SKU-B", "X002", 1, 1, 20, weight, dimensions, "已封箱")]
            with self.subTest(weight=weight, dimensions=dimensions), scan_workbook(headers, rows) as path:
                with self.assertRaisesRegex(ValueError, "第 3 行.*箱号 '20'.*不一致"):
                    load_shipment_options(path)

    def test_scanner_rejects_mismatched_positions_and_totals(self):
        headers = ["SKU", "FNSKU", "实际总数量", "装箱数量", "箱子编号"]
        for row, message in [
            (("SKU-A", "X001", 5, "3 2", "1"), "2 个装箱数量、1 个箱号"),
            (("SKU-A", "X001", 5, "3 1", "1 2"), "合计等于实际总数量 5"),
        ]:
            with self.subTest(row=row), scan_workbook(headers, [row]) as path:
                with self.assertRaisesRegex(ValueError, message):
                    load_shipment_options(path)

    def test_scanner_rejects_repeated_actual_fnsku(self):
        headers = ["SKU", "FNSKU", "实际总数量", "装箱数量", "箱子编号"]
        rows = [("SKU-A", "X001", 1, 1, 1), ("SKU-B", "X001", 1, 1, 1)]
        with scan_workbook(headers, rows) as path:
            with self.assertRaisesRegex(ValueError, "重复 SKU 或 FNSKU"):
                load_shipment_options(path)

    def test_confirmed_shipments_workbook_keeps_rows_and_text(self):
        from openpyxl import load_workbook

        shipments = [
            ("FBA1234", "Shipment 1", "DCA6 - 12 Main St 21001"),
            ("FBA5678", "=Shipment 2", "TEB3 - 18 Other Rd 08085"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = save_confirmed_shipments(shipments, Path(directory))
            workbook = load_workbook(path, read_only=True)
            try:
                rows = list(workbook["FBA货件"].values)
            finally:
                workbook.close()
        self.assertEqual([("FBA号", "货件名称", "地址"), *shipments], rows)

    def test_confirmed_shipments_workbook_places_same_sta_id_on_each_fba(self):
        from openpyxl import load_workbook

        shipment_id = "wf12345678-1234-4567-abcd-123456789abc"
        shipments = [
            ("FBA1234", "Shipment 1", "DCA6 - 12 Main St 21001"),
            ("FBA5678", "=Shipment 2", "TEB3 - 18 Other Rd 08085"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = save_confirmed_shipments(shipments, Path(directory), sta_workflow_id=shipment_id)
            with self.assertRaisesRegex(ValueError, "无效的 STA 任务号"):
                save_confirmed_shipments(shipments, Path(directory), sta_workflow_id="FBA1234")
            workbook = load_workbook(path, read_only=True)
            try:
                rows = list(workbook["FBA货件"].values)
                self.assertEqual(workbook["FBA货件"]["D2"].data_type, "s")
                self.assertEqual(workbook["FBA货件"]["B3"].data_type, "s")
            finally:
                workbook.close()
        self.assertEqual(
            [("FBA号", "货件名称", "地址", "STA任务号"), *[(*shipment, shipment_id) for shipment in shipments]],
            rows,
        )

    def test_sta_workflow_id_requires_one_visible_valid_id(self):
        shipment_id = "wf12345678-1234-4567-abcd-123456789abc"
        other_id = "wf87654321-4321-4567-abcd-abc123456789"
        current = Mock(text=f"工作流程编号：{shipment_id}")
        current.is_displayed.return_value = True
        other = Mock(text=f"Workflow ID: {other_id}")
        other.is_displayed.return_value = False
        driver = Mock()
        driver.find_elements.return_value = [current, other]
        self.assertEqual(read_sta_workflow_id(driver), shipment_id)
        driver.find_elements.assert_called_once_with("css selector", "[data-testid='workflow-summary-workflow-id']")

        other.is_displayed.return_value = True
        self.assertEqual(read_sta_workflow_id(driver), "")
        current.text = "工作流程编号：FBA1234"
        other.is_displayed.return_value = False
        self.assertEqual(read_sta_workflow_id(driver), "")


if __name__ == "__main__":
    unittest.main()
