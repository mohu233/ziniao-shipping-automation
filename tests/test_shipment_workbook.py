import contextlib
import io
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from ziniao_login import _integer_tokens, _normalized_cell_text
from ziniao_login import choose_shipment_from_workbook, load_shipment_options
from ziniao_login import shipment_totals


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


if __name__ == "__main__":
    unittest.main()
