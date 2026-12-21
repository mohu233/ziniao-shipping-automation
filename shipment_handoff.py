"""Continue a confirmed STA batch through Lingxing and KJTong."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import re
from time import monotonic, sleep

from openpyxl import load_workbook
from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

from lingxing_packing_list import read_packing_list
from shipment_browser_login import require_login as _require_login


SKU_PAGE = "https://ctp.kjtong.com/#/SKUManage"
SHIPMENT_PAGE = "https://ctp.kjtong.com/#/FBADocument"
FBA_ID = re.compile(r"FBA[A-Z0-9]+")
STA_ID = re.compile(r"wf[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
BROWSER_PROFILE = Path(__file__).with_name(".shipment-browser")
LINGXING_PROFILE = Path(__file__).with_name(".shipment-browser-lingxing")
OMITTED_KJTONG_PORT_FIELDS = {"指运港", "运抵港"}


def read_amazon_results(path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = list(workbook["FBA货件"].values)
    finally:
        workbook.close()
    if not rows or tuple(rows[0][:4]) != ("FBA号", "货件名称", "地址", "STA任务号"):
        raise ValueError("请使用含 STA任务号列的 Amazon 确认货件结果表")
    shipments = {}
    workflow = None
    for row in rows[1:]:
        if not any(row):
            continue
        fba, name, address, sta = (str(value or "").strip() for value in row[:4])
        if not FBA_ID.fullmatch(fba) or not name or not address or not STA_ID.fullmatch(sta):
            raise ValueError(f"Amazon 确认货件结果缺少有效的 FBA号、货件名称、地址或 STA任务号：{fba}")
        if fba in shipments or workflow not in (None, sta):
            raise ValueError("一个交接文件只能包含同一 STA，且 FBA号须唯一")
        workflow = sta
        shipments[fba] = (name, address)
    if not shipments:
        raise ValueError("Amazon 结果表中没有已确认货件")
    return workflow, shipments


def _decimal(value):
    number = Decimal(str(value).replace(",", "").strip())
    if not number.is_finite():
        raise ValueError(f"无效数值：{value}")
    return number


def _material(value):
    return re.sub(r"\s+", "", value).replace("；", ";")


def _declaration_fields(value, *, require_hs=True):
    text = str(value or "")
    header, _, elements = text.rpartition("申报要素")
    parts = elements.strip().split("|")
    if len(parts) < 6 or not parts[2].strip() or not parts[5].strip():
        raise ValueError("申报要素缺少可核对的工艺或材质")
    hs_labels = re.split(r"\bHSCode\b", header, flags=re.I)
    if len(hs_labels) == 1 and not require_hs:
        return parts[2].strip(), _material(parts[5]), None
    code = re.match(r"\s*[:：]?\s*([0-9]{10})(?=\s|$)", hs_labels[1]) if len(hs_labels) == 2 else None
    if code is None:
        raise ValueError("申报要素中的 HSCode 缺失、重复或无效")
    return parts[2].strip(), _material(parts[5]), code.group(1)


def _check_standalone_hs(value, expected):
    if not re.fullmatch(r"[0-9]{10}", value) or value != expected:
        raise ValueError(f"独立 HSCode 不符（实际 {value or '空白'}，预期 {expected}）")


def _group_key(group):
    return (
        group["mother_sku"], group["product_name"], _decimal(group["total_units"]),
        _decimal(group["unit_price_usd"]), group["workmanship"], _material(group["material"]),
        group["hs_code"],
    )


def load_declaration(path, *, customs_file=None):
    manifest = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    sites = _declaration_sites(manifest)
    customs_path = Path(customs_file if customs_file is not None else manifest["customs_file"]["path"])
    if not customs_path.is_file():
        raise ValueError(f"找不到项号清单引用的报关单：{customs_path}")
    return manifest, sites


def _declaration_sites(manifest):
    if manifest.get("schema_version") != 1 or not manifest.get("groups"):
        raise ValueError("本票报关项号资料不完整，请重新运行 002。")
    groups = manifest["groups"]
    if any(not re.fullmatch(r"[0-9]{10}", str(g["hs_code"])) for g in groups):
        raise ValueError("报关项号清单中的商品编号须为十位数字，请核对 002。")
    if any(type(g.get("serial")) is not int for g in groups):
        raise ValueError("报关项号须为整数，请重新运行 002 核对。")
    groups.sort(key=lambda g: g["serial"])
    if [g["serial"] for g in groups] != list(range(1, len(groups) + 1)):
        raise ValueError("跨境通按行顺序自动编号，报关项号须从 1 连续排列")
    if len({_group_key(g) for g in groups}) != len(groups):
        raise ValueError("报关分组存在无法在跨境通唯一识别的重复项")
    sites = {}
    for group in groups:
        for item in group["items"]:
            sku = item["sku"]
            if sku in sites or not item["fnsku"] or item["units"] <= 0:
                raise ValueError(f"报关项号中的 SKU 重复或数量/FNSKU 无效：{sku}")
            sites[sku] = (group, item)
        if sum(item["units"] for item in group["items"]) != group["total_units"]:
            raise ValueError(f"报关项号 {group['serial']} 的子 SKU 数量不一致")
    totals = manifest["totals"]
    if len(sites) != totals["sku_count"] or sum(i["units"] for _, i in sites.values()) != totals["units"]:
        raise ValueError("报关清单的总件数或 SKU 数不一致")
    return sites


def validate_push(path, sites, enterprise=None):
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = iter(list(workbook["SKU导入模板"].iter_rows(min_row=2, values_only=True)))
        header = next(rows, ())
        seen = set()
        required = (
            "电商平台SKU", "母SKU", "商品条码（FNSKU）", "电商企业", "币种", "单价", "申报品名", "申报要素", "HSCode"
        )
        invalid_columns = [name for name in required if header.count(name) != 1]
        if invalid_columns:
            raise ValueError(f"推送表列缺失或重复：{'、'.join(invalid_columns)}")
        fields = {name: header.index(name) for name in required}
        for row_number, row in enumerate(rows, start=3):
            sku = str(row[fields["电商平台SKU"]] or "").strip()
            if not sku:
                continue
            if sku not in sites or sku in seen:
                raise ValueError(f"推送表出现批次外或重复的 SKU：{sku}")
            group, item = sites[sku]
            data = {name: str(row[index] or "").strip() for name, index in fields.items()}
            if enterprise is None:
                enterprise = data["电商企业"]
                if not enterprise:
                    raise ValueError(f"推送表第 {row_number} 行缺少电商企业")
            try:
                _check_standalone_hs(data["HSCode"], group["hs_code"])
                work, material, hs = _declaration_fields(data["申报要素"])
                if hs != group["hs_code"]:
                    raise ValueError(f"申报要素中的 HSCode 与报关单不符（实际 {hs}，预期 {group['hs_code']}）")
            except ValueError as error:
                raise ValueError(f"推送表第 {row_number} 行 {sku}：{error}。请重新运行 003。") from error
            key = (data["母SKU"], data["申报品名"], _decimal(item["units"]),
                   _decimal(data["单价"]), work, material, hs)
            expected = (_group_key(group)[:2] + (_decimal(item["units"]),) + _group_key(group)[3:])
            if (data["商品条码（FNSKU）"] != item["fnsku"] or data["电商企业"] != enterprise
                    or data["币种"] not in ("美元", "USD") or key != expected):
                raise ValueError(f"推送表与企业、FNSKU 或正式报关项号不一致：{sku}")
            seen.add(sku)
        if seen != sites.keys():
            raise ValueError("推送表缺少正式报关单中的 SKU")
        return enterprise
    finally:
        workbook.close()


def validate_packing(paths, shipments, sites, totals, *, require_fba_id=False, source_name="报关批次"):
    quantities = Counter()
    box_count = 0
    known_fbas = set()
    contents = Counter()
    for path in paths:
        packing = read_packing_list(path)
        if packing.fba_id:
            if packing.fba_id not in shipments or packing.fba_id in known_fbas:
                raise ValueError(f"领星装箱单的 FBA 货件重复或不属于本次申报：{packing.fba_id}")
            known_fbas.add(packing.fba_id)
        elif require_fba_id or len(paths) != 1:
            raise ValueError(f"装箱单须在表内带独立 FBA 货件单号：{path}")
        box_count += packing.box_count
        boxes = defaultdict(list)
        for item in packing.items:
            quantities[(item["SKU"], item["FNSKU"])] += item["total"]
            for box, units in item["packing"].items():
                boxes[box].append((item["SKU"], item["FNSKU"], units))
        contents.update(tuple(sorted(items)) for items in boxes.values())
    expected = Counter({(sku, item["fnsku"]): item["units"] for sku, (_, item) in sites.items()})
    if known_fbas and known_fbas != shipments.keys():
        raise ValueError("领星装箱单未覆盖 Amazon 结果表中全部 FBA 货件")
    if quantities != expected or box_count != totals["box_count"]:
        diffs = sorted(set(quantities) | set(expected))
        diffs = [f"{sku} {fnsku} {quantities[sku, fnsku]}/{expected[sku, fnsku]}"
                 for sku, fnsku in diffs if quantities[sku, fnsku] != expected[sku, fnsku]]
        raise ValueError(f"装箱单与{source_name}不一致。箱数 {box_count}/{totals['box_count']}。{'、'.join(diffs[:12])}")
    expected_boxes = defaultdict(list)
    for sku, (_, item) in sites.items():
        for box, units in item["packing"].items():
            expected_boxes[box].append((sku, item["fnsku"], units))
    if contents != Counter(tuple(sorted(items)) for items in expected_boxes.values()):
        raise ValueError(f"领星装箱单的逐箱 SKU 和数量与{source_name}不一致")
    return box_count


def _wait_until(check, message, seconds=25):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        result = check()
        if result:
            return result
        sleep(0.25)
    raise RuntimeError(message)


def _table_rows(dialog, *, footer=False):
    return dialog.evaluate(r"""(d, footer) => {
        const header = [...d.querySelectorAll('table.el-table__header')].find(t =>
            t.getClientRects().length && t.innerText.includes('数量(QTY)'));
        if (!header) return [];
        const columns = [...header.rows[0].cells].filter(c => !c.classList.contains('gutter'))
            .map(c => c.innerText.trim());
        const body = header.closest('.el-table').querySelector(footer ? 'table.el-table__footer' : 'table.el-table__body');
        if (!body) return [];
        return [...body.rows].map(row => [...row.cells].filter(c => !c.classList.contains('gutter')))
            .filter(cells => cells.length === columns.length).map(cells =>
            Object.fromEntries(cells.map((cell, i) => {
                let text = cell.innerText.trim();
                if (columns[i] === '项号') text = text.replace(/^[\s\uE000-\uF8FF]+/, '');
                return [columns[i], text];
            })));
    }""", footer)


def _row_key(row):
    try:
        work, material, hs = _declaration_fields(row["申报要素"], require_hs=False)
        _check_standalone_hs(row["HSCode"], hs or row["HSCode"])
    except ValueError as error:
        raise ValueError(f"跨境通申报数据 {row['货号(SKU)']}：{error}") from error
    if not row["币种"].startswith("USD"):
        raise ValueError("跨境通申报项的单价币种不是 USD")
    return (row["母 SKU"], row["申报品名"], _decimal(row["数量(QTY)"]),
            _decimal(row["单价"]), work, material, hs or row["HSCode"])


def _verify_raw(dialog, sites):
    raw_tab = dialog.get_by_text("原始数据", exact=True).filter(visible=True)
    if raw_tab.count():
        raw_tab.click()
    rows = _wait_until(lambda: _table_rows(dialog), "没有读到跨境通原始 SKU 数据")
    quantities = Counter()
    for row in rows:
        sku, fnsku = row["货号(SKU)"], row["条码(FNSKU)"]
        if sku not in sites:
            raise ValueError(f"跨境通原始数据有批次外 SKU：{sku}")
        group, item = sites[sku]
        quantity = _decimal(row["数量(QTY)"])
        expected = _group_key(group)[:2] + (quantity,) + _group_key(group)[3:]
        if fnsku != item["fnsku"] or quantity <= 0 or _row_key(row) != expected:
            raise ValueError(f"跨境通原始 SKU、FNSKU、数量或申报字段与报关单不一致：{sku}")
        quantities[sku] += quantity
    if quantities != Counter({sku: item["units"] for sku, (_, item) in sites.items()}):
        raise ValueError("跨境通导入的原始 SKU 及数量与报关明细不一致")
    if raw_tab.count():
        dialog.get_by_text("申报数据", exact=True).filter(visible=True).click()


def _select_declaration_tab(dialog):
    rows = _wait_until(lambda: _table_rows(dialog), "没有读到跨境通申报数据")
    tab = dialog.get_by_text("申报数据", exact=True).filter(visible=True)
    if tab.count():
        tab.click()
        return _wait_until(lambda: _table_rows(dialog), "切换到申报数据后未读到明细")
    return rows


def _all_match(dialog, groups):
    rows = _table_rows(dialog)
    return len(rows) == len(groups) and all(
        row["项号"] == str(group["serial"]) and _row_key(row) == _group_key(group)
        for row, group in zip(rows, groups)
    )


def _verify_customs_codes(dialog, groups):
    rows = _table_rows(dialog)
    if len(rows) != len(groups):
        raise ValueError("货件申报行数与本票报关单不一致")
    differences = []
    for row, group in zip(rows, groups):
        code = row.get("商品编号", row.get("HSCode", "")).strip()
        if code != group["hs_code"]:
            differences.append(f"第 {group['serial']} 项 {group['mother_sku']}：页面 {code or '空白'}，报关单 {group['hs_code']}")
    if differences:
        raise ValueError("跨境通货件商品编号与报关单不一致：" + "；".join(differences))


def _verify_declaration_totals(dialog, expected):
    rows = _table_rows(dialog)
    net_by_serial = expected["net_by_serial"]
    if len(rows) != len(net_by_serial):
        raise ValueError("跨境通申报行数与报关单不符，无法核对重量")

    def number(value, label):
        if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", value):
            raise ValueError(f"跨境通{label}未显示有效数字：{value!r}")
        return _decimal(value)

    def check(label, value, target):
        if value != target:
            raise ValueError(f"跨境通{label}与报关单不符：页面 {value}，报关单 {target}")

    gross_sum = Decimal(0)
    for row, (serial, net_kg) in zip(rows, sorted(net_by_serial.items())):
        if row.get("项号") != str(serial):
            raise ValueError(f"无法核对第 {serial} 项净重：页面项号为 {row.get('项号')!r}")
        check(f"第 {serial} 项净重", number(row.get("净重", ""), "净重"), net_kg)
        gross_sum += number(row.get("毛重", ""), "毛重")
    check("各项毛重合计", gross_sum, expected["gross_kg"])
    footer = _table_rows(dialog, footer=True)
    if len(footer) != 1 or "合计" not in footer[0].values():
        raise ValueError("没有找到跨境通申报数据的合计行")
    for label, key in (("毛重", "gross_kg"), ("净重", "net_kg")):
        check(f"合计{label}", number(footer[0].get(label, ""), label), expected[key])
    amount = dialog.get_by_text(re.compile(r"^总金额\s*[:：]")).filter(visible=True)
    if amount.count() != 1:
        raise ValueError("跨境通申报数据未显示唯一的总金额")
    amount_text = re.split(r"[:：]", amount.inner_text(), maxsplit=1)[1].strip()
    check("总金额（USD）", number(amount_text, "总金额"), expected["amount_usd"])


def _merge_rows(dialog, label, expected_count):
    dialog.get_by_role("button", name=label, exact=True).click()
    title = dialog.page.get_by_text(re.compile(r"^" + re.escape(label) + r"\s*[（(]\s*已选")).filter(visible=True)
    _wait_until(lambda: title.count() or len(_table_rows(dialog)) == expected_count,
                f"跨境通未显示「{label}」确认窗口或合并结果")
    if title.count():
        prompt = title.locator("xpath=ancestor::*[@role='dialog' or contains(concat(' ',normalize-space(@class),' '),' el-dialog ')][1]")
        prompt.get_by_role("button", name="确定", exact=True).click()
    _wait_until(lambda: len(_table_rows(dialog)) == expected_count, f"「{label}」后的项数不符")


def _declaration_drag_points(handles, source_index, target_index, *, drop_only=False):
    """Find clickable drag points, including when the drop row needs its own scroll."""
    return handles.evaluate_all("""(elements, {sourceIndex, targetIndex, dropOnly}) => {
        const source = elements[sourceIndex];
        if (!source) return null;

        function visiblePoint(element, x, top, bottom) {
            top = Math.max(top, 0);
            bottom = Math.min(bottom, window.innerHeight);
            for (let parent = element.parentElement; parent; parent = parent.parentElement) {
                if (/^(auto|scroll|hidden|clip|overlay)$/.test(getComputedStyle(parent).overflowY)) {
                    const clipTop = parent.getBoundingClientRect().top + parent.clientTop;
                    top = Math.max(top, clipTop);
                    bottom = Math.min(bottom, clipTop + parent.clientHeight);
                }
            }
            if (top >= bottom) return null;
            for (const fraction of [0.5, 0.15, 0.85]) {
                const y = top + (bottom - top) * fraction;
                if (element.contains(document.elementFromPoint(x, y))) return [x, y];
            }
            return null;
        }

        function gripOf(handle) { return handle.querySelector('.el-icon-rank') || handle; }
        function cellOf(handle) { return handle.closest('td') || handle; }

        function startPoint() {
            const grip = gripOf(source), rect = grip.getBoundingClientRect();
            const iconPoint = visiblePoint(source, rect.left + rect.width / 2, rect.top, rect.bottom);
            if (iconPoint) return iconPoint;
            const handle = source.getBoundingClientRect();
            return visiblePoint(source, handle.left + handle.width / 2, handle.top, handle.bottom);
        }

        function dropPoint(handle) {
            const cell = cellOf(handle), bounds = cell.getBoundingClientRect();
            const grip = gripOf(handle).getBoundingClientRect();
            return visiblePoint(cell, grip.left + grip.width / 2, bounds.top, bounds.top + bounds.height / 2);
        }

        if (dropOnly) {
            const handle = elements[targetIndex];
            if (!handle) return null;
            const cell = cellOf(handle);
            cell.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
            const end = dropPoint(handle);
            if (end) return end;
            cell.scrollIntoView({block: 'start', inline: 'nearest', behavior: 'instant'});
            return dropPoint(handle);
        }

        function points() {
            const start = startPoint();
            if (!start) return null;
            for (let index = targetIndex; index < sourceIndex; index++) {
                const end = dropPoint(elements[index]);
                if (end) return {start, end, destination: index};
            }
            return null;
        }

        let found = points();
        if (found && found.destination === targetIndex) return found;
        source.scrollIntoView({block: 'end', inline: 'nearest', behavior: 'instant'});
        found = points();
        if (found) return found;
        source.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
        found = points();
        if (found) return found;
        const start = startPoint();
        return start ? {start, end: null, destination: sourceIndex - 1} : null;
    }""", {"sourceIndex": source_index, "targetIndex": target_index, "dropOnly": drop_only})


def _merge_declaration_items(dialog, groups, sites, rows, grid, table_rows):
    if {row["货号(SKU)"] for row in rows} != sites.keys():
        raise ValueError("申报数据已经部分合并，请从本批原始数据重新对齐")
    mothers = [g["mother_sku"] for g in groups]
    if len(set(mothers)) == len(mothers) and len(groups) < len(rows):
        checked = table_rows.locator("input.el-checkbox__original:checked")
        if checked.count() != len(rows):
            checkbox = grid.locator(".el-table__header:visible label.el-checkbox")
            inner = checkbox.locator(".el-checkbox__inner:visible")
            (inner if inner.count() else checkbox).click()
            _wait_until(lambda: checked.count() == len(rows), "跨境通没有选中本批全部原始申报行", seconds=6)
        _merge_rows(dialog, "同母SKU合并", len(groups))
    else:
        for group in groups:
            expected_skus = {item["sku"] for item in group["items"]}
            snapshot = _table_rows(dialog)
            indices = [i for i, r in enumerate(snapshot) if r["货号(SKU)"] in expected_skus]
            if {snapshot[index]["货号(SKU)"] for index in indices} != expected_skus:
                raise ValueError(f"项号 {group['serial']} 的待合并 SKU 无法唯一选择")
            if len(indices) < 2:
                continue
            for index in indices:
                table_rows.nth(index).locator("label.el-checkbox").click()
            expected_count = len(snapshot) - len(indices) + 1
            _merge_rows(dialog, "合并为一项", expected_count)
            if table_rows.locator("input.el-checkbox__original:checked").count():
                raise ValueError("跨境通合并后保留了旧选择状态，请核对当前申报表")
    _wait_until(lambda: len(_table_rows(dialog)) == len(groups), "跨境通合并后的行数与报关单不一致")


def align_declaration_items(dialog, groups, sites):
    rows = _select_declaration_tab(dialog)
    groups_by_key = {_group_key(group): group for group in groups}
    desired = list(groups_by_key)
    expected_contents = Counter(desired)
    already_grouped = len(rows) == len(groups) and Counter(map(_row_key, rows)) == expected_contents
    raw_skus = {row["货号(SKU)"] for row in rows}
    raw_tab = dialog.get_by_text("原始数据", exact=True).filter(visible=True)
    if not already_grouped or raw_skus == sites.keys() or raw_tab.count():
        _verify_raw(dialog, sites)
    else:
        # A merged single-table form retains the child SKU and FNSKU on singleton groups.
        for row in rows:
            group = groups_by_key[_row_key(row)]
            if len(group["items"]) == 1:
                item = group["items"][0]
                if (row["货号(SKU)"], row["条码(FNSKU)"]) != (item["sku"], item["fnsku"]):
                    raise ValueError(f"跨境通单个 SKU 的货号或 FNSKU 与报关项 {group['serial']} 不符")

    grid = dialog.locator(".el-table:visible").filter(
        has=dialog.page.locator("table.el-table__header").filter(has_text="数量(QTY)"))
    table_rows = grid.locator(".el-table__body-wrapper:visible table.el-table__body tbody tr")
    if not already_grouped:
        _merge_declaration_items(dialog, groups, sites, _table_rows(dialog), grid, table_rows)
        if Counter(map(_row_key, _table_rows(dialog))) != expected_contents:
            raise ValueError("跨境通合并后的母 SKU、数量、单价或申报要素与报关项不一致")
    handles = table_rows.locator(".sequence")
    mouse = dialog.page.mouse
    loading = dialog.page.locator(".el-loading-mask:visible")
    for index, group_key in enumerate(desired):
        current = [_row_key(row) for row in _table_rows(dialog)]
        source = current.index(group_key)
        while source > index:
            _wait_until(lambda: not loading.count(),
                        f"跨境通正在加载申报表，无法拖动 {group_key[0]}：加载遮罩未消失。", seconds=15)
            if handles.count() != len(groups):
                raise ValueError("跨境通的项号拖动手柄数与申报行数不一致")
            points = _declaration_drag_points(handles, source, index)
            if points is None:
                raise RuntimeError(f"无法拖动 {group_key[0]}：页面第 {source + 1} 项的拖动手柄不可点击。")
            mouse.move(*points["start"])
            mouse.down()
            try:
                end = points["end"]
                if end is None:
                    x, y = points["start"]
                    mouse.move(x, y - 8, steps=3)  # Activate the drag before scrolling the source out of view.
                    destination = points["destination"]
                    end = _declaration_drag_points(handles, source, destination, drop_only=True)
                    if end is None:
                        raise RuntimeError(f"拖动 {group_key[0]} 时无法定位第 {destination + 1} 项的落点。")
                mouse.move(*end, steps=16)
                mouse.move(*end)  # HTML5 drag targets also require a dragover before release.
            finally:
                mouse.up()

            def moved_rows():
                keys = [_row_key(r) for r in _table_rows(dialog)]
                if (Counter(keys) == expected_contents and keys[:index] == desired[:index]
                        and index <= keys.index(group_key) < source):
                    return keys

            current = _wait_until(moved_rows, f"拖动 {group_key[0]} 后未向报关项号 {index + 1} 移动"
                                  f"（原页面项号 {source + 1}）", seconds=5)
            source = current.index(group_key)
    if not _all_match(dialog, groups):
        raise ValueError("跨境通最终项号未与报关单逐项一致")
    print("跨境通项号已按报关单核对：" + "，".join(
        f"{g['serial']} {g['mother_sku']}（{g['total_units']} 件）" for g in groups))


def _search_documents(page, fba):
    field = page.get_by_placeholder("货件号", exact=True)
    field.fill(fba)
    page.get_by_role("button", name=re.compile("搜索")).click()
    body = page.locator(".el-table__body-wrapper:visible").first
    body.wait_for(timeout=18000)
    mask = page.locator(".el-loading-mask:visible").first
    try:
        mask.wait_for(state="visible", timeout=1500)
    except BrowserTimeout:
        pass
    mask.wait_for(state="hidden", timeout=20000)
    return body.locator("table.el-table__body").get_by_role("row")


def _document_fba_ids(text):
    document = re.split(r"\s+", text.strip(), maxsplit=1)[0]
    first, *rest = document.split("+")
    if not FBA_ID.fullmatch(first):
        return ()
    ids = [first]
    for token in rest:
        if FBA_ID.fullmatch(token):
            ids.append(token)
        elif re.fullmatch(r"[A-Z0-9]{6}", token):
            ids.append(first[:-6] + token)
        else:
            return ()
    return tuple(ids)


def _matching_document_cells(page, fba):
    for query in (fba, fba[-6:]):
        rows = _search_documents(page, query)
        cells = rows.get_by_role("cell").filter(has_text=re.compile(r"^FBA[A-Z0-9]"))
        matches = [cell for cell in cells.all() if fba in _document_fba_ids(cell.inner_text())]
        if matches:
            return matches
    return []


def _upload_skus(page, path, expected_count):
    if page.url != SKU_PAGE:
        page.goto(SKU_PAGE)
    # 跨境通会把「Esc关闭」作为子元素追加到弹窗标题内。
    result = page.get_by_text(re.compile(r"^\s*批量导入结果(?:\s*Esc\s*关闭)?\s*$", re.I)).filter(visible=True)
    result_dialog = page.locator(
        "[role=dialog]:visible, [role=alertdialog]:visible, .el-dialog:visible, .el-message-box:visible"
    ).filter(has=result).last
    if result.count():
        page.reload()
        result.wait_for(state="hidden")
    print(f"在 SKU 管理中批量导入 {path.name}（{expected_count} 个 SKU）")
    choosers = []

    def on_chooser(chooser):
        choosers.append(chooser)

    page.on("filechooser", on_chooser)
    try:
        page.get_by_role("button", name=re.compile("批量导入")).click()
        upload = page.get_by_text("点击上传文件", exact=False).filter(visible=True).first
        _wait_until(lambda: choosers or upload.count(), "SKU 导入窗口未出现「点击上传文件」")
        if not choosers:
            with page.expect_file_chooser(timeout=15000) as chosen:
                upload.click()
            chooser = chosen.value
        else:
            chooser = choosers[0]
        chooser.set_files(str(path.resolve()))
    finally:
        page.remove_listener("filechooser", on_chooser)

    def receipt():
        text = page.locator("body").inner_text()
        if re.search(r"导入失败(?!\s*[:：]?\s*0\s*(?:条|个))|失败\s*[:：]?\s*[1-9]\d*\s*(?:条|个)", text):
            raise RuntimeError("跨境通 SKU 导入有失败记录，请先核对导入结果")
        if not result_dialog.count():
            return False
        counts = re.search(r"新增\s*(\d+)\s*个\s*[/／]\s*更新\s*(\d+)\s*个", result_dialog.inner_text())
        if counts is None:
            return False
        if sum(map(int, counts.groups())) != expected_count:
            raise ValueError(f"跨境通回执为「{counts[0]}」，与推送表的 {expected_count} 个 SKU 不符")
        print(f"跨境通 SKU 导入完成：{counts[0]}")
        return True

    _wait_until(receipt, "没有收到本次 SKU 批量导入的新增和更新数量，流程停在 SKU 管理。")
    close = result_dialog.locator("button.el-dialog__headerbtn, button.el-message-box__headerbtn").or_(
        result_dialog.get_by_role("button", name=re.compile(r"^(关闭|确定|Close)$", re.I))
    ).filter(visible=True).first
    if close.count():
        try:
            close.click(timeout=3000)
            result.wait_for(state="hidden", timeout=3000)
            return
        except BrowserTimeout:
            if not result.is_visible():
                return
    page.keyboard.press("Escape")
    try:
        result.wait_for(state="hidden", timeout=5000)
    except BrowserTimeout:
        raise RuntimeError("SKU 数量已核对，跨境通导入结果窗口仍然打开。请点击该窗口右上角的 ×。") from None


def _verify_editor_shipment(dialog, document_id, boxes):
    shipment = dialog.get_by_placeholder(re.compile("例如：FBA"))
    if _document_fba_ids(shipment.input_value()) != _document_fba_ids(document_id):
        raise ValueError("跨境通表单的货件号与本票确认工作簿不一致")
    box_input = dialog.get_by_placeholder("总箱数", exact=True)
    value = box_input.input_value().strip()
    if not value or _decimal(value) != boxes:
        raise ValueError(f"跨境通表单箱数 {value!r} 与已核对的领星装箱单 {boxes} 箱不符")


def _form_item(dialog, label):
    items = dialog.locator(".el-descriptions-item:visible")
    # 标签内还嵌有隐藏的说明弹层，按标签自身的文字匹配。
    indices = items.evaluate_all(r"""(items, label) => items.flatMap((item, index) => {
        const cell = item.querySelector('.el-descriptions-item__label');
        if (!cell) return [];
        const own = [...cell.childNodes].filter(n => n.nodeType === Node.TEXT_NODE)
            .map(n => n.textContent).join('').trim();
        const text = (own || cell.innerText).trim().replace(/^\*\s*|\s*[:：]$/g, '').trim();
        return text === label ? [index] : [];
    })""", label)
    if len(indices) != 1:
        raise ValueError(f"跨境通表单找到 {len(indices)} 个「{label}」字段，请核对页面。")
    return items.nth(indices[0])


def _field_value_matches(label, expected, displayed, *, country=""):
    expected, displayed = expected.strip(), displayed.strip()
    if not expected or not displayed:
        return False
    if expected.casefold() == displayed.casefold():
        return True
    if label == "电商企业":
        return bool(re.fullmatch(re.escape(expected) + r"\s*[（(][A-Za-z0-9]+[）)]", displayed))
    if label not in {"目的国", "运抵国", "指运港", "成交方式", "币种", "运输方式", "离境口岸", "出境关别", "申报地海关"}:
        return False
    # Country, port, currency and trade term options include both the code and its name.
    parts = re.split(r"\s*[-－]\s*", displayed)
    if label == "指运港" and country:
        match = re.fullmatch(re.escape(expected) + r"\s*[（(]([^()（）]+)[）)]", parts[-1])
        if match and _field_value_matches("目的国", match[1], country):
            return True
    return any(expected.casefold() == part.casefold() for part in parts)


def _fill_shipment_fields(page, dialog, fields):
    for label, value in fields.items():
        item = _form_item(dialog, label)
        control = item.locator("input:not([type=hidden]):visible, textarea:visible")
        if control.count() != 1:
            raise ValueError(f"跨境通当前表单无法唯一定位字段 {label}")
        if label == "合同号码":
            limit = control.get_attribute("maxlength")
            if limit and limit.isdecimal() and len(value) > int(limit):
                raise ValueError(f"跨境通合同号码最多 {limit} 个字符，本票报关单为 {len(value)} 个。请核对短号草单。")
        country = _form_item(dialog, "目的国").locator("input:visible").input_value() if label == "指运港" else ""
        custom_list = item.locator(".infinite-list-wrapper")
        if not custom_list.is_visible() and _field_value_matches(label, value, control.input_value(), country=country):
            continue
        if control.is_disabled():
            raise ValueError(f"跨境通字段「{label}」已锁定，显示 {control.input_value()!r}，本票应为 {value}")
        if custom_list.count() or item.locator(".el-select, .el-cascader").count():
            if not custom_list.is_visible():
                control.click()
            if custom_list.count():
                options = custom_list.locator("li.listHover:visible:not(.disabled)")
            else:
                options = page.locator(".el-select-dropdown__item:visible, .el-cascader-node__label:visible")

            def matching_option():
                labels = options.all_inner_texts()
                matches = [i for i, text in enumerate(labels) if _field_value_matches(label, value, text, country=country)]
                if len(matches) > 1:
                    raise ValueError(f"跨境通字段「{label}」有多个选项与 {value} 匹配")
                return options.nth(matches[0]) if matches else None

            match = matching_option()
            if match is None:
                if control.get_attribute("readonly") is None:
                    control.fill(value)
                match = _wait_until(matching_option, f"跨境通字段「{label}」没有与 {value} 匹配的选项", seconds=6)
            match.click()
            if custom_list.count():
                control.blur()
        else:
            control.fill(value)
            control.press("Tab")
        _wait_until(lambda: _field_value_matches(label, value, control.input_value(), country=country),
                    f"跨境通字段「{label}」填入后未显示 {value}", seconds=5)


def _fill_warehouses(dialog, shipments):
    """Use the Amazon destination codes for identifiable, editable overseas warehouse rows."""
    grid = dialog.locator(".el-table:visible").filter(
        has=dialog.page.get_by_role("columnheader", name=re.compile(r"^\s*\*?\s*仓库\s*$")))
    if grid.count() != 1:
        return
    headers = grid.locator("table.el-table__header th:not(.gutter)").all_inner_texts()
    titles = [re.sub(r"[\s*]", "", name) for name in headers]
    if "货件号" not in titles or "仓库" not in titles:
        return
    for row in grid.locator(".el-table__body-wrapper tr.el-table__row").all():
        cells = row.get_by_role("cell")
        fba_cell = cells.nth(titles.index("货件号"))
        id_input = fba_cell.locator("input")
        fba = (id_input.input_value() if id_input.count() else fba_cell.inner_text()).strip()
        if fba not in shipments:
            continue
        code = re.match(r"^([A-Z0-9]{3,6})\s*[-–]", shipments[fba][1])
        if code is None:
            continue
        target = code.group(1)
        cell = cells.nth(titles.index("仓库"))
        control = cell.locator("input:visible")
        if control.count() == 1 and control.is_editable():
            if control.input_value().strip() != target:
                control.fill(target)
                control.press("Tab")
        actual = control.input_value().strip() if control.count() else cell.inner_text().strip()
        if actual != target:
            raise ValueError(f"海外仓 {fba} 显示 {actual!r}，Amazon 的目的仓为 {target}")


def _missing_required_fields(dialog):
    required = dialog.evaluate("""editor => {
        const missing = [];
        for (const item of editor.querySelectorAll('.el-descriptions-item, .el-form-item')) {
            const label = item.querySelector('.el-descriptions-item__label, .el-form-item__label');
            if (!label || !item.getClientRects().length) continue;
            const fields = [...item.querySelectorAll('input:not([type=hidden]), textarea')]
                .filter(i => i.getClientRects().length);
            if (!fields.length || fields.some(i => i.value.trim())) continue;
            if (fields.some(i => i.required) || item.classList.contains('is-required') ||
                label.innerText.includes('*') || getComputedStyle(label, '::before').content.includes('*')) {
                missing.push(label.innerText.replace(/[*：:]/g, '').trim());
            }
        }
        return [...new Set(missing.filter(Boolean))];
    }""")
    return [label for label in required if label not in OMITTED_KJTONG_PORT_FIELDS]


def run_kjtong(page, paths, push, enterprise, shipments, groups, sites, totals, *,
               form_fields=None, auto_save=False, declaration_totals=None, upload_skus=True):
    document_id = "+".join(shipments)
    if upload_skus:
        _upload_skus(page, push, len(sites))
    page.goto(SHIPMENT_PAGE)
    for fba in shipments:
        if _matching_document_cells(page, fba):
            raise RuntimeError(f"跨境通已存在包含 {fba} 的记录，请在原货件核对，避免重复创建")
    page.get_by_role("button", name=re.compile(r"^(?:[\uE000-\uF8FF]\s*)?添加货件$")).click()
    dialog = page.get_by_role("dialog", name=re.compile(r"^添加货件"))
    dialog.get_by_placeholder(re.compile("例如：FBA")).fill(document_id)
    dialog.get_by_placeholder("请输入货号名称", exact=True).fill(next(iter(shipments.values()))[0])
    fields = {label: value for label, value in (form_fields or {}).items()
              if label not in OMITTED_KJTONG_PORT_FIELDS}
    company = fields.pop("电商企业", enterprise)
    if not _field_value_matches("电商企业", enterprise, company):
        raise ValueError("表单电商企业与已校验的 SKU 推送文件不一致")
    _fill_shipment_fields(page, dialog, {"电商企业": company})
    country = fields.pop("目的国", "")
    if not country and all(re.search(r"(?:^|[,\s-])(?:United States(?: of America)?|USA|美国|US)\s*$", address, re.I)
                           for _, address in shipments.values()):
        country = "美国"
    if country:
        _fill_shipment_fields(page, dialog, {"目的国": country})
    else:
        country_input = _form_item(dialog, "目的国").locator("input:visible")
        if not country_input.input_value().strip():
            input("请在货件页面选择本票目的国，然后按回车导入装箱单。")
            if not country_input.input_value().strip():
                raise ValueError("目的国为空，装箱单尚未导入")
    fields.setdefault("合同号码", document_id)
    _fill_shipment_fields(page, dialog, {"合同号码": fields["合同号码"]})
    dialog.locator("input[type=file].el-upload__input").set_input_files([str(p.resolve()) for p in paths])
    _wait_until(lambda: _table_rows(dialog), "跨境通装箱单导入后未出现申报数据")
    _fill_shipment_fields(page, dialog, fields)
    _fill_warehouses(dialog, shipments)
    _verify_editor_shipment(dialog, document_id, totals["box_count"])
    align_declaration_items(dialog, groups, sites)
    _verify_customs_codes(dialog, groups)
    missing = _missing_required_fields(dialog)
    if missing:
        input(f"请在货件页面补齐{'、'.join(missing)}，完成后按回车。")
        missing = _missing_required_fields(dialog)
        if missing:
            raise ValueError(f"仍有必填资料为空：{'、'.join(missing)}")
    if not auto_save:
        print(f"已核对 {len(groups)} 个报关项。请复核页面资料。输入「保存」保存本票，回车保留当前表单。")
        if input().strip() not in {"保存", "SAVE"}:
            print("已保留核对后的货件表单。")
            return False
    _verify_editor_shipment(dialog, document_id, totals["box_count"])
    expected_fields = {"电商企业": enterprise, **fields}
    if country:
        expected_fields["目的国"] = country
    for label, expected in expected_fields.items():
        value = _form_item(dialog, label).locator("input:visible, textarea:visible").input_value()
        if not _field_value_matches(label, expected, value, country=country):
            raise ValueError(f"保存前「{label}」显示 {value!r}，本票应为 {expected}")
    _select_declaration_tab(dialog)
    if not _all_match(dialog, groups):
        align_declaration_items(dialog, groups, sites)
    _verify_customs_codes(dialog, groups)
    if declaration_totals is not None:
        _verify_declaration_totals(dialog, declaration_totals)
    dialog.get_by_role("button", name="保存", exact=True).click()
    dialog.wait_for(state="hidden", timeout=25000)
    _verify_saved_kjtong(page, shipments, totals, groups, declaration_totals, contract_number=fields["合同号码"])
    return True


def _verify_saved_kjtong(page, shipments, totals, groups, declaration_totals, *, contract_number=None):
    document_id = "+".join(shipments)
    matches = _matching_document_cells(page, next(iter(shipments)))
    exact = [cell for cell in matches if _document_fba_ids(cell.inner_text()) == tuple(shipments)]
    if len(exact) != 1:
        raise RuntimeError(f"未能唯一定位跨境通货件 {document_id}，请回查后再重试")
    exact[0].dblclick()
    reopened = page.get_by_role("dialog", name=re.compile(r"^编辑货件"))
    if contract_number is not None:
        reopened.wait_for(state="visible")
        value = _form_item(reopened, "合同号码").locator("input:visible, textarea:visible").input_value()
        if not _field_value_matches("合同号码", contract_number, value):
            raise ValueError(f"跨境通合同号码回读为 {value!r}，与报关单的 {contract_number!r} 不一致。")
    _select_declaration_tab(reopened)
    _verify_editor_shipment(reopened, document_id, totals["box_count"])
    _wait_until(lambda: _all_match(reopened, groups), "保存后回读的申报项号或商品明细不一致，请核对原货件", seconds=5)
    _verify_customs_codes(reopened, groups)
    if declaration_totals is not None:
        _verify_declaration_totals(reopened, declaration_totals)


def _close_verified_kjtong_editor(page):
    """Return to the shipment list after a successful, read-only verification."""
    editor = page.get_by_role("dialog", name=re.compile(r"^编辑货件")).filter(visible=True)
    search = page.get_by_role("button", name=re.compile("搜索"))
    try:
        if editor.count():
            close = editor.locator("button.el-dialog__headerbtn, button.el-drawer__close-btn").filter(visible=True)
            if not close.count():
                close = editor.get_by_role("button", name=re.compile(r"^(关闭|Close)$", re.I)).filter(visible=True)
            if close.count():
                close.first.click(timeout=5000)
            else:
                page.keyboard.press("Escape")
            editor.wait_for(state="hidden", timeout=8000)
        # An animated backdrop can still intercept the click after the editor is hidden.
        search.click(trial=True, timeout=8000)
    except BrowserTimeout:
        # Re-entering the same fragment URL can leave the old overlay mounted.
        # This editor was only reopened to read an already saved document.
        try:
            page.reload(wait_until="domcontentloaded", timeout=15000)
            search.click(trial=True, timeout=8000)
        except BrowserTimeout as error:
            raise RuntimeError("上一票已核对，但货件列表尚不能操作。请关闭编辑弹窗后重新运行 005。") from error


@dataclass(frozen=True)
class SplitKjtongOrder:
    name: str
    shipments: dict
    packing_paths: list[Path]
    groups: list[dict]
    sites: dict
    totals: dict
    form_fields: dict
    declaration_totals: dict


def prepare_split_kjtong(folder, amazon_result, mode, push):
    from split_declaration import merge_declaration_sites, read_split_declarations

    workflow, shipments = read_amazon_results(amazon_result)
    declarations = read_split_declarations(folder, shipments, mode)
    shared_sites = merge_declaration_sites([(declaration.name, declaration.sites) for declaration in declarations])
    enterprise = validate_push(push, shared_sites)
    paths = _packing_paths(_packing_dir(amazon_result, workflow), shipments)
    missing = [fba for fba, path in paths.items() if not path.is_file()]
    if missing:
        raise ValueError(f"缺少领星装箱单（{'、'.join(missing)}），请先运行 004。")

    orders = []
    for declaration in declarations:
        packing_paths = [paths[fba] for fba in declaration.shipments]
        totals = declaration.manifest["totals"]
        validate_packing(packing_paths, declaration.shipments, declaration.sites, totals, require_fba_id=True)
        fields = _batch_form_fields(declaration.customs, declaration.shipments, mode,
                                    allowed_contract_numbers=(declaration.contract_number,))
        weights_and_amount = _batch_declaration_totals(declaration.customs, declaration.manifest)
        orders.append(SplitKjtongOrder(
            declaration.name, declaration.shipments, packing_paths, declaration.manifest["groups"],
            declaration.sites, totals, fields, weights_and_amount,
        ))
        print(f"{declaration.name}：{len(declaration.shipments)} 个 FBA，{totals['box_count']} 箱、{totals['units']} 件，文件已核对。")
    return enterprise, orders


def _existing_kjtong_shipment(page, shipments):
    page.goto(SHIPMENT_PAGE)
    expected = tuple(shipments)
    found = False
    for fba in shipments:
        matches = _matching_document_cells(page, fba)
        if not matches:
            continue
        if len(matches) != 1 or _document_fba_ids(matches[0].inner_text()) != expected:
            raise RuntimeError(f"跨境通已有其他记录包含 {fba}，请确认原货件归属后再运行 005。")
        found = True
    return found


def run_split_kjtong(page, push, enterprise, orders):
    pending = []
    for order in orders:
        if _existing_kjtong_shipment(page, order.shipments):
            _verify_saved_kjtong(
                page, order.shipments, order.totals, order.groups, order.declaration_totals,
                contract_number=order.form_fields.get("合同号码") or "+".join(order.shipments),
            )
            print(f"{order.name}已存在，回读核对通过：{'+'.join(order.shipments)}")
            _close_verified_kjtong_editor(page)
        else:
            pending.append(order)
    if not pending:
        return

    _upload_skus(page, push, len({sku for order in orders for sku in order.sites}))
    for position, order in enumerate(pending):
        print(f"正在办理{order.name}：{'+'.join(order.shipments)}，合同号码 {order.form_fields.get('合同号码') or '+'.join(order.shipments)}")
        saved = run_kjtong(
            page, order.packing_paths, push, enterprise, order.shipments, order.groups, order.sites, order.totals,
            form_fields=order.form_fields, auto_save=True, declaration_totals=order.declaration_totals,
            upload_skus=False,
        )
        if not saved:
            raise RuntimeError(f"{order.name}未完成保存，流程已暂停。")
        print(f"{order.name}已保存并回读核对：{'+'.join(order.shipments)}")
        if position + 1 < len(pending):
            _close_verified_kjtong_editor(page)


def _packing_dir(amazon_result, workflow):
    return amazon_result.resolve().parent / f"{workflow}_领星装箱单"


def _packing_paths(folder, shipments):
    return {fba: folder / f"{fba}_装箱清单.xlsx" for fba in shipments}


def _batch_result(batch):
    result = batch.get("result")
    if not result or not Path(result).is_file():
        raise ValueError("请先完成 001，等亚马逊生成本票 FBA 号后再运行。")
    return Path(result)


def _batch_declaration(folder):
    if (folder / "分派报关.json").exists():
        raise ValueError("本批已按配送方式拆分报关，请按快递派、卡派分别办理，并使用各分组目录内的报关单和项号。")
    final = folder / "正式报关单.xls"
    confirmed = folder / "报关项号.json"
    if final.exists() or confirmed.exists():
        if not final.is_file() or not confirmed.is_file():
            raise ValueError("正式报关资料有变动，请重新运行 002。")
        return final, confirmed
    draft, items = folder / "报关草单.xls", folder / "草单项号.json"
    if not draft.is_file() or not items.is_file():
        raise ValueError("本票尚无报关资料，请先运行 002。")
    return draft, items


def _batch_declaration_totals(customs, manifest):
    """Read weights and line amounts from the current XLS for this batch."""
    import xlrd

    content = Path(customs).read_bytes()
    book = xlrd.open_workbook(file_contents=content, on_demand=True)
    try:
        sheet = book.sheet_by_name("报关单")

        def kg(row, col):
            value = str(sheet.cell_value(row, col)).strip()
            match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:KG|千克|公斤)?", value, re.I)
            if not match:
                raise ValueError(f"报关单 {xlrd.colname(col)}{row + 1} 公斤数无效：{value!r}")
            return _decimal(match[1])

        net_by_serial = {}
        amount = Decimal(0)
        for row in range(19, sheet.nrows, 3):
            serial = sheet.cell_value(row, 0)
            if serial == "":
                continue
            serial = int(_decimal(serial))
            net_by_serial[serial] = kg(row, 6)
            amount += _decimal(sheet.cell_value(row + 1, 8))
        if set(net_by_serial) != {g["serial"] for g in manifest["groups"]}:
            raise ValueError("报关单中的重量行与本票项号不一致")
        net, gross = kg(11, 6), kg(11, 5)
        if sum(net_by_serial.values()) != net or gross < net:
            raise ValueError("报关单逐项净重合计、总净重或总毛重不一致，请核对 002")
        return {"net_by_serial": net_by_serial, "gross_kg": gross, "net_kg": net, "amount_usd": amount}
    finally:
        book.release_resources()


def _batch_form_fields(customs, shipments, mode, *, allowed_contract_numbers=None):
    import xlrd

    book = xlrd.open_workbook(str(customs), on_demand=True)
    try:
        sheet = book.sheet_by_name("报关单")
        number = str(sheet.cell_value(9, 0)).strip()
        expected = allowed_contract_numbers if allowed_contract_numbers is not None else ("+".join(shipments),)
        if number not in expected:
            raise ValueError("报关单合同号码与本票合同号记录不一致，请核对后重新运行 002。")
        if allowed_contract_numbers is not None:
            if "合同" not in book.sheet_names():
                raise ValueError("报关单缺少合同页，请核对 002。")
            contract = book.sheet_by_name("合同")
            if contract.nrows <= 5 or contract.ncols <= 6 or str(contract.cell_value(5, 6)).strip() != number:
                raise ValueError("报关单与合同页的合同号码不一致，请核对 002。")
        fields = {
            "合同号码": number,
            "运输方式": {"sea": "2 - 水路运输", "air": "5 - 航空运输"}[mode],
        }
        for label, row, col in (("目的国", 9, 6), ("离境口岸", 9, 14),
                                ("成交方式", 11, 8), ("币种", 21, 8)):
            value = str(sheet.cell_value(row, col)).strip()
            if value:
                fields[label] = value
        return fields
    finally:
        book.release_resources()


def _download_packing_lists(page, workflow, paths, *, store, created_on, config_path=None):
    from lingxing_shipment_browser import (
        FBA_CARGO_URL, download_lingxing_fba_packing_list, ensure_lingxing_shipments,
    )

    _require_login(
        page, FBA_CARGO_URL, page.get_by_role("button", name="STA任务", exact=True),
        "lingxing", config_path=config_path,
    )
    ensure_lingxing_shipments(page, workflow, list(paths), store_name=store, created_on=created_on)
    return [
        download_lingxing_fba_packing_list(page, fba, path, created_on=created_on)
        for fba, path in paths.items()
    ]


def download_lingxing_main(argv=None):
    from lingxing_shipment_browser import validate_lingxing_packing_list
    from shipment_ide import current_batch, no_arguments

    ide_run = no_arguments(argv)
    parser = argparse.ArgumentParser(description="按 Amazon 已确认的 STA/FBA 货件下载领星装箱单")
    parser.add_argument("--amazon-result", required=not ide_run, type=Path, help="001 导出的 Amazon FBA 货件结果表")
    parser.add_argument("--store", help="货件尚未同步时使用的领星店铺全名")
    parser.add_argument("--created-on", type=date.fromisoformat, help="领星货件查询起始日期，YYYY-MM-DD")
    parser.add_argument("--output-dir", type=Path, help="装箱单输出目录，默认在结果表旁按 STA 归档")
    parser.add_argument("--profile", type=Path, default=LINGXING_PROFILE, help="004 专用的 Chrome 用户目录")
    parser.add_argument("--login-config", type=Path, help="账号配置，默认使用项目根目录的 config.yaml")
    args = parser.parse_args(argv)
    if ide_run:
        try:
            args.amazon_result = _batch_result(current_batch())
        except (OSError, ValueError, RuntimeError) as error:
            parser.exit(1, f"{error}\n")
        args.store = "亚马逊C-US 美国"

    workflow, shipments = read_amazon_results(args.amazon_result)
    folder = args.output_dir or _packing_dir(args.amazon_result, workflow)
    paths = _packing_paths(folder, shipments)
    needs_download = False
    for fba, path in paths.items():
        if path.is_file():
            validate_lingxing_packing_list(path, expected_fba_id=fba)
        else:
            needs_download = True
    if needs_download:
        print(f"正在下载领星装箱单，FBA {'、'.join(shipments)}")
        with sync_playwright() as pw:
            profile = args.profile.resolve()
            try:
                context = pw.chromium.launch_persistent_context(str(profile), channel="chrome", headless=False)
            except BrowserError as error:
                detail = str(error)
                if re.search(r"exitCode=21\b|ProcessSingleton|profile is in use", detail, flags=re.I):
                    parser.exit(1, f"无法启动 004：Chrome 用户目录正在使用（{profile}）。"
                                   "请结束同目录的 004 会话后重试，或用 --profile 指定独立目录。\n")
                raise
            try:
                page = context.pages[0] if context.pages else context.new_page()
                _download_packing_lists(
                    page, workflow, paths, store=args.store, created_on=args.created_on,
                    config_path=args.login_config,
                )
            finally:
                context.close()
    print(f"STA {workflow} | 已核对 {len(paths)} 份领星装箱单")
    for path in paths.values():
        print(path.resolve())


def main(argv=None, *, cross_border_only=False):
    from shipment_ide import batch_folder, current_batch, no_arguments

    ide_run = cross_border_only and no_arguments(argv)
    description = (
        "使用已下载的领星装箱单办理跨境通货件" if cross_border_only
        else "核验 Amazon STA、领星装箱单和跨境通报关项号"
    )
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--amazon-result", required=not ide_run, type=Path)
    parser.add_argument("--customs-manifest", required=not ide_run, type=Path)
    parser.add_argument("--push", required=not ide_run, type=Path)
    parser.add_argument("--company", required=not ide_run)
    packing_input = parser.add_mutually_exclusive_group()
    packing_input.add_argument(
        "--packing-list", action="append", type=Path, default=[], help="领星原版装箱单 XLSX，多票时重复指定",
    )
    packing_input.add_argument("--packing-archive", type=Path, help="领星原版批量导出的装箱清单 ZIP")
    if not cross_border_only:
        parser.add_argument("--store", help="领星同步所需的完整店铺选项文字")
        parser.add_argument("--created-on", type=date.fromisoformat, help="领星货件查询起始日期，YYYY-MM-DD")
    else:
        parser.epilog = "省略装箱单参数时，读取 004 在 Amazon 结果表旁生成的装箱单。"
    parser.add_argument("--fields", type=Path, help="本票跨境通表单字段 JSON，键为页面字段名称")
    parser.add_argument("--apply", action="store_true", help="打开网页继续处理本批")
    parser.add_argument("--profile", type=Path, default=BROWSER_PROFILE)
    parser.add_argument("--login-config", type=Path, help="账号配置，默认使用项目根目录的 config.yaml")
    args = parser.parse_args(argv)
    split_orders = None
    if ide_run:
        try:
            batch = current_batch()
            folder = batch_folder(batch)
            args.amazon_result = _batch_result(batch)
            args.push = folder / "SKU推送.xlsx"
            if not args.push.is_file():
                raise ValueError("本票尚无 SKU 推送文件，请先运行 003。")
            if (folder / "分派报关.json").exists():
                args.company, split_orders = prepare_split_kjtong(folder, args.amazon_result, batch["mode"], args.push)
            else:
                customs, args.customs_manifest = _batch_declaration(folder)
        except (OSError, ValueError, RuntimeError) as error:
            parser.exit(1, f"{error}\n")
    if split_orders is not None:
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(str(args.profile.resolve()), channel="chrome", headless=False)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                _require_login(
                    page, SKU_PAGE, page.get_by_role("button", name=re.compile("批量导入")),
                    "kjtong", config_path=args.login_config,
                )
                run_split_kjtong(page, args.push, args.company, split_orders)
            except Exception as error:
                print(f"流程停在当前页面。{error}")
                input("核对页面后按 Enter 结束：")
                raise
            else:
                input("按 Enter 关闭流程浏览器：")
        return
    workflow, shipments = read_amazon_results(args.amazon_result)
    manifest, sites = load_declaration(args.customs_manifest)
    args.company = validate_push(args.push, sites, args.company)
    form_fields = {}
    declaration_totals = None
    if ide_run:
        if Path(manifest["customs_file"]["path"]).resolve() != customs.resolve():
            parser.exit(1, "报关项号引用了其他文件，请重新运行 002。\n")
        form_fields = _batch_form_fields(customs, shipments, batch["mode"])
        declaration_totals = _batch_declaration_totals(customs, manifest)
    if args.fields:
        form_fields = json.loads(args.fields.read_text(encoding="utf-8-sig"))
        if (not isinstance(form_fields, dict)
                or any(not isinstance(value, str) or not value.strip() for value in form_fields.values())
                or {"货件号", "货件名称", "总箱数", "模式"} & form_fields.keys()):
            raise ValueError("表单配置使用字段名和非空字符串。货件身份、模式和箱数取自本批文件。")
    packing_paths = args.packing_list
    if args.packing_archive:
        from lingxing_shipment_browser import extract_lingxing_packing_archive

        folder = _packing_dir(args.amazon_result, workflow)
        extracted = extract_lingxing_packing_archive(args.packing_archive, list(shipments), folder)
        packing_paths = [extracted[fba] for fba in shipments]
    elif cross_border_only and not packing_paths:
        paths = _packing_paths(_packing_dir(args.amazon_result, workflow), shipments)
        missing = [fba for fba, path in paths.items() if not path.is_file()]
        if missing:
            parser.exit(1, f"本票缺少领星装箱单（{'、'.join(missing)}），请先运行 004。\n")
        packing_paths = list(paths.values())
    if packing_paths:
        validate_packing(
            packing_paths, shipments, sites, manifest["totals"],
            require_fba_id=cross_border_only and not args.packing_list,
        )
    print(f"STA {workflow} | {len(shipments)} 票 FBA | {len(sites)} SKU | {manifest['totals']['units']} 件")
    if ide_run:
        print(f"本票 {'、'.join(shipments)}，{manifest['totals']['box_count']} 箱。报关、推送和领星装箱单已核对。")
        if customs.name == "报关草单.xls":
            print(f"本票按 002 生成的报关草单核对项号：{customs}")
        args.apply = True
    if not args.apply:
        print("本地文件校验通过。" if packing_paths else "推送和报关文件校验通过，等待领星装箱单。")
        return
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(str(args.profile.resolve()), channel="chrome", headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        try:
            if not cross_border_only and not packing_paths:
                paths = _packing_paths(_packing_dir(args.amazon_result, workflow), shipments)
                packing_paths = _download_packing_lists(
                    page, workflow, paths, store=args.store, created_on=args.created_on,
                    config_path=args.login_config,
                )
                validate_packing(packing_paths, shipments, sites, manifest["totals"])
            _require_login(
                page, SKU_PAGE, page.get_by_role("button", name=re.compile("批量导入")),
                "kjtong", config_path=args.login_config,
            )
            saved = run_kjtong(
                page, packing_paths, args.push, args.company, shipments, manifest["groups"], sites,
                manifest["totals"], form_fields=form_fields, auto_save=ide_run, declaration_totals=declaration_totals,
            )
            if saved:
                print(f"跨境通已保存并回读核对：{'+'.join(shipments)}")
        except Exception as error:
            print(f"流程停在当前页面。{error}")
            input("核对页面后按 Enter 结束：")
            raise
        else:
            input("按 Enter 关闭流程浏览器：")


if __name__ == "__main__":
    main()
