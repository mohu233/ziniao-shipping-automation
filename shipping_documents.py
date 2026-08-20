"""Generate customs and SKU push workbooks from the validated shipment sheet."""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable

from ziniao_login import (
    _find_shipment_worksheet,
    _normalized_cell_text,
    load_shipment_mode,
    shipment_totals,
)


DOCUMENT_COLUMNS = {
    "weight": (12, "重量(KG)"),
    "material": (13, "材质"),
    "cost": (14, "成本(USD)"),
    "gross_weight": (15, "毛重"),
    "name": (16, "品名"),
    "workmanship": (17, "工艺"),
}

MODE_ALIASES = {
    "1": "air",
    "air": "air",
    "空运": "air",
    "空派": "air",
    "2": "sea",
    "sea": "sea",
    "海运": "sea",
    "海派": "sea",
}


@dataclass(frozen=True)
class DocumentSettings:
    hs_code: str = "6104490000"
    brand: str = "Chevibe"
    enterprise: str = "东莞市鑫丰鼎服饰有限公司"
    source_code: str = "44199"
    source_name: str = "东莞"
    destination: str = "美国"
    currency: str = "美元"


def _decimal(value: Any, field: str, sku: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValueError(f"SKU {sku} 的{field}不是有效数字：{value!r}") from error
    if not result.is_finite() or result < 0:
        raise ValueError(f"SKU {sku} 的{field}必须是非负数：{value!r}")
    return result


def normalize_mode(mode: str) -> str:
    normalized = MODE_ALIASES.get(str(mode).strip().lower())
    if normalized is None:
        raise ValueError(f"未知运输方式：{mode!r}，请使用 air 或 sea")
    return normalized


def load_document_shipment_data(
    workbook_path: str | os.PathLike[str],
    mode: str,
) -> list[dict[str, Any]]:
    """Load packing data plus the product fields required by both exports."""
    from openpyxl import load_workbook

    path = Path(workbook_path)
    mode_key = normalize_mode(mode)
    shipment_data = load_shipment_mode(path, mode_key)
    shipment_by_sku = {item["SKU"]: dict(item) for item in shipment_data}

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        worksheet = _find_shipment_worksheet(workbook)
        wrong_headers = [
            f"{column}={_normalized_cell_text(worksheet.cell(1, column).value)!r}"
            for column, expected in DOCUMENT_COLUMNS.values()
            if _normalized_cell_text(worksheet.cell(1, column).value) != expected
        ]
        if wrong_headers:
            raise ValueError(
                "发货表缺少单据导出字段（L-Q 列）：" + "，".join(wrong_headers)
            )

        found = set()
        for row_number in range(2, worksheet.max_row + 1):
            sku = _normalized_cell_text(worksheet.cell(row_number, 2).value)
            if sku not in shipment_by_sku:
                continue
            item = shipment_by_sku[sku]
            for field, (column, label) in DOCUMENT_COLUMNS.items():
                value = _normalized_cell_text(worksheet.cell(row_number, column).value)
                if not value:
                    raise ValueError(f"第 {row_number} 行 SKU {sku!r} 的{label}不能为空")
                item[field] = value
            _decimal(item["weight"], "净重", sku)
            _decimal(item["gross_weight"], "毛重", sku)
            _decimal(item["cost"], "成本", sku)
            found.add(sku)
    finally:
        workbook.close()

    missing = set(shipment_by_sku) - found
    if missing:
        raise ValueError(f"发货表中未找到 SKU 的单据字段：{sorted(missing)}")
    return [shipment_by_sku[item["SKU"]] for item in shipment_data]


def usd_num_to_chinese(value: Any) -> str:
    """Convert a non-negative USD amount to the uppercase format used by the template."""
    amount = _decimal(value, "金额", "合计").quantize(
        Decimal("0.00"), rounding=ROUND_HALF_UP
    )
    digits = ["零", "壹", "贰", "叁", "肆", "伍", "陆", "柒", "捌", "玖"]
    units = ["", "拾", "佰", "仟", "万", "拾", "佰", "仟", "亿"]
    integer = int(amount)
    if len(str(integer)) > len(units):
        raise ValueError("金额过大，无法转换为中文大写")

    result = ""
    integer_text = str(integer)
    for index, character in enumerate(integer_text):
        number = int(character)
        position = len(integer_text) - index - 1
        if number:
            result += digits[number] + units[position]
        elif result and not result.endswith("零"):
            result += "零"
    result = result.rstrip("零") or "零"

    decimals = int((amount - integer) * 100)
    first, second = divmod(decimals, 10)
    if first or second:
        result += "点"
        if first:
            result += digits[first]
        if second:
            result += digits[second]
    return result + "元整"


def _validate_output_path(template_path: Path, output_path: Path) -> None:
    if not template_path.is_file():
        raise FileNotFoundError(f"模板不存在：{template_path}")
    if template_path.resolve() == output_path.resolve():
        raise ValueError("输出文件不能覆盖原始模板")
    output_path.parent.mkdir(parents=True, exist_ok=True)


def generate_customs_documents(
    shipment_data: list[dict[str, Any]],
    template_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    settings: DocumentSettings | None = None,
) -> dict[str, Any]:
    """Fill the four-sheet legacy XLS customs workbook."""
    import xlrd
    from xlutils.copy import copy
    from xlwt import easyxf

    settings = settings or DocumentSettings()
    source = Path(template_path)
    destination = Path(output_path)
    _validate_output_path(source, destination)
    if not shipment_data:
        raise ValueError("没有可导出的发货数据")

    units, box_count = shipment_totals(shipment_data)
    box_entries = sum(len(item["packing"]) for item in shipment_data)
    if box_entries > 64:
        raise ValueError("箱单模板的明细区最多支持 64 条 SKU/箱号记录")

    source_workbook = xlrd.open_workbook(source, formatting_info=True)
    if source_workbook.nsheets < 4:
        raise ValueError("报关单模板必须至少包含报关单、发票、箱单和合同 4 个工作表")
    customs_capacity = max((source_workbook.sheet_by_index(0).nrows - 19) // 3, 0)
    invoice_capacity = max(73 - 7, 0)
    contract_capacity = max(80 - 17, 0)
    sku_capacity = min(customs_capacity, invoice_capacity, contract_capacity)
    if len(shipment_data) > sku_capacity:
        raise ValueError(
            f"报关模板最多支持 {sku_capacity} 个 SKU，"
            f"本次货件包含 {len(shipment_data)} 个"
        )
    workbook = copy(source_workbook)
    customs_sheet = workbook.get_sheet(0)
    invoice_sheet = workbook.get_sheet(1)
    packing_sheet = workbook.get_sheet(2)
    contract_sheet = workbook.get_sheet(3)
    center_style = easyxf("align: horiz center, vert center;")

    def merge_range(sheet, start_row, end_row, start_col, end_col, text=""):
        sheet.merge(start_row, end_row, start_col, end_col)
        sheet.write(start_row, start_col, text, center_style)

    total_net_weight = Decimal("0")
    total_amount = Decimal("0")
    for index, item in enumerate(shipment_data):
        sku = item["SKU"]
        quantity = int(item["total"])
        unit_weight = _decimal(item["weight"], "净重", sku)
        unit_cost = _decimal(item["cost"], "成本", sku)
        item_weight = (unit_weight * quantity).quantize(
            Decimal("0.000"), rounding=ROUND_HALF_UP
        )
        item_amount = (unit_cost * quantity).quantize(
            Decimal("0.00"), rounding=ROUND_HALF_UP
        )
        total_net_weight += item_weight
        total_amount += item_amount

        first_row = 19 + index * 3
        second_row = first_row + 1
        third_row = first_row + 2
        for row in (first_row, second_row, third_row):
            merge_range(customs_sheet, row, row, 1, 2)
            merge_range(customs_sheet, row, row, 8, 9)
            merge_range(customs_sheet, row, row, 10, 11)
            merge_range(customs_sheet, row, row, 12, 14)
            merge_range(customs_sheet, row, row, 15, 17)
        merge_range(customs_sheet, first_row, first_row, 3, 5)
        merge_range(customs_sheet, second_row, third_row, 3, 5)

        detail = (
            f"1|0|{item['workmanship']}|{item['name']}|女式|"
            f"{item['material']}|{settings.brand}|{sku}"
        )
        customs_sheet.write(first_row, 0, index + 1, center_style)
        customs_sheet.write(first_row, 1, settings.hs_code, center_style)
        customs_sheet.write(first_row, 3, item["name"], center_style)
        customs_sheet.write(second_row, 3, detail, center_style)
        customs_sheet.write(first_row, 6, f"{item_weight} KG", center_style)
        customs_sheet.write(second_row, 6, f"{quantity} 件", center_style)
        customs_sheet.write(third_row, 6, f"{quantity} 件", center_style)
        customs_sheet.write(first_row, 8, str(unit_cost), center_style)
        customs_sheet.write(second_row, 8, str(item_amount), center_style)
        customs_sheet.write(third_row, 8, "USD", center_style)
        customs_sheet.write(first_row, 10, "中国", center_style)
        customs_sheet.write(first_row, 12, settings.destination, center_style)
        customs_sheet.write(first_row, 15, settings.source_name, center_style)
        customs_sheet.write(first_row, 18, "照章征税", center_style)

        invoice_row = 7 + index
        invoice_sheet.write(invoice_row, 2, sku, center_style)
        invoice_sheet.write(invoice_row, 3, f"{quantity}件", center_style)
        invoice_sheet.write(invoice_row, 6, "USD", center_style)
        invoice_sheet.write(invoice_row, 7, float(item_amount), center_style)

        contract_row = 17 + index
        contract_sheet.write(contract_row, 1, sku, center_style)
        contract_sheet.write(contract_row, 3, str(quantity), center_style)
        contract_sheet.write(contract_row, 4, "件", center_style)
        contract_sheet.write(contract_row, 6, "USD", center_style)
        contract_sheet.write(contract_row, 7, float(item_amount), center_style)

    customs_sheet.write(11, 4, str(box_count), center_style)
    customs_sheet.write(11, 5, f"{total_net_weight}KG", center_style)
    customs_sheet.write(
        11, 6, f"{total_net_weight + Decimal(box_count)}KG", center_style
    )
    invoice_sheet.write(73, 2, usd_num_to_chinese(total_amount), center_style)
    invoice_sheet.write(73, 7, float(total_amount), center_style)

    packing_rows: dict[int, list[tuple[str, int]]] = {
        box: [] for box in range(1, box_count + 1)
    }
    for item in shipment_data:
        for box, quantity in item["packing"].items():
            packing_rows[int(box)].append((item["SKU"], int(quantity)))

    packing_row = 9
    total_packed = 0
    for box_number, entries in packing_rows.items():
        if not entries:
            raise ValueError(f"第 {box_number} 箱没有 SKU 明细")
        end_row = packing_row + len(entries) - 1
        merge_range(packing_sheet, packing_row, end_row, 0, 0)
        merge_range(packing_sheet, packing_row, end_row, 2, 2)
        packing_sheet.write(packing_row, 0, box_number, center_style)
        packing_sheet.write(packing_row, 2, 1, center_style)
        for sku, quantity in entries:
            packing_sheet.write(packing_row, 1, sku, center_style)
            packing_sheet.write(packing_row, 3, quantity, center_style)
            total_packed += quantity
            packing_row += 1
    packing_sheet.write(73, 2, box_count, center_style)
    packing_sheet.write(73, 3, total_packed, center_style)
    contract_sheet.write(82, 4, usd_num_to_chinese(total_amount), center_style)
    contract_sheet.write(80, 7, float(total_amount), center_style)

    workbook.save(str(destination))
    return {
        "path": destination,
        "sku_count": len(shipment_data),
        "units": units,
        "box_count": box_count,
        "total_amount": total_amount,
        "net_weight": total_net_weight,
    }


def load_fnsku_index(index_path: str | os.PathLike[str]) -> dict[str, str]:
    """Read and validate the SKU-to-FNSKU index workbook."""
    from openpyxl import load_workbook

    path = Path(index_path)
    if not path.is_file():
        raise FileNotFoundError(f"FNSKU 索引表不存在：{path}")
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        worksheet = workbook.active
        result: dict[str, str] = {}
        for row_number in range(2, worksheet.max_row + 1):
            sku = _normalized_cell_text(worksheet.cell(row_number, 1).value)
            fnsku = _normalized_cell_text(worksheet.cell(row_number, 2).value)
            if not sku and not fnsku:
                continue
            if not sku or not fnsku:
                continue
            if sku in result and result[sku] != fnsku:
                raise ValueError(f"FNSKU 索引表中 SKU {sku!r} 对应多个 FNSKU")
            result[sku] = fnsku
        if not result:
            raise ValueError("FNSKU 索引表中没有有效数据")
        return result
    finally:
        workbook.close()


def generate_push_file(
    shipment_data: list[dict[str, Any]],
    template_path: str | os.PathLike[str],
    index_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    settings: DocumentSettings | None = None,
) -> dict[str, Any]:
    """Fill the cross-border SKU import workbook using the FNSKU index."""
    from openpyxl import load_workbook

    settings = settings or DocumentSettings()
    source = Path(template_path)
    destination = Path(output_path)
    _validate_output_path(source, destination)
    if not shipment_data:
        raise ValueError("没有可导出的发货数据")
    fnsku_by_sku = load_fnsku_index(index_path)
    missing = [item["SKU"] for item in shipment_data if item["SKU"] not in fnsku_by_sku]
    if missing:
        raise ValueError(f"FNSKU 索引表缺少本次货件 SKU：{missing}")

    workbook = load_workbook(source)
    try:
        worksheet = workbook.active
        expected_headers = {
            1: "母SKU",
            2: "电商平台SKU",
            3: "HSCode",
            4: "申报品名",
            6: "申报要素",
            13: "商品条码（FNSKU）",
        }
        wrong_headers = [
            f"{column}={_normalized_cell_text(worksheet.cell(2, column).value)!r}"
            for column, expected in expected_headers.items()
            if _normalized_cell_text(worksheet.cell(2, column).value) != expected
        ]
        if wrong_headers:
            raise ValueError("推送模板第 2 行表头不匹配：" + "，".join(wrong_headers))

        for row in worksheet.iter_rows(min_row=3, max_col=17):
            for cell in row:
                cell.value = None

        for offset, item in enumerate(shipment_data, start=3):
            sku = item["SKU"]
            if "-" not in sku:
                raise ValueError(f"SKU {sku!r} 缺少用于提取母 SKU 的连字符")
            parent_sku = sku.split("-", 1)[0]
            declaration = (
                f"母SKU\n{parent_sku}\n"
                f"电商平台SKU\n{sku}\n"
                f"HSCode\n{settings.hs_code}\n"
                f"申报品名\n{item['name']}\n"
                "成交单位\n007 - 个\n"
                f"境内货源地\n{settings.source_code} - {settings.source_name}\n"
                f"毛重(kg)\n{item['gross_weight']}\n"
                f"净重(kg)\n{item['weight']}\n"
                "申报要素\n"
                f"1|0|{item['workmanship']}|{item['name']}|女式|"
                f"{item['material']}|{settings.brand}|{sku}|||"
            )
            values = [
                parent_sku,
                sku,
                settings.hs_code,
                item["name"],
                "",
                declaration,
                settings.source_code,
                "件",
                float(_decimal(item["gross_weight"], "毛重", sku)),
                float(_decimal(item["weight"], "净重", sku)),
                1,
                "FBA",
                fnsku_by_sku[sku],
                settings.enterprise,
                float(_decimal(item["cost"], "成本", sku)),
                settings.currency,
                settings.destination,
            ]
            for column, value in enumerate(values, start=1):
                worksheet.cell(offset, column).value = value
        workbook.save(destination)
    finally:
        workbook.close()

    return {"path": destination, "sku_count": len(shipment_data)}


def _settings_from_args(args: argparse.Namespace) -> DocumentSettings:
    return DocumentSettings(
        hs_code=args.hs_code,
        brand=args.brand,
        enterprise=args.enterprise,
        source_code=args.source_code,
        source_name=args.source_name,
        destination=args.destination,
        currency=args.currency,
    )


def _add_settings_arguments(parser: argparse.ArgumentParser) -> None:
    defaults = DocumentSettings()
    parser.add_argument("--hs-code", default=defaults.hs_code)
    parser.add_argument("--brand", default=defaults.brand)
    parser.add_argument("--enterprise", default=defaults.enterprise)
    parser.add_argument("--source-code", default=defaults.source_code)
    parser.add_argument("--source-name", default=defaults.source_name)
    parser.add_argument("--destination", default=defaults.destination)
    parser.add_argument("--currency", default=defaults.currency)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="输出报关单或 SKU 推送文件")
    subparsers = parser.add_subparsers(dest="command", required=True)

    customs = subparsers.add_parser("customs", help="输出四联报关 XLS")
    customs.add_argument("--shipment", default=str(Path("发货") / "发货.xlsx"))
    customs.add_argument("--mode", required=True, help="air/sea 或空运/海运")
    customs.add_argument("--template", default=str(Path("报关文件") / "原件.xls"))
    customs.add_argument("--output", default=str(Path("报关文件") / "输出报关单.xls"))
    _add_settings_arguments(customs)

    push = subparsers.add_parser("push", help="输出跨境通 SKU 推送 XLSX")
    push.add_argument("--shipment", default=str(Path("发货") / "发货.xlsx"))
    push.add_argument("--mode", required=True, help="air/sea 或空运/海运")
    push.add_argument("--template", default=str(Path("推送文件") / "原件.xlsx"))
    push.add_argument("--index", default=str(Path("推送文件") / "索引表.xlsx"))
    push.add_argument("--output", default=str(Path("推送文件") / "output.xlsx"))
    _add_settings_arguments(push)
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    shipment_data = load_document_shipment_data(args.shipment, args.mode)
    settings = _settings_from_args(args)
    if args.command == "customs":
        result = generate_customs_documents(
            shipment_data, args.template, args.output, settings
        )
        print(
            f"报关单已生成：{result['path']}（{result['sku_count']} 个 SKU，"
            f"{result['units']} 件，{result['box_count']} 箱）"
        )
    else:
        result = generate_push_file(
            shipment_data, args.template, args.index, args.output, settings
        )
        print(f"推送文件已生成：{result['path']}（{result['sku_count']} 个 SKU）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
