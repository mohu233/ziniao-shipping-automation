"""Browser steps for a confirmed Amazon STA batch in Lingxing FBA."""

from __future__ import annotations

import re
import shutil
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from zipfile import BadZipFile, ZipFile

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError


FBA_CARGO_URL = "https://erp.lingxing.com/erp/msupply/fbaCargo"
FBA_ID = re.compile(r"FBA[A-Z0-9]+")
STA_ID = re.compile(r"wf[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
FBA_SEARCH = ".ak-advanced-input__new input.el-input__inner:not([readonly])"
FBA_SHIPMENT_CHECKBOX = ".vxe-cell--checkbox:not([title])"
FBA_TABLE_BODY = ".vxe-table--body-wrapper, .el-table__body-wrapper"
SYNC_BUTTON_NAME = re.compile(r"^同步(?:\s*[\ue000-\uf8ff]+)?$")
EXPORT_BUTTON_NAME = re.compile(r"^导出(?:\s*[\ue000-\uf8ff]+)?$")
RESULT_LOADING = ".vxe-loading.is--visible:visible, .el-loading-mask:visible"


class LingxingShipmentError(RuntimeError):
    """The displayed Lingxing state did not establish a safe handoff."""


def _remaining_ms(deadline):
    return max(1, int((deadline - monotonic()) * 1000))


def _detail_url(url):
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.netloc == "erp.lingxing.com"
        and parts.path.startswith("/erp/msupply/")
        and parts.path.endswith("/SendToAmazonDetail")
        and bool(parse_qs(parts.query).get("localTaskId"))
    )


def _open_fba_list(page, timeout_ms, *, created_on=None, refresh=False):
    if refresh or page.url.split("?", 1)[0] != FBA_CARGO_URL:
        page.goto(FBA_CARGO_URL, wait_until="domcontentloaded", timeout=timeout_ms)
    page.get_by_role("button", name=SYNC_BUTTON_NAME).wait_for(timeout=timeout_ms)
    if created_on is not None:
        date_text = date.fromisoformat(str(created_on)).isoformat()
        start = page.get_by_placeholder("开始日期", exact=True)
        start.fill(date_text, timeout=timeout_ms)
        start.press("Enter", timeout=timeout_ms)
        if start.input_value(timeout=timeout_ms) != date_text:
            raise LingxingShipmentError("未能确认领星的开始日期已生效。")


def _submit_fba_search(page, fba_id, timeout_ms):
    search = page.locator(FBA_SEARCH).filter(visible=True)
    search.wait_for(timeout=timeout_ms)
    readonly = page.locator(".ak-advanced-input__new input[readonly]").filter(visible=True)
    if readonly.count() != 2 or readonly.first.input_value() != "货件单号":
        raise LingxingShipmentError("领星 FBA 搜索条件不是「货件单号」。")
    search.fill(fba_id, timeout=timeout_ms)
    search.press("Enter", timeout=timeout_ms)


def _search_result_presence(page, fba_id, timeout_ms):
    deadline = monotonic() + timeout_ms / 1000
    loading = page.locator(RESULT_LOADING).first
    found = page.locator(f"{FBA_TABLE_BODY}, .el-table").get_by_text(fba_id, exact=True).filter(visible=True).first
    empty = page.locator(".vxe-table--empty-block:visible, .el-table__empty-block:visible").first
    loading.wait_for(state="hidden", timeout=timeout_ms)
    already_empty = empty.is_visible()
    _submit_fba_search(page, fba_id, _remaining_ms(deadline))

    loading_seen = False
    empty_since = None
    while monotonic() < deadline:
        if loading.is_visible():
            loading_seen = True
            empty_since = None
        elif found.is_visible():
            return True
        elif empty.is_visible() and (loading_seen or not already_empty):
            now = monotonic()
            if empty_since is None:
                empty_since = now
            if now - empty_since >= 0.65:
                return False
        else:
            empty_since = None
        page.wait_for_timeout(min(100, _remaining_ms(deadline)))
    raise LingxingShipmentError(f"领星未回读 {fba_id} 本次搜索的新结果，无法确认货件是否已存在。")


def _existing_task(page, sta_id, fba_ids, deadline, created_on=None):
    task = page.locator(FBA_TABLE_BODY).get_by_text(sta_id, exact=True).filter(visible=True)
    if task.first.is_visible():
        return task.first

    for i, fba_id in enumerate(fba_ids):
        timeout = min(_remaining_ms(deadline), 12_000)
        if i:
            _open_fba_list(page, timeout, created_on=created_on, refresh=True)
        # The shipment number and STA may be rendered in separate frozen/main tables.
        if _search_result_presence(page, fba_id, timeout):
            try:
                task.first.wait_for(timeout=timeout)
            except PlaywrightTimeoutError as error:
                raise LingxingShipmentError(f"领星能查到 {fba_id}，但没有与之匹配的 STA 任务号 {sta_id}。") from error
            return task.first
    return None


def _open_verified_detail(page, task, fba_ids, deadline):
    boxes = page.get_by_role("tabpanel", name="箱子标签", exact=True).filter(visible=True)
    tab = page.get_by_role("tab", name="箱子标签", exact=True).filter(visible=True)
    try:
        task.click(timeout=_remaining_ms(deadline))
        page.wait_for_url(lambda url: _detail_url(url), timeout=_remaining_ms(deadline))
        detail_url = page.url
        boxes.or_(tab).first.wait_for(timeout=_remaining_ms(deadline))
        if not boxes.is_visible():
            tab.click(timeout=_remaining_ms(deadline))
    except PlaywrightTimeoutError as error:
        raise LingxingShipmentError("领星已显示对应 STA，无法打开其详情和箱子标签，请核对当前页面。") from error
    for fba_id in fba_ids:
        try:
            boxes.get_by_text(fba_id, exact=True).filter(visible=True).first.wait_for(timeout=_remaining_ms(deadline))
        except PlaywrightTimeoutError as error:
            raise LingxingShipmentError(f"已打开领星已同步的 STA 详情，但未在箱子标签找到 {fba_id}。") from error
    exact_fba = re.compile(r"^FBA[A-Z0-9]+$")
    shown_fba = {text.strip() for text in boxes.get_by_text(exact_fba).filter(visible=True).all_text_contents()}
    unexpected = sorted(shown_fba - set(fba_ids))
    if unexpected:
        raise LingxingShipmentError(f"领星 STA 内还有未在本次确认表中的货件：{'、'.join(unexpected)}。")
    return detail_url


def _request_sync(page, sta_id, store_name, deadline):
    page.get_by_role("button", name=SYNC_BUTTON_NAME).click(timeout=_remaining_ms(deadline))
    page.get_by_text("同步货件", exact=True).click(timeout=_remaining_ms(deadline))
    dialog = page.get_by_role("dialog", name="同步货件", exact=True)
    dialog.get_by_text("STA任务号", exact=True).click(timeout=_remaining_ms(deadline))
    dialog.get_by_placeholder("一行一个，多个时回车换行").fill(sta_id, timeout=_remaining_ms(deadline))
    dialog.get_by_text("选择店铺", exact=True).click(timeout=_remaining_ms(deadline))
    store = page.get_by_role("tooltip").get_by_text(store_name, exact=True).filter(visible=True)
    store.click(timeout=_remaining_ms(deadline))
    dialog.get_by_role("button", name="确定", exact=True).click(timeout=_remaining_ms(deadline))
    dialog.wait_for(state="hidden", timeout=min(_remaining_ms(deadline), 20_000))


def ensure_lingxing_shipments(
    page: Page,
    sta_workflow_id: str,
    fba_ids,
    *,
    store_name: str | None = None,
    created_on: str | date | None = None,
    timeout_ms: int = 120_000,
) -> str:
    """Find the STA detail, syncing once only if the exact FBA IDs are absent."""
    sta_id = sta_workflow_id.strip().lower()
    ids = tuple(dict.fromkeys(fba_ids))
    if not STA_ID.fullmatch(sta_id) or not ids or any(not FBA_ID.fullmatch(code) for code in ids):
        raise ValueError("请提供有效的 STA 任务号和已确认的完整 FBA 货件号。")
    if timeout_ms <= 0:
        raise ValueError("领星等待时间须大于 0。")
    deadline = monotonic() + timeout_ms / 1000
    try:
        _open_fba_list(page, min(_remaining_ms(deadline), 25_000), created_on=created_on)
        task = _existing_task(page, sta_id, ids, deadline, created_on)
    except PlaywrightTimeoutError as error:
        raise LingxingShipmentError("领星 FBA 列表或货件单号搜索框未加载，检查浏览器中的登录和页面状态。") from error
    if task is not None:
        return _open_verified_detail(page, task, ids, deadline)
    if not store_name:
        raise LingxingShipmentError("领星尚未显示这批货件，同步前需要提供领星店铺全名。")

    try:
        _request_sync(page, sta_id, store_name, deadline)
    except PlaywrightTimeoutError as error:
        raise LingxingShipmentError("领星同步货件对话框未按预期完成。重新运行前，请按 STA 或 FBA 货件号回查。") from error

    try:
        while monotonic() < deadline:
            page.wait_for_timeout(min(_remaining_ms(deadline), 2500))
            _open_fba_list(page, min(_remaining_ms(deadline), 20_000), created_on=created_on, refresh=True)
            task = _existing_task(page, sta_id, ids, deadline, created_on)
            if task is not None:
                return _open_verified_detail(page, task, ids, deadline)
    except PlaywrightTimeoutError as error:
        raise LingxingShipmentError("领星同步请求已发出，但界面未回读到完整的确认结果。") from error
    raise LingxingShipmentError(f"领星同步请求已发出，但等待 {sta_id} 的货件结果超时。")


def validate_lingxing_packing_list(path, *, expected_fba_id=None):
    """Read a manual or downloaded workbook and optionally require per-FBA identity."""
    from lingxing_packing_list import read_packing_list

    path = Path(path)
    packing = read_packing_list(path)
    if expected_fba_id is not None and packing.fba_id != expected_fba_id:
        raise LingxingShipmentError(
            f"装箱单表内的 FBA 货件号为 {packing.fba_id or '空白'}，预期 {expected_fba_id}：{path}"
        )
    return packing


def extract_lingxing_packing_archive(source, fba_ids, output_dir) -> dict[str, Path]:
    """Extract the requested original XLSX files after verifying their FBA cells."""
    ids = tuple(dict.fromkeys(fba_ids))
    if not ids or any(not FBA_ID.fullmatch(fba_id) for fba_id in ids):
        raise ValueError("请指定要从领星批量导出 ZIP 提取的完整 FBA 货件号。")
    source = Path(source)
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        with ZipFile(source) as archive, TemporaryDirectory(dir=output_dir) as directory:
            stage = Path(directory)
            matched = {}
            for number, info in enumerate(archive.infolist(), 1):
                if info.is_dir() or Path(info.filename).suffix.lower() != ".xlsx":
                    continue
                # Use a local name, never the archive member's possible path.
                if info.file_size > 100 * 1024 * 1024:
                    raise LingxingShipmentError(f"领星批量导出的单个工作簿过大：{info.filename}")
                candidate = stage / f"{number}.xlsx"
                with archive.open(info) as excel, candidate.open("wb") as output:
                    shutil.copyfileobj(excel, output)
                try:
                    packing = validate_lingxing_packing_list(candidate)
                except (ValueError, BadZipFile) as error:
                    raise LingxingShipmentError(f"领星 ZIP 工作簿无法校验：{info.filename}，{error}") from error
                fba_id = packing.fba_id
                if not fba_id:
                    raise LingxingShipmentError(f"领星 ZIP 工作簿没有表内 FBA 货件号：{info.filename}")
                if fba_id not in ids:
                    candidate.unlink()
                    continue
                if fba_id in matched:
                    raise LingxingShipmentError(f"领星 ZIP 有重复的货件装箱清单：{fba_id}")
                matched[fba_id] = candidate

            missing = [fba_id for fba_id in ids if fba_id not in matched]
            if missing:
                raise LingxingShipmentError(f"领星 ZIP 缺少指定货件的装箱清单：{'、'.join(missing)}")
            result = {fba_id: output_dir / f"{fba_id}_装箱清单.xlsx" for fba_id in ids}
            for fba_id, target in result.items():
                matched[fba_id].replace(target)
            return result
    except BadZipFile as error:
        raise LingxingShipmentError(f"无法打开领星批量导出 ZIP：{source}") from error


def _select_fba_export(page, fba_id, created_on, deadline):
    _open_fba_list(page, _remaining_ms(deadline), created_on=created_on, refresh=created_on is not None)
    _submit_fba_search(page, fba_id, _remaining_ms(deadline))
    exact_fba = page.locator(".vxe-table--body-wrapper").get_by_text(fba_id, exact=True).filter(visible=True)
    exact_fba.first.wait_for(timeout=_remaining_ms(deadline))
    page.locator(RESULT_LOADING).first.wait_for(state="hidden", timeout=_remaining_ms(deadline))
    rows = page.locator(".vxe-table--body-wrapper tr").filter(
        has=page.get_by_text(fba_id, exact=True).filter(visible=True),
    ).filter(visible=True)
    row_ids = rows.evaluate_all("rows => rows.map(row => row.getAttribute('rowid'))")
    # The main table and the pinned columns can render the same shipment row twice.
    same_row = len(row_ids) == 1 or (len(row_ids) > 1 and row_ids[0] and len(set(row_ids)) == 1)
    checkbox = rows.locator(FBA_SHIPMENT_CHECKBOX).filter(visible=True)
    if not same_row or checkbox.count() != 1 or page.locator(FBA_SHIPMENT_CHECKBOX).filter(visible=True).count() != 1:
        raise LingxingShipmentError(f"无法将 {fba_id} 唯一对应到领星货件行和勾选框，未提交装箱清单导出。")
    classes = (checkbox.get_attribute("class") or "").split()
    if checkbox.get_attribute("aria-checked") != "true" and "is--checked" not in classes:
        checkbox.click(timeout=_remaining_ms(deadline))
    page.get_by_role("button", name=EXPORT_BUTTON_NAME).click(timeout=_remaining_ms(deadline))
    page.get_by_text("导出装箱清单", exact=True).filter(visible=True).click(timeout=_remaining_ms(deadline))
    dialog = page.get_by_role("dialog", name="导出装箱清单", exact=True)
    dialog.get_by_text("导出不包含图片", exact=True).click(timeout=_remaining_ms(deadline))
    confirm = dialog.get_by_role("button", name="确定", exact=True)
    confirm.wait_for(timeout=_remaining_ms(deadline))
    return confirm


def download_lingxing_fba_packing_list(
    page: Page,
    fba_id: str,
    output_path,
    *,
    created_on: str | date | None = None,
    timeout_ms: int = 45_000,
) -> Path:
    """Download an original, individually verified list from the FBA cargo table."""
    path = Path(output_path).resolve()
    if not FBA_ID.fullmatch(fba_id) or path.suffix.lower() != ".xlsx" or timeout_ms <= 0:
        raise ValueError("请提供完整 FBA 货件号、.xlsx 输出路径和有效等待时间。")
    if path.is_file():
        validate_lingxing_packing_list(path, expected_fba_id=fba_id)
        return path

    deadline = monotonic() + timeout_ms / 1000
    try:
        confirm = _select_fba_export(page, fba_id, created_on, deadline)
    except PlaywrightTimeoutError as error:
        raise LingxingShipmentError(f"未能打开 {fba_id} 的逐票导出。请核对货件筛选与创建日期范围。") from error
    try:
        with page.expect_download(timeout=_remaining_ms(deadline)) as event:
            confirm.click(timeout=_remaining_ms(deadline))
        download = event.value
    except PlaywrightTimeoutError as error:
        raise LingxingShipmentError(
            f"{fba_id} 的导出已尝试提交，但未收到浏览器下载。请查看下载记录或使用已导出的原始 XLSX/ZIP。"
        ) from error
    failure = download.failure()
    if failure:
        raise LingxingShipmentError(f"领星逐票装箱清单下载失败：{failure}")
    suffix = Path(download.suggested_filename).suffix.lower()
    if suffix not in {".xlsx", ".zip"}:
        raise LingxingShipmentError(f"领星逐票导出返回了无法校验的文件：{download.suggested_filename}")

    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        stage = Path(directory)
        downloaded = stage / f"领星装箱清单{suffix}"
        download.save_as(downloaded)
        if suffix == ".zip":
            downloaded = extract_lingxing_packing_archive(downloaded, [fba_id], stage)[fba_id]
        else:
            try:
                validate_lingxing_packing_list(downloaded, expected_fba_id=fba_id)
            except (ValueError, BadZipFile) as error:
                raise LingxingShipmentError(f"领星逐票装箱 XLSX 未通过校验：{error}") from error
        downloaded.replace(path)
    return path


def download_lingxing_packing_list(
    page: Page,
    detail_url: str,
    output_path,
    *,
    timeout_ms: int = 45_000,
) -> Path:
    """Download from 商品装箱 at STA scope. Several groups use 合并导出."""
    if not _detail_url(detail_url):
        raise ValueError("请提供从领星 FBA 列表核对过的 STA 详情 URL。")
    path = Path(output_path).resolve()
    if path.suffix.lower() != ".xlsx" or timeout_ms <= 0:
        raise ValueError("导出的装箱清单需要 .xlsx 输出路径和有效等待时间。")

    deadline = monotonic() + timeout_ms / 1000
    try:
        if page.url != detail_url:
            page.goto(detail_url, wait_until="domcontentloaded", timeout=_remaining_ms(deadline))
        page.get_by_text("商品装箱", exact=True).click(timeout=_remaining_ms(deadline))
        panel = page.get_by_role("tabpanel", name="商品装箱", exact=True)
        group_exports = panel.get_by_role("button", name="导出装箱清单", exact=True).filter(visible=True)
        group_exports.first.wait_for(timeout=_remaining_ms(deadline))
        if group_exports.count() == 1:
            export = group_exports.first
            action = "导出装箱清单"
        else:
            action = "合并导出"
            export = panel.get_by_text(action, exact=True).filter(visible=True)
        export.wait_for(timeout=_remaining_ms(deadline))
    except PlaywrightTimeoutError as error:
        raise LingxingShipmentError("领星 STA 详情的「商品装箱」未显示可用导出。") from error

    try:
        with page.expect_download(timeout=_remaining_ms(deadline)) as event:
            export.click(timeout=_remaining_ms(deadline))
        download = event.value
    except PlaywrightTimeoutError as error:
        raise LingxingShipmentError(f"在领星「商品装箱」点击「{action}」后未收到浏览器下载。可使用人工下载的原始 XLSX。") from error
    error = download.failure()
    if error:
        raise LingxingShipmentError(f"领星装箱清单下载失败：{error}")
    if Path(download.suggested_filename).suffix.lower() != ".xlsx":
        raise LingxingShipmentError(f"领星返回了非 XLSX 下载：{download.suggested_filename}")

    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".xlsx", delete=False) as temporary:
        temporary_path = Path(temporary.name)
    try:
        download.save_as(temporary_path)
        try:
            validate_lingxing_packing_list(temporary_path)
        except ValueError as error:
            raise LingxingShipmentError(f"收到领星 XLSX，但未通过装箱单校验：{error}") from error
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return path
