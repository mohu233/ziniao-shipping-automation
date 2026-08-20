import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook

from ziniao_login import fill_amazon_packing_template


class PackingTemplateTests(unittest.TestCase):
    def test_fills_eleven_boxes(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            template_path = directory / "packing-template.xlsx"
            output_path = directory / "packing-filled.xlsx"

            workbook = Workbook()
            sheet = workbook.active
            sheet["E1"] = "包装箱总数"
            sheet["A2"] = "SKU"
            sheet["B2"] = "预计数量"
            for box_number in range(1, 12):
                sheet.cell(2, 5 + box_number).value = f"箱 {box_number}"
            sheet["A3"] = "TEST-SKU"
            sheet["B3"] = 11
            sheet["A4"] = "包装箱名称"
            sheet["A5"] = "包装箱重量"
            sheet["A6"] = "包装箱宽度"
            sheet["A7"] = "包装箱长度"
            sheet["A8"] = "包装箱高度"
            workbook.save(template_path)
            workbook.close()

            result = fill_amazon_packing_template(
                template_path,
                [{
                    "SKU": "TEST-SKU",
                    "total": 11,
                    "packing": {str(box): 1 for box in range(1, 12)},
                }],
                box_count=11,
                output_path=output_path,
            )

            self.assertEqual(11, result["box_count"])
            self.assertEqual("F", result["first_box_column"])
            self.assertEqual("P", result["last_box_column"])

            filled = load_workbook(output_path, data_only=False, read_only=True)
            try:
                filled_sheet = filled.active
                self.assertEqual(11, filled_sheet["F1"].value)
                self.assertEqual([1] * 11, [
                    filled_sheet.cell(3, column).value
                    for column in range(6, 17)
                ])
            finally:
                filled.close()


if __name__ == "__main__":
    unittest.main()
