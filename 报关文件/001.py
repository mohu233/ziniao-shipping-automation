"""按发货批次和公共产品索引填写报关、发票、箱单及合同。"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from typing import Any


PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from shipment_product_index import PRODUCT_INDEX_FILE, enrich_shipment_items


TEMPLATE_FILE = Path(__file__).with_name("原件.xls")
OUTPUT_FILE = Path(__file__).with_name("输出报关单.xls")
# 沿用原报关工具中的申报规则。索引不含 HSCode，未知品名要先核实。
CUSTOMS_HS_CODES = {
    "连衣裙": "6104490000",
    "毛衣": "6110300090",
    "吊带": "6110300090",
    "长裤": "6204630000",
    "衬衫": "6206400000",
}


def usd_num_to_chinese(num) -> str:
    """
    外币金额转报关单中文大写（匹配截图样式：66.69 → 陆拾陆点陆玖元整）
    :param num: 数字 int/float/Decimal
    :return: 中文大写字符串
    """
    # 简体大写汉字（陆 对应6，和截图一致）
    digit = ["零", "壹", "贰", "叁", "肆", "伍", "陆", "柒", "捌", "玖"]
    # 整数单位
    unit_int = ["", "拾", "佰", "仟", "万", "拾", "佰", "仟", "亿"]

    # 统一转为Decimal，保留2位小数，四舍五入
    m = Decimal(str(num)).quantize(Decimal("0.00"), rounding=ROUND_HALF_UP)
    # 拆分整数、小数部分
    yuan_part = int(m)
    dec_part = int((m - yuan_part) * 100)
    d1 = dec_part // 10  # 小数点后第一位
    d2 = dec_part % 10   # 小数点后第二位

    # ========== 处理整数部分 ==========
    yuan_str = ""
    yuan_list = list(str(yuan_part))
    length = len(yuan_list)
    for idx, char in enumerate(yuan_list):
        n = int(char)
        pos = length - idx - 1
        if n != 0:
            yuan_str += digit[n] + unit_int[pos]
        else:
            # 连续零只保留一个
            if yuan_str and not yuan_str.endswith("零"):
                yuan_str += "零"
    # 清除末尾多余的零
    if yuan_str.endswith("零"):
        yuan_str = yuan_str[:-1]
    # 金额为0时补零
    if not yuan_str:
        yuan_str = "零"

    # ========== 处理小数部分 ==========
    dec_str = ""
    if d1 != 0 or d2 != 0:
        dec_str += "点"
        if d1 != 0:
            dec_str += digit[d1]
        if d2 != 0:
            dec_str += digit[d2]

    # 拼接最终格式 + 强制末尾「元整」
    full_text = yuan_str + dec_str + "元整"
    return full_text


def _style_of(sku_code: str) -> str:
    """保留货号内部的横杠，兼容颜色紧接货号的 SKU。"""
    sku = str(sku_code).strip()
    style = re.match(
        r"(?:[0-9]+-[0-9]+|[A-Za-z]+-[A-Za-z]?[0-9]+|"
        r"[A-Za-z]+[0-9]+[A-Z]{1,2}(?=-)|[A-Za-z]+[0-9]+)",
        sku,
    )
    return style.group() if style else sku.split("-", 1)[0]


def merge_by_parent_sku(shipment_data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """每个母 SKU 对应一个项号，按首次出现的顺序汇总数量和重量。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in shipment_data:
        parent_sku = _style_of(item["SKU"])
        if not parent_sku:
            raise ValueError(f"无法从 SKU {item['SKU']!r} 提取母 SKU")
        groups.setdefault(parent_sku.casefold(), []).append(item)

    merged: list[dict[str, Any]] = []
    conflicts = []
    for items in groups.values():
        first = items[0]
        parent_sku = _style_of(first["SKU"])
        prices = {Decimal(str(item["cost"])) for item in items}
        if len(prices) > 1:
            details = "、".join(f"{item['SKU']}={item['cost']}" for item in items)
            conflicts.append(f"{parent_sku} 单价不一致（USD）：{details}")
        for field, label in (("name", "品名"), ("material", "材质"), ("workmanship", "工艺")):
            values = dict.fromkeys(item[field] for item in items)
            if len(values) > 1:
                conflicts.append(f"{parent_sku} 的{label}不一致：{'、'.join(values)}")
        total_qty = sum(int(item["total"]) for item in items)
        total_weight = sum(
            (Decimal(item["weight"]) * int(item["total"]) for item in items),
            Decimal("0"),
        )
        total_gross = sum(
            (Decimal(item["weight_m"]) * int(item["total"]) for item in items),
            Decimal("0"),
        )
        merged.append({
            **first,
            "total": total_qty,
            "total_weight": total_weight,
            "total_gross": total_gross,
            "style": parent_sku,
            "skus": tuple(item["SKU"] for item in items),
        })
    if conflicts:
        raise ValueError("同母 SKU 必须合为一项，请核对索引表后重跑 002：\n" + "\n".join(conflicts))
    return merged


def _customs_declaration_detail(group: dict[str, Any]) -> str:
    """The declaration text used for a group in the existing XLS template."""
    name = group["name"]
    if name == "毛衣":
        product_detail = "女式|非背心"
    elif name == "吊带":
        product_detail = "女式|背心"
    else:
        product_detail = f"{name}|女式"
    return (
        f"1|0|{group['workmanship']}|{product_detail}|"
        f"{group['material']}|Chevibe|{group['style']}"
    )


def _load_customs_items(shipment_data: list[dict[str, Any]], index_path: str | Path) -> list[dict[str, Any]]:
    if not shipment_data:
        raise ValueError("本次发货批次没有可生成报关资料的 SKU")
    items = enrich_shipment_items(shipment_data, index_path=index_path)
    placeholders = {"-", "--", "—", "无", "未知", "待补", "待确认", "暂无", "n/a", "na", "none"}
    incomplete = []
    for item in items:
        missing = [
            label for field, label in (("name", "品名"), ("material", "材质"), ("workmanship", "工艺"))
            if item[field].casefold() in placeholders
        ]
        if missing:
            incomplete.append(f"{item['SKU']} 缺少有效的{'、'.join(missing)}")
    if incomplete:
        raise ValueError("以下 SKU 的申报要素待补：\n" + "\n".join(incomplete))
    unknown = [f"{item['SKU']}：{item['name']}" for item in items if item['name'] not in CUSTOMS_HS_CODES]
    if unknown:
        raise ValueError("未配置以下 SKU 的品名对应报关编码，请先核实：" + "；".join(unknown))
    return items


def generate_customs_documents(
    shipment_data: list[dict[str, Any]],
    template_path: str | Path = TEMPLATE_FILE,
    output_path: str | Path = OUTPUT_FILE,
    *,
    index_path: str | Path = PRODUCT_INDEX_FILE,
    contract_number: str | None = None,
) -> dict[str, Any]:
    """生成报关工作簿并返回确切 SKU 到申报序号的映射。"""
    import xlrd
    from xlutils.filter import XLRDReader, XLWTWriter, process
    from xlwt import easyxf

    from ziniao_login import shipment_totals

    src = Path(template_path)
    dest = Path(output_path)
    if dest.suffix.lower() != ".xls":
        raise ValueError("报关文件输出路径必须使用 .xls 扩展名")
    if src.resolve() == dest.resolve():
        raise ValueError("报关文件输出路径不能覆盖原件模板")

    items = _load_customs_items(shipment_data, index_path)
    units, boxes = shipment_totals(items)
    merged_groups = merge_by_parent_sku(items)

    rb = xlrd.open_workbook(str(src), formatting_info=True)
    if rb.sheet_names()[:4] != ["报关单", "发票", "箱单", "合同"]:
        raise ValueError("报关模板的前四张工作表应依次为：报关单、发票、箱单、合同")
    writer = XLWTWriter()
    process(XLRDReader(rb, src.name), writer)
    wb = writer.output[0][1]
    ws = wb.get_sheet(0)
    ws_1 = wb.get_sheet(1)
    ws_2 = wb.get_sheet(2)
    ws_3 = wb.get_sheet(3)
    center_style = easyxf("align: horiz center, vert center;")
    if contract_number is not None:
        for sheet_index, row, column in ((0, 9, 0), (3, 5, 6)):
            style = writer.style_list[rb.sheet_by_index(sheet_index).cell_xf_index(row, column)]
            wb.get_sheet(sheet_index).write(row, column, contract_number, style)

    def merge_range(sheet, start_row, end_row, start_col, end_col):
        sheet.merge(start_row, end_row, start_col, end_col)
        sheet.write(start_row, start_col, "", center_style)

    start_excel_row = 19  # A20 对应行索引19
    serial_num = 1        # 申报序号 递增

    weight_all = 0
    weight_all_all = 0
    for sku_item in merged_groups:

        # 当前组三行索引：A20、A21、A22 对应 19,20,21
        r0 = start_excel_row
        r1 = start_excel_row + 1
        r2 = start_excel_row + 2

        # 提取当前母 SKU 的合并数据。
        total_qty = int(sku_item["total"])
        name = sku_item["name"]
        # 改用Decimal精确运算，杜绝浮点误差
        unit_cost = Decimal(sku_item["cost"])

        # 精确计算，重量保留3位小数，金额保留2位四舍五入
        total_weight = Decimal(sku_item["total_weight"]).quantize(Decimal("0.000"), rounding=ROUND_HALF_UP)
        total_weight_all = Decimal(sku_item["total_gross"]).quantize(Decimal("0.000"), rounding=ROUND_HALF_UP)
        total_cost = (unit_cost * total_qty).quantize(Decimal("0.00"), rounding=ROUND_HALF_UP)
        weight_all += total_weight
        weight_all_all += total_weight_all
        # -------------------------- 批量合并当前组所有区域 --------------------------
        # B-C 合并
        merge_range(ws, r0, r0, 1, 2)  # 20B-20C
        merge_range(ws, r1, r1, 1, 2)  # 21B-21C
        merge_range(ws, r2, r2, 1, 2)  # 22B-22C
        # D-F 合并
        merge_range(ws, r0, r0, 3, 5)  # 20D-20F
        merge_range(ws, r1, r2, 3, 5)  # 21D-22F 跨两行
        # I-J 合并
        merge_range(ws, r0, r0, 8, 9)  # 20I-20J
        merge_range(ws, r1, r1, 8, 9)  # 21I-21J
        merge_range(ws, r2, r2, 8, 9)  # 22I-22J
        # K-L 合并
        merge_range(ws, r0, r0, 10, 11)# 20K-20L
        merge_range(ws, r1, r1, 10, 11)# 21K-21L
        merge_range(ws, r2, r2, 10, 11)# 22K-22L
        # M-O 合并
        merge_range(ws, r0, r0, 12, 14)# 20M-20O
        merge_range(ws, r1, r1, 12, 14)# 21M-21O
        merge_range(ws, r2, r2, 12, 14)# 22M-22O
        # P-R 合并
        merge_range(ws, r0, r0, 15, 17)# 20P-20R
        merge_range(ws, r1, r1, 15, 17)# 21P-21R
        merge_range(ws, r2, r2, 15, 17)# 22P-22R

        # -------------------------- 单元格填充数据 --------------------------
        # 20A：申报序号（递增）
        ws.write(r0, 0, serial_num, center_style)
        ws.write(r0, 1, CUSTOMS_HS_CODES[name], center_style)
        ws.write(r0, 3, name, center_style)

        ws.write(r1, 3, _customs_declaration_detail(sku_item), center_style)

        # G列：重量、数量 G=6
        ws.write(r0, 6, f"{total_weight} KG", center_style)  # 20G 总重
        ws.write(r1, 6, f"{total_qty} 件", center_style)     # 21G 总件数
        ws.write(r2, 6, f"{total_qty} 件", center_style)  # 22G 总件数

        # I-J列：单价、总价、币种 I=8
        ws.write(r0, 8, f"{unit_cost}", center_style)        # 20I 单价USD
        ws.write(r1, 8, f"{total_cost}", center_style)       # 21I 总价
        ws.write(r2, 8, "USD", center_style)                # 22I 币种

        # K-L 原产国 中国 K=10
        ws.write(r0, 10, "中国", center_style)
        # M-O 目的国 美国 M=12
        ws.write(r0, 12, "美国", center_style)
        # P-R 出口城市 东莞 P=15
        ws.write(r0, 15, "东莞", center_style)
        # S列：照章征税 S=18
        ws.write(r0, 18, "照章征税", center_style)

        # 序号+1，下一组往下挪3行
        serial_num += 1
        start_excel_row += 3
    #
    ws.write(11, 4, str(boxes), center_style)
    ws.write(11, 5, str(weight_all_all)+"KG", center_style)
    ws.write(11, 6, str(weight_all)+"KG", center_style)
    # 报关单完成，
    # 发票单开始
    # ws_1
    # 从8C 开始
    NUM_ALL = 0
    start_excel_row = 7  # 发票明细从第8行开始
    for sku_item in merged_groups:
        unit_cost = Decimal(sku_item["cost"])
        total_qty = int(sku_item["total"])
        total_cost = (unit_cost * total_qty).quantize(Decimal("0.00"), rounding=ROUND_HALF_UP)
        NUM_ALL += total_cost
        ws_1.write(start_excel_row, 2, sku_item["style"], center_style)
        ws_1.write(start_excel_row, 3, str(total_qty) + "件", center_style)
        ws_1.write(start_excel_row, 6, "USD", center_style)
        ws_1.write(start_excel_row, 7, total_cost, center_style)
        start_excel_row += 1
    NUM_ALL_MAX = usd_num_to_chinese(NUM_ALL)
    ws_1.write(93, 2, NUM_ALL_MAX, center_style)
    ws_1.write(93, 7, NUM_ALL, center_style)


    # 整理箱单（草单格式：每个合并分组一行）
    # 表格列：A=箱号/序号、B=货物名称及规格、C=箱数Pkg、D=数量、F=毛重、G=净重
    start_row = 9            # 箱单明细从第10行开始（行索引9）
    BOX_NUM = int(boxes)     # 总箱数
    NUM_ALL = 0              # 总件数
    for idx, group in enumerate(merged_groups, start=1):
        name_text = group["name"]
        qty = int(group["total"])
        gross = Decimal(group["total_gross"]).quantize(Decimal("0.000"), rounding=ROUND_HALF_UP)
        net = Decimal(group["total_weight"]).quantize(Decimal("0.000"), rounding=ROUND_HALF_UP)
        ws_2.write(start_row, 0, idx, center_style)        # A 箱号/序号
        ws_2.write(start_row, 1, name_text, center_style)  # B 品名
        ws_2.write(start_row, 3, qty, center_style)        # D 数量
        ws_2.write(start_row, 5, gross, center_style)      # F 毛重
        ws_2.write(start_row, 6, net, center_style)        # G 净重
        NUM_ALL += qty
        start_row += 1

    # 合计行：填写原件模板预置的合计行（箱单第94行，行索引93），与草单结构一致
    # 草单中合计固定落在模板的总计行上（C=箱数、D=数量，F毛重/G净重留空）
    TOTAL_ROW_INDEX = 93  # 原件.xls 箱单模板的合计行索引（第94行）
    ws_2.write(TOTAL_ROW_INDEX, 0, "合计", center_style)
    ws_2.write(TOTAL_ROW_INDEX, 2, BOX_NUM, center_style)
    ws_2.write(TOTAL_ROW_INDEX, 3, NUM_ALL, center_style)

    # 最后一页，合同
    NUM_ALL = 0
    start_excel_row = 17  # 合同明细从第18行开始
    for sku_item in merged_groups:
        unit_cost = Decimal(sku_item["cost"])
        total_qty = int(sku_item["total"])
        total_cost = (unit_cost * total_qty).quantize(Decimal("0.00"), rounding=ROUND_HALF_UP)
        NUM_ALL += total_cost
        ws_3.write(start_excel_row, 1, sku_item["style"], center_style)
        ws_3.write(start_excel_row, 3, str(total_qty), center_style)
        ws_3.write(start_excel_row, 4, "件", center_style)
        ws_3.write(start_excel_row, 6, "USD", center_style)
        ws_3.write(start_excel_row, 7, total_cost, center_style)
        # print(start_excel_row)
        start_excel_row += 1

    NUM_ALL_MAX = usd_num_to_chinese(NUM_ALL)
    ws_3.write(102, 4, NUM_ALL_MAX, center_style)
    ws_3.write(100, 7, NUM_ALL, center_style)

    dest.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=dest.parent, suffix=".xls", delete=False) as temp:
        temporary_path = Path(temp.name)
    try:
        wb.save(str(temporary_path))
        temporary_path.replace(dest)
    finally:
        temporary_path.unlink(missing_ok=True)
    return {
        "path": dest,
        "sku_count": len(items),
        "units": units,
        "box_count": boxes,
        "declaration_count": len(merged_groups),
        "sku_declaration_serial": {
            sku: serial
            for serial, group in enumerate(merged_groups, 1)
            for sku in group["skus"]
        },
    }


def _positive_decimal(value: Any, location: str) -> Decimal:
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"{location} 应为正数，实际为 {value!r}") from None
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{location} 应为正数，实际为 {value!r}")
    return number


def _positive_integer(value: Any, location: str) -> int:
    number = _positive_decimal(value, location)
    if number != number.to_integral_value():
        raise ValueError(f"{location} 应为正整数，实际为 {value!r}")
    return int(number)


def _declaration_key(name: str, code: str, detail: str, unit_price: Decimal) -> tuple:
    # Spacing around separators does not change a declaration element. Keep
    # material punctuation, workmanship, manufacturer and mother code exact.
    return name, code, tuple(value.strip() for value in detail.split("|")), unit_price


def build_customs_declaration_manifest(
    shipment_data: list[dict[str, Any]],
    customs_path: str | Path,
    *,
    index_path: str | Path = PRODUCT_INDEX_FILE,
    contract_number: str | None = None,
) -> dict[str, Any]:
    """Match exact SKU quantities to existing XLS declaration serials without changing the XLS."""
    import xlrd

    items_by_sku = {}
    used_boxes = set()
    for item in _load_customs_items(shipment_data, index_path):
        sku = item["SKU"]
        if sku in items_by_sku:
            raise ValueError(f"发货批次包含重复 SKU：{sku}")
        total = _positive_integer(item.get("total"), f"SKU {sku} 总数")
        packing = {}
        for raw_box, raw_qty in item.get("packing", {}).items():
            box = _positive_integer(raw_box, f"SKU {sku} 箱号")
            if str(box) in packing:
                raise ValueError(f"SKU {sku} 箱号重复：{box}")
            packing[str(box)] = _positive_integer(raw_qty, f"SKU {sku} 的第 {box} 箱数量")
            used_boxes.add(box)
        if sum(packing.values()) != total:
            raise ValueError(f"SKU {sku} 装箱合计 {sum(packing.values())} 与总数 {total} 不一致")
        items_by_sku[sku] = {**item, "total": total, "packing": packing}
    box_count = len(used_boxes)
    if used_boxes != set(range(1, box_count + 1)):
        raise ValueError(f"发货批次箱号必须从 1 连续编号，实际箱号：{sorted(used_boxes)}")

    expected = {}
    for group in merge_by_parent_sku(list(items_by_sku.values())):
        group["hs_code"] = CUSTOMS_HS_CODES[group["name"]]
        group["detail"] = _customs_declaration_detail(group)
        key = _declaration_key(group["name"], group["hs_code"], group["detail"], Decimal(group["cost"]))
        if key in expected:
            raise ValueError(f"母 SKU {group['style']} 的多个发货分组具有相同申报字段，无法唯一对应项号")
        expected[key] = group

    path = Path(customs_path).resolve()
    data = path.read_bytes()
    try:
        workbook = xlrd.open_workbook(file_contents=data)
    except xlrd.XLRDError as error:
        raise ValueError(f"无法读取报关 XLS：{path}（{error}）") from error
    if "报关单" not in workbook.sheet_names():
        raise ValueError(f"没有找到“报关单”工作表：{path}")
    sheet = workbook.sheet_by_name("报关单")

    def cell(row, column):
        if row >= sheet.nrows or column >= sheet.ncols:
            return ""
        return str(sheet.cell_value(row, column)).strip()

    if (cell(18, 0), cell(18, 1), cell(18, 3)) != ("项号", "商品编号", "商品名称及规格型号"):
        raise ValueError(f"报关单未使用现有的三行一项模板：{path}")
    if contract_number is not None:
        if cell(9, 0) != contract_number or "合同" not in workbook.sheet_names():
            raise ValueError(f"报关单合同号码与本票 FBA 号 {contract_number} 不一致")
        contract = workbook.sheet_by_name("合同")
        if (contract.nrows <= 5 or contract.ncols <= 6
                or str(contract.cell_value(5, 6)).strip() != contract_number):
            raise ValueError(f"合同页的合同号码与本票 FBA 号 {contract_number} 不一致")
    declared_boxes = _positive_integer(cell(11, 4), "报关单 E12 箱数")
    if declared_boxes != box_count:
        raise ValueError(f"报关单箱数 {declared_boxes} 与发货批次箱数 {box_count} 不一致")

    result_groups = []
    serials = set()
    for row in range(19, sheet.nrows, 3):
        if not any(cell(r, col) for r in range(row, row + 3) for col in (0, 1, 3, 6, 8)):
            continue
        serial = _positive_integer(cell(row, 0), f"报关单 A{row + 1} 项号")
        if serial in serials:
            raise ValueError(f"报关单项号重复：{serial}")
        serials.add(serial)
        label = f"报关单第 {serial} 项（第 {row + 1} 行）"
        name = cell(row, 3)
        code = cell(row, 1)
        # xlrd exposes numeric cells as floats, even when the XLS displays an integer.
        code_match = re.fullmatch(r"([0-9]{10})(?:\.0+)?", code)
        if not code_match:
            raise ValueError(f"{label} 缺少有效的 10 位商品编号：{code!r}")
        code = code_match.group(1)
        detail = cell(row + 1, 3)
        parent = detail.rsplit("|", 1)[-1].strip()
        price = _positive_decimal(cell(row, 8), f"{label} 单价")
        key = _declaration_key(name, code, detail, price)
        group = expected.pop(key, None)
        if group is None:
            raise ValueError(
                f"{label} 的货号 {parent!r}、品名、商品编号、申报要素及单价没有唯一对应的发货分组，"
                "请核对是否使用了同一批次和最新报关单"
            )

        quantity_cells = [cell(row + 1, 6), cell(row + 2, 6)]
        quantities = [
            _positive_integer(value.removesuffix("件"), f"{label} 数量")
            for value in quantity_cells
            if value.endswith("件")
        ]
        if quantities != [group["total"], group["total"]]:
            raise ValueError(f"{label} 数量 {quantity_cells} 与发货分组 {group['total']} 件不一致")
        if cell(row + 2, 8) != "USD":
            raise ValueError(f"{label} 报关币制不是 USD：{cell(row + 2, 8)!r}")
        amount = _positive_decimal(cell(row + 1, 8), f"{label} 总价")
        expected_amount = (price * group["total"]).quantize(Decimal("0.00"), rounding=ROUND_HALF_UP)
        if amount != expected_amount:
            raise ValueError(f"{label} 总金额 {amount} USD 与发货分组 {expected_amount} USD 不一致")

        result_groups.append({
            "serial": serial,
            "mother_sku": group["style"],
            "product_name": name,
            "hs_code": code,
            "material": group["material"],
            "workmanship": group["workmanship"],
            "unit_price_usd": format(price, "f"),
            "total_units": group["total"],
            "items": [
                {
                    "sku": sku,
                    "asin": items_by_sku[sku]["ASIN"],
                    "fnsku": items_by_sku[sku]["FNSKU"],
                    "units": items_by_sku[sku]["total"],
                    "packing": items_by_sku[sku]["packing"],
                }
                for sku in group["skus"]
            ],
        })
    if expected:
        missing = "、".join(f"{group['style']}（{group['total']} 件，{group['cost']} USD）" for group in expected.values())
        raise ValueError(f"报关单缺少本发货批次的分组：{missing}")

    matched_skus = [item["sku"] for group in result_groups for item in group["items"]]
    if len(matched_skus) != len(items_by_sku) or set(matched_skus) != set(items_by_sku):
        raise ValueError("报关分组未完整对应本批全部子 SKU")
    total_units = sum(item["total"] for item in items_by_sku.values())
    if sum(group["total_units"] for group in result_groups) != total_units:
        raise ValueError("报关各项合计与发货批次总件数不一致")
    return {
        "schema_version": 1,
        "customs_file": {"path": str(path), "sha256": hashlib.sha256(data).hexdigest()},
        "totals": {
            "sku_count": len(items_by_sku),
            "units": total_units,
            "box_count": box_count,
            "group_count": len(result_groups),
        },
        "groups": result_groups,
    }


def write_customs_declaration_manifest(manifest: dict[str, Any], output_path: str | Path) -> Path:
    """Atomically replace the manifest only after the entire batch is verified."""
    output = Path(output_path).resolve()
    if output.suffix.lower() != ".json":
        raise ValueError("项号对照文件须使用 .json 扩展名")
    output.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=output.parent, suffix=".tmp", delete=False) as temp:
            temp_path = Path(temp.name)
            json.dump(manifest, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
        os.replace(temp_path, output)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return output


def main(argv: list[str] | None = None) -> int:
    from shipment_ide import no_arguments
    from ziniao_login import SHIPMENT_WORKBOOK_FILE, choose_shipment_from_workbook

    parser = argparse.ArgumentParser(description="从发货批次和公共索引生成 XLS 报关资料")
    parser.add_argument("--shipment", "--workbook", type=Path, default=SHIPMENT_WORKBOOK_FILE, help="发货工作簿")
    parser.add_argument("--mode", choices=("air", "sea"), help="空运或海运，省略时在命令行选择")
    parser.add_argument("--index", type=Path, default=PRODUCT_INDEX_FILE, help="公共 SKU 产品索引")
    parser.add_argument("--template", type=Path, default=TEMPLATE_FILE, help="原件 XLS 模板")
    parser.add_argument("--output", type=Path, default=OUTPUT_FILE, help="输出 XLS 文件")
    parser.add_argument("--verify-customs", type=Path, help="核对已经确认的报关 XLS 并保留其原始项号")
    parser.add_argument("--manifest-output", type=Path, help="将通过核对的完整 SKU 和项号导出成 JSON")
    args = parser.parse_args(argv)
    ide_run = no_arguments(argv)
    if bool(args.verify_customs) != bool(args.manifest_output):
        parser.error("--verify-customs 与 --manifest-output 须同时指定")
    contract_number = None
    try:
        if ide_run:
            from shipment_handoff import read_amazon_results
            from shipment_ide import batch_folder, current_batch

            batch = current_batch()
            if not batch["result"] or not Path(batch["result"]).is_file():
                raise ValueError("请等 001 输出本票 FBA 号，再运行 002。")
            _, shipments = read_amazon_results(batch["result"])
            contract_number = "+".join(shipments)
            folder = batch_folder(batch)
            args.shipment, args.mode = Path(batch["workbook"]), batch["mode"]
            args.output = folder / "报关草单.xls"
            confirmed = folder / "正式报关单.xls"
            if confirmed.is_file():
                args.verify_customs, args.manifest_output = confirmed, folder / "报关项号.json"
            else:
                args.manifest_output = folder / "草单项号.json"
            print(f"本票 {contract_number}")
        label, items = choose_shipment_from_workbook(args.shipment, mode=args.mode)
        if not args.verify_customs:
            result = generate_customs_documents(
                items, args.template, args.output, index_path=args.index, contract_number=contract_number,
            )
            print(
                f"{label}报关草单已生成：{result['sku_count']} 个 SKU、{result['units']} 件、"
                f"{result['box_count']} 箱。\n{result['path'].resolve()}"
            )
        if args.manifest_output:
            manifest = build_customs_declaration_manifest(
                items, args.verify_customs or args.output, index_path=args.index, contract_number=contract_number,
            )
            output_path = write_customs_declaration_manifest(manifest, args.manifest_output)
            totals = manifest["totals"]
            print(f"已核对 {totals['sku_count']} 个 SKU、{totals['units']} 件、{totals['group_count']} 个报关项号。")
            print(f"项号对照：{output_path}")
    except (OSError, RuntimeError, ValueError) as error:
        print(f"报关文件生成失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
