"""用本票 001、004 的结果和产品索引生成物流商散货下单 Excel。"""

from collections import defaultdict
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from lxml import etree
from openpyxl import load_workbook

from lingxing_packing_list import read_packing_list
from shipment_handoff import (
    _batch_result, _material, _packing_dir, _packing_paths, read_amazon_results, validate_packing,
)
from shipment_ide import batch_folder, current_batch
from shipment_product_index import (
    CUSTOMS_HS_CODES, DECLARATION_PLACEHOLDERS, enrich_shipment_items, style_of_sku,
)
from ziniao_login import _load_shipment_mode_results


TEMPLATE = Path(__file__).with_name("物流下单") / "原件.xlsx"
SHEET_PART = "xl/worksheets/sheet1.xml"
STRINGS_PART = "xl/sharedStrings.xml"
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
ENGLISH_NAMES = {"连衣裙": "dress", "吊带": "camisole", "毛衣": "sweater", "长裤": "trousers", "衬衫": "shirt"}
LOGISTICS_INDEX_FIELDS = ("SKU", "ASIN", "FNSKU", "name", "material", "cost")


def _reference_ids(amazon_result):
    workbook = load_workbook(amazon_result, read_only=True, data_only=True)
    try:
        rows = iter(workbook["FBA货件"].values)
        headers = tuple(next(rows))
        if "货件追踪编号" in headers:
            column = headers.index("货件追踪编号")
            return {row[0]: str(row[column] or "").strip() for row in rows if row[0]}
        return {}
    finally:
        workbook.close()


def _recipient(template, address, *, delivery_group=None, allow_manual_address=False):
    destination = re.fullmatch(
        r"([A-Z0-9]+)\s+-\s+(.+?)\s+(\d{5}(?:-\d{4})?)\s+-\s+(.+),\s*([A-Z]{2})\s+-\s+(?:United States(?: of America)?|USA|US)",
        address, flags=re.I,
    )
    if not destination:
        raise ValueError(f"无法从 Amazon 收货地址核对美国仓库和邮编：{address}")
    warehouse, street, postal, city, state = destination.groups()
    warehouse, state = warehouse.upper(), state.upper()

    def street_key(value):
        return re.sub(r"\s+", "", str(value or "")).casefold()

    def postal_matches(value):
        listed = str(value).strip()
        return listed == postal or (re.fullmatch(r"[0-9]{5}(?:-[0-9]{4})?", listed) and
            listed[:5] == postal[:5] and (len(listed) == 5 or len(postal) == 5)
        )

    workbook = load_workbook(template, read_only=True, data_only=True)
    try:
        address_book = workbook["2026.9.4 FBA地址库编码表"]
        rows = [
            (index, row) for index, row in enumerate(address_book.iter_rows(max_col=14, values_only=True), 1)
            if row[0] and str(row[2]).upper() == warehouse and str(row[12]).upper() == "US"
            and postal_matches(row[13]) and street_key(row[7]) == street_key(street)
            and str(row[10]).strip().casefold() == city.strip().casefold() and str(row[11]).upper() == state
        ]
        order = workbook.worksheets[0]
        if order["A17"].value != "货箱编号*" or order["Q17"].value != "产品图片*":
            raise ValueError("物流下单模板明细表头与原件不符")
        service = order["B1"].value
        if delivery_group == "快递派":
            template_service = str(service or "")
            service = template_service.removesuffix("卡派").removesuffix("包税") + "UPS派"
            channels = workbook["2026.9.4服务渠道表"]
            choices = {value for (value,) in channels.iter_rows(min_col=5, max_col=5, values_only=True)}
            if not template_service.endswith("卡派") or service not in choices:
                raise ValueError("物流下单模板中没有与默认渠道对应的 UPS 派送选项")
        exact = [(number, row) for number, row in rows if str(row[13]).strip() == postal]
        if len(exact or rows) == 1:
            return (*(exact or rows)[0], service)
        if (delivery_group is not None or allow_manual_address) and not rows:
            # Use 001's confirmed destination only. The carrier address code
            # and contact details must come from its own address book.
            manual = (None, None, warehouse, None, None, None, None, street.strip(),
                      None, None, city.strip(), state, "US", postal)
            return None, manual, service
        raise ValueError(f"下单模板地址库里找不到唯一匹配的 {warehouse} {postal} 收货地址")
    finally:
        workbook.close()


def _carton_contents(items):
    contents = defaultdict(list)
    for item in items:
        for box, quantity in item["packing"].items():
            contents[box].append((item["SKU"], quantity))
    return {number: tuple(sorted(rows)) for number, rows in contents.items()}


def _indexed_sites(scan):
    sites = {}
    for item in enrich_shipment_items(scan, required_fields=LOGISTICS_INDEX_FIELDS):
        sku, name, asin, material = item["SKU"], item["name"], item["ASIN"], item["material"]
        hs_code = CUSTOMS_HS_CODES.get(name)
        if hs_code is None or name not in ENGLISH_NAMES:
            raise ValueError(f"{sku} 的品名「{name}」缺少物流模板用的英文品名或商品编号")
        if not re.fullmatch(r"[A-Z0-9]{10}", asin) or material.casefold() in DECLARATION_PLACEHOLDERS:
            raise ValueError(f"{sku} 缺少有效的 ASIN 或材质，请核对索引表")
        sites[sku] = ({
            "mother_sku": style_of_sku(sku),
            "product_name": name,
            "hs_code": hs_code,
            "unit_price_usd": Decimal(item["cost"]),
            "material": material,
            "workmanship": item["workmanship"],
        }, {
            "fnsku": item["FNSKU"], "asin": asin,
            "units": item["total"], "packing": item["packing"],
        })
    return sites


def _delivery_methods(folder, shipments):
    marker = folder / "分派报关.json"
    if not marker.is_file():
        return {}
    try:
        index = json.loads(marker.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        print("本批历史派送记录无法读取，按物流下单资料或模板默认渠道生成。")
        return {}
    choices = index.get("派送确认", {}) if isinstance(index, dict) else {}
    if not isinstance(choices, dict):
        return {}
    methods = {}
    for fba, (_, address) in shipments.items():
        choice = choices.get(fba)
        if isinstance(choice, dict) and choice.get("地址") == address:
            method = choice.get("派送方式")
            if method in ("快递派", "卡派"):
                methods[fba] = method
    return methods


def _carton_specs(box, scan_spec):
    if scan_spec is not None:
        weight, dimensions = scan_spec
        return (weight, *dimensions)
    if not all((box.weight, box.length, box.width, box.height)):
        raise ValueError(f"{box.box_id} 缺少可核对的箱重或长宽高")
    kg = {"kg": Decimal(1), "lb": Decimal("0.45359237")}.get(box.weight_unit)
    cm = {"cm": Decimal(1), "in": Decimal("2.54")}.get(box.length_unit)
    if kg is None or cm is None:
        raise ValueError(f"{box.box_id} 的领星箱重或尺寸单位无法识别")
    return tuple((Decimal(str(value)) * unit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                 for value, unit in zip((box.weight, box.length, box.width, box.height), (kg, cm, cm, cm)))


def _carton_declaration_key(group):
    return (
        group["mother_sku"], group["product_name"], group["hs_code"],
        Decimal(group["unit_price_usd"]), _material(group["material"]), group["workmanship"],
    )


def _detail_rows(packing, fba, reference, sites, scanned_boxes, measurements, one_shipment):
    seen = set()
    for number, products in sorted(_carton_contents(packing.items).items(), key=lambda item: int(item[0])):
        box = packing.boxes[number]
        if not re.fullmatch(re.escape(fba) + r"U\d{6}", box.box_id or "") or box.box_id in seen:
            raise ValueError(f"领星的箱号无效或重复：{box.box_id}，FBA {fba}")
        seen.add(box.box_id)
        if one_shipment and scanned_boxes.get(number) == products:
            scan_spec = measurements.get(number)
        else:
            candidates = {measurements[index] for index, items in scanned_boxes.items()
                          if index in measurements and items == products}
            scan_spec = next(iter(candidates)) if len(candidates) == 1 else None
        specs = _carton_specs(box, scan_spec)
        quantity = sum(units for _, units in products)
        if quantity != box.total:
            raise ValueError(f"{box.box_id} 合计件数与领星单箱件数不一致。")
        # Keep the first line in the existing output order as the carton representative.
        first_key = _carton_declaration_key(sites[products[0][0]][0])
        first_line = [(sku, units) for sku, units in products if _carton_declaration_key(sites[sku][0]) == first_key]
        representative_sku, _ = max(first_line, key=lambda product: product[1])
        group, item = sites[representative_sku]
        name = group["product_name"]
        english = ENGLISH_NAMES.get(name)
        asin = item["asin"]
        if not english or not re.fullmatch(r"[A-Z0-9]{10}", asin):
            raise ValueError(f"{representative_sku} 缺少英文品名映射或有效的 ASIN")
        product_sku = group["mother_sku"] if len(first_line) > 1 else representative_sku
        yield {**dict(zip("ABCDEFGHIJKLMNOP", (
            box.box_id, english, name, quantity, "个", Decimal(group["unit_price_usd"]), *specs,
            int(group["hs_code"]), "Chevibe", group["material"], group["mother_sku"], "穿着",
            f"https://www.amazon.com/dp/{asin}",
        ), strict=True)), "R": reference, "S": None, "T": product_sku}


def _cell(row, column):
    address = column + row.get("r")
    match = row.find(f"{NS}c[@r='{address}']")
    if match is not None:
        return match
    cell = etree.Element(f"{NS}c", r=address)
    for index, other in enumerate(row):
        if other.get("r", "").rstrip("0123456789") > column:
            row.insert(index, cell)
            break
    else:
        row.append(cell)
    return cell


def _write_order(template, target, recipient, header, details):
    address_row, address = recipient
    with ZipFile(template) as original:
        root = etree.fromstring(original.read(SHEET_PART))
        strings = etree.fromstring(original.read(STRINGS_PART))
        pool = {"".join(item.itertext()): index for index, item in enumerate(strings)}
        sheet = root.find(f"{NS}sheetData")
        rows = {int(row.get("r")): row for row in sheet}

        def set_cell(cell, value, *, cache_only=False):
            for node in list(cell):
                if not cache_only or node.tag != f"{NS}f":
                    cell.remove(node)
            cell.attrib.pop("t", None)
            if value is None or value == "":
                return
            if isinstance(value, str):
                if cache_only:
                    cell.set("t", "str")
                else:
                    if value not in pool:
                        pool[value] = len(strings)
                        etree.SubElement(etree.SubElement(strings, f"{NS}si"), f"{NS}t").text = value
                    cell.set("t", "s")
                    value = pool[value]
            etree.SubElement(cell, f"{NS}v").text = str(value)

        for coordinate, value in header.items():
            set_cell(_cell(rows[int(coordinate[1:])], coordinate[0]), value)
        for row_number, col in {3: 4, 4: 5, 5: 8, 6: 9, 7: 11, 8: 12, 9: 14, 10: 13, 11: 6}.items():
            lookup = _cell(rows[row_number], "B")
            if address_row is None:
                set_cell(lookup, address[col - 1])
                continue
            formula = lookup.find(f"{NS}f")
            if formula is None or not formula.text:
                raise ValueError(f"模板 B{row_number} 缺少地址库匹配公式")
            formula.text = re.sub(r"(!A1:N)(\d+)", lambda m: m[1] + str(max(address_row, int(m[2]))), formula.text)
            set_cell(lookup, address[col - 1] or 0, cache_only=True)

        sample = deepcopy(rows[18])
        image = sample.find(f"{NS}c[@r='Q18']/{NS}f")
        if image is None or "DISPIMG" not in (image.text or ""):
            raise ValueError("原件 Q18 缺少已确认用于占位的 WPS 图片")
        for number, row in rows.items():
            if number >= 18:
                sheet.remove(row)
        for number, values in enumerate(details, 18):
            row = deepcopy(sample)
            row.set("r", str(number))
            for cell in row:
                column = cell.get("r").rstrip("0123456789")
                cell.set("r", column + str(number))
            for column, value in values.items():
                set_cell(_cell(row, column), value)
            sheet.append(row)
        root.find(f"{NS}dimension").set("ref", f"A1:U{17 + len(details)}")
        # WPS cell images and the rest of the package keep their original relationships.
        previous_shared_cells = len(etree.fromstring(original.read(SHEET_PART)).findall(f".//{NS}c[@t='s']"))
        current_shared_cells = len(root.findall(f".//{NS}c[@t='s']"))
        if "count" in strings.attrib:
            strings.set("count", str(int(strings.get("count")) - previous_shared_cells + current_shared_cells))
        strings.set("uniqueCount", str(len(strings)))
        replacements = {SHEET_PART: etree.tostring(root), STRINGS_PART: etree.tostring(strings)}
        with NamedTemporaryFile(dir=target.parent, suffix=".xlsx", delete=False) as f:
            staged = Path(f.name)
        try:
            with ZipFile(staged, "w") as output:
                for part in original.infolist():
                    output.writestr(part, replacements[part.filename] if part.filename in replacements else original.read(part))
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)


def main():
    batch = current_batch()
    folder = batch_folder(batch)
    if batch["mode"] != "sea":
        raise ValueError("这份 006 原件预设海运渠道，空运批次需用对应的原件")
    result = _batch_result(batch)
    sta, shipments = read_amazon_results(result)
    settings_file = folder / "物流下单资料.json"
    settings = json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.is_file() else {}
    tracking = _reference_ids(result)
    paths = _packing_paths(_packing_dir(result, sta), shipments)
    missing = [fba for fba, path in paths.items() if not path.is_file()]
    if missing:
        raise ValueError(f"缺少领星装箱单（{'、'.join(missing)}），请先运行 004。")
    options, errors = _load_shipment_mode_results(batch["workbook"])
    if batch["mode"] in errors:
        raise errors[batch["mode"]]
    scan = options[batch["mode"]]
    sites = _indexed_sites(scan)
    scanned_boxes = _carton_contents(scan)
    validate_packing(list(paths.values()), shipments, sites, {"box_count": len(scanned_boxes)},
                     require_fba_id=True, source_name="扫码批次")
    methods = _delivery_methods(folder, shipments)
    measurements = getattr(scan, "carton_measurements", {})

    orders = []
    for fba, path in paths.items():
        extra = settings.get(fba, {})
        reference = tracking.get(fba) or str(extra.get("reference_id", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9]+", reference):
            raise ValueError(f"{fba} 缺少货件追踪编号，请使用 001 的结果或本批物流下单资料.json")
        if tracking.get(fba) and extra.get("reference_id") not in (None, "", tracking[fba]):
            raise ValueError(f"{fba} 的 001 追踪编号和本批物流资料不一致，请核对")
        method = extra.get("delivery_method", methods.get(fba))
        if method not in (None, "快递派", "卡派"):
            raise ValueError(f"{fba} 的物流下单资料 delivery_method 须为快递派或卡派")
        address_row, address, service = _recipient(
            TEMPLATE, shipments[fba][1], delivery_group=method, allow_manual_address=len(paths) > 1,
        )
        packing = read_packing_list(path)
        if packing.fba_id != fba:
            raise ValueError(f"{fba} 的领星装箱单表内货件号不一致：{packing.fba_id}")
        details = list(_detail_rows(packing, fba, reference, sites, scanned_boxes, measurements, len(paths) == 1))
        carton_ids = {row["A"] for row in details}
        if (len(details) != packing.box_count or len(carton_ids) != packing.box_count
                or sum(row["D"] for row in details) != packing.total_units):
            raise ValueError(f"{fba} 的物流下单明细箱数或件数与装箱单不一致")
        orders.append((fba, (address_row, address), service, packing, details, reference, extra))
    for fba, recipient, service, packing, details, reference, extra in orders:
        target = folder / f"物流下单_{fba}.xlsx"
        _write_order(TEMPLATE, target, recipient, {
            "B1": service, "B2": recipient[1][0], "B13": fba, "B14": packing.box_count,
            "F12": reference, "F13": extra.get("arrival_date"),
        }, details)
        print(f"{fba} | PO {reference} | {service} | {packing.box_count} 箱、{packing.total_units} 件、{len(details)} 条明细")
        print(target)
        if recipient[0] is None:
            print(f"{recipient[1][2]} 不在承运商地址库中。该文件已填 001 收货地址，下单前请补齐地址编码及联系人资料。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        raise SystemExit(f"物流下单文件生成失败：{error}") from None
