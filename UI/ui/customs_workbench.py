"""Local customs and SKU document workflow for the Qt workbench."""

import argparse
from collections import Counter
from contextlib import redirect_stdout
from datetime import datetime, time
import hashlib
import json
from pathlib import Path
import re
from runpy import run_path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4


class Snapshots:
    """Bind the plan to the exact bytes used by the existing generators."""

    def __init__(self):
        self.digests = {}

    def copy(self, source, target, *, optional=False):
        if optional and not source.is_file():
            self.digests[str(source)] = None
            return None
        data = source.read_bytes()
        self.digests[str(source)] = hashlib.sha256(data).hexdigest()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def verify_current(self):
        for path, original_digest in self.digests.items():
            source = Path(path)
            current = hashlib.sha256(source.read_bytes()).hexdigest() if source.is_file() else None
            if current != original_digest:
                raise ValueError(f"源文件已变化：{source.name}。请重新核对并预览。")


def request_path(request, key, label, suffix=None):
    value = request.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"请选择{label}。")
    path = Path(value).resolve()
    if suffix is not None and (path.suffix.lower() != suffix or path.name.startswith("~$") or not path.is_file()):
        raise ValueError(f"{label}须是存在的 {suffix} 文件：{path}")
    if suffix is None and path.exists() and not path.is_dir():
        raise ValueError(f"{label}须是目录：{path}")
    return path


def read_allocation(split, original_amazon, amazon, workflow, shipments, scan_items, snapshots):
    from lingxing_packing_list import read_packing_list
    from shipment_handoff import _packing_dir, _packing_paths

    pack_sources = _packing_paths(_packing_dir(original_amazon, workflow), shipments)
    pack_targets = _packing_paths(_packing_dir(amazon, workflow), shipments)
    copied_packing = {}
    copied_labels = {}
    for fba in shipments:
        copied_packing[fba] = snapshots.copy(pack_sources[fba], pack_targets[fba], optional=True)
        label = f"FBA箱标_{fba}.pdf"
        copied_labels[fba] = snapshots.copy(original_amazon.parent / label, amazon.parent / label, optional=True)

    if len(shipments) == 1 and not any(copied_packing.values()) and not any(copied_labels.values()):
        fba = next(iter(shipments))
        return {fba: list(split["carton_contents"](scan_items).values())}, "单票扫码装箱表"
    if not all(copied_packing.values()) and not all(copied_labels.values()):
        missing_packing = "、".join(fba for fba, path in copied_packing.items() if path is None)
        missing_labels = "、".join(fba for fba, path in copied_labels.items() if path is None)
        raise ValueError(
            "无法核对逐票装箱。请在 Amazon 结果表同目录补齐领星装箱单或 FBA 箱标。\n"
            f"缺领星装箱单（{_packing_dir(original_amazon, workflow).name}）：{missing_packing}\n"
            f"缺 FBA 箱标：{missing_labels}"
        )
    allocation, source = split["allocate_cartons"](scan_items, amazon, workflow, shipments)
    if source == "Amazon 箱标重量与扫码表":
        for fba, path in copied_packing.items():
            if path is None:
                continue
            packing = read_packing_list(path)
            cartons = split["carton_contents"](packing.items)
            if packing.fba_id != fba or packing.box_count != len(cartons) or (
                Counter(cartons.values()) != Counter(allocation[fba])
            ):
                raise ValueError(f"{fba} 的领星装箱明细与 Amazon 箱标分配不一致。")
    return allocation, source


def item_summary(item, product):
    from shipment_product_index import (
        CUSTOMS_HS_CODES, DECLARATION_PLACEHOLDERS, DECLARATION_RULES, shipment_index_issues,
    )

    issues = shipment_index_issues(item, product)
    product = product or {}
    name = product.get("name", "")
    if product:
        for field, label in (("name", "品名"), ("material", "材质"), ("workmanship", "工艺")):
            if product[field].casefold() in DECLARATION_PLACEHOLDERS:
                issues.append(f"{label}仍待补齐")
        if name and (name not in CUSTOMS_HS_CODES or name not in DECLARATION_RULES):
            issues.append(f"未配置品名「{name}」的报关或推送规则")
    return {
        "sku": item["SKU"],
        "fnsku": item["FNSKU"],
        "asin": product.get("ASIN", ""),
        "quantity": item["total"],
        "product_name": name,
        "hs_code": CUSTOMS_HS_CODES.get(name, ""),
        "issue": "，".join(issues),
    }


def inspect_shipments(shipments, allocation, split, products, allocation_issue):
    summaries = []
    for fba, (name, address) in shipments.items():
        cartons = allocation.get(fba, [])
        items = split["shipment_items"](cartons)
        details = [item_summary(item, products.get(item["SKU"])) for item in items]
        issues = [f"{row['sku']}：{row['issue']}" for row in details if row["issue"]]
        if allocation_issue:
            issues.insert(0, allocation_issue)
        warehouse = re.match(r"^([A-Z0-9]+)(?:\s*[-–—]\s*|$)", address.upper())
        summaries.append({
            "fba": fba,
            "name": name,
            "warehouse": warehouse[1] if warehouse else "",
            "address": address,
            "boxes": len(cartons) if not allocation_issue else None,
            "units": sum(item["total"] for item in items) if not allocation_issue else None,
            "skus": len(items) if not allocation_issue else None,
            "issues": issues,
            "items": details,
        })
    return summaries


def delivery_confirmations(raw, shipments):
    if not isinstance(raw, dict) or raw.keys() != shipments.keys():
        raise ValueError("请为本批每个 FBA 选择派送方式和报关分组。")
    confirmed = {}
    for fba, (_, address) in shipments.items():
        choice = raw[fba]
        if not isinstance(choice, dict):
            raise ValueError(f"请为 {fba} 选择派送方式和报关分组。")
        confirmed[fba] = {
            "地址": address,
            "派送方式": choice.get("method"),
            "单独报关": choice.get("separate"),
        }
    return confirmed


def write_bundle(
    staging, destination, groups, confirmed, allocation, allocation_source, scan_items,
    index, customs_template, push_template, split, root,
):
    from shipment_handoff import _declaration_sites
    from split_declaration import merge_declaration_sites

    customs = run_path(str(root / "报关文件" / "001.py"))
    push = run_path(str(root / "推送文件" / "001.py"))
    grouping = {"分箱依据": allocation_source, "派送确认": confirmed, "分组": {}}
    summaries = []
    files = []
    declaration_sites = []
    for name, warehouses in groups.items():
        fbas = list(warehouses)
        contract = fbas[0]
        items = split["shipment_items"](carton for fba in fbas for carton in allocation[fba])
        folder = staging / name
        folder.mkdir(parents=True)
        draft = folder / "报关草单.xls"
        manifest_path = folder / "草单项号.json"
        customs["generate_customs_documents"](
            items, template_path=customs_template, output_path=draft, index_path=index, contract_number=contract,
        )
        manifest = customs["build_customs_declaration_manifest"](
            items, draft, index_path=index, contract_number=contract,
        )
        declaration_sites.append((name, _declaration_sites(manifest)))
        published_draft = destination / name / draft.name
        published_manifest = destination / name / manifest_path.name
        manifest["customs_file"]["path"] = str(published_draft)
        customs["write_customs_declaration_manifest"](manifest, manifest_path)
        totals = manifest["totals"]
        summaries.append({
            "name": name,
            "fbas": fbas,
            "boxes": totals["box_count"],
            "units": totals["units"],
            "items": [
                {
                    "item_no": group["serial"],
                    "product_name": group["product_name"],
                    "hs_code": group["hs_code"],
                    "quantity": group["total_units"],
                    "skus": [item["sku"] for item in group["items"]],
                }
                for group in manifest["groups"]
            ],
        })
        grouping["分组"][name] = {
            "货件": warehouses,
            "报关单": str(published_draft),
            "项号": str(published_manifest),
            "合同号码": contract,
            "件数": totals["units"],
            "箱数": totals["box_count"],
        }
        files.extend((
            {"kind": "customs_draft", "path": str(published_draft), "group": name},
            {"kind": "customs_manifest", "path": str(published_manifest), "group": name},
        ))

    push_path = staging / "SKU推送.xlsx"
    push["generate_push_file"](
        scan_items, index_path=index, template_path=push_template, output_path=push_path,
        declaration_sites=merge_declaration_sites(declaration_sites),
    )
    grouping_path = staging / "分派报关.json"
    customs["write_customs_declaration_manifest"](grouping, grouping_path)
    files.extend((
        {"kind": "sku_push", "path": str(destination / push_path.name), "group": ""},
        {"kind": "group_index", "path": str(destination / grouping_path.name), "group": ""},
    ))
    return summaries, files


def draft_workbook_preview(path):
    """Read the visible cell values and merges from the generated XLS."""
    import xlrd

    def cell_text(kind, value):
        if kind == xlrd.XL_CELL_NUMBER:
            return format(value, ".15g")
        if kind == xlrd.XL_CELL_DATE:
            try:
                date = xlrd.xldate_as_datetime(value, workbook.datemode)
            except OverflowError:
                return format(value, ".15g")
            if 0 <= value < 1:
                return date.time().isoformat(timespec="seconds")
            if date.time() == time.min:
                return date.date().isoformat()
            return date.isoformat(sep=" ", timespec="seconds")
        if kind == xlrd.XL_CELL_BOOLEAN:
            return "TRUE" if value else "FALSE"
        if kind == xlrd.XL_CELL_ERROR:
            return xlrd.error_text_from_code.get(value, "#ERROR!")
        return value if kind == xlrd.XL_CELL_TEXT and value.strip() else ""

    workbook = xlrd.open_workbook(str(path), formatting_info=True, on_demand=True, ragged_rows=True)
    try:
        sheets = []
        # Only the four sheets produced by 002 are included. Keep the Qt
        # preview bounded without affecting the generated files.
        for sheet in (workbook.sheet_by_index(i) for i in range(min(workbook.nsheets, 4))):
            row_limit, col_limit = min(sheet.nrows, 512), min(sheet.ncols, 96)
            rows = []
            last_row = last_col = 0
            for row in range(row_limit):
                cells = [
                    cell_text(kind, value)
                    for kind, value in zip(
                        sheet.row_types(row, end_colx=col_limit),
                        sheet.row_values(row, end_colx=col_limit),
                    )
                ]
                while cells and not cells[-1]:
                    cells.pop()
                rows.append(cells)
                if cells:
                    last_row, last_col = row + 1, max(last_col, len(cells))

            merges = []
            for top, bottom, left, right in sheet.merged_cells:
                if top >= row_limit or left >= len(rows[top]) or not rows[top][left]:
                    continue
                bottom, right = min(bottom, row_limit), min(right, col_limit)
                if bottom - top > 1 or right - left > 1:
                    merges.append([top, bottom, left, right])
                    last_row, last_col = max(last_row, bottom), max(last_col, right)
            sheets.append({
                "name": sheet.name,
                "rows": [row + [""] * (last_col - len(row)) for row in rows[:last_row]],
                "merges": merges,
                "truncated": row_limit < sheet.nrows or col_limit < sheet.ncols,
            })
            workbook.unload_sheet(sheet.name)
        return sheets
    finally:
        workbook.release_resources()


def run(command, request, work):
    if not isinstance(request, dict):
        raise ValueError("报关请求必须是 JSON 对象。")
    root = request_path(request, "root", "发货项目目录")
    split_script = root / "002输出报关单.py"
    script_paths = (split_script, root / "报关文件" / "001.py", root / "推送文件" / "001.py")
    if not all(path.is_file() for path in script_paths):
        raise ValueError(f"发货项目目录缺少 002 或 003 的业务脚本：{root}")
    sys.path.insert(0, str(root))

    from shipment_handoff import read_amazon_results
    from shipment_product_index import load_product_index
    from split_declaration import group_shipments
    from ziniao_login import _load_shipment_mode_results

    scan = request_path(request, "scan", "扫码装箱表", ".xlsx")
    original_amazon = request_path(request, "amazon", "Amazon 确认货件结果", ".xlsx")
    index = request_path(request, "index", "产品索引", ".xlsx")
    if len({scan, original_amazon, index}) != 3:
        raise ValueError("扫码装箱表、Amazon 结果和产品索引须使用不同的文件。")
    mode = request.get("mode")
    if mode not in ("sea", "air"):
        raise ValueError("请选择海运或空运。")

    snapshots = Snapshots()
    work_scan = snapshots.copy(scan, work / "scan" / scan.name)
    work_amazon = snapshots.copy(original_amazon, work / "amazon" / original_amazon.name)
    work_index = snapshots.copy(index, work / "index" / index.name)
    workflow, shipments = read_amazon_results(work_amazon)
    options, errors = _load_shipment_mode_results(work_scan)
    if mode in errors:
        raise errors[mode]
    scan_items = options[mode]
    products = load_product_index(work_index)
    split = run_path(str(split_script))
    allocation_issue = ""
    try:
        allocation, allocation_source = read_allocation(
            split, original_amazon, work_amazon, workflow, shipments, scan_items, snapshots,
        )
    except (OSError, ValueError) as error:
        allocation, allocation_source = {}, ""
        allocation_issue = str(error)

    summaries = inspect_shipments(shipments, allocation, split, products, allocation_issue)
    template_sources = (root / "报关文件" / "原件.xls", root / "推送文件" / "原件.xlsx")
    template_issues = [f"缺少模板：{path}" for path in template_sources if not path.is_file()]
    issues = list(dict.fromkeys(template_issues + [issue for shipment in summaries for issue in shipment["issues"]]))
    inspected = {"root": str(root), "mode": mode, "sources": snapshots.digests}
    inspection_token = hashlib.sha256(json.dumps(inspected, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    inspection_changed = request.get("inspection_token") not in (None, "", inspection_token)
    response = {
        "ok": True,
        "shipments": summaries,
        "allocation_source": allocation_source,
        "issues": issues,
        "can_generate": not issues,
        "inspection_token": inspection_token,
    }
    if command == "inspect":
        snapshots.verify_current()
        return response
    inspection_failure = {
        **response,
        "ok": False,
        "can_generate": False,
        "groups": [],
        "preview_token": "",
        "reinspect": True,
        "error": "本批资料或运输方式已变化。请重新核对逐票明细并重新预览。",
    }
    if issues:
        if inspection_changed:
            return {**inspection_failure, "error": "\n".join([inspection_failure["error"], *issues])}
        return {
            **response, "ok": False, "error": "\n".join(issues), "groups": [], "preview_token": "",
        }
    if command == "preview" and inspection_changed:
        return inspection_failure

    parent = request_path(request, "output_dir", "结果保存目录")
    confirmed = delivery_confirmations(request.get("delivery"), shipments)
    groups = group_shipments(shipments, confirmed)
    customs_template = snapshots.copy(template_sources[0], work / "templates" / "原件.xls")
    push_template = snapshots.copy(template_sources[1], work / "templates" / "原件.xlsx")
    plan = {
        "version": 1, "root": str(root), "sources": snapshots.digests, "mode": mode, "output_dir": str(parent),
        "workflow": workflow, "confirmed": confirmed, "groups": groups, "allocation": allocation,
    }
    token = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    if command == "generate" and request.get("preview_token") != token:
        if inspection_changed:
            return inspection_failure
        raise ValueError("装箱、索引、模板或派送分组已变化。请重新预览后再生成。")
    if inspection_changed:
        return inspection_failure

    bundle_args = (
        groups, confirmed, allocation, allocation_source, scan_items,
        work_index, customs_template, push_template, split, root,
    )
    if command == "preview":
        preview_dir = work / "preview"
        summaries, files = write_bundle(preview_dir, preview_dir, *bundle_args)
        drafts = {file["group"]: Path(file["path"]) for file in files if file["kind"] == "customs_draft"}
        for summary in summaries:
            summary["draft_sheets"] = draft_workbook_preview(drafts[summary["name"]])
        snapshots.verify_current()
        return {**response, "groups": summaries, "preview_token": token}

    parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    destination = parent / f"报关资料_{stamp}_{uuid4().hex}"
    with TemporaryDirectory(prefix=".报关生成-", dir=parent) as temp:
        staging = Path(temp) / "资料"
        summaries, files = write_bundle(staging, destination, *bundle_args)
        snapshots.verify_current()
        staging.rename(destination)
    return {
        **response, "groups": summaries, "preview_token": token,
        "output_dir": str(destination), "files": files,
    }


class RequestParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"请求字段重复：{key}")
        result[key] = value
    return result


def main():
    try:
        with redirect_stdout(sys.stderr):
            parser = RequestParser(add_help=False)
            parser.add_argument("command", choices=("inspect", "preview", "generate"))
            parser.add_argument("--request", required=True, type=Path)
            args = parser.parse_args()
            request = json.loads(args.request.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_object)
            with TemporaryDirectory(prefix="发货报关-") as work:
                result = run(args.command, request, Path(work))
    except ImportError as error:
        result = {"ok": False, "error": f"当前 Python 缺少发货脚本依赖：{error}", "can_generate": False}
    except Exception as error:
        result = {"ok": False, "error": str(error) or type(error).__name__, "can_generate": False}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
