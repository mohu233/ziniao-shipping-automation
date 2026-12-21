"""Generate the cross-border SKU upload file from a shipment and the product index."""

import argparse
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import load_workbook


PUSH_FOLDER = Path(__file__).resolve().parent
PROJECT_FOLDER = PUSH_FOLDER.parent
sys.path.insert(0, str(PROJECT_FOLDER))

from shipment_product_index import DECLARATION_RULES, PRODUCT_INDEX_FILE, enrich_shipment_items
from split_declaration import merge_declaration_sites, read_split_declarations


PUSH_TEMPLATE_FILE = PUSH_FOLDER / "原件.xlsx"
PUSH_OUTPUT_FILE = PUSH_FOLDER / "output.xlsx"

def _push_row(item, declaration_group=None):
    sku = item["SKU"]
    parent_sku = sku.split("-", 1)[0]
    name = item["name"]
    net_weight = item["weight"]
    gross_weight = item["weight_m"]
    hs_code, element_hs_code, garment_elements = DECLARATION_RULES[name]
    if declaration_group is not None:
        parent_sku = declaration_group["mother_sku"]
        hs_code = element_hs_code = declaration_group["hs_code"]
        if not re.fullmatch(r"[0-9]{10}", hs_code):
            raise ValueError(f"{sku} 在本票报关单中的商品编号无效：{hs_code!r}")
    elements = "|".join((
        "1", "0", item["workmanship"],
        *(element.format(name=name) for element in garment_elements),
        item["material"], "Chevibe", sku, "", "", "",
    ))
    declaration = "\n".join((
        "母SKU", parent_sku,
        "电商平台SKU", sku,
        "HSCode", element_hs_code,
        "申报品名", name,
        "成交单位", "007 - 个",
        "境内货源地", "44199 - 东莞",
        "毛重(kg)", gross_weight,
        "净重(kg)", net_weight,
        "申报要素", elements,
    ))
    return (
        parent_sku, sku, hs_code, name, "", declaration, "44199", "件",
        gross_weight, net_weight, "1", "FBA", item["FNSKU"],
        "东莞市鑫丰鼎服饰有限公司", item["cost"], "美元", "美国",
    )


def generate_push_file(
    shipment_data,
    index_path=PRODUCT_INDEX_FILE,
    template_path=PUSH_TEMPLATE_FILE,
    output_path=PUSH_OUTPUT_FILE,
    *,
    declaration_sites=None,
):
    """Write the SKU upload rows in the order of the selected shipment."""
    items = enrich_shipment_items(shipment_data, index_path=index_path)
    if not items:
        raise ValueError("未读取到可以生成推送文件的 SKU")
    unknown = [f"{item['SKU']}（{item['name']}）" for item in items if item["name"] not in DECLARATION_RULES]
    if unknown:
        raise ValueError("推送模板缺少以下申报品名的规则：" + "、".join(unknown))
    if declaration_sites is None:
        rows = [_push_row(item) for item in items]
    else:
        if len(items) != len(declaration_sites) or {item["SKU"] for item in items} != declaration_sites.keys():
            raise ValueError("本票扫码 SKU 与 002 报关项号清单不一致，或存在重复 SKU")
        rows = []
        for item in items:
            sku = item["SKU"]
            group, declared = declaration_sites[sku]
            if item["total"] != declared["units"] or item["FNSKU"] != declared["fnsku"]:
                raise ValueError(f"{sku} 的数量或 FNSKU 与 002 本票报关明细不一致")
            rows.append(_push_row(item, group))

    template = Path(template_path).resolve()
    output = Path(output_path).resolve()
    if output == template or output == Path(index_path).resolve():
        raise ValueError("推送文件路径不能指向原始模板或产品索引")
    workbook = load_workbook(template)
    try:
        sheet = workbook["SKU导入模板"]
        for row in sheet.iter_rows(min_row=3, max_col=len(rows[0])):
            for cell in row:
                cell.value = None
        for row_number, values in enumerate(rows, start=3):
            for column, value in enumerate(values, start=1):
                sheet.cell(row_number, column, value)

        output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=output.parent, suffix=".xlsx", delete=False) as temporary:
            temporary_path = Path(temporary.name)
        try:
            workbook.save(temporary_path)
            if declaration_sites is not None:
                from shipment_handoff import validate_push
                with temporary_path.open("rb") as saved:
                    validate_push(saved, declaration_sites)
            temporary_path.replace(output)
        finally:
            temporary_path.unlink(missing_ok=True)
    finally:
        workbook.close()
    return output


def main(argv=None):
    from shipment_ide import no_arguments
    from ziniao_login import SHIPMENT_WORKBOOK_FILE, choose_shipment_from_workbook

    parser = argparse.ArgumentParser(description="按发货 SKU 和产品索引生成跨境通 SKU 推送文件")
    parser.add_argument("--workbook", "--input", type=Path, default=SHIPMENT_WORKBOOK_FILE, help="发货表或扫码导出的 XLSX")
    parser.add_argument("--mode", choices=("air", "sea"), help="air 空运，sea 海运")
    parser.add_argument("--index", type=Path, default=PRODUCT_INDEX_FILE, help="共用产品索引")
    parser.add_argument("--output", type=Path, default=PUSH_OUTPUT_FILE, help="推送文件目标路径")
    args = parser.parse_args(argv)
    try:
        declaration_sites = None
        if no_arguments(argv):
            from shipment_handoff import (
                _batch_declaration, _batch_form_fields, _batch_result, load_declaration, read_amazon_results,
            )
            from shipment_ide import batch_folder, current_batch

            batch = current_batch()
            folder = batch_folder(batch)
            args.workbook, args.mode = Path(batch["workbook"]), batch["mode"]
            args.output = folder / "SKU推送.xlsx"
            _, shipments = read_amazon_results(_batch_result(batch))
            if (folder / "分派报关.json").exists():
                declarations = read_split_declarations(folder, shipments, args.mode, index_path=args.index)
                declaration_sites = merge_declaration_sites([(declaration.name, declaration.sites) for declaration in declarations])
                print(f"{'、'.join(declaration.name for declaration in declarations)}共用一份 SKU 上传文件。")
            else:
                customs, manifest_path = _batch_declaration(folder)
                manifest, declaration_sites = load_declaration(manifest_path)
                if Path(manifest["customs_file"]["path"]).resolve() != customs.resolve():
                    raise ValueError("报关项号清单引用了其他报关文件，请重新运行 002。")
                _batch_form_fields(customs, shipments, args.mode)
                print(f"本票 {'+'.join(shipments)}，推送商品编号取自 {customs.name}")
        label, items = choose_shipment_from_workbook(args.workbook, mode=args.mode)
        if args.output.resolve() == args.workbook.resolve():
            raise ValueError("推送文件路径不能指向发货表")
        output = generate_push_file(items, index_path=args.index, output_path=args.output,
                                    declaration_sites=declaration_sites)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"生成推送文件失败：{error}\n")
    print(f"已生成 {label}推送文件：{output}（{len(items)} 个 SKU）")


if __name__ == "__main__":
    main()
