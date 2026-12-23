"""Read shipment declaration data from the shared product index."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from openpyxl import load_workbook


PRODUCT_INDEX_FILE = Path(__file__).resolve().parent / "索引表.xlsx"
# Existing invoice and customs mapping. The separate SKU upload list has its own HSCode column.
CUSTOMS_HS_CODES = {
    "连衣裙": "6104490000",
    "毛衣": "6110300090",
    "吊带": "6110300090",
    "长裤": "6204630000",
    "衬衫": "6206400000",
}
DECLARATION_PLACEHOLDERS = {"-", "--", "—", "无", "未知", "待补", "待确认", "暂无", "n/a", "na", "none"}
# The SKU upload form has its own HSCode column and a separate declaration text field.
DECLARATION_RULES = {
    "连衣裙": ("6104430000", "6104490000", ("{name}", "女式")),
    "毛衣": ("6110300090", "6110300090", ("女式", "非背心")),
    "吊带": ("6110300090", "6110300090", ("女式", "背心")),
    "长裤": ("6204630000", "6204599000", ("{name}", "女式")),
    "衬衫": ("6206400000", "6204599000", ("{name}", "女式")),
}
INDEX_HEADERS = {
    "SKU": "SKU",
    "ASIN": "ASIN",
    "FNSKU": "FNSKU",
    "重量(KG)": "weight",
    "材质": "material",
    "成本(USD)": "cost",
    "毛重": "weight_m",
    "品名": "name",
    "工艺": "workmanship",
}


def _cell_text(value):
    return "" if value is None else str(value).strip()


def style_of_sku(sku_code: str) -> str:
    """保留货号内部的横杠，兼容颜色紧接货号的 SKU。"""
    sku = str(sku_code).strip()
    style = re.match(
        r"(?:[0-9]+-[0-9]+|[A-Za-z]+-[A-Za-z]?[0-9]+|"
        r"[A-Za-z]+[0-9]+[A-Z]{1,2}(?=-)|[A-Za-z]+[0-9]+)",
        sku,
    )
    return style.group() if style else sku.split("-", 1)[0]


def load_product_index(path=PRODUCT_INDEX_FILE):
    """Return index rows keyed by the exact SKU printed in the workbook."""
    path = Path(path)
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook["索引表"] if "索引表" in workbook else workbook.active
        rows = sheet.iter_rows(values_only=True)
        headers = tuple(_cell_text(value) for value in next(rows, ()))
        invalid_headers = [header for header in INDEX_HEADERS if headers.count(header) != 1]
        if invalid_headers:
            raise ValueError(f"产品索引列缺失或重复（{path}）：{', '.join(invalid_headers)}")
        columns = {key: headers.index(header) for header, key in INDEX_HEADERS.items()}
        products = {}
        row_numbers = {}
        for row_number, row in enumerate(rows, start=2):
            product = {key: _cell_text(row[column]) for key, column in columns.items()}
            sku = product["SKU"]
            if not sku:
                if any(product.values()):
                    raise ValueError(f"产品索引第 {row_number} 行有数据但缺少 SKU：{path}")
                continue
            if sku in products:
                raise ValueError(f"产品索引 SKU 重复：{sku}（第 {row_numbers[sku]}、{row_number} 行）")
            products[sku] = product
            row_numbers[sku] = row_number
        return products
    finally:
        workbook.close()


def shipment_index_issues(item, product, *, required_fields=None):
    """Explain why one scanned item cannot use its matching index row."""
    if product is None:
        return ["索引中无该 SKU"]
    required = set(INDEX_HEADERS.values() if required_fields is None else required_fields)
    problems = []
    missing = [header for header, key in INDEX_HEADERS.items() if key in required and not product[key]]
    if missing:
        problems.append(f"缺少 {', '.join(missing)}")
    numbers = {}
    for key, label in (("weight", "重量(KG)"), ("cost", "成本(USD)"), ("weight_m", "毛重")):
        if key not in required or not product[key]:
            continue
        try:
            number = Decimal(product[key])
            if not number.is_finite() or number <= 0:
                raise InvalidOperation
            numbers[key] = number
        except InvalidOperation:
            problems.append(f"{label}须为正数，当前为 {product[key]!r}")
    if "weight" in numbers and "weight_m" in numbers and numbers["weight_m"] < numbers["weight"]:
        problems.append("毛重小于净重")

    supplied_fnsku = _cell_text(item.get("FNSKU") or item.get("fnsku"))
    if supplied_fnsku and product["FNSKU"] and supplied_fnsku != product["FNSKU"]:
        problems.append(f"FNSKU 不一致（发货表 {supplied_fnsku}，索引 {product['FNSKU']}）")
    return problems


def enrich_shipment_items(items, index_path=PRODUCT_INDEX_FILE, *, required_fields=None):
    """Join an entire shipment with the index fields required by the caller."""
    products = load_product_index(index_path)
    required = set(INDEX_HEADERS.values() if required_fields is None else required_fields)
    enriched = []
    problems = []
    for item in items:
        sku = _cell_text(item.get("SKU"))
        product = products.get(sku)
        problems_for_sku = shipment_index_issues(item, product, required_fields=required)
        if problems_for_sku:
            problems.append(f"{sku or '（空 SKU）'}：{'，'.join(problems_for_sku)}")
        else:
            enriched.append({**item, **product})

    if problems:
        raise ValueError("以下发货 SKU 的产品索引数据需要补齐或核对：\n" + "\n".join(problems))
    return enriched
