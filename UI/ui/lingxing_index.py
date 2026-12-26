"""Preview the customs index and sync listing identifiers from Lingxing web inventory."""

import argparse
from collections import defaultdict
from datetime import datetime
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook


class IndexProblem(ValueError):
    """A safe error message for the workbench."""


def cell_text(value):
    return "" if value is None else str(value).strip()


def fetch_listings(root):
    # The Qt runner extracts the browser helper next to this script.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from lingxing_web_inventory import WebInventoryError, fetch_web_listings

    try:
        return fetch_web_listings(root)
    except WebInventoryError as error:
        raise IndexProblem(str(error)) from None


def index_rows(sheet, headers):
    first_row = tuple(cell_text(cell.value) for cell in sheet[1])
    missing = [header for header in headers if first_row.count(header) != 1]
    if missing:
        raise IndexProblem("索引表列缺失或重复：" + "、".join(missing))
    positions = {header: first_row.index(header) for header in headers}
    found = {}
    for number, row in enumerate(sheet.iter_rows(min_row=2), start=2):
        cells = tuple(row[column] for column in positions.values())
        sku = cell_text(cells[0].value)
        if not sku:
            if any(cell_text(cell.value) for cell in cells):
                raise IndexProblem(f"索引表第 {number} 行有数据但缺少 SKU。")
            continue
        if sku in found:
            raise IndexProblem(f"索引表 SKU 重复：{sku}（第 {found[sku][0].row}、{number} 行）。")
        found[sku] = cells
    return positions, found


def group_catalog(listings):
    by_alias = defaultdict(set)
    primary_aliases = defaultdict(set)
    primary_case = defaultdict(set)
    for record in listings:
        local_sku = cell_text(record.get("local_sku"))
        seller_sku = cell_text(record.get("seller_sku"))
        primary = local_sku or seller_sku
        pair = (cell_text(record.get("asin")), cell_text(record.get("fnsku")))
        if not primary or not all(pair):
            continue
        aliases = {local_sku, seller_sku} - {""}
        primary_aliases[primary].update(aliases)
        primary_case[primary.casefold()].add(primary)
        for alias in aliases:
            by_alias[alias].add(pair)
    return by_alias, primary_aliases, primary_case


def merge_listings(sheet, positions, found, listings):
    by_alias, primary_aliases, primary_case = group_catalog(listings)
    existing_fold = {sku.casefold() for sku in found}
    warnings = []
    updated = added = 0
    for sku, cells in found.items():
        choices = by_alias.get(sku)
        if not choices:
            continue
        if len(choices) > 1:
            warnings.append(f"{sku} 在领星有多个 ASIN/FNSKU 组合，保留原值。")
            continue
        asin, fnsku = next(iter(choices))
        if any(cell.data_type == "f" for cell in cells[1:3]):
            warnings.append(f"{sku} 的 ASIN/FNSKU 包含公式，保留原公式。")
            continue
        if (cell_text(cells[1].value), cell_text(cells[2].value)) != (asin, fnsku):
            for cell, value in zip(cells[1:3], (asin, fnsku)):
                cell.value = value
                cell.data_type = "s"
            updated += 1
    for sku, aliases in primary_aliases.items():
        if any(alias in found for alias in aliases):
            continue
        if any(alias.casefold() in existing_fold for alias in aliases) or len(primary_case[sku.casefold()]) > 1:
            warnings.append(f"{sku} 存在大小写相近的 SKU，请核对后再添加。")
            continue
        choices = by_alias[sku]
        if len(choices) > 1:
            warnings.append(f"{sku} 在领星有多个 ASIN/FNSKU 组合，暂未添加。")
            continue
        values = [""] * (max(positions.values()) + 1)
        asin, fnsku = next(iter(choices))
        for header, value in (("SKU", sku), ("ASIN", asin), ("FNSKU", fnsku)):
            values[positions[header]] = value
        sheet.append(values)
        for header in ("SKU", "ASIN", "FNSKU"):
            sheet.cell(sheet.max_row, positions[header] + 1).data_type = "s"
        existing_fold.add(sku.casefold())
        added += 1
    if added:
        warnings.append(f"新增 {added} 条商品，请在报关前补齐重量、品名、材质、成本和工艺等申报资料。")
    return updated, added, warnings


def save_index(workbook, path, original):
    with NamedTemporaryFile(dir=path.parent, prefix=".index-", suffix=".xlsx", delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        workbook.save(staged)
        before = path.read_bytes() if path.is_file() else None
        if before != original:
            raise IndexProblem("索引表在更新期间已被修改，请关闭编辑窗口后重新更新。")
        backup = None
        if original is not None:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            with NamedTemporaryFile(
                dir=path.parent, prefix=f"{path.stem}.更新前-{stamp}-", suffix=".xlsx", delete=False,
            ) as file:
                file.write(original)
                backup = Path(file.name)
        os.replace(staged, path)
        return str(backup) if backup is not None else ""
    finally:
        staged.unlink(missing_ok=True)


def execute(action, request):
    if not isinstance(request, dict):
        raise IndexProblem("索引请求格式无效。")
    root_value, path_value = request.get("root"), request.get("index")
    if not isinstance(root_value, str) or not root_value.strip() or not Path(root_value).is_dir():
        raise IndexProblem("请先在工作环境中选择有效的业务目录。")
    if not isinstance(path_value, str) or not path_value.strip():
        raise IndexProblem("请指定产品索引表。")
    root, path = Path(root_value).resolve(), Path(path_value).resolve()
    if path.suffix.lower() != ".xlsx" or path.name.startswith("~$") or not path.parent.is_dir() or path.is_dir():
        raise IndexProblem("请指定有效的索引表 .xlsx 文件。")
    sys.path.insert(0, str(root))
    from shipment_product_index import INDEX_HEADERS

    headers = list(INDEX_HEADERS)
    original = path.read_bytes() if path.is_file() else None
    if original is None:
        if action == "preview":
            raise IndexProblem("索引表还未建立。请选取已有索引表或从领星更新。")
        workbook = Workbook()
        workbook.active.title = "索引表"
        workbook.active.append(headers)
    else:
        workbook = load_workbook(BytesIO(original), data_only=action == "preview")
    try:
        sheet = workbook["索引表"] if "索引表" in workbook else workbook.active
        positions, found = index_rows(sheet, headers)
        updated = added = 0
        warnings = []
        backup = ""
        if action == "refresh":
            updated, added, warnings = merge_listings(sheet, positions, found, fetch_listings(root))
            if updated or added:
                # Validate the generated rows before saving the new file.
                _, found = index_rows(sheet, headers)
                backup = save_index(workbook, path, original)
            elif not warnings:
                warnings.append("领星未返回需要更新的商品，索引保持原样。")
        rows = [[cell_text(cell.value) for cell in cells] for cells in found.values()]
    finally:
        workbook.close()
    return {
        "ok": True, "headers": headers, "rows": rows, "row_count": len(rows),
        "updated": updated, "added": added, "warnings": warnings, "backup": backup,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "refresh"))
    parser.add_argument("--request", required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read() if args.request == "-" else Path(args.request).read_bytes()
        result = execute(args.action, json.loads(raw.decode("utf-8-sig")))
    except IndexProblem as error:
        result = {"ok": False, "error": str(error)}
    except (json.JSONDecodeError, UnicodeError, BadZipFile):
        result = {"ok": False, "error": "索引请求或 Excel 文件格式无效。"}
    except PermissionError:
        result = {"ok": False, "error": "索引表可能正在编辑或没有写入权限，请关闭后重试。"}
    except ImportError:
        result = {"ok": False, "error": "请在工作环境中检查 Python 和索引更新依赖。"}
    except (OSError, ValueError):
        result = {"ok": False, "error": "索引处理失败，请检查 Excel 文件和领星配置。"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
