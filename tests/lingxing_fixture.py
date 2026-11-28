"""Offline browser fixture for the production Lingxing STA and XLSX steps."""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
from urllib.parse import urlsplit

from openpyxl import Workbook

from lingxing_shipment_browser import (
    FBA_CARGO_URL,
    FBA_ID,
    STA_ID,
    download_lingxing_fba_packing_list,
    ensure_lingxing_shipments,
    validate_lingxing_packing_list,
)


_PATTERN = "https://erp.lingxing.com/**"
_STORE = "离线测试店铺"
_LIST = urlsplit(FBA_CARGO_URL).path
_DETAIL = f"{_LIST}/SendToAmazonDetail"
_DETAIL_URL = f"{FBA_CARGO_URL}/SendToAmazonDetail?localTaskId=90000000001"
_SYNC = f"{_LIST}/__fixture_sync"
_DOWNLOAD = f"{_LIST}/__fixture_download"


_LIST_HTML = """<!doctype html><meta charset="utf-8">
<title>离线领星 FBA 货件</title>
<button id="sync-menu">同步</button>
<button id="sync-open" hidden>同步货件</button>
<button id="export-menu">导出</button>
<button id="export-open" hidden>导出装箱清单</button>

<div class="ak-advanced-input__new">
  <input readonly value="货件单号">
  <input readonly value="精确">
  <input class="el-input__inner" aria-label="货件号查询">
</div>
<div class="vxe-table--body-wrapper body--wrapper">
  <table><tbody><tr id="result" rowid="row_25" hidden>
    <td><span id="fba-number"></span></td>
    <td><a id="sta-task"></a></td>
  </tr></tbody></table>
  <div class="vxe-table--empty-block" hidden>没有找到货件</div>
</div>
<div class="vxe-table--body-wrapper fixed-left--wrapper">
  <table><tbody><tr id="result-fixed" rowid="row_25" hidden>
    <td><button class="vxe-cell--checkbox" role="checkbox" aria-checked="false">选中货件</button></td>
    <td><span id="fba-number-fixed"></span></td>
  </tr></tbody></table>
</div>

<section role="dialog" aria-label="同步货件" id="sync-dialog" hidden>
  <button id="sta-kind">STA任务号</button>
  <textarea placeholder="一行一个，多个时回车换行"></textarea>
  <button id="store-open">选择店铺</button>
  <div role="tooltip" id="store-tooltip" hidden><button id="store-choice"></button></div>
  <button id="sync-confirm" disabled>确定</button>
</section>

<section role="dialog" aria-label="导出装箱清单" id="export-dialog" hidden>
  <button id="without-images">导出不包含图片</button>
  <button id="export-confirm" disabled>确定</button>
</section>

<script>
const cfg = __CONFIG__;
const elt = id => document.getElementById(id);
const search = document.querySelector('.el-input__inner');
const checkbox = document.querySelector('.vxe-cell--checkbox');
const empty = document.querySelector('.vxe-table--empty-block');

elt('fba-number').textContent = cfg.fba;
elt('fba-number-fixed').textContent = cfg.fba;
elt('sta-task').textContent = cfg.workflow;
elt('sta-task').href = cfg.detail;
elt('store-choice').textContent = cfg.store;
elt('result').hidden = !cfg.synced;
elt('result-fixed').hidden = !cfg.synced;

search.onkeydown = e => {
  if (e.key !== 'Enter') return;
  const found = cfg.synced && search.value === cfg.fba;
  elt('result').hidden = !found;
  elt('result-fixed').hidden = !found;
  empty.hidden = found;
  checkbox.setAttribute('aria-checked', 'false');
};
checkbox.onclick = () => checkbox.setAttribute('aria-checked', 'true');

elt('sync-menu').onclick = () => elt('sync-open').hidden = false;
elt('sync-open').onclick = () => {
  elt('sync-open').hidden = true;
  elt('sync-dialog').hidden = false;
};
elt('sta-kind').onclick = () => elt('sta-kind').setAttribute('aria-pressed', 'true');
elt('store-open').onclick = () => elt('store-tooltip').hidden = false;
elt('store-choice').onclick = () => {
  elt('store-tooltip').hidden = true;
  elt('store-open').textContent = cfg.store;
  elt('sync-confirm').disabled = false;
};
elt('sync-confirm').onclick = async () => {
  const response = await fetch(cfg.sync, {
    method: 'POST',
    body: JSON.stringify({
      workflow: document.querySelector('textarea').value,
      store: elt('store-open').textContent,
      staKind: elt('sta-kind').getAttribute('aria-pressed') === 'true'
    })
  });
  if (response.ok) elt('sync-dialog').hidden = true;
};

elt('export-menu').onclick = () => {
  if (search.value === cfg.fba && checkbox.getAttribute('aria-checked') === 'true') {
    elt('export-open').hidden = false;
  }
};
elt('export-open').onclick = () => {
  elt('export-open').hidden = true;
  elt('export-dialog').hidden = false;
};
elt('without-images').onclick = () => elt('export-confirm').disabled = false;
elt('export-confirm').onclick = () => location.assign(cfg.download);
</script>"""


_DETAIL_HTML = """<!doctype html><meta charset="utf-8">
<title>离线领星 STA 详情</title>
<nav><span class="text">箱子标签</span></nav>
<div role="tablist">
  <div role="tab" id="tab-4" aria-controls="labels" aria-selected="false" tabindex="0">箱子标签</div>
</div>
<section role="tabpanel" aria-labelledby="tab-4" id="labels" hidden>
  <span id="fba-number"></span>
</section>
<script>
document.getElementById('fba-number').textContent = __FBA__;
const labelsTab = document.getElementById('tab-4');
labelsTab.onclick = () => {
  document.getElementById('tab-4').setAttribute('aria-selected', 'true');
  document.getElementById('labels').hidden = false;
};
if (__LABELS_ALREADY_OPEN__) {
  labelsTab.onclick();
  labelsTab.parentElement.hidden = true;
}
</script>"""


def _matrix(shipment_rows):
    return {
        (item["SKU"], item["FNSKU"], str(box)): int(quantity)
        for item in shipment_rows
        for box, quantity in item["packing"].items()
        if int(quantity) != 0
    }


def _workbook(shipment, shipment_rows):
    fba_id, name, address = shipment
    matrix = _matrix(shipment_rows)
    box_count = max(int(box) for _, _, box in matrix)
    box_numbers = [str(n) for n in range(1, box_count + 1)]
    totals = {box: sum(q for (_, _, number), q in matrix.items() if number == box) for box in box_numbers}
    total = sum(totals.values())

    workbook = Workbook()
    try:
        sheet = workbook.active
        sheet.append(["货件单号", fba_id, "货件名称", name, "配送地址", address])
        sheet.append(["装箱方式", "每箱多款SKU", "SKU种类", len(shipment_rows), "总箱数", box_count, "发货量", total])
        sheet.append([
            "序号", "MSKU", "FNSKU", "品名", "SKU", "有效期", "发货数量", "已装箱数",
            *(f"第{number}箱" for number in box_numbers),
        ])
        for index, item in enumerate(shipment_rows, 1):
            sku, fnsku = item["SKU"], item["FNSKU"]
            sheet.append([
                index, sku, fnsku, sku, item.get("local_sku", sku), None, item["total"], item["total"],
                *(matrix.get((sku, fnsku, box), 0) for box in box_numbers),
            ])
        sheet.append([None] * 4 + ["合计", None, total, total, *totals.values()])
        for label, value in (
            ("Weight of box (LB)", 44),
            ("Box length (IN)", 16),
            ("Box width (IN)", 24),
            ("Box height (IN)", 16),
        ):
            sheet.append([None] * 4 + [label, None, None, None] + [value] * box_count)
        sheet.append([None] * 4 + ["箱号", None, None, None, *(f"{fba_id}U{n:06d}" for n in range(1, box_count + 1))])
        sheet.append([None] * 4 + ["箱子名称", None, None, None, *(f"P1 - B{n}" for n in box_numbers)])
        buffer = BytesIO()
        workbook.save(buffer)
        return buffer.getvalue(), matrix, totals
    finally:
        workbook.close()


def run_lingxing_fixture(page, workflow, shipments, shipment_rows, output_dir, *, labels_already_open=False) -> list[Path]:
    """Exercise the real Lingxing browser steps and reconcile the downloaded fixture."""
    shipments = list(shipments)
    rows = list(shipment_rows)
    workflow = workflow.strip().lower()
    if not STA_ID.fullmatch(workflow) or len(shipments) != 1 or not FBA_ID.fullmatch(shipments[0][0]):
        raise ValueError("离线领星夹具需要一个有效格式的 STA 和一票虚构 FBA。")
    fba_id = shipments[0][0]
    target = Path(output_dir).resolve() / f"{fba_id}_装箱清单.xlsx"
    if target.exists():
        raise FileExistsError(f"本次测试须验证实际下载，输出文件已存在：{target}")

    payload, expected_matrix, expected_totals = _workbook(shipments[0], rows)
    state = {"sync": 0, "download": 0}

    def serve(route):
        request = route.request
        path = urlsplit(request.url).path
        if request.method == "GET" and path == _LIST:
            cfg = {
                "workflow": workflow, "fba": fba_id, "store": _STORE, "synced": bool(state["sync"]),
                "detail": _DETAIL_URL, "sync": _SYNC, "download": _DOWNLOAD,
            }
            route.fulfill(content_type="text/html; charset=utf-8", body=_LIST_HTML.replace("__CONFIG__", json.dumps(cfg)))
        elif request.method == "GET" and request.url == _DETAIL_URL and state["sync"] == 1:
            detail = _DETAIL_HTML.replace("__FBA__", json.dumps(fba_id)).replace(
                "__LABELS_ALREADY_OPEN__", json.dumps(labels_already_open),
            )
            route.fulfill(content_type="text/html; charset=utf-8", body=detail)
        elif request.method == "POST" and path == _SYNC:
            expected = {"workflow": workflow, "store": _STORE, "staKind": True}
            if state["sync"] or json.loads(request.post_data or "{}") != expected:
                route.fulfill(status=400, body="Unexpected fixture sync")
                return
            state["sync"] += 1
            route.fulfill(content_type="application/json", body="{}")
        elif request.method == "GET" and path == _DOWNLOAD and state["sync"] == 1:
            state["download"] += 1
            route.fulfill(
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": f'attachment; filename="{fba_id}_packing.xlsx"'},
                body=payload,
            )
        else:
            route.abort()

    page.context.route(_PATTERN, serve)
    try:
        detail_url = ensure_lingxing_shipments(page, workflow, [fba_id], store_name=_STORE, timeout_ms=12_000)
        downloaded = download_lingxing_fba_packing_list(page, fba_id, target, timeout_ms=8_000)
        parsed = validate_lingxing_packing_list(downloaded, expected_fba_id=fba_id)
    finally:
        page.context.unroute(_PATTERN, serve)

    if detail_url != _DETAIL_URL or state != {"sync": 1, "download": 1}:
        raise AssertionError(f"离线领星未按预期同步并下载一次：{state}")
    if _matrix(parsed.items) != expected_matrix or parsed.box_totals != expected_totals:
        raise AssertionError("离线领星回读的逐 SKU、FNSKU、箱号、件数与原始虚构数据不符。")
    return [downloaded]
