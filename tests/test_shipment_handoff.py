import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from openpyxl import Workbook
from xlwt import Workbook as XlsWorkbook
from playwright.sync_api import TimeoutError as BrowserTimeout, sync_playwright

from kjtong_fixture import _HTML
from shipment_handoff import (
    _batch_declaration, _batch_declaration_totals, _batch_result, _close_verified_kjtong_editor,
    _field_value_matches, _group_key,
    _missing_required_fields, _row_key,
    _table_rows, _verify_customs_codes, _verify_declaration_totals, align_declaration_items,
    load_declaration, run_kjtong, run_split_kjtong, validate_push,
)
from shipment_ide import batch_folder, bind_result, current_batch, start_batch
from shipment_product_index import INDEX_HEADERS


DETAILS = "HSCode\n6104490000\n申报要素\n1|0|针织|连衣裙|女式|100%涤纶"
GROUP = {
    "mother_sku": "TESTDRESS", "product_name": "连衣裙", "total_units": 2,
    "unit_price_usd": "7.20", "workmanship": "针织", "material": "100%涤纶",
    "serial": 1, "hs_code": "6104490000",
}
ITEM = {"sku": "TESTDRESS-Red-M", "fnsku": "X0TESTDRES", "units": 2}
SITES = {ITEM["sku"]: (GROUP, ITEM)}


class CustomsGroupingTests(unittest.TestCase):
    def setUp(self):
        self.customs = run_path(str(Path(__file__).resolve().parents[1] / "报关文件" / "001.py"))
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.index = Path(folder.name) / "索引表.xlsx"
        self.output = Path(folder.name) / "报关草单.xls"
        self.template = Path(folder.name) / "报关模板.xls"
        template = XlsWorkbook()
        customs_sheet = template.add_sheet("报关单")
        for column, title in ((0, "项号"), (1, "商品编号"), (3, "商品名称及规格型号")):
            customs_sheet.write(18, column, title)
        for name in ("发票", "箱单", "合同"):
            template.add_sheet(name).write(0, 0, name)
        template.save(str(self.template))
        self.items = [
            {"SKU": "98-765-White-L", "total": 2, "packing": {"1": 2}},
            {"SKU": "98-765Black-XL", "total": 3, "packing": {"1": 3}},
            {"SKU": "98-776-Black-XL", "total": 1, "packing": {"1": 1}},
        ]

    def write_index(self, *, second_cost=7.2, material="100%涤纶", workmanship="针织"):
        book = Workbook()
        sheet = book.active
        sheet.title = "索引表"
        sheet.append(list(INDEX_HEADERS))
        for i, item in enumerate(self.items, 1):
            sheet.append([
                item["SKU"], f"ASIN{i}", f"FNSKU{i}", 0.44 + i / 100,
                material, second_cost if i == 2 else 7.2, 0.7, "连衣裙", workmanship,
            ])
        book.save(self.index)
        book.close()

    def test_one_serial_for_the_same_mother_across_sizes_and_color_spellings(self):
        self.write_index()
        generate = self.customs["generate_customs_documents"]
        generate(self.items, template_path=self.template, output_path=self.output, index_path=self.index)
        manifest = self.customs["build_customs_declaration_manifest"](
            self.items, self.output, index_path=self.index,
        )
        self.assertEqual(
            [(g["serial"], g["mother_sku"], g["total_units"]) for g in manifest["groups"]],
            [(1, "98-765", 5), (2, "98-776", 1)],
        )
        self.assertEqual([i["sku"] for i in manifest["groups"][0]["items"]],
                         [i["SKU"] for i in self.items[:2]])

    def test_regenerated_xls_passes_with_a_different_file_checksum(self):
        self.write_index()
        self.customs["generate_customs_documents"](self.items, template_path=self.template, output_path=self.output, index_path=self.index)
        manifest = self.customs["build_customs_declaration_manifest"](
            self.items, self.output, index_path=self.index,
        )
        manifest["customs_file"]["sha256"] = sha256(b"earlier copy of the workbook").hexdigest()
        items_path = self.output.with_suffix(".json")
        self.customs["write_customs_declaration_manifest"](manifest, items_path)

        loaded, skus = load_declaration(items_path)
        self.assertEqual(set(skus), {item["SKU"] for item in self.items})
        totals = _batch_declaration_totals(self.output, loaded)
        self.assertEqual(totals["amount_usd"], Decimal("43.20"))

    def test_incomplete_or_conflicting_index_stops_before_writing(self):
        for values, message in (
            ({"second_cost": None}, "成本"),
            ({"second_cost": 8.2}, "单价不一致"),
            ({"material": None}, "材质"),
            ({"workmanship": "待补"}, "工艺"),
        ):
            with self.subTest(values=values):
                self.write_index(**values)
                with self.assertRaisesRegex(ValueError, message):
                    self.customs["generate_customs_documents"](
                        self.items, template_path=self.template, output_path=self.output, index_path=self.index,
                    )
                self.assertFalse(self.output.exists())


class BatchHandoffTests(unittest.TestCase):
    def test_old_amazon_result_cannot_switch_the_current_shipment(self):
        with TemporaryDirectory() as temp, patch("shipment_ide.BATCH_ROOT", Path(temp) / "批次"):
            source = Path(temp) / "装箱单.xlsx"
            source.write_bytes(b"first scan")
            previous = start_batch(source, "sea")
            source.write_bytes(b"second scan")
            active = start_batch(source, "air")
            result = Path(temp) / "FBA1.xlsx"
            result.touch()
            bind_result(previous, result)
            self.assertNotEqual(batch_folder(previous), batch_folder(active))
            self.assertEqual(current_batch()["id"], active["id"])
            with self.assertRaisesRegex(ValueError, "001"):
                _batch_result(current_batch())

    def test_updated_formal_declaration_never_falls_back_to_draft(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            for name in ("报关草单.xls", "草单项号.json"):
                (folder / name).touch()
            self.assertEqual(_batch_declaration(folder)[0].name, "报关草单.xls")
            (folder / "正式报关单.xls").touch()
            with self.assertRaisesRegex(ValueError, "002"):
                _batch_declaration(folder)
            (folder / "报关项号.json").touch()
            self.assertEqual(_batch_declaration(folder)[0].name, "正式报关单.xls")

    def test_declaration_uses_serial_values_even_when_manifest_rows_are_unordered(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            customs = folder / "草单.xls"
            customs.write_bytes(b"fixture")
            items_path = folder / "草单项号.json"
            groups = [{**GROUP, "serial": n, "mother_sku": f"STYLE{n}", "items": [{**ITEM, "sku": f"SKU{n}"}]}
                      for n in (2, 1, 3)]
            manifest = {"schema_version": 1, "groups": groups, "totals": {"sku_count": 3, "units": 6},
                        "customs_file": {"path": str(customs), "sha256": sha256(customs.read_bytes()).hexdigest()}}
            items_path.write_text(json.dumps(manifest), encoding="utf-8")
            loaded, _ = load_declaration(items_path)
            self.assertEqual([g["mother_sku"] for g in loaded["groups"]], ["STYLE1", "STYLE2", "STYLE3"])
            for invalid in (1, 4, "2"):
                with self.subTest(serial=invalid):
                    groups[0]["serial"] = invalid
                    items_path.write_text(json.dumps(manifest), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "项号"):
                        load_declaration(items_path)


class MergedDeclarationOrderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime = sync_playwright().start()
        cls.addClassCleanup(runtime.stop)
        cls.browser = runtime.chromium.launch(channel="chrome", headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.groups, self.sites, self.merged = [], {}, []
        for serial, (mother, name, material, price, quantities, hs) in enumerate((
            ("TEST7994", "连衣裙", "100%涤纶", "3.25", [14, 13], "6104490000"),
            ("TEST1239", "吊带", "92%棉8%氨纶", "5.00", [10, 9], "6110300090"),
            ("TEST0859", "连衣裙", "95%涤5%氨纶", "6.75", [3], "6104490000"),
        ), 1):
            items = [
                {"sku": f"{mother}-Black-{size}", "fnsku": f"TEST{serial}{size}", "units": units}
                for size, units in zip(("S", "M"), quantities)
            ]
            group = {
                "serial": serial, "mother_sku": mother, "product_name": name, "material": material,
                "workmanship": "针织", "unit_price_usd": price, "total_units": sum(quantities),
                "items": items, "hs_code": hs,
            }
            self.groups.append(group)
            self.sites.update({item["sku"]: (group, item) for item in items})
            self.merged.append({
                "货号(SKU)": mother if len(items) > 1 else items[0]["sku"],
                "条码(FNSKU)": "" if len(items) > 1 else items[0]["fnsku"], "母 SKU": mother,
                "申报品名": group["product_name"], "数量(QTY)": group["total_units"],
                "单价": price, "币种": "USD", "HSCode": hs,
                "申报要素": f"HSCode\n{hs}\n申报要素\n1|0|针织|{name}|女式|{material}",
            })
        self.payload = {"fields": {}, "enterprise": "测试企业"}
        self.page.route("**/*", lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body=_HTML.replace("__FIXTURE_PAYLOAD__", json.dumps(self.payload)),
        ))
        self.page.goto("http://fixture.test/")

    def open_single_table(self, rows):
        self.page.evaluate("""rows => {
            openEditor({rows});
            document.querySelector('#raw').remove();
            document.querySelector('#declared').remove();
        }""", rows)
        return self.page.get_by_role("dialog", name="编辑货件")

    def test_swapped_merged_rows_are_sorted_once(self):
        first, second, third = self.merged
        dialog = self.open_single_table([second, first, third])
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                align_declaration_items(dialog, self.groups, self.sites)
                self.assertEqual(
                    [(row["项号"], row["母 SKU"]) for row in _table_rows(dialog)],
                    [("1", "TEST7994"), ("2", "TEST1239"), ("3", "TEST0859")],
                )
                self.assertEqual(self.page.evaluate("[state().drag, state().merge]"), [1, 0])

    def test_three_rows_in_reverse_order_without_rank_icon(self):
        self.page.evaluate("payload.rankIcon = false")
        dialog = self.open_single_table(list(reversed(self.merged)))
        align_declaration_items(dialog, self.groups, self.sites)
        self.assertEqual([r["母 SKU"] for r in _table_rows(dialog)], [g["mother_sku"] for g in self.groups])
        self.assertEqual(self.page.evaluate("state().drag"), 2)

    def test_drag_scrolls_when_adjacent_rows_cannot_both_fit(self):
        dialog = self.open_single_table(list(reversed(self.merged)))
        self.page.add_style_tag(content="""
            .el-table__body-wrapper { max-height: 104px; overflow: auto; }
            .el-table__body td { height: 118px; }
        """)

        align_declaration_items(dialog, self.groups, self.sites)

        self.assertEqual(
            [(row["项号"], row["母 SKU"]) for row in _table_rows(dialog)],
            [(str(group["serial"]), group["mother_sku"]) for group in self.groups],
        )
        self.assertGreaterEqual(self.page.evaluate("state().drag"), 2)

    def test_rank_icon_can_pass_pointer_events_to_the_sequence_handle(self):
        dialog = self.open_single_table(list(reversed(self.merged)))
        self.page.add_style_tag(content=".sequence .el-icon-rank { pointer-events: none; }")

        align_declaration_items(dialog, self.groups, self.sites)

        self.assertEqual([row["母 SKU"] for row in _table_rows(dialog)],
                         [group["mother_sku"] for group in self.groups])

    def test_drag_waits_for_loading_mask_after_merge_and_each_move(self):
        dialog = self.open_single_table(list(reversed(self.merged)))
        self.page.evaluate("""() => {
            const original = renderRows;
            renderRows = function () {
                original();
                const overlay = document.createElement('div');
                overlay.className = 'el-loading-mask el-loading-fade-leave-active';
                overlay.style.cssText = 'position: fixed; inset: 0; z-index: 9999;';
                document.body.append(overlay);
                setTimeout(() => overlay.remove(), 500);
            };
            renderRows();
        }""")

        align_declaration_items(dialog, self.groups, self.sites)

        self.assertEqual([row["母 SKU"] for row in _table_rows(dialog)],
                         [group["mother_sku"] for group in self.groups])
        self.assertEqual(self.page.evaluate("state().drag"), 2)

    def exercise_save(self, *, corrupt_on_reopen, additional_fields=None, optional_fields=(),
                      fbas=("FBATEST001",), contract_limit=None, corrupt_contract_on_reopen=False,
                      blocking_editor=False):
        shipments = {fba: ("TEST-MIT2", "MIT2 - 美国") for fba in fbas}
        fields = {"目的国": "美国", "合同号码": "+".join(fbas), **(additional_fields or {})}
        raw = [
            {**row, "货号(SKU)": item["sku"], "条码(FNSKU)": item["fnsku"], "数量(QTY)": item["units"]}
            for group, row in reversed(list(zip(self.groups, self.merged))) for item in group["items"]
        ]
        self.payload.update(fields=fields, optionalFields=optional_fields, packing=["箱单.xlsx"], boxes=3, raw=raw)
        # The saved-data UI can reopen on the raw SKU tab. Only the declaration tab shows item numbers.
        self.page.add_init_script("""document.addEventListener('dblclick', e => {
            if (!e.target.closest('#documents')) return;
            document.querySelector('#raw').click();
        });""")
        if corrupt_on_reopen:
            self.page.add_init_script("""document.addEventListener('dblclick', e => {
                if (e.target.closest('#documents')) rows.reverse();
            });""")
        if contract_limit is not None:
            self.page.add_init_script(f"""document.addEventListener('click', e => {{
                if (e.target.id === 'new-shipment') {{
                    document.querySelector('[data-field="合同号码"] + input').maxLength = {contract_limit};
                }}
            }});""")
        if corrupt_contract_on_reopen:
            self.page.add_init_script("""document.addEventListener('dblclick', e => {
                if (e.target.closest('#documents')) {
                    document.querySelector('[data-field="合同号码"] + input').value = 'WRONG';
                }
            });""")
        if blocking_editor:
            self.page.add_init_script("""document.addEventListener('dblclick', e => {
                if (!e.target.closest('#documents')) return;
                const panel = document.querySelector('#dialog');
                Object.assign(panel.style, {position: 'fixed', inset: '0', zIndex: '10',
                                           overflow: 'auto', background: 'white'});
                const close = document.createElement('button');
                close.className = 'el-dialog__headerbtn';
                close.setAttribute('aria-label', '关闭');
                close.textContent = '×';
                close.onclick = () => setTimeout(() => { panel.hidden = true; }, 150);
                panel.prepend(close);
            });""")
        with TemporaryDirectory() as temp, patch("shipment_handoff._upload_skus"), patch(
            "builtins.input", side_effect=AssertionError("齐全的 IDE 批次不应询问是否保存")
        ):
            packing = Path(temp) / "箱单.xlsx"
            packing.write_bytes(b"fixture")
            return run_kjtong(self.page, [packing], Path(temp) / "推送.xlsx", self.payload["enterprise"],
                              shipments, self.groups, self.sites, {"box_count": 3},
                              form_fields=fields, auto_save=True)

    def test_merged_order_is_persisted_and_verified_on_the_declaration_tab(self):
        self.assertTrue(self.exercise_save(corrupt_on_reopen=False))
        saved = self.page.evaluate("state()")
        self.assertEqual([r["母 SKU"] for r in saved["document"]["rows"]], [g["mother_sku"] for g in self.groups])
        self.assertEqual((saved["save"], saved["reopen"]), (1, 1))

    def test_incorrect_order_on_reopen_never_reports_success(self):
        with self.assertRaisesRegex(RuntimeError, "项号"):
            self.exercise_save(corrupt_on_reopen=True, blocking_editor=True)
        self.assertEqual(self.page.evaluate("[state().save, state().reopen]"), [1, 1])
        self.assertTrue(self.page.get_by_role("dialog", name="编辑货件").is_visible())

    def test_closing_the_verified_editor_unblocks_search_without_navigation(self):
        self.assertTrue(self.exercise_save(corrupt_on_reopen=False, blocking_editor=True))
        editor = self.page.get_by_role("dialog", name="编辑货件")
        search = self.page.get_by_role("button", name="搜索", exact=True)
        self.assertTrue(editor.is_visible())
        with self.assertRaises(BrowserTimeout):
            search.click(trial=True, timeout=400)
        searches = self.page.evaluate("state().searches")
        url = self.page.url

        _close_verified_kjtong_editor(self.page)

        self.assertTrue(editor.is_hidden())
        search.click(timeout=2000)
        self.assertEqual(self.page.url, url)
        self.assertEqual(self.page.evaluate("state().searches"), searches + 1)

    def test_short_contract_keeps_all_three_fba_ids_in_shipment_number(self):
        fbas = ("FBATEST00001", "FBATEST00002", "FBATEST00003")
        self.assertTrue(self.exercise_save(
            corrupt_on_reopen=False, fbas=fbas, contract_limit=20,
            additional_fields={"合同号码": fbas[0]},
        ))
        document = self.page.evaluate("state().document")
        self.assertEqual(document["fba"], "+".join(fbas))
        self.assertEqual(document["fields"]["合同号码"], fbas[0])
        self.assertEqual(self.page.evaluate("state().reopen"), 1)

    def test_contract_over_the_page_limit_is_not_saved(self):
        fbas = ("FBATEST00001", "FBATEST00002", "FBATEST00003")
        with self.assertRaisesRegex((ValueError, RuntimeError), "合同号"):
            self.exercise_save(corrupt_on_reopen=False, fbas=fbas, contract_limit=20)
        self.assertEqual(self.page.evaluate("state().save"), 0)

    def test_wrong_contract_on_reopen_never_reports_success(self):
        with self.assertRaisesRegex((ValueError, RuntimeError), "合同号"):
            self.exercise_save(
                corrupt_on_reopen=False, corrupt_contract_on_reopen=True,
                additional_fields={"合同号码": "TEST-CONTRACT-01"},
            )
        self.assertEqual(self.page.evaluate("[state().save, state().reopen]"), [1, 1])

    def test_save_leaves_the_arrival_port_blank(self):
        self.assertTrue(self.exercise_save(
            corrupt_on_reopen=False,
            additional_fields={"指运港": "长滩", "运抵港": "长滩", "离境口岸": "盐田"},
            optional_fields=("指运港", "运抵港"),
        ))
        fields = self.page.evaluate("state().document.fields")
        self.assertEqual(fields["指运港"], "")
        self.assertEqual(fields["运抵港"], "")
        self.assertEqual(fields["离境口岸"], "盐田")
        self.assertEqual(fields["目的国"], "美国")

    def test_missing_field_check_skips_the_arrival_port_only(self):
        self.page.set_content("""
            <section role="dialog">
              <div class="el-form-item is-required"><label class="el-form-item__label">指运港</label><input></div>
              <div class="el-form-item is-required"><label class="el-form-item__label">运抵港</label><input></div>
              <div class="el-form-item is-required"><label class="el-form-item__label">离境口岸</label><input></div>
            </section>""")
        self.assertEqual(_missing_required_fields(self.page.get_by_role("dialog")), ["离境口岸"])

    def test_per_item_net_weights_footer_and_amount_match_the_declaration(self):
        expected = {"net_by_serial": {1: Decimal("1.20"), 2: Decimal("1.80")},
                    "gross_kg": Decimal("3.30"), "net_kg": Decimal("3.00"), "amount_usd": Decimal("12.00")}
        cases = (
            ("一致", "1.2", "1.8", "3.3", "3", "12"),
            ("两项净重互换但合计仍相等", "1.8", "1.2", "3.3", "3", "12"),
            ("总毛重有误", "1.2", "1.8", "3.31", "3", "12"),
            ("总净重有误", "1.2", "1.8", "3.3", "3.01", "12"),
            ("总金额有误", "1.2", "1.8", "3.3", "3", "12.01"),
        )
        for label, first, second, gross, net, amount in cases:
            with self.subTest(label=label):
                self.page.set_content(f"""
                    <section role="dialog"><p>总金额：{amount}</p><div class="el-table">
                    <div class="el-table__header-wrapper"><table class="el-table__header"><tr>
                      <th>项号</th><th>数量(QTY)</th><th>毛重</th><th>净重</th></tr></table></div>
                    <div class="el-table__body-wrapper"><table class="el-table__body">
                      <tr><td>1</td><td>2</td><td>1.3</td><td>{first}</td></tr>
                      <tr><td>2</td><td>3</td><td>2</td><td>{second}</td></tr></table></div>
                    <div class="el-table__footer-wrapper"><table class="el-table__footer">
                      <tr><td>合计</td><td>5</td><td>{gross}</td><td>{net}</td></tr></table></div>
                    </div></section>""")
                dialog = self.page.get_by_role("dialog")
                if label == "一致":
                    _verify_declaration_totals(dialog, expected)
                else:
                    with self.assertRaises(ValueError):
                        _verify_declaration_totals(dialog, expected)

    def test_inconsistent_merged_rows_are_rejected(self):
        first, second, third = self.merged
        cases = {
            "缺少项": [first, third], "重复项": [first, first, third],
            "数量错误": [first, {**second, "数量(QTY)": 18}, third],
            "单条货号的 FNSKU 错误": [first, second, {**third, "条码(FNSKU)": "OTHER"}],
        }
        for label, rows in cases.items():
            with self.subTest(label=label):
                dialog = self.open_single_table(rows)
                with self.assertRaises(ValueError):
                    align_declaration_items(dialog, self.groups, self.sites)
                self.assertEqual(self.page.evaluate("[state().drag, state().merge]"), [0, 0])


class SplitKjtongTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock()
        self.push = Path("SKU推送.xlsx")
        self.enterprise = "测试企业"
        first_group = {**GROUP, "total_units": 2}
        second_group = {**GROUP, "total_units": 3}
        second_item = {**ITEM, "units": 3}
        other_item = {"sku": "OTHER-Black-S", "fnsku": "X0OTHER001", "units": 4}
        other_group = {**GROUP, "serial": 2, "mother_sku": "OTHER", "total_units": 4}
        self.express = SimpleNamespace(
            name="快递派",
            shipments={"FBATESTEX1": ("快递派货件", "LIT3 - 美国")},
            packing_paths=[Path("FBATESTEX1_装箱清单.xlsx")],
            groups=[first_group],
            sites={ITEM["sku"]: (first_group, ITEM)},
            totals={"box_count": 1, "units": 2},
            form_fields={"离境口岸": "盐田", "合同号码": "TEST-EXPRESS-01"},
            declaration_totals={"amount_usd": Decimal("14.40")},
        )
        self.truck = SimpleNamespace(
            name="卡派",
            shipments={"FBATESTTR1": ("卡派货件", "ONT8 - 美国")},
            packing_paths=[Path("FBATESTTR1_装箱清单.xlsx")],
            groups=[second_group, other_group],
            sites={ITEM["sku"]: (second_group, second_item), other_item["sku"]: (other_group, other_item)},
            totals={"box_count": 2, "units": 7},
            form_fields={"离境口岸": "南沙"},
            declaration_totals={"amount_usd": Decimal("50.40")},
        )

    def create_call(self, order):
        return call(
            self.page, order.packing_paths, self.push, self.enterprise, order.shipments,
            order.groups, order.sites, order.totals, form_fields=order.form_fields,
            auto_save=True, declaration_totals=order.declaration_totals, upload_skus=False,
        )

    @patch("shipment_handoff._close_verified_kjtong_editor")
    @patch("shipment_handoff.run_kjtong", return_value=True)
    @patch("shipment_handoff._upload_skus")
    @patch("shipment_handoff._existing_kjtong_shipment", return_value=False)
    def test_shared_upload_and_separate_fba_and_declaration_data(self, existing, upload, create, close):
        actions = Mock()
        actions.attach_mock(create, "create")
        actions.attach_mock(close, "close")
        run_split_kjtong(self.page, self.push, self.enterprise, [self.express, self.truck])
        self.assertEqual(existing.call_args_list, [
            call(self.page, self.express.shipments), call(self.page, self.truck.shipments),
        ])
        upload.assert_called_once_with(self.page, self.push, 2)
        self.assertEqual(create.call_args_list, [self.create_call(self.express), self.create_call(self.truck)])
        self.assertEqual([step[0] for step in actions.mock_calls], ["create", "close", "create"])
        close.assert_called_once_with(self.page)

    @patch("shipment_handoff._close_verified_kjtong_editor")
    @patch("shipment_handoff.run_kjtong", return_value=True)
    @patch("shipment_handoff._upload_skus")
    @patch("shipment_handoff._verify_saved_kjtong")
    @patch("shipment_handoff._existing_kjtong_shipment", side_effect=[True, False])
    def test_retry_verifies_the_saved_group_and_only_creates_the_remaining_group(
        self, existing, verify, upload, create, close,
    ):
        run_split_kjtong(self.page, self.push, self.enterprise, [self.express, self.truck])
        verify.assert_called_once_with(
            self.page, self.express.shipments, self.express.totals,
            self.express.groups, self.express.declaration_totals,
            contract_number=self.express.form_fields["合同号码"],
        )
        close.assert_called_once_with(self.page)
        upload.assert_called_once_with(self.page, self.push, 2)
        self.assertEqual(create.call_args_list, [self.create_call(self.truck)])

    @patch("shipment_handoff._close_verified_kjtong_editor")
    @patch("shipment_handoff.run_kjtong", side_effect=ValueError("回读合同号码不一致"))
    @patch("shipment_handoff._upload_skus")
    @patch("shipment_handoff._existing_kjtong_shipment", return_value=False)
    def test_failed_readback_does_not_close_the_editor_or_start_next_group(self, existing, upload, create, close):
        with self.assertRaisesRegex(ValueError, "回读合同号码"):
            run_split_kjtong(self.page, self.push, self.enterprise, [self.express, self.truck])
        self.assertEqual(create.call_args_list, [self.create_call(self.express)])
        close.assert_not_called()

    @patch("shipment_handoff.run_kjtong")
    @patch("shipment_handoff._upload_skus")
    @patch("shipment_handoff._existing_kjtong_shipment",
           side_effect=[False, RuntimeError("存在包含卡派 FBA 的跨组旧货件")])
    def test_conflicting_existing_record_stops_both_groups_before_upload(self, existing, upload, create):
        with self.assertRaisesRegex(RuntimeError, "跨组旧货件"):
            run_split_kjtong(self.page, self.push, self.enterprise, [self.express, self.truck])
        upload.assert_not_called()
        create.assert_not_called()


class ShipmentHandoffTaxTests(unittest.TestCase):
    def test_port_with_country_qualifier_must_match_both_fields(self):
        option = "USA255 - 长滩（美国）"
        self.assertTrue(_field_value_matches("指运港", "长滩", option, country="USA - 美国"))
        self.assertFalse(_field_value_matches("指运港", "长滩", option, country="加拿大"))
        self.assertFalse(_field_value_matches("指运港", "长", option, country="美国"))

    def write_push(self, path, standalone, elements):
        book = Workbook()
        try:
            sheet = book.active
            sheet.title = "SKU导入模板"
            sheet.append(["测试文件"])
            sheet.append([
                "电商平台SKU", "母SKU", "商品条码（FNSKU）", "电商企业", "币种", "单价",
                "申报品名", "申报要素", "HSCode",
            ])
            sheet.append([
                ITEM["sku"], GROUP["mother_sku"], ITEM["fnsku"], "测试企业", "USD", 7.20,
                GROUP["product_name"], elements, standalone,
            ])
            book.save(path)
        finally:
            book.close()

    def test_push_uses_the_code_on_this_shipment_declaration(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "push.xlsx"
            for expected in ("6104490000", "6104430000"):
                with self.subTest(expected=expected):
                    group = {**GROUP, "hs_code": expected}
                    self.write_push(path, int(expected), DETAILS.replace(GROUP["hs_code"], expected))
                    self.assertEqual(validate_push(path, {ITEM["sku"]: (group, ITEM)}, "测试企业"), "测试企业")

    def test_push_rejects_bad_standalone_or_embedded_code_independently(self):
        wrong_elements = DETAILS.replace("6104490000", "6104430000")
        cases = {
            "独立列填错": ("6104430000", DETAILS),
            "要素填错": ("6104490000", wrong_elements),
            "两处一致但与报关单不符": ("6104430000", wrong_elements),
            "要素缺少编号": ("6104490000", DETAILS.split("申报要素", 1)[1]),
            "要素重复编号": ("6104490000", "HSCode\n6104490000\n" + DETAILS),
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "push.xlsx"
            for label, (standalone, elements) in cases.items():
                with self.subTest(label=label):
                    self.write_push(path, standalone, elements)
                    with self.assertRaisesRegex(ValueError, ITEM["sku"]):
                        validate_push(path, SITES, "测试企业")

    def test_editor_compares_each_visible_code_with_the_declaration(self):
        row = {
            "货号(SKU)": ITEM["sku"], "母 SKU": GROUP["mother_sku"], "申报品名": GROUP["product_name"],
            "数量(QTY)": "2", "单价": "7.20", "币种": "USD", "申报要素": DETAILS, "HSCode": GROUP["hs_code"],
        }
        values_only = DETAILS.split("申报要素", 1)[1]
        for code in ("6104490000", "6104430000"):
            group = {**GROUP, "hs_code": code}
            for elements in (DETAILS.replace(GROUP["hs_code"], code), values_only):
                with self.subTest(code=code, elements=elements):
                    actual = {**row, "申报要素": elements, "HSCode": code}
                    self.assertEqual(_row_key(actual), _group_key(group))
                    with patch("shipment_handoff._table_rows", return_value=[actual]):
                        _verify_customs_codes(None, [group])

        for actual in ({**row, "HSCode": "6104430000"},
                       {**row, "申报要素": DETAILS.replace("6104490000", "6104430000")}):
            with self.subTest(actual=actual), self.assertRaises(ValueError):
                _row_key(actual)

        actual = {**row, "HSCode": "6104430000", "申报要素": values_only}
        self.assertNotEqual(_row_key(actual), _group_key(GROUP))
        with patch("shipment_handoff._table_rows", return_value=[actual]), self.assertRaises(ValueError):
            _verify_customs_codes(None, [GROUP])


if __name__ == "__main__":
    unittest.main()
