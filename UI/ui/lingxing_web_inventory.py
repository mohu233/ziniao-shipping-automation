"""Read FBA inventory through an authenticated Lingxing web session."""

from contextlib import redirect_stdout
import os
import sys
from time import monotonic
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError, sync_playwright

from shipment_browser_login import _is_login_page, _put_credentials, load_login_config


ERP_ORIGIN = "https://erp.lingxing.com"
ERP_HOME = f"{ERP_ORIGIN}/erp/home"
INVENTORY_PATH = "/api/storage/fbaLists"
PAGE_SIZE = 100
LOGIN_TIMEOUT_SECONDS = 120
REQUEST_TIMEOUT_MS = 30_000
SESSION_HEADERS = (
    "auth-token", "x-ak-company-id", "x-ak-env-key", "x-ak-uid", "x-ak-version", "x-ak-zid",
)


class WebInventoryError(ValueError):
    """A user-facing error that does not disclose session information."""


def _progress(message):
    print(f"INDEX_STATUS {message}", file=sys.stderr, flush=True)


def _is_erp_url(url):
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc.lower() in ("erp.lingxing.com", "erp.lingxing.com:443")


def _launch_browser(playwright):
    for channel in ("chrome", "msedge"):
        try:
            return playwright.chromium.launch(channel=channel, headless=False)
        except BrowserError:
            continue
    raise WebInventoryError("无法打开 Chrome 或 Edge。请确认有可用的浏览器后重试。")


def _login(page, credentials):
    headers = {}

    def capture(request):
        if not _is_erp_url(request.url) or not urlsplit(request.url).path.startswith("/api/"):
            return
        observed = request.headers
        if observed.get("auth-token", "").strip():
            headers.update({key: observed[key] for key in SESSION_HEADERS if key in observed})

    page.on("request", capture)
    try:
        page.goto(ERP_HOME, wait_until="domcontentloaded", timeout=REQUEST_TIMEOUT_MS)
        password = page.locator('input[name="pwd"][type="password"]').filter(visible=True)
        account_tab = page.get_by_text("账号登录", exact=True).filter(visible=True)
        submitted = False
        deadline = monotonic() + LOGIN_TIMEOUT_SECONDS
        while monotonic() < deadline:
            if headers and _is_erp_url(page.url) and urlsplit(page.url).path.startswith("/erp/"):
                return headers
            if not submitted and _is_login_page(page.url, "lingxing") and (password.count() or account_tab.count()):
                submitted = True
                with redirect_stdout(sys.stderr):
                    _put_credentials(page, "lingxing", credentials)
                _progress("如果领星要求确认协议或完成验证，请在打开的浏览器中操作。")
            page.wait_for_timeout(250)
        if _is_login_page(page.url, "lingxing"):
            raise WebInventoryError("领星网页登录未完成。请检查保存的账号和密码，并在浏览器中完成验证后重试。")
        raise WebInventoryError("领星未返回可用的登录会话。请确认网页账号可访问领星 ERP 后重试。")
    finally:
        page.remove_listener("request", capture)


def _text(value):
    return str(value).strip() if isinstance(value, (str, int)) else ""


def _read_inventory_page(api, headers, offset):
    response = api.post(
        f"{ERP_ORIGIN}{INVENTORY_PATH}",
        headers={**headers, "origin": ERP_ORIGIN, "referer": ERP_HOME},
        data={
            "cid": "", "bid": "", "attribute": "", "asin_principal": "",
            "search_field": "parent_asin", "search_value": "", "is_cost_page": 0,
            "status": "1,0", "senior_search_list": "[]", "offset": offset, "length": PAGE_SIZE,
            "fulfillment_channel_type": "FBA", "is_hide_zero_stock": "0",
            "is_parant_asin_merge": "0", "req_time_sequence": f"{INVENTORY_PATH}$$2",
        },
        max_redirects=0,
        timeout=REQUEST_TIMEOUT_MS,
    )
    try:
        if response.status in (401, 403) or 300 <= response.status < 400:
            raise WebInventoryError("领星会话没有库存访问权限或已失效。请核对网页账号的 FBA 库存权限后重试。")
        if not response.ok:
            raise WebInventoryError(f"领星库存读取失败（HTTP {response.status}），请稍后重试。")
        try:
            result = response.json()
        except ValueError:
            raise WebInventoryError("领星库存返回了无法读取的数据，请确认网页已正常登录。") from None
    finally:
        response.dispose()
    if not isinstance(result, dict) or _text(result.get("code")) not in {"0", "1", "200"}:
        raise WebInventoryError("领星未返回库存数据，请核对网页账号的 FBA 库存权限。")
    total = _text(result.get("total"))
    rows = result.get("list")
    if not isinstance(rows, list) or not total.isascii() or not total.isdigit() or len(total) > 12:
        raise WebInventoryError("领星库存返回的分页格式有变化，请重试。")
    return int(total), rows


def _read_inventory(api, headers):
    offset = 0
    expected = None
    listings = []
    seen = set()
    while expected is None or offset < expected:
        total, rows = _read_inventory_page(api, headers, offset)
        if expected is None:
            expected = total
        if total != expected or len(rows) > PAGE_SIZE or offset + len(rows) > expected or (not rows and offset < expected):
            raise WebInventoryError("领星库存分页不完整或读取期间发生变化，请重新更新。")
        for row in rows:
            if not isinstance(row, dict) or not {"seller_sku", "asin", "fnsku"} <= row.keys():
                raise WebInventoryError("领星库存缺少 MSKU、ASIN 或 FNSKU 字段，请核对库存页面。")
            sku, asin, fnsku = (_text(row[key]) for key in ("seller_sku", "asin", "fnsku"))
            shop = _text(row.get("sid"))
            row_id = _text(row.get("unique_id")) or _text(row.get("id"))
            identity = (shop, row_id, sku, asin, fnsku)
            if identity in seen:
                raise WebInventoryError("领星库存翻页返回了重复记录，请重新更新。")
            seen.add(identity)
            if sku and asin and fnsku and _text(row.get("is_delete")) in {"", "0"}:
                listings.append({"seller_sku": sku, "asin": asin, "fnsku": fnsku})
        offset += len(rows)
        if rows:
            _progress(f"已读取领星库存 {offset}/{expected} 条。")
    if not listings:
        raise WebInventoryError("领星库存未返回同时包含 MSKU、ASIN 和 FNSKU 的可用记录。")
    return listings


def fetch_web_listings(root):
    """Read identifiers available to the saved Lingxing website account."""
    try:
        credentials = load_login_config(root / "config.yaml", site="lingxing").get("lingxing")
    except (OSError, ValueError):
        raise WebInventoryError("请在工作环境的「账号与店铺」保存领星网页账号和密码。") from None
    if not credentials:
        raise WebInventoryError("请在工作环境的「账号与店铺」保存领星网页账号和密码。")

    # The worker is short-lived. Disable driver debugging to keep session data out of logs.
    os.environ.pop("DEBUG", None)
    os.environ.pop("PWDEBUG", None)
    _progress("正在打开领星网页登录。")
    try:
        with sync_playwright() as playwright:
            browser = _launch_browser(playwright)
            try:
                context = browser.new_context(accept_downloads=False, locale="zh-CN")
                headers = _login(context.new_page(), credentials)
                _progress("网页登录已完成，正在读取领星 FBA 库存。")
                return _read_inventory(context.request, headers)
            finally:
                browser.close()
    except BrowserError:
        raise WebInventoryError("无法访问领星网页或读取库存。请检查网络，并保持浏览器打开直至更新结束。") from None
