"""生成报关单或核对正式报关项号。"""

from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import re
from runpy import run_path
import sys
from tempfile import TemporaryDirectory


PROJECT_DIR = Path(__file__).resolve().parent
CUSTOMS_SCRIPT = PROJECT_DIR / "报关文件" / "001.py"
BOX_LABEL = re.compile(
    r"(?:FBA\s*纸箱编号\s*(\d+)\s*[,，]\s*共\s*(\d+)\s*个纸箱"
    r"|(?:FBA\s*)?Box\s*(\d+)\s*of\s*(\d+))"
    r"\s*[-–—]\s*(\d+(?:\.\d+)?)\s*(?:磅|lbs?\b)",
    re.I,
)


def confirm_delivery_groups(shipments):
    choices = {
        "1": ("快递派", False), "2": ("卡派", False),
        "3": ("快递派", True), "4": ("卡派", True),
    }

    def read_choice(prompt):
        try:
            answer = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            raise ValueError("未确认本批派送方式，本次未生成报关单。") from None
        if answer.casefold() == "q":
            raise ValueError("已取消派送确认，本次未生成报关单。")
        return answer

    print("请确认本批每个 FBA 的派送方式。")
    print("1 快递派合并，2 卡派合并，3 快递派单独报关，4 卡派单独报关，Q 取消")
    confirmed = {}
    for fba, (_, address) in shipments.items():
        print(f"{fba}  {address}")
        while True:
            choice = choices.get(read_choice("请选择 1–4："))
            if choice is not None:
                break
            print("请输入 1、2、3 或 4。没有默认选项。")
        method, separate = choice
        confirmed[fba] = {"地址": address, "派送方式": method, "单独报关": separate}

    print("请核对本批选择：")
    for fba, choice in confirmed.items():
        policy = "单独报关" if choice["单独报关"] else "同方式合并报关"
        print(f"  {fba}  {choice['派送方式']}，{policy}  {choice['地址']}")
    if read_choice("输入 YES 或 确认 后生成报关单：").casefold() not in ("yes", "确认"):
        raise ValueError("未确认本批派送方式，本次未生成报关单。")
    return confirmed


def carton_contents(items):
    cartons = defaultdict(list)
    for item in items:
        for box, units in item["packing"].items():
            cartons[box].append((item["SKU"], item["FNSKU"], units))
    return {box: tuple(sorted(contents)) for box, contents in cartons.items()}


def label_weights(path, fba):
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as error:
        raise ValueError("读取 Amazon 箱标需要 pypdf，请安装后重试，或先运行 004 获取逐票装箱清单。") from error
    if not path.is_file():
        raise ValueError(f"缺少 {path.name}，请补齐箱标或先运行 004 获取逐票装箱清单。")
    weights = {}
    try:
        pages = PdfReader(path).pages
        for page in pages:
            contents = page.extract_text() or ""
            labels = BOX_LABEL.findall(contents)
            ids = re.findall(r"\b(FBA[A-Z0-9]+)U([0-9]{6})\b", contents)
            if len(labels) != 1 or len(set(ids)) != 1:
                raise ValueError(f"{path.name} 中有无法核对的箱标页。")
            number_cn, total_cn, number_en, total_en, pounds = labels[0]
            number = int(number_cn or number_en)
            shipment, carton_id = ids[0]
            if (shipment != fba or int(carton_id) != number or int(total_cn or total_en) != len(pages)
                    or not 1 <= number <= len(pages) or number in weights):
                raise ValueError(f"{path.name} 存在错票、缺页或重复箱号。")
            weights[number] = Decimal(pounds)
    except PyPdfError as error:
        raise ValueError(f"无法读取 {path.name}，请重新下载箱标。") from error
    if not weights:
        raise ValueError(f"{path.name} 中没有可核对的箱标。")
    return [weights[number] for number in sorted(weights)]


def allocate_cartons(items, result_path, workflow, shipments):
    from lingxing_packing_list import read_packing_list
    from shipment_handoff import _packing_dir, _packing_paths

    original = carton_contents(items)
    paths = _packing_paths(_packing_dir(result_path, workflow), shipments)
    if all(path.is_file() for path in paths.values()):
        allocation = {}
        for fba, path in paths.items():
            packing = read_packing_list(path)
            if packing.fba_id != fba:
                raise ValueError(f"{path.name} 的表内货件号与 001 的结果不一致。")
            cartons = carton_contents(packing.items)
            if len(cartons) != packing.box_count:
                raise ValueError(f"{path.name} 的明细箱数与表头不一致。")
            allocation[fba] = list(cartons.values())
        source = "领星逐票装箱清单"
    else:
        measurements = getattr(items, "carton_measurements", {})
        if original.keys() != measurements.keys():
            raise ValueError("扫码表缺少逐箱箱重，无法核对 Amazon 箱标。请先运行 004 下载逐票装箱清单。")
        by_weight = {}
        remaining = Counter()
        for box, contents in original.items():
            weight, dimensions = measurements[box]
            pounds = (weight / Decimal("0.45359237")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            signature = (contents, dimensions)
            if by_weight.setdefault(pounds, signature) != signature:
                raise ValueError(f"有多个箱子的箱标重量同为 {pounds} 磅，但商品或箱规不同。请先运行 004 核对货件内容。")
            remaining[pounds] += 1
        allocation = {}
        for fba in shipments:
            cartons = []
            weights = label_weights(result_path.parent / f"FBA箱标_{fba}.pdf", fba)
            for pounds in weights:
                if remaining[pounds] <= 0:
                    raise ValueError(f"{fba} 的 {pounds} 磅箱标无法与扫码表匹配。请先运行 004 核对货件内容。")
                remaining[pounds] -= 1
                cartons.append(by_weight[pounds][0])
            allocation[fba] = cartons
        if any(remaining.values()):
            raise ValueError("货件箱标没有覆盖扫码表全部箱子。请先运行 004 核对货件内容。")
        source = "Amazon 箱标重量与扫码表"
    if Counter(carton for cartons in allocation.values() for carton in cartons) != Counter(original.values()):
        raise ValueError("各货件的逐箱商品或数量与本批扫码表不一致。")
    return allocation, source


def shipment_items(cartons):
    items = {}
    for number, carton in enumerate(cartons, 1):
        for sku, fnsku, units in carton:
            item = items.setdefault(sku, {"SKU": sku, "FNSKU": fnsku, "total": 0, "packing": {}})
            item["total"] += units
            item["packing"][str(number)] = units
    return list(items.values())


def write_split_documents(batch, folder, result_path, workflow, shipments, confirmed, customs):
    from shipment_handoff import _batch_form_fields
    from split_declaration import group_shipments
    from ziniao_login import choose_shipment_from_workbook

    groups = group_shipments(shipments, confirmed)
    _, items = choose_shipment_from_workbook(batch["workbook"], mode=batch["mode"])
    allocation, source = allocate_cartons(items, result_path, workflow, shipments)
    index = {"分箱依据": source, "派送确认": confirmed, "分组": {}}
    outputs = []
    with TemporaryDirectory(prefix=".分派报关-", dir=folder) as temp:
        staging = Path(temp)
        for group, warehouses in groups.items():
            contract = next(iter(warehouses))
            documents = folder / group
            final = documents / "正式报关单.xls"
            draft = staging / f"{group}_报关草单.xls"
            customs_file = final if final.is_file() else draft
            selected = shipment_items(carton for fba in warehouses for carton in allocation[fba])
            if customs_file == draft:
                customs["generate_customs_documents"](selected, output_path=draft, contract_number=contract)
            else:
                fields = _batch_form_fields(
                    final, warehouses, batch["mode"], allowed_contract_numbers=(contract, "+".join(warehouses)),
                )
                contract = fields["合同号码"]
            manifest = customs["build_customs_declaration_manifest"](selected, customs_file, contract_number=contract)
            summary = manifest["totals"]
            if customs_file == draft:
                customs_file = documents / "报关草单.xls"
                manifest["customs_file"]["path"] = str(customs_file.resolve())
                outputs.append((draft, customs_file))
            manifest_name = "报关项号.json" if final.is_file() else "草单项号.json"
            staged_manifest = customs["write_customs_declaration_manifest"](manifest, staging / f"{group}_项号.json")
            outputs.append((staged_manifest, documents / manifest_name))
            index["分组"][group] = {
                "货件": warehouses, "报关单": str(customs_file), "项号": str(documents / manifest_name),
                "合同号码": contract, "件数": summary["units"], "箱数": summary["box_count"],
            }
        # Publish the confirmed grouping only after verifying every workbook and manifest.
        for staged, destination in outputs:
            destination.parent.mkdir(parents=True, exist_ok=True)
            staged.replace(destination)
        customs["write_customs_declaration_manifest"](index, folder / "分派报关.json")
    for group, entry in index["分组"].items():
        print(f"{group}，{entry['箱数']} 箱、{entry['件数']} 件，合同号 {entry['合同号码']}")
        print(entry["报关单"])
    return index


def main(argv=None):
    from shipment_handoff import read_amazon_results
    from shipment_ide import batch_folder, current_batch, no_arguments
    from split_declaration import group_shipments

    customs = run_path(str(CUSTOMS_SCRIPT))
    if not no_arguments(argv):
        return customs["main"](argv)
    try:
        batch = current_batch()
        result_path = Path(batch["result"]) if batch.get("result") else None
        if not result_path or not result_path.is_file():
            raise ValueError("请等 001 输出本票 FBA 号，再运行 002。")
        workflow, shipments = read_amazon_results(result_path)
        if len(shipments) == 1:
            return customs["main"](argv)
        folder = batch_folder(batch)
        marker_path = folder / "分派报关.json"
        confirmed = None
        if marker_path.is_file():
            index = json.loads(marker_path.read_text(encoding="utf-8-sig"))
            confirmed = index.get("派送确认") if isinstance(index, dict) else None
        try:
            group_shipments(shipments, confirmed)
        except ValueError:
            confirmed = confirm_delivery_groups(shipments)
        else:
            print("沿用本批已确认的派送方式。")
        write_split_documents(batch, folder, result_path, workflow, shipments, confirmed, customs)
        return 0
    except (OSError, RuntimeError, ValueError) as error:
        print(f"报关文件生成失败：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
