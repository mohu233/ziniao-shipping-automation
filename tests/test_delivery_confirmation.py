from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from split_declaration import group_shipments, read_split_declarations


FIRST = "FBATEST00001"
SECOND = "FBATEST00002"
THIRD = "FBATEST00003"
SHIPMENTS = {
    FIRST: ("测试货件甲", "LIT3 - 测试地址甲"),
    SECOND: ("测试货件乙", "ONT8 - 测试地址乙"),
    THIRD: ("测试货件丙", "NEW1 - 测试地址丙"),
}


def delivery(fba, method="快递派", separate=False):
    return {"地址": SHIPMENTS[fba][1], "派送方式": method, "单独报关": separate}


class DeliveryGroupingTests(unittest.TestCase):
    def test_known_warehouses_are_not_used_as_defaults(self):
        with self.assertRaises(ValueError):
            group_shipments({fba: SHIPMENTS[fba] for fba in (FIRST, SECOND)}, {})

    def test_explicit_same_method_merges_all_shipments(self):
        confirmed = {fba: delivery(fba, "卡派") for fba in SHIPMENTS}
        self.assertEqual(group_shipments(SHIPMENTS, confirmed), {
            "卡派": {FIRST: "LIT3", SECOND: "ONT8", THIRD: "NEW1"},
        })

    def test_invalid_confirmation_rejects_missing_extra_or_stale_information(self):
        valid = {fba: delivery(fba) for fba in SHIPMENTS}
        invalid = {
            "缺少货件": {FIRST: valid[FIRST], SECOND: valid[SECOND]},
            "额外货件": {**valid, "FBAEXTRA": valid[FIRST]},
            "地址变化": {**valid, FIRST: {**valid[FIRST], "地址": "LIT3 - 另一地址"}},
            "派送未知": {**valid, FIRST: {**valid[FIRST], "派送方式": "自提"}},
            "单独报关非布尔值": {**valid, FIRST: {**valid[FIRST], "单独报关": "false"}},
        }
        for label, confirmed in invalid.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                group_shipments(SHIPMENTS, confirmed)

    def test_old_split_index_without_confirmation_is_rejected_before_reading_workbooks(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            index = {"分组": {
                "快递派": {"货件": {FIRST: "LIT3", THIRD: "NEW1"}},
                "卡派": {"货件": {SECOND: "ONT8"}},
            }}
            (folder / "分派报关.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
            with patch("split_declaration._group_files", side_effect=AssertionError("未确认时不读取旧草单")):
                with self.assertRaisesRegex(ValueError, "派送|确认"):
                    read_split_declarations(folder, SHIPMENTS, "sea")


class DeliveryPromptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = Path(__file__).resolve().parents[1] / "002输出报关单.py"
        entry = run_path(str(script))
        cls.confirm = staticmethod(entry["confirm_delivery_groups"])
        cls.run_002 = staticmethod(entry["main"])

    def test_explicit_choices_override_historical_warehouse_methods(self):
        cases = (("3", "快递派", "确认"), ("4", "卡派", "YES"))
        for choice, method, acknowledgement in cases:
            with self.subTest(choice=choice), patch("builtins.input", side_effect=["2", "1", choice, acknowledgement]):
                result = self.confirm(SHIPMENTS)
                self.assertEqual(result, {
                    FIRST: delivery(FIRST, "卡派"),
                    SECOND: delivery(SECOND, "快递派"),
                    THIRD: delivery(THIRD, method, True),
                })
                groups = group_shipments(SHIPMENTS, result)
                self.assertEqual(groups["卡派"], {FIRST: "LIT3"})
                self.assertEqual(groups["快递派"], {SECOND: "ONT8"})
                self.assertIn({THIRD: "NEW1"}, groups.values())

    def test_cancel_eof_and_skipped_choices_never_confirm(self):
        for inputs in (["Q"], [EOFError()], ["", "Q"], ["1", "1", "1", "", EOFError()],
                       ["1", "1", "1", "Q"]):
            with self.subTest(inputs=inputs), patch("builtins.input", side_effect=inputs):
                with self.assertRaises(ValueError):
                    self.confirm(SHIPMENTS)

    def test_cancelling_the_batch_entry_never_generates_a_declaration(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            result = folder / "FBA货件.xlsx"
            result.touch()
            batch = {"id": "abc123", "mode": "sea", "workbook": str(folder / "扫码.xlsx"), "result": str(result)}
            single = Mock()
            split = Mock()
            read_results = Mock(return_value=("STA-TEST", SHIPMENTS))
            replacements = {
                "run_path": Mock(return_value={"main": single}),
                "write_split_documents": split,
                "read_amazon_results": read_results,
            }
            with patch.dict(self.run_002.__globals__, replacements), patch(
                "shipment_ide.current_batch", return_value=batch,
            ), patch("shipment_ide.batch_folder", return_value=folder), patch(
                "shipment_handoff.read_amazon_results", read_results,
            ), patch("builtins.input", return_value="Q"), redirect_stderr(StringIO()):
                self.assertEqual(self.run_002([]), 1)
            single.assert_not_called()
            split.assert_not_called()
            self.assertEqual(list(folder.iterdir()), [result])


if __name__ == "__main__":
    unittest.main()
