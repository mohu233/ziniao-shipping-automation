"""Read and validate packing lists exported by Lingxing STA."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import TypedDict

from openpyxl import load_workbook


_ID_HEADERS = ("MSKU", "FNSKU", "SKU")
_MIXED_HEADERS = (*_ID_HEADERS, "发货数量", "已装箱数")
_SINGLE_HEADERS = (*_ID_HEADERS, "发货量", "已装量", "单箱数量", "箱数", "箱号")
_BOX_HEADER = re.compile(r"第\s*([1-9][0-9]*)\s*箱")
_BOX_SPEC = re.compile(r"(weight of box|box length|box width|box height)\s*\((lb|kg|in|cm)\)", re.I)
_SINGLE_SPEC = re.compile(r"箱子(毛重|长度|宽度|高度)[（(](lb|kg|in|cm)[）)]", re.I)
_SPEC_FIELDS = {
    "weight of box": "weight",
    "box length": "length",
    "box width": "width",
    "box height": "height",
    "毛重": "weight",
    "长度": "length",
    "宽度": "width",
    "高度": "height",
}


class PackingItem(TypedDict):
    SKU: str
    MSKU: str
    FNSKU: str
    local_sku: str
    total: int
    packing: dict[str, int]


@dataclass(frozen=True)
class PackingBox:
    total: int
    weight: float | None = None
    weight_unit: str | None = None
    length: float | None = None
    width: float | None = None
    height: float | None = None
    length_unit: str | None = None
    box_id: str | None = None
    box_name: str | None = None


@dataclass(frozen=True)
class PackingList:
    group_id: str | None
    fba_id: str | None
    items: list[PackingItem]
    boxes: dict[str, PackingBox]

    @property
    def box_count(self) -> int:
        return len(self.boxes)

    @property
    def box_totals(self) -> dict[str, int]:
        return {number: box.total for number, box in self.boxes.items()}

    @property
    def total_units(self) -> int:
        return sum(item["total"] for item in self.items)


def _label(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _code(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}缺失或不是文本")
    return value


def _number(value: object, field: str) -> Decimal:
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"{field}不是有效数值（{value!r}）") from None
    if not number.is_finite() or number < 0:
        raise ValueError(f"{field}必须为非负数（{value!r}）")
    return number


def _count(value: object, field: str, *, blank_is_zero: bool = False) -> int:
    if blank_is_zero and not _label(value):
        return 0
    number = _number(value, field)
    if number != number.to_integral_value():
        raise ValueError(f"{field}必须为整数（{value!r}）")
    return int(number)


def _check_total(expected: int, reported: object, field: str) -> None:
    value = _count(reported, field)
    if value != expected:
        raise ValueError(f"{field}为 {value}，明细合计为 {expected}")


def _columns(headers: tuple[str, ...], required: tuple[str, ...]) -> dict[str, int]:
    columns = {}
    for name in required:
        if headers.count(name) != 1:
            raise ValueError(f"列「{name}」缺失或重复")
        columns[name] = headers.index(name)
    return columns


def _metadata(rows: list[tuple]) -> dict[str, object]:
    keys = {"Group_ID", "货件单号", "SKU种类", "总箱数", "发货量"}
    metadata = {}
    for row in rows:
        for column, value in enumerate(row[:-1]):
            label = _label(value)
            if label in keys:
                if label in metadata:
                    raise ValueError(f"表头「{label}」重复")
                metadata[label] = row[column + 1]
    return metadata


def _item(row: tuple, columns: dict[str, int], where: str, packing: dict[str, int]) -> PackingItem:
    msku = _code(row[columns["MSKU"]], f"{where} MSKU")
    return {
        "SKU": msku,
        "MSKU": msku,
        "FNSKU": _code(row[columns["FNSKU"]], f"{where} FNSKU"),
        "local_sku": _code(row[columns["SKU"]], f"{where} SKU"),
        "total": sum(packing.values()),
        "packing": packing,
    }


def _set_spec(specs: dict, match: re.Match, value: object, where: str) -> None:
    if not _label(value):
        return
    field = _SPEC_FIELDS[match[1].lower()]
    unit = match[2].lower()
    if field in specs:
        raise ValueError(f"{where} {match[1]} 重复")
    unit_field = "weight_unit" if field == "weight" else "length_unit"
    if specs.get(unit_field, unit) != unit:
        raise ValueError(f"{where}尺寸单位不一致")
    specs[unit_field] = unit
    specs[field] = float(_number(value, f"{where} {match[1]}"))


def _mixed_boxes(
    rows: list[tuple], sku_column: int, box_columns: dict[str, int], box_totals: dict[str, int],
) -> dict[str, PackingBox]:
    boxes = {}
    for number, column in box_columns.items():
        specs = {}
        for row in rows:
            field = _label(row[sku_column])
            match = _BOX_SPEC.fullmatch(field)
            if match:
                _set_spec(specs, match, row[column], f"第{number}箱")
            elif field == "箱号" and _label(row[column]):
                specs["box_id"] = _code(row[column], f"第{number}箱箱号")
            elif field == "箱子名称" and _label(row[column]):
                specs["box_name"] = _code(row[column], f"第{number}箱名称")
        boxes[number] = PackingBox(box_totals[number], **specs)
    return boxes


def _read_mixed(
    rows: list[tuple], header_index: int, headers: tuple[str, ...],
) -> tuple[list[PackingItem], dict[str, PackingBox]]:
    columns = _columns(headers, _MIXED_HEADERS)
    box_columns = {}
    for column, header in enumerate(headers):
        match = _BOX_HEADER.fullmatch(header)
        if match:
            number = match[1]
            if number in box_columns:
                raise ValueError(f"「第{number}箱」列重复")
            box_columns[number] = column
    if not box_columns or list(box_columns) != [str(n) for n in range(1, len(box_columns) + 1)]:
        raise ValueError("箱号必须按第1箱至最后一箱连续排列")

    sku_column = columns["SKU"]
    footer_index = next(
        (i for i in range(header_index + 1, len(rows)) if _label(rows[i][sku_column]) in {"合计", "总计"}),
        None,
    )
    if footer_index is None:
        raise ValueError("缺少装箱合计行")

    items = {}
    box_totals = dict.fromkeys(box_columns, 0)
    for index in range(header_index + 1, footer_index):
        row = rows[index]
        if not any(_label(cell) for cell in row):
            continue
        where = f"第{index + 1}行"
        packing = {}
        for number, column in box_columns.items():
            quantity = _count(row[column], f"{where}第{number}箱数量", blank_is_zero=True)
            if quantity:
                packing[number] = quantity
                box_totals[number] += quantity
        item = _item(row, columns, where, packing)
        if item["MSKU"] in items:
            raise ValueError(f"{where} MSKU {item['MSKU']!r} 重复")
        if not item["total"]:
            raise ValueError(f"{where} {item['MSKU']!r} 没有装箱数量")
        for field in ("发货数量", "已装箱数"):
            _check_total(item["total"], row[columns[field]], f"{where} {item['MSKU']!r} {field}")
        items[item["MSKU"]] = item

    footer = rows[footer_index]
    total_units = sum(box_totals.values())
    for field in ("发货数量", "已装箱数"):
        _check_total(total_units, footer[columns[field]], f"合计行{field}")
    for number, column in box_columns.items():
        _check_total(box_totals[number], footer[column], f"合计行第{number}箱数量")
        if not box_totals[number]:
            raise ValueError(f"第{number}箱没有装箱数量")

    return list(items.values()), _mixed_boxes(rows[footer_index + 1:], sku_column, box_columns, box_totals)


def _expand_ranges(value: object, prefix_pattern: str, range_pattern: str, limit: int, field: str):
    pattern = re.compile(rf"({prefix_pattern})([0-9]+)(?:\s*[～~]\s*{range_pattern}([0-9]+))?")
    for token in re.split(r"[；;]", _code(value, field)):
        if not token.strip():
            continue
        match = pattern.fullmatch(token.strip())
        if not match:
            raise ValueError(f"{field}存在无法识别的箱号范围（{token!r}）")
        start, end = int(match[2]), int(match[3] or match[2])
        if not 0 < start <= end or end - start + 1 > limit:
            raise ValueError(f"{field}箱号范围无效（{token!r}）")
        for number in range(start, end + 1):
            yield match[1], number


def _read_single(
    rows: list[tuple], header_index: int, headers: tuple[str, ...], fba_id: str | None,
) -> tuple[list[PackingItem], dict[str, PackingBox]]:
    if not fba_id:
        raise ValueError("每箱一款SKU的装箱单缺少货件单号")
    columns = _columns(headers, _SINGLE_HEADERS)
    spec_columns = {index: match for index, header in enumerate(headers) if (match := _SINGLE_SPEC.fullmatch(header))}
    name_column = headers.index("箱子名称") if "箱子名称" in headers else None
    boxes = {}
    items = {}

    for index in range(header_index + 1, len(rows)):
        row = rows[index]
        if not any(_label(cell) for cell in row):
            continue
        where = f"第{index + 1}行"
        quantity = _count(row[columns["单箱数量"]], f"{where}单箱数量")
        count = _count(row[columns["箱数"]], f"{where}箱数")
        if not quantity or not count:
            raise ValueError(f"{where}单箱数量和箱数须大于零")
        numbers = [int(num) for _, num in _expand_ranges(row[columns["箱号"]], re.escape(f"{fba_id}U"), "", count, f"{where}箱号")]
        if len(numbers) != count or len(set(numbers)) != count:
            raise ValueError(f"{where}箱号数与箱数不符")
        names = [None] * count
        if name_column is not None and _label(row[name_column]):
            names = [
                f"{prefix}{number}"
                for prefix, number in _expand_ranges(row[name_column], r"P[0-9]+\s*-\s*B", "B", count, f"{where}箱子名称")
            ]
            if len(names) != count:
                raise ValueError(f"{where}箱子名称数量与箱数不符")

        item = _item(row, columns, where, {str(number): quantity for number in numbers})
        for field in ("发货量", "已装量"):
            _check_total(item["total"], row[columns[field]], f"{where} {item['MSKU']!r} {field}")
        existing = items.get(item["MSKU"])
        if existing is None:
            items[item["MSKU"]] = item
        else:
            if (existing["FNSKU"], existing["local_sku"]) != (item["FNSKU"], item["local_sku"]):
                raise ValueError(f"{where} MSKU {item['MSKU']!r} 的 FNSKU 或本地 SKU 不一致")
            existing["total"] += item["total"]
            existing["packing"].update(item["packing"])

        specs = {}
        for column, match in spec_columns.items():
            _set_spec(specs, match, row[column], where)
        for number, name in zip(numbers, names):
            if number in boxes:
                raise ValueError(f"{where}货件箱号 {number} 重复")
            boxes[number] = PackingBox(quantity, box_id=f"{fba_id}U{number:06d}", box_name=name, **specs)

    if sorted(boxes) != list(range(1, len(boxes) + 1)):
        raise ValueError("货件箱号未从 1 连续编号")
    return list(items.values()), {str(number): boxes[number] for number in sorted(boxes)}


def read_packing_list(path: str | Path) -> PackingList:
    """Read one packing group or one FBA shipment, preserving the SKU row order.

    Item SKU is the Amazon MSKU. The Lingxing SKU is available as local_sku.
    For a group export without a shipment ID, use the download context to
    identify the FBA shipment.
    """
    source = Path(path)
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        candidates = []
        for sheet in workbook.worksheets:
            rows = list(sheet.iter_rows(values_only=True))
            for index, row in enumerate(rows):
                headers = tuple(_label(value) for value in row)
                if set(_MIXED_HEADERS).issubset(headers):
                    candidates.append((rows, index, headers, _read_mixed))
                elif set(_SINGLE_HEADERS).issubset(headers):
                    candidates.append((rows, index, headers, _read_single))
        if len(candidates) != 1:
            raise ValueError("文件中须有一张可识别的领星装箱清单")
        rows, index, headers, reader = candidates[0]

        metadata = _metadata(rows[:index])
        group_id = _code(metadata["Group_ID"], "Group_ID") if "Group_ID" in metadata else None
        fba_id = _code(metadata["货件单号"], "货件单号") if "货件单号" in metadata else None
        if fba_id and not re.fullmatch(r"FBA[A-Z0-9]{7,}", fba_id):
            raise ValueError(f"货件单号格式无效（{fba_id!r}）")
        if not (group_id or fba_id):
            raise ValueError("缺少 Group_ID 或货件单号")
        if reader is _read_mixed:
            items, boxes = _read_mixed(rows, index, headers)
        else:
            items, boxes = _read_single(rows, index, headers, fba_id)
        if not items:
            raise ValueError("未找到有效商品行")

        packing_list = PackingList(group_id, fba_id, items, boxes)
        for key, actual in (("SKU种类", len(items)), ("总箱数", packing_list.box_count), ("发货量", packing_list.total_units)):
            if key in metadata:
                _check_total(actual, metadata[key], f"表头{key}")
        box_ids = [box.box_id for box in boxes.values() if box.box_id is not None]
        if len(box_ids) != len(set(box_ids)):
            raise ValueError("货件箱号重复")
        if fba_id and any(not re.fullmatch(rf"{re.escape(fba_id)}U[0-9]+", box_id) for box_id in box_ids):
            raise ValueError("箱号与表头货件单号不一致")
        return packing_list
    except ValueError as error:
        raise ValueError(f"领星装箱单「{source.name}」：{error}") from error
    finally:
        workbook.close()
