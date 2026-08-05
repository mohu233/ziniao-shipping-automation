"""Minimal ZiNiao WebDriver client extracted from the Amazon RPA project.

The client talks to the ZiNiao desktop application's local HTTP bridge,
starts a store browser, and attaches Selenium to its debugging port.
"""

from __future__ import annotations

import json
import os
import platform
import re
import socket
import subprocess
import time
import traceback
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import requests


Version = Literal["v5", "v6"]


@dataclass
class ZiNiaoConfig:
    company: str
    username: str
    password: str
    client_path: str
    webdriver_path: str
    socket_port: int = 16851
    version: Version = "v6"

    @classmethod
    def from_mapping(cls, config: dict[str, Any]) -> "ZiNiaoConfig":
        browser = config.get("browser", {})
        user = config.get("user_info", {})
        return cls(
            company=str(user.get("company", "")),
            username=str(user.get("username", "")),
            password=str(user.get("password", "")),
            client_path=str(browser.get("client_path", "")),
            webdriver_path=str(browser.get("webdriver_path", "")),
            socket_port=int(browser.get("socket_port", 16851)),
            version=browser.get("version", "v6"),
        )


class ZiNiaoClient:
    def __init__(self, config: ZiNiaoConfig):
        self.config = config
        self._system = platform.system()
        self._user_info = {
            "company": config.company,
            "username": config.username,
            "password": config.password,
        }

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.config.socket_port}"

    def request(self, action: str, **payload: Any) -> dict[str, Any]:
        data = {"action": action, "requestId": str(uuid.uuid4()), **payload}
        data.update(self._user_info)
        response = requests.post(self.endpoint, json=data, timeout=120)
        response.raise_for_status()
        result = response.json()
        if str(result.get("statusCode")) != "0":
            raise RuntimeError(f"ZiNiao {action} failed: {json.dumps(result, ensure_ascii=False)}")
        return result

    def kill_process(self) -> None:
        """Stop an already running ZiNiao client before web-driver mode."""
        if self._system == "Windows":
            process = "SuperBrowser.exe" if self.config.version == "v5" else "ziniao.exe"
            subprocess.run(["taskkill", "/f", "/t", "/im", process], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif self._system == "Darwin":
            subprocess.run(["killall", "ziniao"], check=False)
        elif self._system == "Linux":
            subprocess.run(["killall", "ziniaobrowser"], check=False)

    def start(self) -> None:
        """Start ZiNiao in local WebDriver bridge mode."""
        if self._system == "Windows":
            command = [self.config.client_path, "--run_type=web_driver", "--ipc_type=http",
                       f"--port={self.config.socket_port}"]
        elif self._system == "Darwin":
            command = ["open", "-a", self.config.client_path, "--args", "--run_type=web_driver",
                       "--ipc_type=http", f"--port={self.config.socket_port}"]
        elif self._system == "Linux":
            command = [self.config.client_path, "--no-sandbox", "--run_type=web_driver",
                       "--ipc_type=http", f"--port={self.config.socket_port}"]
        else:
            raise OSError(f"Unsupported platform: {self._system}")
        subprocess.Popen(command)
        timeout = float(os.getenv("ZINIAO_CLIENT_WAIT_TIMEOUT", "60"))
        poll_interval = float(os.getenv("AMAZON_RPA_POLL_INTERVAL", "0.25"))
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("client wait timeout and poll interval must be positive")
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(
                    ("127.0.0.1", self.config.socket_port), timeout=1
                ):
                    return
            except OSError as error:
                last_error = error
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(poll_interval, remaining))
        raise RuntimeError(
            f"ZiNiao local service did not start on port "
            f"{self.config.socket_port} within {timeout:g} seconds"
        ) from last_error

    def get_browser_list(self) -> list[dict[str, Any]]:
        return self.request("getBrowserList").get("browserList", [])

    def open_store(self, store: str | int, **options: Any) -> dict[str, Any]:
        payload = {
            "isWaitPluginUpdate": 0,
            "isHeadless": options.get("is_headless", 0),
            "isWebDriverReadOnlyMode": options.get("read_only", 0),
            "cookieTypeLoad": 0,
            "cookieTypeSave": options.get("cookie_type_save", 0),
            "runMode": "1",
            "isLoadUserPlugin": False,
            "pluginIdType": 1,
            "privacyMode": options.get("privacy_mode", 0),
            "notPromptForDownload": 1,
        }
        if str(store).isdigit():
            payload["browserId"] = str(store)
        else:
            payload["browserOauth"] = str(store)
        if options.get("inject_js"):
            payload["injectJsInfo"] = json.dumps(options["inject_js"])
        return self.request("startBrowser", **payload)

    def close_store(self, browser_oauth: str) -> dict[str, Any]:
        return self.request("stopBrowser", duplicate=0, browserOauth=browser_oauth)

    def attach_driver(self, opened: dict[str, Any]):
        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service
        browser_path = opened.get("browserPath")
        driver_path = None
        if browser_path:
            if browser_path.lower().endswith(("superbrowser.exe", "superbrowser")):
                browser_path = os.path.dirname(browser_path)
            driver_name = "webdriver.exe" if self._system == "Windows" else "webdriver"
            candidate = os.path.join(browser_path, driver_name)
            if os.path.exists(candidate):
                driver_path = candidate
        if not driver_path:
            raise FileNotFoundError("ZiNiao store webdriver was not found in browserPath")
        port = opened.get("debuggingPort")
        if not port:
            raise RuntimeError("ZiNiao response did not include debuggingPort")
        options = webdriver.ChromeOptions()
        options.add_argument("--log-level=3")
        options.add_experimental_option("debuggerAddress", f"127.0.0.1:{port}")
        return webdriver.Chrome(service=Service(driver_path), options=options)

    def wait_for_debugger(
        self,
        opened: dict[str, Any],
        timeout: float | None = None,
    ) -> None:
        """Wait only until the store's DevTools endpoint is actually ready."""
        port = opened.get("debuggingPort")
        if not port:
            raise RuntimeError("ZiNiao response did not include debuggingPort")
        if timeout is None:
            timeout = float(os.getenv("ZINIAO_BROWSER_WAIT_TIMEOUT", "90"))
        else:
            timeout = float(timeout)
        poll_interval = float(os.getenv("AMAZON_RPA_POLL_INTERVAL", "0.25"))
        stable_polls = int(os.getenv("ZINIAO_DEBUGGER_STABLE_POLLS", "3"))
        if timeout <= 0 or poll_interval <= 0 or stable_polls <= 0:
            raise ValueError("browser wait settings must be positive")

        endpoint = f"http://127.0.0.1:{port}/json/version"
        targets_endpoint = f"http://127.0.0.1:{port}/json/list"
        deadline = time.monotonic() + timeout
        last_error = None
        last_websocket_url = None
        stable_count = 0
        while time.monotonic() < deadline:
            try:
                response = requests.get(endpoint, timeout=1)
                response.raise_for_status()
                websocket_url = response.json().get("webSocketDebuggerUrl")
                targets_response = requests.get(targets_endpoint, timeout=1)
                targets_response.raise_for_status()
                has_page_target = any(
                    target.get("type") == "page"
                    and target.get("webSocketDebuggerUrl")
                    for target in targets_response.json()
                )
                if (
                    websocket_url
                    and has_page_target
                    and websocket_url == last_websocket_url
                ):
                    stable_count += 1
                elif websocket_url and has_page_target:
                    last_websocket_url = websocket_url
                    stable_count = 1
                else:
                    last_websocket_url = None
                    stable_count = 0
                if stable_count >= stable_polls:
                    return
            except (OSError, ValueError, requests.RequestException) as error:
                last_error = error
                last_websocket_url = None
                stable_count = 0
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_interval, remaining))
        raise RuntimeError(
            f"ZiNiao browser debugger did not become ready within {timeout:g} seconds"
        ) from last_error

    @staticmethod
    def _is_recoverable_driver_error(error: Exception) -> bool:
        from selenium.common.exceptions import (
            InvalidSessionIdException,
            NoSuchWindowException,
            WebDriverException,
        )

        if isinstance(error, (InvalidSessionIdException, NoSuchWindowException)):
            return True
        if not isinstance(error, WebDriverException):
            return False
        message = str(error).lower()
        return any(
            marker in message
            for marker in (
                "invalid session id",
                "disconnected",
                "not connected to devtools",
                "chrome not reachable",
                "browser has closed",
                "target window already closed",
                "no such window",
                "cannot connect to chrome",
                "unable to discover open pages",
                "failed to check if window was closed",
            )
        )

    @staticmethod
    def _discard_driver(driver: Any) -> None:
        if driver is None:
            return
        try:
            driver.quit()
            return
        except Exception:
            pass
        service = getattr(driver, "service", None)
        if service is not None:
            try:
                service.stop()
            except Exception:
                pass

    def open_url_with_reconnect(
        self,
        opened: dict[str, Any],
        url: str,
        driver: Any = None,
    ) -> tuple[Any, str]:
        """Open a URL, reattaching when ZiNiao replaces its startup browser session."""
        timeout = float(os.getenv("ZINIAO_DRIVER_CONNECT_TIMEOUT", "120"))
        poll_interval = float(os.getenv("AMAZON_RPA_POLL_INTERVAL", "0.25"))
        max_attempts = int(os.getenv("ZINIAO_DRIVER_CONNECT_ATTEMPTS", "8"))
        if timeout <= 0 or poll_interval <= 0 or max_attempts <= 0:
            raise ValueError(
                "driver connect timeout, poll interval, and attempts must be positive"
            )

        deadline = time.monotonic() + timeout
        candidate = driver
        last_error = None
        attempt = 0
        while time.monotonic() < deadline and attempt < max_attempts:
            attempt += 1
            try:
                if candidate is None:
                    remaining = deadline - time.monotonic()
                    self.wait_for_debugger(opened, timeout=remaining)
                    candidate = self.attach_driver(opened)
                candidate.get(url)
                handle = candidate.current_window_handle
                candidate.execute_script("return document.readyState")
                return candidate, handle
            except Exception as error:
                if not self._is_recoverable_driver_error(error):
                    self._discard_driver(candidate)
                    raise
                last_error = error
                self._discard_driver(candidate)
                candidate = None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                print(
                    "紫鸟浏览器在初始化时替换了 Selenium 会话，"
                    f"正在自动重新连接（第 {attempt} 次）。"
                )
                time.sleep(min(poll_interval, remaining))

        raise RuntimeError(
            f"无法建立稳定的紫鸟 Selenium 会话：已尝试 {attempt} 次，"
            f"调试端口 {opened.get('debuggingPort')}，最长 {timeout:g} 秒"
        ) from last_error

    def exit(self) -> None:
        self.request("exit")


def load_config(path: str | os.PathLike[str] = "config.yaml") -> ZiNiaoConfig:
    import yaml

    with Path(path).open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    return ZiNiaoConfig.from_mapping(raw.get("ziniao", raw))


SHIPMENT_WORKBOOK_FILE = Path(__file__).with_name("发货") / "发货.xlsx"
SHIPMENT_MODES = {
    "air": {
        "label": "空运",
        "quantity_column": 6,
        "box_column": 7,
        "aliases": {"1", "air", "空运", "空派"},
    },
    "sea": {
        "label": "海运",
        "quantity_column": 9,
        "box_column": 10,
        "aliases": {"2", "sea", "海运", "海派", "还运"},
    },
}


def _normalized_cell_text(value: Any) -> str:
    return str(value or "").replace("\r", "").replace("\n", "").strip()


def _integer_tokens(value: Any, cell_name: str) -> list[int]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return []
    if isinstance(value, bool):
        raise ValueError(f"{cell_name} 不能使用布尔值作为数量或箱号")

    if isinstance(value, (int, float, Decimal)):
        raw_tokens = [str(value)]
    else:
        raw_tokens = [
            token
            for token in re.split(r"[\s,，;；/]+", str(value).strip())
            if token
        ]

    result = []
    for token in raw_tokens:
        try:
            number = Decimal(token)
        except (InvalidOperation, ValueError) as error:
            raise ValueError(f"{cell_name} 包含非数字内容：{token!r}") from error
        if not number.is_finite() or number != number.to_integral_value():
            raise ValueError(f"{cell_name} 必须全部是整数：{token!r}")
        result.append(int(number))
    return result


def _find_shipment_worksheet(workbook):
    expected_headers = {
        2: "SKU",
        6: "实际装箱",
        7: "箱子编号",
        9: "实际装箱",
        10: "箱子编号",
    }
    for worksheet in workbook.worksheets:
        if all(
            _normalized_cell_text(worksheet.cell(1, column).value) == expected
            for column, expected in expected_headers.items()
        ):
            return worksheet
    sheet_names = ", ".join(workbook.sheetnames)
    raise ValueError(
        "发货表中找不到标题为 B=SKU、F/I=实际装箱、G/J=箱子编号的工作表；"
        f"当前工作表：{sheet_names}"
    )


def _parse_shipment_mode(worksheet, mode_key: str) -> list[dict[str, Any]]:
    mode = SHIPMENT_MODES[mode_key]
    quantity_column = int(mode["quantity_column"])
    box_column = int(mode["box_column"])
    shipments = []
    seen_skus = set()
    used_box_numbers = set()

    for row_number in range(2, worksheet.max_row + 1):
        sku = _normalized_cell_text(worksheet.cell(row_number, 2).value)
        if not sku:
            continue

        quantity_cell = worksheet.cell(row_number, quantity_column)
        box_cell = worksheet.cell(row_number, box_column)
        quantities = _integer_tokens(quantity_cell.value, quantity_cell.coordinate)
        box_numbers = _integer_tokens(box_cell.value, box_cell.coordinate)
        if not quantities and not box_numbers:
            continue
        if not quantities or not box_numbers:
            raise ValueError(
                f"第 {row_number} 行 SKU {sku!r} 的实际装箱和箱子编号必须同时填写"
            )
        if len(quantities) != len(box_numbers):
            raise ValueError(
                f"第 {row_number} 行 SKU {sku!r} 有 {len(quantities)} 个装箱数量，"
                f"但有 {len(box_numbers)} 个箱号"
            )
        if any(quantity <= 0 for quantity in quantities):
            raise ValueError(f"第 {row_number} 行 SKU {sku!r} 的装箱数量必须大于 0")
        if any(box_number <= 0 for box_number in box_numbers):
            raise ValueError(f"第 {row_number} 行 SKU {sku!r} 的箱号必须从 1 开始")
        if len(set(box_numbers)) != len(box_numbers):
            raise ValueError(f"第 {row_number} 行 SKU {sku!r} 有重复箱号")
        if sku in seen_skus:
            raise ValueError(f"第 {row_number} 行出现重复 SKU：{sku!r}")

        packing = {
            str(box_number): quantity
            for box_number, quantity in zip(box_numbers, quantities)
        }
        shipments.append({
            "SKU": sku,
            "total": sum(quantities),
            "packing": packing,
        })
        seen_skus.add(sku)
        used_box_numbers.update(box_numbers)

    if not shipments:
        raise ValueError(f"{mode['label']}列中没有可创建货件的 SKU 数据")
    expected_boxes = set(range(1, max(used_box_numbers) + 1))
    if used_box_numbers != expected_boxes:
        missing = ", ".join(str(number) for number in sorted(expected_boxes - used_box_numbers))
        raise ValueError(f"{mode['label']}箱号不连续，缺少箱号：{missing}")
    return shipments


def _load_shipment_mode_results(
    workbook_path: str | os.PathLike[str] = SHIPMENT_WORKBOOK_FILE,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, ValueError]]:
    """Read each shipment mode independently so one bad mode cannot hide another."""
    from openpyxl import load_workbook

    path = Path(workbook_path)
    if not path.is_file():
        raise FileNotFoundError(f"发货表不存在：{path}")
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as error:
        raise RuntimeError(f"无法读取发货表：{path}") from error
    try:
        worksheet = _find_shipment_worksheet(workbook)
        options = {}
        errors = {}
        for mode_key in SHIPMENT_MODES:
            try:
                options[mode_key] = _parse_shipment_mode(worksheet, mode_key)
            except ValueError as error:
                errors[mode_key] = error
        return options, errors
    finally:
        workbook.close()


def load_shipment_options(
    workbook_path: str | os.PathLike[str] = SHIPMENT_WORKBOOK_FILE,
) -> dict[str, list[dict[str, Any]]]:
    """Read and strictly validate both shipment modes."""
    options, errors = _load_shipment_mode_results(workbook_path)
    for mode_key in SHIPMENT_MODES:
        if mode_key in errors:
            raise errors[mode_key]
    return options


def shipment_totals(shipment_data: list[dict[str, Any]]) -> tuple[int, int]:
    units = sum(int(item["total"]) for item in shipment_data)
    boxes = max(
        int(box_number)
        for item in shipment_data
        for box_number in item["packing"]
    )
    return units, boxes


def choose_shipment_from_workbook(
    workbook_path: str | os.PathLike[str] = SHIPMENT_WORKBOOK_FILE,
) -> tuple[str, list[dict[str, Any]]]:
    """Prompt for air or sea freight before any ZiNiao process is started."""
    options, errors = _load_shipment_mode_results(workbook_path)
    print(f"已读取发货表：{Path(workbook_path)}")
    print("请选择本次要创建的货件：")
    for index, mode_key in enumerate(SHIPMENT_MODES, start=1):
        label = SHIPMENT_MODES[mode_key]["label"]
        if mode_key in options:
            items = options[mode_key]
            units, boxes = shipment_totals(items)
            print(f"  {index}. {label}：{len(items)} 个 SKU，{units} 件，{boxes} 箱")
        else:
            print(f"  {index}. {label}：不可用（{errors[mode_key]}）")

    if not options:
        details = "；".join(str(errors[key]) for key in SHIPMENT_MODES)
        raise ValueError(f"空运和海运数据都不可用：{details}")

    alias_to_mode = {
        str(alias).strip().lower(): mode_key
        for mode_key, mode in SHIPMENT_MODES.items()
        for alias in mode["aliases"]
    }
    while True:
        choice = input("输入 1 创建空运货件，输入 2 创建海运货件：").strip().lower()
        mode_key = alias_to_mode.get(choice)
        if not mode_key:
            print("输入无效，请输入 1 或 2。")
            continue
        if mode_key not in options:
            print(f"{SHIPMENT_MODES[mode_key]['label']}数据不可用：{errors[mode_key]}")
            continue
        break

    label = str(SHIPMENT_MODES[mode_key]["label"])
    selected = options[mode_key]
    units, boxes = shipment_totals(selected)
    print(f"已选择{label}：{len(selected)} 个 SKU，{units} 件，{boxes} 箱")
    for item in selected:
        packing = json.dumps(item["packing"], ensure_ascii=False)
        print(f"  {item['SKU']} | 总数 {item['total']} | 装箱 {packing}")
    return label, selected





data = [
    {
        "SKU": "YMZH010-Wine red-S",
        "total": 10,
        'packing': {'1': 5, '2': 5}
    },
    {
        "SKU": "YMZH010-Wine red-M",
        "total": 10,
        'packing': {'1': 5, '2': 5}
    },
    {
        "SKU": "YMZH010-Wine red-L",
        "total": 10,
        'packing': {'1': 5, '2': 5}
    },
    {
        "SKU": "YMZH010-Wine red-XL",
        "total": 10,
        'packing': {'1': 5, '2': 5}
    },


]


REMOTE_WAREHOUSE_FILE = Path(__file__).with_name("western_remote_warehouses.json")


def load_western_remote_warehouses() -> set[str]:
    """Load the editable western remote-FC list used for placement checks."""
    try:
        raw = json.loads(REMOTE_WAREHOUSE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        # GEU3 is the business-confirmed minimum fallback.
        return {"GEU3"}
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Cannot load remote warehouse list: {REMOTE_WAREHOUSE_FILE}"
        ) from error

    entries = raw.get("warehouses", raw) if isinstance(raw, dict) else raw
    result: set[str] = set()
    if isinstance(entries, dict):
        iterable = entries.keys()
    elif isinstance(entries, list):
        iterable = (
            entry.get("code") if isinstance(entry, dict) else entry
            for entry in entries
        )
    else:
        raise RuntimeError(
            f"Remote warehouse list must be an object or list: {REMOTE_WAREHOUSE_FILE}"
        )

    for code in iterable:
        normalized = str(code or "").strip().upper()
        if not re.fullmatch(r"[A-Z]{3}\d", normalized):
            raise RuntimeError(f"Invalid warehouse code in remote list: {code!r}")
        result.add(normalized)
    if "GEU3" not in result:
        raise RuntimeError("Remote warehouse list must contain business-confirmed code GEU3")
    return result

# 工作函数
class WorkflowPaused(RuntimeError):
    """The workflow has stopped and diagnostic artifacts have been saved."""


def Work_Module(driver, shipment_data=None, stop_before_submit=False):
    """Prepare a shipment, inspect the minimum-split FC, and ask what to do."""
    from datetime import datetime
    from selenium.common.exceptions import StaleElementReferenceException, TimeoutException
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support.ui import WebDriverWait

    shipment_data = shipment_data or data
    wait_timeout = float(os.getenv("AMAZON_RPA_WAIT_TIMEOUT", "300"))
    packing_refresh_timeout = float(
        os.getenv("AMAZON_RPA_PACKING_REFRESH_TIMEOUT", "120")
    )
    poll_interval = float(os.getenv("AMAZON_RPA_POLL_INTERVAL", "0.25"))
    stable_polls = int(os.getenv("AMAZON_RPA_STABLE_POLLS", "3"))
    if (
        wait_timeout <= 0
        or packing_refresh_timeout <= 0
        or poll_interval <= 0
        or stable_polls <= 0
    ):
        raise ValueError("RPA wait settings must be positive numbers")
    western_remote_warehouses = load_western_remote_warehouses()
    all_box_numbers = []
    for item in shipment_data:
        packing = item.get("packing")
        if not isinstance(packing, dict) or not packing:
            raise ValueError(f"SKU {item.get('SKU')} must have non-empty packing data")
        try:
            box_numbers = [int(number) for number in packing]
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"SKU {item.get('SKU')} has a non-numeric box number"
            ) from error
        if any(number <= 0 for number in box_numbers):
            raise ValueError(f"SKU {item.get('SKU')} box numbers must start at 1")
        if len(set(box_numbers)) != len(box_numbers):
            raise ValueError(
                f"SKU {item.get('SKU')} has duplicate normalized box numbers"
            )
        all_box_numbers.extend(box_numbers)
        packed_total = sum(int(amount) for amount in item["packing"].values())
        if packed_total != int(item["total"]):
            raise ValueError(
                f"SKU {item['SKU']} packing total is {packed_total}, expected {item['total']}"
            )
    box_count = max(all_box_numbers)
    debug_dir = Path(__file__).with_name("debug_artifacts")
    debug_dir.mkdir(exist_ok=True)
    step = "initializing"

    def pause(reason, error=None):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        html_path = debug_dir / f"{stamp}_{step}.html"
        screenshot_path = debug_dir / f"{stamp}_{step}.png"
        try:
            html_path.write_text(driver.page_source, encoding="utf-8")
            driver.save_screenshot(str(screenshot_path))
        except Exception as capture_error:
            reason = f"{reason}; diagnostic capture failed: {capture_error}"
        details = f"Workflow paused at '{step}': {reason}"
        if error:
            details = f"{details}\n{type(error).__name__}: {error}"
        details = f"{details}\nHTML: {html_path}\nScreenshot: {screenshot_path}"
        print(details)
        raise WorkflowPaused(details) from error

    def wait_until(condition, reason, timeout=None):
        try:
            return WebDriverWait(
                driver,
                timeout or wait_timeout,
                poll_frequency=poll_interval,
                ignored_exceptions=(StaleElementReferenceException,),
            ).until(condition)
        except WorkflowPaused:
            raise
        except Exception as error:
            pause(reason, error)

    def visible_elements(driver_instance, selector):
        result = []
        for element in driver_instance.find_elements(By.CSS_SELECTOR, selector):
            try:
                if element.is_displayed():
                    result.append(element)
            except StaleElementReferenceException:
                continue
        return result

    def wait_css(selector, timeout=None):
        return wait_until(
            lambda d: next(iter(visible_elements(d, selector)), None),
            f"visible element not found: {selector}",
            timeout,
        )

    def wait_many(selector, minimum=1, timeout=None):
        return wait_until(
            lambda d: (
                elements
                if len(elements := visible_elements(d, selector)) >= minimum
                else False
            ),
            f"fewer than {minimum} visible elements found: {selector}",
            timeout,
        )

    def wait_document_ready():
        return wait_until(
            lambda d: d.execute_script("return document.readyState") == "complete",
            "document did not finish loading",
        )

    def shadow_query(host, selector):
        try:
            return driver.execute_script(
                """
                const host = arguments[0], selector = arguments[1];
                return (host.shadowRoot && host.shadowRoot.querySelector(selector))
                    || host.querySelector(selector);
                """,
                host,
                selector,
            )
        except StaleElementReferenceException:
            return None

    def shadow_element(host, selector):
        element = shadow_query(host, selector)
        if not element:
            pause(f"shadow element not found: {selector}")
        return element

    def control_ready(host, inner_selector=None):
        try:
            if (
                not host.is_displayed()
                or not host.is_enabled()
                or host.get_attribute("disabled") is not None
                or host.get_attribute("aria-disabled") == "true"
            ):
                return False
            if not inner_selector:
                return host
            target = shadow_query(host, inner_selector)
            if not target:
                return False
            if (
                not target.is_displayed()
                or not target.is_enabled()
                or target.get_attribute("disabled") is not None
                or target.get_attribute("aria-disabled") == "true"
            ):
                return False
            return host, target
        except StaleElementReferenceException:
            return False

    def first_available(selectors, timeout=None):
        def locate(d):
            for name, selector in selectors:
                for element in d.find_elements(By.CSS_SELECTOR, selector):
                    if control_ready(element):
                        return name, element
            return None
        return wait_until(
            locate,
            f"none of the expected visible enabled controls appeared: {selectors}",
            timeout,
        )

    def deep_element(selector, timeout=None):
        script = """
        const selector = arguments[0];
        const visit = root => {
            const direct = root.querySelector(selector);
            if (direct) return direct;
            for (const node of root.querySelectorAll('*')) {
                if (node.shadowRoot) {
                    const found = visit(node.shadowRoot);
                    if (found) return found;
                }
            }
            return null;
        };
        return visit(document);
        """
        return wait_until(
            lambda d: (
                element
                if (element := d.execute_script(script, selector))
                and element.is_displayed()
                and element.is_enabled()
                else False
            ),
            f"visible enabled deep Shadow DOM element not found: {selector}",
            timeout,
        )

    def kat_click(selector, inner_selector="button, [role='button'], input"):
        host, target = wait_until(
            lambda d: next(
                (
                    ready
                    for element in d.find_elements(By.CSS_SELECTOR, selector)
                    if (ready := control_ready(element, inner_selector))
                ),
                None,
            ),
            f"visible enabled Katal control not found: {selector}",
        )
        driver.execute_script(
            "arguments[0].scrollIntoView({block: 'center'}); arguments[0].click();",
            target,
        )
        return host, target

    def kat_click_in(container_locator, selector, inner_selector="button, [role='button'], input"):
        def locate(d):
            container = container_locator(d)
            if not container:
                return False
            for element in container.find_elements(By.CSS_SELECTOR, selector):
                ready = control_ready(element, inner_selector)
                if ready:
                    return ready
            return False

        host, target = wait_until(
            locate,
            f"visible enabled Katal control not found inside row: {selector}",
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'}); arguments[0].click();", target)
        return host, target

    def wait_shadow_state(selector, inner_selector, expected=True):
        def selected(d):
            for host in d.find_elements(By.CSS_SELECTOR, selector):
                target = shadow_query(host, inner_selector)
                if not target:
                    continue
                state = (
                    target.is_selected()
                    or target.get_attribute("checked") is not None
                    or target.get_attribute("aria-checked") == "true"
                )
                if state is expected:
                    return target
            return False

        return wait_until(
            selected,
            f"control state did not become {expected}: {selector}",
        )

    def wait_element_gone(element, description):
        def gone(_):
            try:
                return not element.is_displayed()
            except StaleElementReferenceException:
                return True

        return wait_until(gone, description)

    def closest_element(element, selector):
        try:
            result = driver.execute_script(
                "return arguments[0].closest(arguments[1]);", element, selector
            )
        except StaleElementReferenceException as error:
            pause(f"element became stale before locating ancestor: {selector}", error)
        if not result:
            pause(f"ancestor not found for active control: {selector}")
        return result

    def kat_fill(host_locator, value, description="input"):
        expected_value = str(value)

        def fill_once(d):
            host = host_locator(d)
            if not host:
                return False
            ready = control_ready(host, "input, textarea")
            if not ready:
                return False
            host, field = ready
            driver.execute_script(
                "arguments[0].scrollIntoView({block: 'center'}); arguments[0].focus();",
                field,
            )
            field.clear()
            if field.get_attribute("value"):
                field.send_keys(Keys.CONTROL, "a")
                field.send_keys(Keys.BACKSPACE)
            if field.get_attribute("value"):
                pause(f"input did not clear before typing {value!r}")
            field.send_keys(expected_value)
            driver.execute_script("arguments[0].blur();", field)
            return True

        wait_until(fill_once, f"could not type {value!r} into {description}")

        def value_matches(d):
            host = host_locator(d)
            if not host:
                return False
            field = shadow_query(host, "input, textarea")
            return bool(
                field
                and field.get_attribute("value") == expected_value
                and host.get_attribute("value") == expected_value
            )

        wait_until(
            value_matches,
            f"{description} value did not update to {value!r}",
        )

    def kat_fill_selector(selector, value):
        kat_fill(
            lambda d: next(iter(visible_elements(d, selector)), None),
            value,
            selector,
        )

    def inventory_result_fingerprint(driver_instance):
        values = driver_instance.execute_script(
            """
            return [...document.querySelectorAll('div[data-sku]')]
                .filter(row => row.getClientRects().length > 0)
                .map(row => row.getAttribute('data-sku') || '')
                .sort();
            """
        )
        return tuple(str(value) for value in (values or []))

    def wait_search_result(sku, previous_fingerprint):
        def loaded(d):
            current_fingerprint = inventory_result_fingerprint(d)
            if current_fingerprint == previous_fingerprint:
                return False
            row = d.execute_script("return document.getElementById(arguments[0]);", sku)
            if not row or not row.is_displayed() or row.get_attribute("data-sku") != sku:
                return False
            checkboxes = row.find_elements(By.CSS_SELECTOR, "kat-checkbox")
            if not checkboxes:
                return False
            return control_ready(
                checkboxes[0],
                "div[role='checkbox'], input[type='checkbox']",
            ) and row

        return wait_until(loaded, f"inventory search did not finish loading SKU: {sku}")

    def wait_sku_selected(sku):
        def selected(d):
            row = d.execute_script("return document.getElementById(arguments[0]);", sku)
            if not row:
                return False
            for host in row.find_elements(By.CSS_SELECTOR, "kat-checkbox"):
                target = shadow_query(host, "div[role='checkbox'], input[type='checkbox']")
                if target and (
                    target.is_selected()
                    or target.get_attribute("checked") is not None
                    or target.get_attribute("aria-checked") == "true"
                ):
                    return target
            return False

        return wait_until(selected, f"SKU checkbox did not become selected: {sku}")

    def shipment_row_locator(driver_instance, sku):
        rows = visible_elements(
            driver_instance, f"div[data-testid='sku-row-{sku}']"
        )
        return rows[0] if rows else None

    def shipment_quantity_input_locator(driver_instance, sku):
        row = shipment_row_locator(driver_instance, sku)
        if not row:
            return None
        inputs = row.find_elements(
            By.CSS_SELECTOR,
            "kat-input[data-testid='sku-readiness-number-of-units-input']",
        )
        return inputs[0] if inputs else None

    def wait_sku_ready(sku, expected_total):
        def ready(d):
            rows = visible_elements(d, f"div[data-testid='sku-row-{sku}']")
            if not rows:
                return False
            indicators = visible_elements(rows[0], "[data-testid='ready-to-send-text']")
            if not indicators:
                return False
            quantity_pattern = rf"商品数量\s*[：:]\s*{re.escape(str(expected_total))}(?!\d)"
            return (
                indicators[0]
                if re.search(quantity_pattern, text_of(indicators[0]))
                else False
            )

        return wait_until(ready, f"SKU quantity was not accepted: {sku}")

    def workflow_row_for_sku(sku, expected_inputs=None):
        def locate(d):
            row = d.execute_script(
                    """
                    return [...document.querySelectorAll(
                        "[data-testid='input-row']"
                    )].find(node => node.innerText.includes(arguments[0]));
                    """,
                    sku,
                )
            if not row or not row.is_displayed():
                return False
            if expected_inputs is not None:
                inputs = visible_elements(row, "kat-input")
                if len(inputs) != expected_inputs:
                    return False
            return row

        return wait_until(locate, f"packing row did not finish loading for SKU {sku}")

    def working_pack_spinner(driver_instance):
        selectors = (
            "div[data-testid='sta-spinner'] > kat-progress.sta-spinner[state='working']",
            "[data-testid='pack-mixed-unit-body'] "
            "kat-progress[data-testid='pack-groups-spinner'][state='working']",
        )
        return next(
            (
                spinner
                for selector in selectors
                for spinner in visible_elements(driver_instance, selector)
            ),
            None,
        )

    def pack_method_ready(driver_instance, selector):
        if working_pack_spinner(driver_instance):
            return False
        for host in driver_instance.find_elements(By.CSS_SELECTOR, selector):
            ready = control_ready(host, "input[role='radio']")
            if ready:
                return ready
        return False

    def wait_pack_method(selector):
        return wait_until(
            lambda d: pack_method_ready(d, selector),
            f"packing method did not finish loading: {selector}",
        )

    def wait_own_carrier():
        selector = "kat-box[data-testid='own-carrier-box']"

        def loaded(d):
            for box in d.find_elements(By.CSS_SELECTOR, selector):
                details = visible_elements(
                    box, "[data-testid='cross-border-nonpcp-fist-Info']"
                )
                if details and text_of(details[0]) and control_ready(box, "div"):
                    return box
            return False

        return wait_until(loaded, "the own-carrier option did not finish loading")

    def wait_packing_saved(*expected_text):
        """Wait until Amazon has rendered and persisted the packing summary."""
        spinner_selector = (
            "#confirm-pack-groups-button "
            "kat-progress[data-testid='pack-later-operation-started-spinner']"
            "[state='working']"
        )
        continue_selector = "kat-button[data-testid='confirm-and-continue']"

        def saved(d):
            if visible_elements(d, spinner_selector):
                return False
            results = visible_elements(d, "[data-testid='pack-group-success-results']")
            result_text = " ".join(text_of(result) for result in results)
            if not results or not all(fragment in result_text for fragment in expected_text):
                return False
            for button in d.find_elements(By.CSS_SELECTOR, continue_selector):
                if control_ready(button):
                    return button
            return False

        return wait_until(saved, "Amazon did not finish saving the box information")

    def text_of(element):
        return str(
            driver.execute_script(
                "return arguments[0].innerText || arguments[0].textContent || '';",
                element,
            )
            or ""
        ).strip()

    def wait_for_minimum_split_codes(timeout=None):
        """Return FC codes from the minimum-split row for the West region."""
        row_selector = "kat-table-row.placement-list-view-table__data-row"

        def locate(d):
            try:
                for row in d.find_elements(By.CSS_SELECTOR, row_selector):
                    labels = row.find_elements(
                        By.CSS_SELECTOR,
                        "[data-testid='placement-list-view-plan-option']",
                    )
                    if not any(
                        (label.get_attribute("text") or text_of(label)).strip()
                        == "最小拆分"
                        for label in labels
                    ):
                        continue
                    regions = row.find_elements(
                        By.CSS_SELECTOR,
                        "[data-testid='plan-option-region-location']",
                    )
                    region_text = " ".join(text_of(region) for region in regions)
                    if not re.search(r"(?:\bWest\b|西部)", region_text, re.IGNORECASE):
                        continue
                    destination_nodes = row.find_elements(
                        By.CSS_SELECTOR, "[data-testid='destination-nodes']"
                    )
                    destination_text = " ".join(
                        text_of(node) for node in destination_nodes if text_of(node)
                    ).strip()
                    codes = list(dict.fromkeys(
                        re.findall(
                            r"(?<![A-Z0-9])[A-Z]{3}\d(?![A-Z0-9])",
                            destination_text.upper(),
                        )
                    ))
                    if codes:
                        return codes
            except StaleElementReferenceException:
                return None
            return None

        return wait_until(
            locate,
            "West-region minimum-split placement row or destination code did not load",
            timeout,
        )

    def visible_restart_modal(d):
        restart_words = ("重新开始", "新工作流程", "start new", "restart")
        for modal in d.find_elements(By.CSS_SELECTOR, "kat-modal"):
            try:
                if not modal.is_displayed():
                    continue
                modal_text = text_of(modal).lower()
                if any(word in modal_text for word in restart_words):
                    return modal
            except StaleElementReferenceException:
                return None
        return None

    def click_restart_and_wait():
        """Discard the current workflow after the user has explicitly chosen y."""
        nonlocal step
        step = "restart-current-workflow"
        workflow_id_selector = "[data-testid='workflow-summary-workflow-id']"

        def current_workflow_id(d):
            for element in d.find_elements(By.CSS_SELECTOR, workflow_id_selector):
                value = text_of(element)
                if value:
                    return value
            return ""

        previous_url = driver.current_url
        previous_workflow_id = current_workflow_id(driver)
        restart_kind, _ = first_available([
            ("button", "kat-button[data-testid='start-new-button']"),
            ("link", "kat-link[data-testid='start-new-link']"),
        ])
        if restart_kind == "button":
            kat_click("kat-button[data-testid='start-new-button']")
        else:
            kat_click(
                "kat-link[data-testid='start-new-link']",
                "a, button, [role='button']",
            )

        # Wait for whichever response Amazon uses. Direct restarts no longer pay
        # a fixed delay while checking for a confirmation dialog that never opens.
        row_selector = "kat-table-row.placement-list-view-table__data-row"
        start_marker_selectors = (
            "kat-input[data-testid='sku-readiness-number-of-units-input']",
            "kat-button[data-testid='step1-continue']",
        )

        def restart_completed(d):
            if d.execute_script("return document.readyState") != "complete":
                return False
            current_url = d.current_url
            current_id = current_workflow_id(d)
            if current_id and current_id != previous_workflow_id:
                return current_url, current_id
            if current_url != previous_url:
                return current_url, current_id
            start_ready = any(
                visible_elements(d, selector) for selector in start_marker_selectors
            )
            if (
                previous_workflow_id
                and not current_id
                and start_ready
                and not visible_elements(d, row_selector)
            ):
                return current_url, current_id
            return False

        def restart_outcome(d):
            try:
                return "alert", d.switch_to.alert
            except Exception:
                pass
            modal = visible_restart_modal(d)
            if modal is not None:
                return "modal", modal
            completed = restart_completed(d)
            if completed:
                return "restarted", completed
            return False

        outcome, prompt = wait_until(
            restart_outcome,
            "Amazon did not respond after clicking restart",
        )

        if outcome == "modal":
            modal = prompt
            confirm_labels = ("重新开始", "确认", "是", "继续", "start new", "confirm")
            candidates = []
            for button in modal.find_elements(By.CSS_SELECTOR, "kat-button"):
                label = (button.get_attribute("label") or text_of(button)).strip().lower()
                if (
                    button.is_displayed()
                    and button.get_attribute("disabled") is None
                    and label not in ("取消", "cancel", "否", "no")
                    and any(expected in label for expected in confirm_labels)
                ):
                    candidates.append(button)
            if len(candidates) != 1:
                labels = [
                    (button.get_attribute("label") or text_of(button)).strip()
                    for button in modal.find_elements(By.CSS_SELECTOR, "kat-button")
                ]
                pause(f"restart confirmation button is ambiguous: {labels}")
            target = shadow_element(candidates[0], "button, [role='button'], input")
            driver.execute_script("arguments[0].click();", target)
        elif outcome == "alert":
            alert = prompt
            alert_text = (alert.text or "").lower()
            if not any(word in alert_text for word in ("重新开始", "start new", "restart")):
                pause(f"unexpected browser confirmation dialog: {alert_text!r}")
            alert.accept()

        step = "wait-for-workflow-restart"
        wait_until(
            restart_completed,
            "Amazon did not finish starting a new workflow after restart",
        )

    try:
        step = "select-skus"
        for item in shipment_data:
            sku = item["SKU"]
            previous_results = inventory_result_fingerprint(driver)
            kat_fill_selector("kat-input[placeholder*='SKU']", sku)
            wait_css("div[class*='SearchBox-module__searchButton']").click()
            wait_search_result(sku, previous_results)
            kat_click_in(
                lambda d, current_sku=sku: d.execute_script(
                    "return document.getElementById(arguments[0]);", current_sku
                ),
                "kat-checkbox",
                "div[role='checkbox']",
            )
            wait_sku_selected(sku)

        step = "open-restock-workflow"
        kat_click("kat-dropdown-button[variant='primary']", "button[part*='toggle']")
        menu_item = deep_element("button[role='menuitem'][data-action='9']")
        existing_windows = set(driver.window_handles)
        driver.execute_script("arguments[0].click();", menu_item)
        new_window = wait_until(
            lambda d: next(
                (handle for handle in d.window_handles if handle not in existing_windows),
                None,
            ),
            "the restock workflow did not open a new browser tab",
        )
        driver.switch_to.window(new_window)
        wait_document_ready()
        wait_css("body")

        step = "acknowledge-prep-instructions"
        prep_link_selector = "kat-link[data-testid='prep-instructions-updated']"
        quantity_selector = (
            "kat-input[data-testid='sku-readiness-number-of-units-input']"
        )

        def next_prep_or_quantities():
            state = {"quantity_ready": 0}

            def locate(d):
                prep_links = visible_elements(d, prep_link_selector)
                if prep_links:
                    state["quantity_ready"] = 0
                    return "prep", prep_links[0], len(prep_links)
                ready_quantities = [
                    ready
                    for host in d.find_elements(By.CSS_SELECTOR, quantity_selector)
                    if (ready := control_ready(host, "input, textarea"))
                ]
                if not ready_quantities:
                    state["quantity_ready"] = 0
                    return False
                state["quantity_ready"] += 1
                if state["quantity_ready"] >= stable_polls:
                    return "quantities", ready_quantities[0][0], 0
                return False

            return wait_until(
                locate,
                "neither preparation instructions nor SKU quantity inputs became ready",
            )

        while True:
            prep_state, link, previous_prep_count = next_prep_or_quantities()
            if prep_state == "quantities":
                break
            target = shadow_element(link, "a, button")
            driver.execute_script("arguments[0].click();", target)
            kat_click("kat-button[data-testid='prep-instruction-ack-btn']")
            save_selector = "kat-button[data-testid='packing-template-save-button']"
            save_host = wait_css(save_selector)
            prep_modal = closest_element(save_host, "kat-modal")
            kat_click(save_selector)
            wait_element_gone(
                prep_modal,
                "the preparation-instructions dialog did not close after saving",
            )

            def prep_item_saved(d):
                if visible_elements(d, save_selector):
                    return False
                current_links = visible_elements(d, prep_link_selector)
                if len(current_links) < previous_prep_count:
                    return True
                try:
                    return not link.is_displayed()
                except StaleElementReferenceException:
                    return True

            wait_until(
                prep_item_saved,
                "the saved preparation instruction did not leave the pending state",
            )

        step = "enter-sku-quantities"
        for item in shipment_data:
            sku = item["SKU"]
            kat_fill(
                lambda d, current_sku=sku: shipment_quantity_input_locator(
                    d, current_sku
                ),
                item["total"],
                f"quantity for SKU {sku}",
            )
            kat_click_in(
                lambda d, current_sku=sku: shipment_row_locator(d, current_sku),
                "kat-button[data-testid='skureadiness-confirm-button']",
            )
            wait_sku_ready(sku, item["total"])

        step = "temporary-single-box"
        kat_click("kat-button[data-testid='step1-continue']")
        single_box_selector = "kat-radiobutton[value='EVERYTHING_IN_A_BOX']"
        wait_pack_method(single_box_selector)
        kat_click(single_box_selector, "input[role='radio']")
        wait_shadow_state(
            single_box_selector,
            "input[role='radio']",
        )
        kat_click("kat-button[data-testid='cli-input-method-verify-button']")
        kat_fill_selector("kat-input[data-testid='cli-single-box-width-input']", 24)
        kat_fill_selector("kat-input[data-testid='cli-single-box-height-input']", 16)
        kat_fill_selector("kat-input[data-testid='cli-single-box-length-input']", 16)
        kat_fill_selector("kat-input[data-testid='cli-single-box-weight-input']", 44)
        kat_click("kat-button[data-testid='cli-single-box-confirm-btn']")
        wait_packing_saved("1 箱")
        kat_click("kat-button[data-testid='confirm-and-continue']")

        step = "choose-own-carrier"
        wait_own_carrier()
        kat_click("kat-box[data-testid='own-carrier-box']", "div")
        old_pack_results = visible_elements(
            driver, "[data-testid='pack-group-success-results']"
        )
        old_pack_result = old_pack_results[0] if old_pack_results else None
        old_pack_text = text_of(old_pack_result) if old_pack_result else ""
        kat_click("kat-button[data-testid='submit-toggle-modal']")

        step = "choose-multiple-boxes"
        # After the carrier change Amazon rebuilds all packing groups. With
        # several SKUs this spinner can legitimately remain for over a minute.
        # Occasionally it never resolves even though the backend has finished;
        # one page reload makes the already-saved multi-box choices appear.
        multi_box_selector = "kat-radiobutton[value='MULTI_BOX_WEBFORM']"
        rebuild_state = {"transition_seen": old_pack_result is None}

        def rebuilt_multi_box_ready(d):
            if old_pack_result is not None:
                try:
                    if (
                        not d.execute_script(
                            "return arguments[0].isConnected;", old_pack_result
                        )
                        or not old_pack_result.is_displayed()
                        or text_of(old_pack_result) != old_pack_text
                    ):
                        rebuild_state["transition_seen"] = True
                except StaleElementReferenceException:
                    rebuild_state["transition_seen"] = True
            if working_pack_spinner(d):
                rebuild_state["transition_seen"] = True
                return False
            ready = pack_method_ready(d, multi_box_selector)
            return ready if rebuild_state["transition_seen"] else False

        try:
            WebDriverWait(
                driver,
                packing_refresh_timeout,
                poll_frequency=poll_interval,
                ignored_exceptions=(StaleElementReferenceException,),
            ).until(
                rebuilt_multi_box_ready
            )
        except TimeoutException:
            print(
                "装箱组持续加载，已达到 AMAZON_RPA_PACKING_REFRESH_TIMEOUT，"
                "自动刷新页面一次后继续等待。"
            )
            driver.refresh()
            rebuild_state["transition_seen"] = True
            wait_document_ready()
            wait_css("body")
        wait_until(
            rebuilt_multi_box_ready,
            "the multiple-box packing method did not finish rebuilding",
        )
        kat_click("kat-radiobutton[value='MULTI_BOX_WEBFORM']", "input[role='radio']")
        wait_shadow_state(
            "kat-radiobutton[value='MULTI_BOX_WEBFORM']",
            "input[role='radio']",
        )
        kat_click("kat-button[data-testid='cli-input-method-verify-button']")
        kat_fill_selector(
            "kat-input[data-testid='cli-multi-box-webform-intial-container-quantity-input']",
            box_count,
        )
        kat_click("kat-button[data-testid='cli-multi-box-open-webform-btn']")

        step = "allocate-sku-box-quantities"
        wait_css("[data-testid='sku-quantity-inputs']")
        for item in shipment_data:
            quantities = [
                item["packing"].get(
                    str(box_number), item["packing"].get(box_number, 0)
                )
                for box_number in range(1, box_count + 1)
            ]
            row = workflow_row_for_sku(item["SKU"], expected_inputs=box_count)
            inputs = visible_elements(row, "kat-input")
            for input_host, amount in zip(inputs, quantities):
                input_test_id = input_host.get_attribute("data-testid")
                if not input_test_id:
                    pause(f"box quantity input has no data-testid for SKU {item['SKU']}")
                kat_fill_selector(
                    f"kat-input[data-testid='{input_test_id}']",
                    amount,
                )

        step = "enter-box-measurements"
        for suffix, value in (("-dim-index-0-0", 24), ("-dim-index-0-1", 16), ("-dim-index-0-2", 16)):
            kat_fill_selector(f"kat-input[data-testid$='{suffix}']", value)
        for index in range(1, box_count + 1):
            kat_fill_selector(f"kat-input[data-testid$='-box-{index}']", 44)
        dimension_selector = "kat-checkbox[data-testid='dimension-checkbox']"

        def dimension_states(d):
            states = []
            for checkbox in visible_elements(d, dimension_selector):
                target = shadow_query(checkbox, "div[role='checkbox']")
                if target:
                    states.append((
                        target,
                        target.get_attribute("aria-checked") == "true",
                    ))
            return states

        wait_until(
            lambda d: (
                states
                if len(states := dimension_states(d)) >= box_count
                else False
            ),
            "box-dimension checkboxes did not finish loading",
        )
        while True:
            current_states = wait_until(
                lambda d: dimension_states(d) or False,
                "box-dimension checkbox state could not be read",
            )
            unchecked = [target for target, checked in current_states if not checked]
            if not unchecked:
                break
            checked_before = sum(checked for _, checked in current_states)
            click_state = {"clicked": False}

            def click_and_wait_for_dimension(d):
                states = dimension_states(d)
                if sum(checked for _, checked in states) > checked_before:
                    return states
                if not click_state["clicked"]:
                    current_unchecked = [
                        target for target, checked in states if not checked
                    ]
                    if not current_unchecked:
                        return False
                    d.execute_script("arguments[0].click();", current_unchecked[0])
                    click_state["clicked"] = True
                return False

            wait_until(
                click_and_wait_for_dimension,
                "a box-dimension checkbox did not become selected",
            )

        step = "confirm-box-information"
        modal_confirm_selector = "kat-button[data-testid='modal-confirm-button']"
        modal_confirm_host = wait_css(modal_confirm_selector)
        multi_box_modal = closest_element(modal_confirm_host, "kat-modal")
        kat_click(modal_confirm_selector)
        wait_element_gone(
            multi_box_modal,
            "the multi-box form did not close after confirming box information",
        )
        step = "review-after-box-confirmation"
        wait_packing_saved(f"{box_count} 箱", "Web 表单")
        if stop_before_submit:
            pause(
                "Box information has been confirmed successfully. Review the page; "
                "the next '确认并继续' button has not been clicked."
            )
        step = "confirm-and-continue"
        kat_click("kat-button[data-testid='confirm-and-continue']")

        step = "wait-placement-options"
        warehouse_codes = wait_for_minimum_split_codes()
        remote_codes = [
            code for code in warehouse_codes if code in western_remote_warehouses
        ]
        warehouse_display = ", ".join(warehouse_codes)
        if remote_codes:
            print(
                f"[偏远仓] West 地区最小拆分目的仓：{warehouse_display}；"
                f"命中偏远仓索引：{', '.join(remote_codes)}"
            )
        else:
            print(
                f"[非偏远仓] West 地区最小拆分目的仓：{warehouse_display}；"
                "未命中偏远仓索引。"
            )
        while True:
            decision = input(
                "输入 y：放弃当前货件并重新创建；输入 N：结束程序并保留浏览器："
            ).strip().lower()
            if decision == "n":
                print("程序结束；紫鸟店铺浏览器保持打开。")
                return "keep_open"
            if decision == "y":
                click_restart_and_wait()
                print("当前货件已重新开始，准备返回库存页重新创建。")
                return "restart"
            print("输入无效，请只输入 y 或 N。")
    except WorkflowPaused:
        raise
    except Exception as error:
        pause("unexpected browser or page-state error", error)




if __name__ == "__main__":
    config_path = Path(__file__).with_name("config.yaml")
    client = None
    opened = None
    driver = None
    client_started = False
    keep_browser_open = False
    inventory_handle = None
    try:
        shipment_label, selected_shipment_data = choose_shipment_from_workbook()
        client = ZiNiaoClient(load_config(config_path))
        if "YOUR_" in client.config.company or "YOUR_" in client.config.username:
            raise SystemExit("请先在 config.yaml 中填写紫鸟 company、username、password。")
        client.kill_process()
        client.start()
        client_started = True
        stores = client.get_browser_list()
        target_store_name = "CH亚马逊-杭杭"
        selected = next(
            (store for store in stores if store.get("browserName") == target_store_name),
            None,
        )
        if not selected:
            available = ", ".join(str(store.get("browserName", "(unnamed)")) for store in stores)
            raise RuntimeError(f"Store '{target_store_name}' was not found. Available: {available}")
        store_key = selected.get("browserOauth") or selected.get("browserId")
        if not store_key:
            raise RuntimeError("Selected store has no browserOauth or browserId.")
        print(f"Opening store: {selected.get('browserName', store_key)}")
        opened = client.open_store(store_key)
        inventory_url = (
            "https://sellercentral.amazon.com/myinventory/inventory?fulfilledBy=all"
            "&page=1&pageSize=50&sort=last_updated&status=all&ref_=xx_invmgr_dnav_xx"
        )
        driver, inventory_handle = client.open_url_with_reconnect(opened, inventory_url)
        print(
            f"CH亚马逊-杭杭已打开，并已跳转到库存管理页；"
            f"准备创建{shipment_label}货件。"
        )
        while True:
            result = Work_Module(
                driver,
                shipment_data=selected_shipment_data,
                stop_before_submit=False,
            )
            if result == "keep_open":
                keep_browser_open = True
                break
            if result != "restart":
                raise RuntimeError(f"Unexpected workflow result: {result!r}")

            # The STA workflow opens in a separate tab. Close only that tab,
            # return to the original inventory tab, refresh it, and run again.
            current_handle = driver.current_window_handle
            current_handles = driver.window_handles
            if inventory_handle in current_handles:
                if current_handle != inventory_handle:
                    driver.close()
                driver.switch_to.window(inventory_handle)
            else:
                remaining = driver.window_handles
                if not remaining:
                    raise RuntimeError("No browser tab remained after workflow restart")
                inventory_handle = remaining[0]
                driver.switch_to.window(inventory_handle)
            driver, inventory_handle = client.open_url_with_reconnect(
                opened,
                inventory_url,
                driver=driver,
            )
            print("已返回库存管理页，开始重新创建货件。")
    except WorkflowPaused as error:
        print(error)
        if os.getenv("KEEP_BROWSER_OPEN") == "1":
            print("浏览器将保持打开，等待人工验证。")
            while True:
                time.sleep(60)
        input("流程已暂停。检查浏览器和 debug_artifacts 后，按 Enter 关闭。")
    except Exception:
        print(traceback.format_exc())
        input("发生未处理异常。检查浏览器和 debug_artifacts 后，按 Enter 关闭。")
    finally:
        if keep_browser_open:
            print("已按要求跳过 Selenium、店铺和紫鸟退出操作。")
        else:
            if driver:
                ZiNiaoClient._discard_driver(driver)
            if client and opened:
                store_key = opened.get("browserOauth") or opened.get("browserId")
                if store_key:
                    try:
                        client.close_store(str(store_key))
                    except Exception as error:
                        print(f"关闭紫鸟店铺失败：{error}")
            if client and client_started:
                try:
                    client.exit()
                except Exception as error:
                    print(f"退出紫鸟客户端失败：{error}")
