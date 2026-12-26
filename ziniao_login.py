"""Minimal ZiNiao WebDriver client extracted from the Amazon RPA project.

The client talks to the ZiNiao desktop application's local HTTP bridge,
starts a store browser, and attaches Selenium to its debugging port.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import re
import shutil
import socket
import subprocess
import tempfile
import time
import traceback
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, parse_qsl, unquote, urlsplit

import requests


Version = Literal["v5", "v6"]


def lifecycle_debug(message: str) -> None:
    """Print connection diagnostics without exposing ZiNiao credentials."""
    enabled = os.getenv("AMAZON_RPA_DEBUG", "1").strip().lower() not in {
        "0",
        "false",
        "no",
    }
    if enabled:
        print(f"[紫鸟调试 {time.strftime('%H:%M:%S')}] {message}", flush=True)


@dataclass
class ZiNiaoConfig:
    company: str
    username: str
    password: str
    client_path: str
    webdriver_path: str
    socket_port: int = 16851
    version: Version = "v6"
    store_name: str = ""

    @classmethod
    def from_mapping(cls, config: dict[str, Any]) -> "ZiNiaoConfig":
        browser = config.get("browser", {})
        user = config.get("user_info", {})
        if not isinstance(browser, dict) or not isinstance(user, dict):
            raise ValueError("紫鸟 browser 和 user_info 必须是按名称分组的配置。")
        raw_port = browser.get("socket_port")
        if raw_port is None or raw_port == "":
            raw_port = 16851
        port = str(raw_port)
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ValueError("紫鸟服务端口须为 1 至 65535 的整数。")
        return cls(
            company=str(user.get("company") or ""),
            username=str(user.get("username") or ""),
            password=str(user.get("password") or ""),
            client_path=str(browser.get("client_path") or ""),
            webdriver_path=str(browser.get("webdriver_path") or ""),
            socket_port=int(port),
            version=browser.get("version") or "v6",
            store_name=str(config.get("store_name") or "").strip(),
        )


class ZiNiaoAuthorizationRequired(RuntimeError):
    """The configured account needs manual sign-in in the desktop client."""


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
        started_at = time.monotonic()
        lifecycle_debug(
            f"本地接口请求开始：动作={action}，端口={self.config.socket_port}"
        )
        data = {"action": action, "requestId": str(uuid.uuid4()), **payload}
        data.update(self._user_info)
        response = requests.post(self.endpoint, json=data, timeout=120)
        lifecycle_debug(
            f"本地接口收到响应：动作={action}，HTTP={response.status_code}，"
            f"耗时={time.monotonic() - started_at:.2f}秒"
        )
        response.raise_for_status()
        result = response.json()
        status = str(result.get("statusCode"))
        if not re.fullmatch(r"-?[0-9]{1,10}", status):
            status = "未知"
        if status != "0":
            lifecycle_debug(f"本地接口业务失败：动作={action}，statusCode={status}")
            failure = f"紫鸟接口 {action} 失败，状态码 {status}。"
            if status == "-10003":
                raise ZiNiaoAuthorizationRequired(failure)
            raise RuntimeError(failure)
        lifecycle_debug(
            f"本地接口业务成功：动作={action}，statusCode={result.get('statusCode')!r}"
        )
        return result

    def kill_process(self) -> None:
        """Stop an already running ZiNiao client before web-driver mode."""
        lifecycle_debug(f"准备结束旧紫鸟进程：系统={self._system}，版本={self.config.version}")
        if self._system == "Windows":
            process = "SuperBrowser.exe" if self.config.version == "v5" else "ziniao.exe"
            subprocess.run(["taskkill", "/f", "/t", "/im", process], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif self._system == "Darwin":
            subprocess.run(["killall", "ziniao"], check=False)
        elif self._system == "Linux":
            subprocess.run(["killall", "ziniaobrowser"], check=False)
        lifecycle_debug("旧紫鸟进程清理命令已执行")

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
        lifecycle_debug(
            f"启动紫鸟客户端：端口={self.config.socket_port}，版本={self.config.version}"
        )
        started_at = time.monotonic()
        subprocess.Popen(command)
        timeout = float(os.getenv("ZINIAO_CLIENT_WAIT_TIMEOUT", "60"))
        poll_interval = float(os.getenv("AMAZON_RPA_POLL_INTERVAL", "0.25"))
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("client wait timeout and poll interval must be positive")
        deadline = time.monotonic() + timeout
        last_error = None
        next_report_at = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(
                    ("127.0.0.1", self.config.socket_port), timeout=1
                ):
                    lifecycle_debug(
                        f"紫鸟本地服务已就绪：端口={self.config.socket_port}，"
                        f"耗时={time.monotonic() - started_at:.2f}秒"
                    )
                    return
            except OSError as error:
                last_error = error
                if time.monotonic() >= next_report_at:
                    lifecycle_debug(
                        f"仍在等待紫鸟本地服务：端口={self.config.socket_port}，"
                        f"已等待={time.monotonic() - started_at:.1f}秒，"
                        f"最近错误={type(error).__name__}"
                    )
                    next_report_at = time.monotonic() + 5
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
        lifecycle_debug(
            f"准备附加 Selenium：调试端口={port}，WebDriver={driver_path}"
        )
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
        started_at = time.monotonic()
        lifecycle_debug(
            f"开始等待浏览器调试端口：端口={port}，超时={timeout:g}秒，"
            f"稳定检测次数={stable_polls}"
        )
        deadline = time.monotonic() + timeout
        last_error = None
        last_websocket_url = None
        stable_count = 0
        next_report_at = time.monotonic() + 5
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
                    lifecycle_debug(
                        f"浏览器调试端口已稳定：端口={port}，"
                        f"耗时={time.monotonic() - started_at:.2f}秒"
                    )
                    return
            except (OSError, ValueError, requests.RequestException) as error:
                last_error = error
                last_websocket_url = None
                stable_count = 0
            if time.monotonic() >= next_report_at:
                lifecycle_debug(
                    f"仍在等待浏览器调试端口：端口={port}，"
                    f"已等待={time.monotonic() - started_at:.1f}秒，"
                    f"稳定进度={stable_count}/{stable_polls}"
                )
                next_report_at = time.monotonic() + 5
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
        message = str(error).lower()
        recoverable_message = any(
            marker in message
            for marker in (
                "invalid session id",
                "connection aborted",
                "connection reset",
                "connectionreseterror",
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
        if recoverable_message:
            return True
        if not isinstance(error, WebDriverException):
            return False
        return recoverable_message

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
            attempt_started_at = time.monotonic()
            lifecycle_debug(
                f"建立 Selenium 会话：第 {attempt}/{max_attempts} 次，"
                f"目标={url.split('?', 1)[0]}"
            )
            try:
                if candidate is None:
                    remaining = deadline - time.monotonic()
                    self.wait_for_debugger(opened, timeout=remaining)
                    candidate = self.attach_driver(opened)
                candidate.get(url)
                handle = candidate.current_window_handle
                candidate.execute_script("return document.readyState")
                lifecycle_debug(
                    f"Selenium 会话可用：第 {attempt} 次，窗口={handle}，"
                    f"标签页数={len(candidate.window_handles)}，"
                    f"耗时={time.monotonic() - attempt_started_at:.2f}秒"
                )
                return candidate, handle
            except Exception as error:
                lifecycle_debug(
                    f"Selenium 会话失败：第 {attempt} 次，"
                    f"异常={type(error).__name__}，信息={str(error)[:240]}"
                )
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

    try:
        with Path(path).open("r", encoding="utf-8-sig") as handle:
            raw = yaml.safe_load(handle)
    except FileNotFoundError:
        raise ValueError("缺少 config.yaml，请在工作环境填写紫鸟配置。") from None
    except (UnicodeError, yaml.YAMLError):
        raise ValueError("config.yaml 格式有误，请检查 UTF-8 编码和 YAML 缩进。") from None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict) or not isinstance(raw.get("ziniao", raw), dict):
        raise ValueError("config.yaml 的紫鸟设置必须是按名称分组的配置。")
    return ZiNiaoConfig.from_mapping(raw.get("ziniao", raw))


SHIPMENT_WORKBOOK_FILE = Path(__file__).with_name("发货") / "发货.xlsx"
SHIPMENT_RESULTS_DIR = SHIPMENT_WORKBOOK_FILE.parent / "货件结果"
DEFAULT_ZINIAO_STORE_NAME = "CH亚马逊-杭杭"
ZINIAO_STORE_NAME = os.getenv("ZINIAO_STORE_NAME", "").strip() or DEFAULT_ZINIAO_STORE_NAME
AMAZON_STORE_DOWNLOAD_DIR = (
    Path(os.getenv("APPDATA") or Path.home() / "AppData" / "Roaming")
    / "ziniaobrowserdatas" / "ziniao browser" / ZINIAO_STORE_NAME
)


def amazon_download_directory(store_name=None):
    override = os.getenv("ZINIAO_STORE_DOWNLOAD_DIR")
    if override:
        return Path(override)
    if store_name and store_name != ZINIAO_STORE_NAME:
        return AMAZON_STORE_DOWNLOAD_DIR.with_name(store_name)
    return AMAZON_STORE_DOWNLOAD_DIR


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
        "找不到有效发货工作表。扫码表需包含 SKU、FNSKU、实际总数量或总数量、装箱数量、箱子编号。"
        "旧发货表需包含 B=SKU、F/I=实际装箱、G/J=箱子编号。"
        f"文件中的工作表：{sheet_names}"
    )


def _parse_shipment_mode(worksheet, mode_key: str) -> list[dict[str, Any]]:
    from openpyxl.utils import get_column_letter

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
        # ReadOnlyWorksheet returns an EmptyCell for cells that have no XML
        # record. EmptyCell has ``value`` but no ``coordinate`` attribute, so
        # construct the references from the known row/column positions.
        quantity_name = f"{get_column_letter(quantity_column)}{row_number}"
        box_name = f"{get_column_letter(box_column)}{row_number}"
        quantities = _integer_tokens(quantity_cell.value, quantity_name)
        box_numbers = _integer_tokens(box_cell.value, box_name)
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


SCAN_PACKING_HEADERS = ("SKU", "FNSKU", "装箱数量", "箱子编号")
SCAN_TOTAL_HEADERS = ("实际总数量", "总数量")
SCAN_SEAL_HEADERS = ("箱重(kg)", "箱规(cm)", "封箱状态")


def _find_scan_packing_worksheet(workbook):
    matches = []
    for worksheet in workbook.worksheets:
        row = next(worksheet.iter_rows(max_row=1, values_only=True), ())
        headers = [_normalized_cell_text(value).lstrip("\ufeff") for value in row]
        if not all(header in headers for header in SCAN_PACKING_HEADERS):
            continue
        totals = [header for header in SCAN_TOTAL_HEADERS if header in headers]
        if not totals:
            continue
        fields = (*SCAN_PACKING_HEADERS, *totals)
        if len(totals) != 1 or any(headers.count(field) != 1 for field in fields):
            raise ValueError(f"扫码装箱工作表 {worksheet.title!r} 的表头有重复或多个总数量列")
        columns = {field: headers.index(field) for field in fields}
        folded_headers = [header.casefold() for header in headers]
        if any(field.casefold() in folded_headers for field in (*SCAN_SEAL_HEADERS, "封箱时间")):
            invalid_fields = [
                field for field in SCAN_SEAL_HEADERS if folded_headers.count(field.casefold()) != 1
            ]
            if invalid_fields:
                names = "、".join(invalid_fields)
                raise ValueError(f"扫码装箱工作表 {worksheet.title!r} 的封箱列缺失或重复：{names}")
            columns.update({field: folded_headers.index(field.casefold()) for field in SCAN_SEAL_HEADERS})
        matches.append((worksheet, columns, totals[0]))
    if len(matches) > 1:
        sheets = "、".join(worksheet.title for worksheet, _, _ in matches)
        raise ValueError(f"找到多个扫码装箱工作表：{sheets}。请使用只包含本批装箱数据的导出文件。")
    return matches[0] if matches else None


def _positive_scan_measurement(value: str, location: str) -> Decimal:
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"{location} 必须是大于 0 的有限数值，当前：{value!r}") from error
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{location} 必须是大于 0 的有限数值，当前：{value!r}")
    return number


def _validate_scan_seals(cells, boxes, location, carton_measurements) -> None:
    tokens = {
        field: [] if cells[field] is None else str(cells[field]).split()
        for field in SCAN_SEAL_HEADERS
    }
    for field, values in tokens.items():
        if len(values) != len(boxes):
            raise ValueError(f"{location} 有 {len(boxes)} 个箱号，{field} 有 {len(values)} 项，须与箱号一一对应")
    for box, weight, dimensions, state in zip(boxes, *(tokens[field] for field in SCAN_SEAL_HEADERS)):
        carton = f"{location} 箱号 {box!r}"
        if state != "已封箱":
            raise ValueError(f"{carton} 必须已封箱，当前封箱状态：{state!r}")
        box_weight = _positive_scan_measurement(weight, f"{carton} 箱重(kg)")
        sides = re.split(r"[xX×]", dimensions)
        if len(sides) != 3:
            raise ValueError(f"{carton} 箱规(cm) 须包含长、宽、高，当前：{dimensions!r}")
        box_dimensions = tuple(
            _positive_scan_measurement(side, f"{carton} 箱规(cm)的{axis}")
            for side, axis in zip(sides, ("长", "宽", "高"))
        )
        measurements = (box_weight, box_dimensions)
        if carton_measurements.setdefault(box, measurements) != measurements:
            raise ValueError(f"{carton} 的箱重或长宽高与其他行不一致")


class _ScannedShipmentItems(list):
    def __init__(self, items, carton_measurements):
        super().__init__(items)
        self.carton_measurements = carton_measurements


def _parse_scan_packing(worksheet, columns, total_header):
    shipments = []
    seen_skus = set()
    seen_fnskus = set()
    used_boxes = {}
    carton_measurements = {}
    for row_number, row in enumerate(worksheet.iter_rows(min_row=2, values_only=True), 2):
        cells = {name: row[index] if index < len(row) else None for name, index in columns.items()}
        sku = _normalized_cell_text(cells["SKU"])
        fnsku = _normalized_cell_text(cells["FNSKU"])
        location = f"扫码装箱表第 {row_number} 行 SKU {sku!r}"
        quantities = _integer_tokens(cells["装箱数量"], f"{location} 装箱数量")
        box_value = cells["箱子编号"]
        boxes = str(box_value).split() if box_value is not None else []
        totals = _integer_tokens(cells[total_header], f"{location} {total_header}")
        if not quantities and not boxes and (not totals or totals == [0]):
            continue
        if len(totals) != 1 or totals[0] <= 0:
            raise ValueError(f"{location} 需要填写一个大于 0 的{total_header}")
        if not sku or not fnsku:
            raise ValueError(f"{location} 有实装数量，SKU 和 FNSKU 必须齐全")
        if len(quantities) != len(boxes) or not boxes:
            raise ValueError(f"{location} 有 {len(quantities)} 个装箱数量、{len(boxes)} 个箱号")
        if any(quantity <= 0 for quantity in quantities) or sum(quantities) != totals[0]:
            raise ValueError(f"{location} 的装箱数量须为正整数且合计等于{total_header} {totals[0]}")
        if len(set(boxes)) != len(boxes):
            raise ValueError(f"{location} 有重复箱号")
        if sku in seen_skus or fnsku in seen_fnskus:
            raise ValueError(f"{location} 出现重复 SKU 或 FNSKU {fnsku!r}")
        if "封箱状态" in columns:
            _validate_scan_seals(cells, boxes, location, carton_measurements)

        shipments.append({
            "SKU": sku,
            "FNSKU": fnsku,
            "total": totals[0],
            "packing": dict(zip(boxes, quantities)),
        })
        seen_skus.add(sku)
        seen_fnskus.add(fnsku)
        for box in boxes:
            used_boxes.setdefault(box, None)

    if not shipments:
        raise ValueError("扫码装箱表中没有实装商品")
    box_order = list(used_boxes)
    if all(re.fullmatch(r"[0-9]+", box) for box in box_order):
        box_order.sort(key=int)
    box_map = {box: str(number) for number, box in enumerate(box_order, 1)}
    for item in shipments:
        item["packing"] = {box_map[box]: quantity for box, quantity in item["packing"].items()}
    measurements = {box_map[box]: dimensions for box, dimensions in carton_measurements.items()}
    return _ScannedShipmentItems(shipments, measurements), box_map


def _read_shipment_workbook(
    workbook_path: str | os.PathLike[str] = SHIPMENT_WORKBOOK_FILE,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, ValueError], dict[str, str] | None]:
    from openpyxl import load_workbook

    path = Path(workbook_path)
    if not path.is_file():
        raise FileNotFoundError(f"发货表不存在：{path}")
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as error:
        raise RuntimeError(f"无法读取发货表：{path}") from error
    try:
        scan_sheet = _find_scan_packing_worksheet(workbook)
        if scan_sheet:
            shipments, box_map = _parse_scan_packing(*scan_sheet)
            return {mode: shipments for mode in SHIPMENT_MODES}, {}, box_map
        worksheet = _find_shipment_worksheet(workbook)
        options = {}
        errors = {}
        for mode_key in SHIPMENT_MODES:
            try:
                options[mode_key] = _parse_shipment_mode(worksheet, mode_key)
            except ValueError as error:
                errors[mode_key] = error
        return options, errors, None
    finally:
        workbook.close()


def _load_shipment_mode_results(
    workbook_path: str | os.PathLike[str] = SHIPMENT_WORKBOOK_FILE,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, ValueError]]:
    options, errors, _ = _read_shipment_workbook(workbook_path)
    return options, errors


def load_shipment_mode(
    workbook_path: str | os.PathLike[str],
    mode_key: str,
) -> list[dict[str, Any]]:
    """Read one shipment mode without requiring the other mode to be populated."""
    if mode_key not in SHIPMENT_MODES:
        raise ValueError(f"未知运输方式：{mode_key!r}")
    options, errors = _load_shipment_mode_results(workbook_path)
    if mode_key in errors:
        raise errors[mode_key]
    return options[mode_key]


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
    *,
    mode: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    mode_key, selected, _ = _select_shipment(workbook_path, mode=mode)
    return str(SHIPMENT_MODES[mode_key]["label"]), selected


def _select_shipment(workbook_path, *, mode, offer_preview=False):
    """Prompt for air or sea freight before any ZiNiao process is started."""
    from shipment_ide import read_input

    preview = False
    options, errors, box_map = _read_shipment_workbook(workbook_path)
    print(f"已读取发货表：{Path(workbook_path)}")
    if box_map is not None:
        print("已识别扫码装箱表。空运或海运使用所选这一票的实装数据。")
        if any(original != amazon for original, amazon in box_map.items()):
            mapping = "，".join(f"{original} → {amazon}" for original, amazon in box_map.items())
            print(f"扫码箱号 → 装箱表箱号：{mapping}")
    elif mode is None:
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

    if mode is not None:
        if mode not in SHIPMENT_MODES:
            raise ValueError(f"运输方式无效：{mode}")
        if mode in errors:
            raise errors[mode]
        mode_key = mode
    else:
        alias_to_mode = {
            alias: key for key, settings in SHIPMENT_MODES.items() for alias in settings["aliases"]
        }
        while True:
            prompt = "输入 1 选空运，2 选海运，Q 退出："
            if offer_preview and not preview:
                prompt = "输入 1 创建空运货件，2 创建海运货件，3 只校验装箱数据，Q 退出："
            choice = read_input(prompt).lower()
            if offer_preview and not preview and choice == "3":
                preview = True
                continue
            mode_key = alias_to_mode.get(choice)
            if not mode_key:
                print("输入无效，请按提示选择。")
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
    return mode_key, selected, preview


STA_WORKFLOW_ID_SELECTOR = "[data-testid='workflow-summary-workflow-id']"
CONFIRMED_SHIPMENTS_SELECTOR = "[data-testid='print-labels-body-div'] [data-testid='shipment-summary']"
STA_WORKFLOW_ID_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])wf[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)


def read_sta_workflow_id(driver) -> str:
    """Read the unique, visible Amazon Send to Amazon workflow ID."""
    from selenium.webdriver.common.by import By

    workflow_ids = {
        match.lower()
        for element in driver.find_elements(By.CSS_SELECTOR, STA_WORKFLOW_ID_SELECTOR)
        if element.is_displayed()
        for match in STA_WORKFLOW_ID_PATTERN.findall(element.text)
    }
    return next(iter(workflow_ids)) if len(workflow_ids) == 1 else ""


def read_sta_draft_summary(driver) -> dict[str, str | None]:
    """Read the workflow ID and Amazon's displayed timestamps from its footer."""
    from selenium.webdriver.common.by import By

    workflow_id = read_sta_workflow_id(driver)
    summary = {
        "sta_workflow_id": workflow_id or None,
        "created_at": None,
        "last_modified_at": None,
    }
    if not workflow_id:
        return summary

    fields = {
        "创建日期": "created_at",
        "最后修改日期": "last_modified_at",
        "creation date": "created_at",
        "last modified date": "last_modified_at",
    }
    dates = {key: set() for key in fields.values()}
    for footer in driver.find_elements(By.CSS_SELECTOR, "[data-testid='container-footer']"):
        if read_sta_workflow_id(footer) != workflow_id:
            continue
        for detail in footer.find_elements(By.CSS_SELECTOR, "span.detail-title"):
            label = re.split(r"[：:]", detail.text, maxsplit=1)[0].strip().casefold()
            if label not in fields:
                continue
            for value in detail.find_elements(By.CSS_SELECTOR, "span.created-updated-date"):
                if value.is_displayed() and (timestamp := value.text.strip()):
                    dates[fields[label]].add(timestamp)
    for key, values in dates.items():
        if len(values) == 1:
            summary[key] = next(iter(values))
    return summary


def read_west_minimum_split(driver) -> dict[str, Any] | None:
    """Read the shipment count and destinations from the same West option."""
    from selenium.webdriver.common.by import By

    for row in driver.find_elements(By.CSS_SELECTOR, "kat-table-row.placement-list-view-table__data-row"):
        if not row.is_displayed():
            continue
        labels = row.find_elements(By.CSS_SELECTOR, "[data-testid='placement-list-view-plan-option']")
        if not any(
            (label.get_attribute("text") or label.text).strip().casefold()
            in {"最小拆分", "minimal shipment splits"}
            for label in labels
        ):
            continue
        regions = row.find_elements(By.CSS_SELECTOR, "[data-testid='plan-option-region-location']")
        if not any(re.search(r"\bWest\b|西部", region.text, re.I) for region in regions):
            continue

        destinations = row.find_elements(By.CSS_SELECTOR, "[data-testid='destination-nodes']")
        destination_text = " ".join(node.text.strip() for node in destinations).lstrip(",， ")
        codes = list(dict.fromkeys(re.findall(
            r"(?<![A-Z0-9])[A-Z]{3}\d(?![A-Z0-9])", destination_text.upper()
        )))
        if not codes:
            continue
        counts = set()
        for destination in destinations:
            for sibling in destination.find_elements(By.XPATH, "preceding-sibling::span[1]"):
                match = re.fullmatch(r"(\d+)\s*(?:个货件|shipments?)", sibling.text.strip(), re.I)
                if match:
                    counts.add(int(match[1]))
        return {
            "shipment_count": next(iter(counts)) if len(counts) == 1 else None,
            "warehouse_codes": codes,
            "destination": destination_text,
        }
    return None


def record_sta_draft(
    driver, placement: dict[str, Any], output_dir: Path = SHIPMENT_RESULTS_DIR
) -> Path | None:
    summary = read_sta_draft_summary(driver)
    workflow_id = summary["sta_workflow_id"]
    unavailable = "页面未显示"
    print("第一步完成，亚马逊 STA 草稿")
    print(f"工作流程编号：{workflow_id or unavailable}")
    print(f"创建日期：{summary['created_at'] or unavailable}")
    print(f"最后修改日期：{summary['last_modified_at'] or unavailable}")
    count = placement["shipment_count"]
    count_text = f"{count} 个货件" if count is not None else "货件数未显示"
    print(f"西部最小拆分：{count_text}，{placement['destination']}")
    if not workflow_id:
        return None

    path = output_dir / f"STA草稿_{workflow_id}.json"
    temporary_path = None
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output_dir, suffix=".tmp", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump({**summary, "west_minimum_split": placement}, temporary, ensure_ascii=False, indent=2)
            temporary.write("\n")
        temporary_path.replace(path)
    except OSError as error:
        print(f"STA 草稿记录保存失败：{error}")
        return None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    print(f"已保存 STA 草稿记录：{path}")
    return path


def read_confirmed_shipments(driver) -> list[tuple[str, str, str]]:
    """Read the confirmed FBA shipments rendered in the label-printing step."""
    from selenium.webdriver.common.by import By

    summaries = driver.find_elements(By.CSS_SELECTOR, CONFIRMED_SHIPMENTS_SELECTOR)
    shipments = []
    seen_ids = set()
    for summary in summaries:
        if not summary.is_displayed():
            return []
        fields = []
        for selector in (
            "[data-testid='shipment-id'] strong",
            "[data-testid='shipment-name'] strong",
            "[data-testid='send-to-address']",
        ):
            matches = summary.find_elements(By.CSS_SELECTOR, selector)
            if len(matches) != 1:
                return []
            fields.append(" ".join(matches[0].text.split()))
        shipment_id, name, address = fields
        address = re.sub(r"^(?:收货地址|送货地址|Ship to|Delivery address)\s*[:：]\s*", "", address, flags=re.I)
        if not re.fullmatch(r"FBA[A-Z0-9]+", shipment_id) or not name or not address:
            return []
        if shipment_id in seen_ids:
            return []
        shipments.append((shipment_id, name, address))
        seen_ids.add(shipment_id)
    return shipments


def save_confirmed_shipments(
    shipments: list[tuple[str, str, str]],
    output_dir: Path = SHIPMENT_RESULTS_DIR,
    *,
    sta_workflow_id: str | None = None,
    tracking_numbers: dict[str, str] | None = None,
    overwrite: bool = True,
) -> Path:
    from openpyxl import Workbook

    if not shipments:
        raise ValueError("确认页没有可导出的 FBA 货件")
    if sta_workflow_id is not None and not STA_WORKFLOW_ID_PATTERN.fullmatch(sta_workflow_id):
        raise ValueError(f"无效的 STA 任务号：{sta_workflow_id!r}")

    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"FBA货件_{shipments[0][0]}.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "FBA货件"
    headers = ["FBA号", "货件名称", "地址"]
    if sta_workflow_id:
        headers.append("STA任务号")
    if tracking_numbers is not None:
        headers.append("货件追踪编号")
    sheet.append(headers)
    for shipment in shipments:
        row = list(shipment)
        if sta_workflow_id:
            row.append(sta_workflow_id)
        if tracking_numbers is not None:
            row.append(tracking_numbers.get(shipment[0]))
        sheet.append(row)
        for cell in sheet[sheet.max_row]:
            cell.data_type = "s"
    sheet.freeze_panes = "A2"
    for column, width in (("A", 22), ("B", 45), ("C", 100)):
        sheet.column_dimensions[column].width = width
    if sta_workflow_id:
        sheet.column_dimensions["D"].width = 44
    if tracking_numbers is not None:
        sheet.column_dimensions["E" if sta_workflow_id else "D"].width = 22

    with tempfile.NamedTemporaryFile(dir=output_dir, suffix=".xlsx", delete=False) as temporary:
        temporary_path = Path(temporary.name)
    try:
        workbook.save(temporary_path)
        if overwrite:
            temporary_path.replace(path)
        else:
            os.link(temporary_path, path)
    finally:
        workbook.close()
        temporary_path.unlink(missing_ok=True)
    return path


def read_shipment_tracking_numbers(driver) -> dict[str, str]:
    from selenium.webdriver.common.by import By

    numbers = {}
    for summary in driver.find_elements(By.CSS_SELECTOR, CONFIRMED_SHIPMENTS_SELECTOR):
        if not summary.is_displayed():
            continue
        ids = summary.find_elements(By.CSS_SELECTOR, "[data-testid='shipment-id'] strong")
        values = summary.find_elements(By.CSS_SELECTOR, "[data-testid='purchase-order-id'] strong")
        if len(ids) == len(values) == 1:
            shipment_id, value = ids[0].text.strip(), values[0].text.strip()
            if re.fullmatch(r"FBA[A-Z0-9]+", shipment_id) and re.fullmatch(r"[A-Z0-9]{5,}(?:-[A-Z0-9]+)*", value):
                numbers[shipment_id] = value
    return numbers


def wait_for_tracking_numbers(driver, shipments, sta_workflow_id, refresh_seconds=180, *, on_saved=None):
    """Keep Step 3 open while Amazon assigns shipment reference numbers."""
    from selenium.common.exceptions import StaleElementReferenceException
    from selenium.webdriver.support.ui import WebDriverWait

    expected = {shipment[0] for shipment in shipments}
    window = driver.current_window_handle
    original_url = driver.current_url
    numbers = {}

    def same_workflow(d):
        return (
            read_sta_workflow_id(d) == sta_workflow_id
            and {shipment[0] for shipment in read_confirmed_shipments(d)} == expected
        )

    while True:
        if driver.current_window_handle != window or driver.current_url != original_url:
            raise RuntimeError("已离开原货件标签页，暂停刷新")
        WebDriverWait(
            driver, 30, ignored_exceptions=(StaleElementReferenceException,)
        ).until(same_workflow, "无法核实刷新后的 STA 和 FBA 号")
        found = {key: value for key, value in read_shipment_tracking_numbers(driver).items() if key in expected}
        if found and found != numbers:
            path = save_confirmed_shipments(
                shipments, sta_workflow_id=sta_workflow_id, tracking_numbers=found
            )
            if on_saved:
                on_saved(path)
            for shipment_id, value in found.items():
                if numbers.get(shipment_id) != value:
                    print(f"{shipment_id} | 货件追踪编号：{value}", flush=True)
            print(f"已更新货件结果：{path}", flush=True)
        numbers = found
        if numbers.keys() == expected:
            return numbers
        print(f"等待货件追踪编号：{len(numbers)}/{len(expected)}，{refresh_seconds:g} 秒后刷新", flush=True)
        time.sleep(refresh_seconds)
        if driver.current_window_handle != window or driver.current_url != original_url:
            raise RuntimeError("已离开原货件标签页，暂停刷新")
        driver.refresh()


def download_amazon_box_labels(driver, shipment_id, output_dir=SHIPMENT_RESULTS_DIR, *, store_name=None):
    from selenium.webdriver.support.ui import WebDriverWait

    if not re.fullmatch(r"FBA[A-Z0-9]+", shipment_id):
        raise ValueError(f"无效的货件编号：{shipment_id}")
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / f"FBA箱标_{shipment_id}.pdf"
    if destination.is_file() and destination.read_bytes().startswith(b"%PDF-"):
        return destination

    downloads = amazon_download_directory(store_name)
    if not downloads.is_dir():
        raise FileNotFoundError(f"紫鸟下载目录不存在：{downloads}")
    expected_name = re.compile(rf"{re.escape(shipment_id)}(?:-\d{{13}})?(?: \(\d+\))?\.pdf", re.I)
    before = {
        path.name: path.stat().st_mtime_ns
        for path in downloads.glob(f"{shipment_id}*.pdf") if expected_name.fullmatch(path.name)
    }
    locate_tile = """
        const tiles = [...document.querySelectorAll("[data-testid='print-labels-body-div'] .shipment-module")];
        const matches = tiles.filter(tile =>
            tile.querySelector("[data-testid='shipment-id'] strong")?.innerText.trim() === arguments[0]);
        return matches.length === 1 ? matches[0] : null;
    """
    tile = WebDriverWait(driver, 30).until(lambda d: d.execute_script(locate_tile, shipment_id))
    format_value = "PackageLabel_Thermal_NonPCP"
    driver.execute_script("""
        const dropdown = arguments[0].querySelector("[data-testid='print-label-dropdown']");
        if (dropdown?.getAttribute("value") !== arguments[1])
            dropdown?.shadowRoot?.querySelector("[part='dropdown-header']")?.click();
    """, tile, format_value)

    def select_or_verify_format(d):
        return d.execute_script("""
            const dropdown = arguments[0].querySelector("[data-testid='print-label-dropdown']");
            if (dropdown?.getAttribute("value") === arguments[1]) return true;
            const option = dropdown?.shadowRoot?.querySelector("kat-option[value='" + arguments[1] + "']");
            if (option?.getClientRects().length) option.click();
            return false;
        """, tile, format_value)

    WebDriverWait(driver, 20).until(select_or_verify_format, f"{shipment_id} 的热敏箱标规格未生效")
    printed = driver.execute_script("""
        const selector = "kat-button[data-testid='print-box-labels-button']";
        const button = arguments[0].querySelector(selector)?.shadowRoot?.querySelector("button:not(:disabled)");
        if (!button) return false;
        button.scrollIntoView({block:'center'});
        button.click();
        return true;
    """, tile)
    if not printed:
        raise RuntimeError(f"{shipment_id} 的打印箱标按钮未启用")

    def completed_pdf(_):
        for path in downloads.glob(f"{shipment_id}*.pdf"):
            if not expected_name.fullmatch(path.name):
                continue
            try:
                if path.stat().st_mtime_ns == before.get(path.name):
                    continue
                with path.open("rb") as stream:
                    data = stream.read()
                if data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF"):
                    return path
            except OSError:
                continue
        return None

    source = WebDriverWait(driver, 60).until(completed_pdf, f"{shipment_id} 的箱标 PDF 下载未完成")
    with tempfile.NamedTemporaryFile(dir=output_dir, suffix=".tmp", delete=False) as temp:
        temporary_path = Path(temp.name)
    try:
        shutil.copyfile(source, temporary_path)
        temporary_path.replace(destination)
    finally:
        temporary_path.unlink(missing_ok=True)
    return destination


def _amazon_box_details(shipment_data, box_count):
    measurements = getattr(shipment_data, "carton_measurements", {})
    numbers = [str(number) for number in range(1, int(box_count) + 1)]
    if not measurements:
        return {number: {"weight": 44, "width": 24, "length": 16, "height": 16} for number in numbers}
    if measurements.keys() != set(numbers):
        raise ValueError("实测箱重和箱规未覆盖亚马逊装箱的全部箱号")

    def imperial(value, divisor):
        return float((value / divisor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    details = {}
    for number in numbers:
        weight, (length, width, height) = measurements[number]
        details[number] = {
            "weight": imperial(weight, Decimal("0.45359237")),
            "length": imperial(length, Decimal("2.54")),
            "width": imperial(width, Decimal("2.54")),
            "height": imperial(height, Decimal("2.54")),
        }
    return details


def fill_amazon_packing_template(
    template_path: str | os.PathLike[str],
    shipment_data: list[dict[str, Any]],
    box_count: int,
    output_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Fill an Amazon box-content workbook after strictly matching its SKUs."""
    import warnings

    from openpyxl import load_workbook
    from openpyxl.cell.cell import MergedCell
    from openpyxl.utils import get_column_letter

    source = Path(template_path)
    if not source.is_file():
        raise FileNotFoundError(f"Amazon 装箱模板不存在：{source}")
    if int(box_count) <= 0:
        raise ValueError("Amazon 装箱模板的箱数必须大于 0")
    carton_details = _amazon_box_details(shipment_data, box_count)
    destination = (
        Path(output_path)
        if output_path is not None
        else source.with_name(f"{source.stem}_filled{source.suffix}")
    )
    if source.resolve() == destination.resolve():
        raise ValueError("填写后的 Amazon 装箱模板不能覆盖原始下载文件")

    shipment_by_sku = {}
    for item in shipment_data:
        sku = _normalized_cell_text(item.get("SKU"))
        if not sku:
            raise ValueError("发货数据中存在空 SKU")
        if sku in shipment_by_sku:
            raise ValueError(f"发货数据中存在重复 SKU：{sku}")
        shipment_by_sku[sku] = item

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="Workbook contains no default style, apply openpyxl's default",
            category=UserWarning,
        )
        workbook = load_workbook(source, data_only=False, read_only=False)
    try:
        sheet_matches = []
        for worksheet in workbook.worksheets:
            for row in worksheet.iter_rows():
                for cell in row:
                    if isinstance(cell, MergedCell):
                        continue
                    if _normalized_cell_text(cell.value).upper() == "SKU":
                        sheet_matches.append((worksheet, cell.row, cell.column))
        if len(sheet_matches) != 1:
            raise ValueError(
                f"Amazon 装箱模板中的 SKU 表格数量异常：{len(sheet_matches)}"
            )
        worksheet, header_row, sku_column = sheet_matches[0]

        box_count_labels = []
        for row in worksheet.iter_rows():
            for cell in row:
                if isinstance(cell, MergedCell):
                    continue
                label = _normalized_cell_text(cell.value).lower()
                if "包装箱总数" in label or "total number of boxes" in label:
                    box_count_labels.append(cell)
        if len(box_count_labels) != 1:
            raise ValueError(
                f"Amazon 装箱模板中的包装箱总数字段数量异常：{len(box_count_labels)}"
            )
        box_count_label = box_count_labels[0]
        box_count_column = box_count_label.column + 1
        for merged_range in worksheet.merged_cells.ranges:
            if box_count_label.coordinate in merged_range:
                box_count_column = merged_range.max_col + 1
                break
        box_count_cell = worksheet.cell(box_count_label.row, box_count_column)
        first_box_column = box_count_column

        header_values = {
            _normalized_cell_text(worksheet.cell(header_row, column).value).lower(): column
            for column in range(1, worksheet.max_column + 1)
            if _normalized_cell_text(worksheet.cell(header_row, column).value)
        }
        expected_quantity_column = next(
            (
                column
                for label, column in header_values.items()
                if label in {"预计数量", "expected quantity"}
            ),
            None,
        )
        if expected_quantity_column is None:
            raise ValueError("Amazon 装箱模板中未找到预计数量列")

        detail_row_labels = {
            "weight": ("包装箱重量", "box weight"),
            "width": ("包装箱宽度", "box width"),
            "length": ("包装箱长度", "box length"),
            "height": ("包装箱高度", "box height"),
        }
        detail_rows = {}
        box_name_row = None
        for row_number in range(header_row + 1, worksheet.max_row + 1):
            row_label = _normalized_cell_text(
                worksheet.cell(row_number, sku_column).value
            ).lower()
            if "包装箱名称" in row_label or "box name" in row_label:
                box_name_row = row_number
            for detail_name, keywords in detail_row_labels.items():
                if any(keyword in row_label for keyword in keywords):
                    detail_rows[detail_name] = row_number
        if box_name_row is None or set(detail_rows) != set(detail_row_labels):
            raise ValueError(
                f"Amazon 装箱模板的箱规行不完整：包装箱名称行={box_name_row}，"
                f"箱规行={detail_rows}"
            )

        template_rows = {}
        for row_number in range(header_row + 1, box_name_row):
            sku = _normalized_cell_text(
                worksheet.cell(row_number, sku_column).value
            )
            if not sku:
                continue
            if sku in template_rows:
                raise ValueError(f"Amazon 装箱模板中存在重复 SKU：{sku}")
            template_rows[sku] = row_number

        template_skus = set(template_rows)
        shipment_skus = set(shipment_by_sku)
        if template_skus != shipment_skus:
            raise ValueError(
                "Amazon 装箱模板与本次货件 SKU 不一致："
                f"模板多出={sorted(template_skus - shipment_skus)}，"
                f"模板缺少={sorted(shipment_skus - template_skus)}"
            )

        last_box_column = first_box_column + int(box_count) - 1
        if last_box_column > worksheet.max_column:
            raise ValueError(
                f"Amazon 装箱模板最多提供到列 "
                f"{get_column_letter(worksheet.max_column)}，"
                f"但 {box_count} 箱需要到列 {get_column_letter(last_box_column)}"
            )

        written_quantities = {}
        for sku, item in shipment_by_sku.items():
            row_number = template_rows[sku]
            expected_value = worksheet.cell(
                row_number, expected_quantity_column
            ).value
            try:
                expected_decimal = Decimal(str(expected_value))
            except (InvalidOperation, TypeError, ValueError) as error:
                raise ValueError(
                    f"Amazon 装箱模板 SKU {sku} 的预计数量无效：{expected_value!r}"
                ) from error
            if expected_decimal != expected_decimal.to_integral_value():
                raise ValueError(
                    f"Amazon 装箱模板 SKU {sku} 的预计数量不是整数：{expected_value!r}"
                )
            expected_total = int(expected_decimal)
            shipment_total = int(item["total"])
            if expected_total != shipment_total:
                raise ValueError(
                    f"Amazon 装箱模板 SKU {sku} 的预计数量为 {expected_total}，"
                    f"发货表总数为 {shipment_total}"
                )

            sku_quantities = []
            for box_number in range(1, int(box_count) + 1):
                amount = int(
                    item["packing"].get(
                        str(box_number), item["packing"].get(box_number, 0)
                    )
                )
                if amount < 0:
                    raise ValueError(
                        f"SKU {sku} 的第 {box_number} 箱数量不能为负数"
                    )
                worksheet.cell(
                    row_number, first_box_column + box_number - 1
                ).value = amount
                sku_quantities.append(amount)
            if sum(sku_quantities) != shipment_total:
                raise ValueError(
                    f"SKU {sku} 写入模板的装箱合计为 {sum(sku_quantities)}，"
                    f"发货表总数为 {shipment_total}"
                )
            written_quantities[sku] = sku_quantities

        box_count_cell.value = int(box_count)
        for box_number in range(1, int(box_count) + 1):
            column = first_box_column + box_number - 1
            for detail_name, detail_value in carton_details[str(box_number)].items():
                worksheet.cell(detail_rows[detail_name], column).value = detail_value

        destination.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(destination)
        sheet_name = worksheet.title
    finally:
        workbook.close()

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="Workbook contains no default style, apply openpyxl's default",
            category=UserWarning,
        )
        # Verification uses random cell access. Streaming mode would reparse
        # the worksheet for every cell in all 38 box columns.
        verification = load_workbook(destination, data_only=False, read_only=False)
    try:
        verified_sheet = verification[sheet_name]
        if int(verified_sheet.cell(box_count_label.row, box_count_column).value) != int(box_count):
            raise ValueError("填写后的 Amazon 装箱模板箱数校验失败")
        for box_number in range(1, int(box_count) + 1):
            column = first_box_column + box_number - 1
            for detail_name, expected in carton_details[str(box_number)].items():
                if verified_sheet.cell(detail_rows[detail_name], column).value != expected:
                    raise ValueError(f"填写后的 Amazon 装箱模板第 {box_number} 箱箱规校验失败：{detail_name}")
        for sku, quantities in written_quantities.items():
            row_number = template_rows[sku]
            actual = [
                int(verified_sheet.cell(row_number, first_box_column + offset).value)
                for offset in range(int(box_count))
            ]
            if actual != quantities:
                raise ValueError(f"填写后的 Amazon 装箱模板 SKU 数量校验失败：{sku}")
    finally:
        verification.close()

    return {
        "path": destination,
        "sheet": sheet_name,
        "sku_count": len(template_rows),
        "box_count": int(box_count),
        "first_box_column": get_column_letter(first_box_column),
        "last_box_column": get_column_letter(last_box_column),
    }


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


def _inventory_batch_query_matches(url: str, skus: list[str]) -> bool:
    """Amazon encodes the searchSku value twice, including spaces and commas."""
    if not skus:
        return False
    raw = parse_qs(urlsplit(url).query).get("searchSku", [""])[0]
    expected = set(skus)
    return any(
        {part.strip() for part in candidate.split(",") if part.strip()} == expected
        for candidate in (raw, unquote(raw))
    )


RESTOCK_ORIGIN = "https://sellercentral.amazon.com"
RESTOCK_BRIDGE_PATH = "/gp/ssof/workflow/sendinventory.html"


def _checked_restock_bridge(url: str, skus: list[str]) -> str:
    """Accept only Amazon's own Send Inventory link for this exact SKU set."""
    page = urlsplit(url)
    if (page.scheme, page.netloc) != ("https", "sellercentral.amazon.com"):
        raise ValueError("发送库存链接不在美国站 Seller Central")
    if page.path == "/mons-selections":
        redirects = parse_qs(page.query, keep_blank_values=True).get("redirect_to", [])
        if len(redirects) != 1:
            raise ValueError("亚马逊跳转未提供唯一的补货地址")
        bridge = urlsplit(redirects[0])
        if bridge.scheme or bridge.netloc:
            raise ValueError("亚马逊返回的补货地址不是站内路径")
    else:
        bridge = page
    if bridge.path != RESTOCK_BRIDGE_PATH or not bridge.query or bridge.fragment:
        raise ValueError("亚马逊返回的补货地址无效")
    parameters = parse_qsl(bridge.query, keep_blank_values=True)
    bridge_skus = [value for key, value in parameters if re.fullmatch(r"mSku\.\d+", key)]
    if not skus or len(bridge_skus) != len(skus) or set(bridge_skus) != set(skus):
        raise ValueError("发送库存跳转参数中的 SKU 与发货表不一致")
    return f"{RESTOCK_ORIGIN}{bridge.path}?{bridge.query}"


def Work_Module(
    driver, shipment_data=None, stop_before_submit=False, *, resume_sta_id=None, batch=None,
    qt_event=None, store_name=None
):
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
    first_inventory_search_timeout = float(
        os.getenv("AMAZON_RPA_FIRST_INVENTORY_SEARCH_TIMEOUT", "180")
    )
    first_inventory_page_ready_delay = float(
        os.getenv("AMAZON_RPA_FIRST_INVENTORY_PAGE_READY_DELAY", "5")
    )
    first_inventory_search_delay = float(
        os.getenv("AMAZON_RPA_FIRST_INVENTORY_SEARCH_DELAY", "0")
    )
    poll_interval = float(os.getenv("AMAZON_RPA_POLL_INTERVAL", "0.25"))
    stable_polls = int(os.getenv("AMAZON_RPA_STABLE_POLLS", "3"))
    if (
        wait_timeout <= 0
        or packing_refresh_timeout <= 0
        or first_inventory_search_timeout <= 0
        or first_inventory_page_ready_delay < 0
        or first_inventory_search_delay < 0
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
    debug_enabled = os.getenv("AMAZON_RPA_DEBUG", "1").strip().lower() not in {
        "0",
        "false",
        "no",
    }

    def debug(message):
        if debug_enabled:
            print(
                f"[调试 {datetime.now().strftime('%H:%M:%S')}] {message}",
                flush=True,
            )

    def safe_attribute(element, name):
        try:
            return element.get_attribute(name)
        except Exception as error:
            return f"<读取失败:{type(error).__name__}>"

    def describe_element(element):
        if element is None:
            return "<无元素>"
        try:
            tag_name = element.tag_name
        except Exception as error:
            return f"<元素已失效:{type(error).__name__}>"
        attributes = []
        for name in (
            "id",
            "data-testid",
            "name",
            "label",
            "part",
            "disabled",
            "aria-disabled",
        ):
            value = safe_attribute(element, name)
            if value not in (None, ""):
                attributes.append(f"{name}={value!r}")
        return f"<{tag_name}{(' ' + ' '.join(attributes)) if attributes else ''}>"

    def debug_page_state(label):
        if not debug_enabled:
            return
        try:
            debug(
                f"页面状态[{label}]：步骤={step}，标题={driver.title!r}，"
                f"URL={driver.current_url}，窗口={driver.current_window_handle}，"
                f"标签页数={len(driver.window_handles)}"
            )
        except Exception as error:
            debug(
                f"页面状态[{label}]读取失败：步骤={step}，"
                f"异常={type(error).__name__}: {error}"
            )

    def pause(reason, error=None):
        debug(
            f"准备暂停流程：步骤={step}，原因={reason}，"
            f"异常={type(error).__name__ if error else '无'}"
        )
        debug_page_state("暂停前")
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
        effective_timeout = timeout or wait_timeout
        started_at = time.monotonic()
        debug(
            f"开始等待：步骤={step}，超时={effective_timeout:g}秒，条件={reason}"
        )
        try:
            result = WebDriverWait(
                driver,
                effective_timeout,
                poll_frequency=poll_interval,
                ignored_exceptions=(StaleElementReferenceException,),
            ).until(condition)
        except WorkflowPaused:
            raise
        except Exception as error:
            debug(
                f"等待失败：步骤={step}，用时={time.monotonic() - started_at:.2f}秒，"
                f"条件={reason}，异常={type(error).__name__}: {error}"
            )
            pause(reason, error)
        debug(
            f"等待完成：步骤={step}，用时={time.monotonic() - started_at:.2f}秒，"
            f"条件={reason}"
        )
        return result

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
        element = wait_until(
            lambda d: next(iter(visible_elements(d, selector)), None),
            f"visible element not found: {selector}",
            timeout,
        )
        debug(f"CSS 元素已可见：selector={selector!r}，元素={describe_element(element)}")
        return element

    def wait_many(selector, minimum=1, timeout=None):
        elements = wait_until(
            lambda d: (
                elements
                if len(elements := visible_elements(d, selector)) >= minimum
                else False
            ),
            f"fewer than {minimum} visible elements found: {selector}",
            timeout,
        )
        debug(
            f"CSS 元素列表已可见：selector={selector!r}，"
            f"可见数量={len(elements)}，最低要求={minimum}"
        )
        return elements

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

    def diagnostic_shadow_query(host, selector):
        try:
            return shadow_query(host, selector) if host else None
        except Exception as error:
            debug(
                f"诊断读取 Shadow DOM 失败：selector={selector!r}，"
                f"异常={type(error).__name__}: {error}"
            )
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
        debug(
            f"准备点击 KAT 控件：selector={selector!r}，"
            f"shadow selector={inner_selector!r}"
        )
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
        debug(
            f"KAT 控件定位成功：宿主={describe_element(host)}，"
            f"点击目标={describe_element(target)}"
        )
        driver.execute_script(
            "arguments[0].scrollIntoView({block: 'center'}); arguments[0].click();",
            target,
        )
        debug(f"KAT 控件点击命令已执行：selector={selector!r}")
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
        # time.sleep(random.randint(5,10))

        debug(
            f"准备在行内点击 KAT 控件：selector={selector!r}，"
            f"shadow selector={inner_selector!r}"
        )
        host, target = wait_until(
            locate,
            f"visible enabled Katal control not found inside row: {selector}",
        )
        debug(
            f"行内 KAT 控件定位成功：宿主={describe_element(host)}，"
            f"点击目标={describe_element(target)}"
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'}); arguments[0].click();", target)
        debug(f"行内 KAT 控件点击命令已执行：selector={selector!r}")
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
        debug(f"准备填写输入框：说明={description}，目标值={expected_value!r}")

        def fill_once(d):
            host = host_locator(d)
            if not host:
                return False
            ready = control_ready(host, "input, textarea")
            if not ready:
                return False
            host, field = ready
            before_value = safe_attribute(field, "value")
            debug(
                f"输入框定位成功：说明={description}，宿主={describe_element(host)}，"
                f"内部输入框={describe_element(field)}，填写前值={before_value!r}"
            )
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
            debug(
                f"输入和失焦命令已执行：说明={description}，"
                f"内部值={safe_attribute(field, 'value')!r}，"
                f"宿主值={safe_attribute(host, 'value')!r}"
            )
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
        try:
            verified_host = host_locator(driver)
            verified_field = (
                shadow_query(verified_host, "input, textarea")
                if verified_host
                else None
            )
            debug(
                f"输入框最终校验通过：说明={description}，目标值={expected_value!r}，"
                f"内部值={safe_attribute(verified_field, 'value')!r}，"
                f"宿主值={safe_attribute(verified_host, 'value')!r}"
            )
        except Exception as error:
            debug(
                f"输入值已校验通过，但补充状态读取失败：说明={description}，"
                f"异常={type(error).__name__}: {error}"
            )

    def kat_fill_selector(selector, value):
        kat_fill(
            lambda d: next(iter(visible_elements(d, selector)), None),
            value,
            selector,
        )

    def kat_select_dropdown(selector, value, description="dropdown"):
        expected_value = str(value)
        debug(
            f"准备选择下拉框：说明={description}，selector={selector!r}，"
            f"目标值={expected_value!r}"
        )

        def select_once(d):
            host = next(iter(visible_elements(d, selector)), None)
            if not host or not control_ready(host):
                return False
            state = d.execute_script(
                """
                const host = arguments[0], value = arguments[1];
                const currentValue = String(
                    host.value || host.getAttribute('value') || ''
                );
                if (currentValue === value) {
                    return {
                        method: 'already-selected',
                        hostValue: currentValue,
                        innerValue: '',
                    };
                }
                const option = host.shadowRoot
                    && host.shadowRoot.querySelector(
                        `kat-option[value="${CSS.escape(value)}"]`
                    );
                if (option) {
                    option.click();
                    return {
                        method: 'kat-option-click',
                        hostValue: String(
                            host.value || host.getAttribute('value') || ''
                        ),
                        innerValue: '',
                    };
                }
                const inner = (host.shadowRoot && host.shadowRoot.querySelector('select'))
                    || host.querySelector('select');
                if (inner) {
                    inner.value = value;
                    for (const type of ['input', 'change']) {
                        inner.dispatchEvent(new Event(type, {
                            bubbles: true,
                            composed: true,
                        }));
                    }
                }
                host.value = value;
                host.setAttribute('value', value);
                for (const type of ['input', 'change']) {
                    host.dispatchEvent(new CustomEvent(type, {
                        bubbles: true,
                        composed: true,
                        detail: {value},
                    }));
                }
                return {
                    method: inner ? 'native-select-events' : 'host-events',
                    hostValue: String(host.value || host.getAttribute('value') || ''),
                    innerValue: inner ? String(inner.value || '') : '',
                };
                """,
                host,
                expected_value,
            )
            debug(
                f"下拉框选择事件已发送：说明={description}，"
                f"宿主={describe_element(host)}，状态={state}"
            )
            return host if str(host.get_attribute("value") or "") == expected_value else False

        host = wait_until(
            select_once,
            f"{description} did not change to {expected_value}",
        )
        debug(
            f"下拉框选择完成：说明={description}，"
            f"当前值={safe_attribute(host, 'value')!r}"
        )
        return host

    def deep_file_input(container_selector):
        script = """
        const container = document.querySelector(arguments[0]);
        if (!container) return null;
        const visit = root => {
            if (!root) return null;
            if (root.matches && root.matches("input[type='file']")) return root;
            const direct = root.querySelector && root.querySelector("input[type='file']");
            if (direct) return direct;
            const nodes = root.querySelectorAll ? root.querySelectorAll('*') : [];
            for (const node of nodes) {
                if (node.shadowRoot) {
                    const found = visit(node.shadowRoot);
                    if (found) return found;
                }
            }
            return null;
        };
        return visit(container);
        """
        file_input = wait_until(
            lambda d: d.execute_script(script, container_selector) or False,
            f"file input did not appear inside {container_selector}",
        )
        debug(
            f"Excel 文件输入框已定位：容器={container_selector!r}，"
            f"元素={describe_element(file_input)}，"
            f"accept={safe_attribute(file_input, 'accept')!r}"
        )
        return file_input

    def wait_for_new_download(download_dir, expected_filename, before_files):
        stable_state = {"path": None, "size": None, "count": 0}
        expected_stem = Path(expected_filename).stem

        def downloaded(_):
            candidates = []
            for path in download_dir.glob(f"{expected_stem}*.xlsx"):
                try:
                    signature = (path.stat().st_mtime_ns, path.stat().st_size)
                except OSError:
                    continue
                if before_files.get(path.name) == signature:
                    continue
                candidates.append((signature[0], path, signature[1]))
            if not candidates:
                return False
            _, newest_path, size = max(candidates, key=lambda item: item[0])
            if size <= 0 or newest_path.with_suffix(newest_path.suffix + ".crdownload").exists():
                return False
            if stable_state["path"] == newest_path and stable_state["size"] == size:
                stable_state["count"] += 1
            else:
                stable_state.update({"path": newest_path, "size": size, "count": 1})
            return newest_path if stable_state["count"] >= stable_polls else False

        downloaded_path = wait_until(
            downloaded,
            f"downloaded Amazon packing template did not appear: {expected_filename}",
        )
        debug(
            f"Amazon 装箱模板下载完成：路径={downloaded_path}，"
            f"大小={downloaded_path.stat().st_size} 字节"
        )
        return downloaded_path

    def new_inventory_field(driver_instance):
        for field in visible_elements(driver_instance, "input[role='combobox']"):
            label = (field.get_attribute("aria-label") or "").strip().casefold()
            if label in {"筛选商品", "filter products"}:
                return field
        return None

    def inventory_text_control(driver_instance, selector, labels, prefix=False):
        for element in visible_elements(driver_instance, selector):
            text = " ".join((element.text or "").split()).casefold()
            aria = (element.get_attribute("aria-label") or "").strip().casefold()
            for label in labels:
                label = label.casefold()
                if text == label or aria == label or (prefix and text.startswith(label)):
                    return element
        return None

    def new_inventory_rows(driver_instance):
        # React IDs such as :r1hj: are regenerated. Match the decoded mSku in
        # the actual SKU link, never a substring in a title or a parent SKU.
        return driver_instance.execute_script(
            """
            return [...document.querySelectorAll('tbody tr')].flatMap(row => {
                if (!row.getClientRects().length) return [];
                const links = [...row.querySelectorAll('a[href]')];
                const link = links.find(a => {
                    const url = new URL(a.getAttribute('href'), document.baseURI);
                    return url.pathname === '/skucentral' && url.searchParams.has('mSku');
                });
                if (!link) return [];
                const url = new URL(link.getAttribute('href'), document.baseURI);
                return [{sku: url.searchParams.get('mSku'), row}];
            });
            """
        ) or []

    def new_inventory_row(driver_instance, sku):
        rows = [entry["row"] for entry in new_inventory_rows(driver_instance)
                if entry["sku"] == sku]
        if len(rows) > 1:
            pause(f"新版库存页同一 SKU 出现多个商品行，无法唯一选择：{sku}")
        return rows[0] if rows else None

    def new_inventory_selected_count(driver_instance):
        button = inventory_text_control(
            driver_instance, "button", ("批量操作", "bulk actions"), prefix=True
        )
        if not button:
            return None
        match = re.search(r"[（(]\s*([\d,]+)\s*[)）]", button.text or "")
        return int(match.group(1).replace(",", "")) if match else 0

    def select_new_inventory_skus():
        skus = [str(item["SKU"]) for item in shipment_data]
        if not skus or len(set(skus)) != len(skus):
            pause("发货数据的 SKU 为空或重复，请先核对发货表")
        if any(not sku.strip() or sku != sku.strip() or re.search(r"[,\r\n]", sku)
               for sku in skus):
            pause("批量 SKU 筛选不支持空 SKU、首尾空格、逗号或换行，请先核对发货表")
        driver.execute_script("window.scrollTo(0, 0);")
        clear = inventory_text_control(driver, "a", ("清除筛选条件", "clear filters"))
        if clear:
            clear.click()
            wait_until(
                lambda d: not inventory_text_control(d, "a", ("清除筛选条件", "clear filters")),
                "新版库存页未清除原有筛选条件",
            )

        # Load up to 250 products together. Re-searching one SKU at a time
        # clears the new UI's selectedItems, so it cannot be used here.
        preferences = wait_until(
            lambda d: inventory_text_control(d, "button", ("首选项", "preferences")),
            "新版库存页未找到首选项按钮",
        )
        preferences.click()
        def page_size_radio(d):
            # Cloudscape hides the native input with opacity: 0. Selenium's
            # is_displayed() is false for it even while its label is visible.
            for radio in d.find_elements(By.CSS_SELECTOR, "input[type='radio'][value='250']"):
                if not radio.is_enabled():
                    continue
                label = d.execute_script(
                    r"""
                    const input = arguments[0];
                    const ids = (input.getAttribute('aria-labelledby') || '').split(/\s+/);
                    return ids.map(id => document.getElementById(id))
                        .find(element => element && element.textContent.trim() === '250')
                        || [...input.labels].find(element => element.textContent.trim() === '250')
                        || null;
                    """,
                    radio,
                )
                if label and label.is_displayed():
                    return radio
            return None

        page_size = wait_until(page_size_radio, "新版库存页未找到每页 250 个结果的可见标签")
        if not page_size.is_selected():
            driver.execute_script("arguments[0].click();", page_size)
        wait_until(
            lambda d: (radio := page_size_radio(d)) and radio.is_selected(),
            "新版库存页每页 250 个结果未成功选中",
        )
        debug("新版库存页每页 250 个结果已选中，准备确认首选项")
        confirm = wait_until(
            lambda d: inventory_text_control(d, "button", ("确认", "confirm")),
            "新版库存页首选项未找到确认按钮",
        )
        confirm.click()
        wait_element_gone(confirm, "新版库存页首选项未关闭")

        field = wait_until(new_inventory_field, "新版库存页筛选框未出现")
        field.click()
        sku_option = wait_until(
            lambda d: inventory_text_control(d, "[role='option']", ("SKUs (",), prefix=True),
            "新版库存页未找到 SKUs (SKU1, SKU2,...) 批量筛选属性",
        )
        sku_option.click()
        field = wait_until(new_inventory_field, "新版库存页 SKU 筛选输入框未出现")
        if not (field.get_attribute("value") or "").strip().startswith("SKUs"):
            pause("未进入批量 SKU 筛选状态，已停止以避免误选")
        field.send_keys(Keys.END)
        field.send_keys(",".join(skus))
        field.send_keys(Keys.ENTER)
        catalog_mode = False
        try:
            WebDriverWait(driver, 8, poll_frequency=poll_interval).until(
                lambda d: _inventory_batch_query_matches(d.current_url, skus)
            )
        except TimeoutException:
            # Some Seller Central deployments silently discard long SKU lists.
            # Keep one catalog view and select exact child SKUs instead of
            # changing filters repeatedly (which would clear the selection).
            catalog_mode = True
            debug("批量筛选未生效，改为展开目录变体并按完整 SKU 精确选择")
            clear = inventory_text_control(driver, "a", ("清除筛选条件", "clear filters"))
            if clear:
                clear.click()
            wait_until(
                lambda d: not inventory_text_control(d, "a", ("清除筛选条件", "clear filters")),
                "目录回退模式未清除原筛选条件",
            )

        def results_ready(d):
            if d.execute_script(
                "return [...document.querySelectorAll('tbody tr')].some(row => "
                "/正在加载商品|Loading products/i.test(row.innerText));"
            ):
                return False
            entries = new_inventory_rows(d)
            # A URL update can precede React replacing the previous results.
            return entries if entries and (catalog_mode or all(entry["sku"] in skus for entry in entries)) else False

        selected_skus = set()
        seen_pages = set()
        wanted = set(skus)

        def select_matching_rows(entries):
            for sku in [entry["sku"] for entry in entries]:
                if sku not in wanted or sku in selected_skus:
                    continue
                row = wait_until(lambda d, current=sku: new_inventory_row(d, current),
                                 f"新版库存页未找到精确 SKU：{sku}")
                checkboxes = row.find_elements(By.CSS_SELECTOR, "input[type='checkbox']")
                if len(checkboxes) != 1 or not checkboxes[0].is_enabled():
                    pause(f"新版库存页 SKU 复选框不可用或不唯一：{sku}")
                checkbox = checkboxes[0]
                if not checkbox.is_selected():
                    driver.execute_script("arguments[0].click();", checkbox)
                wait_until(
                    lambda d, current=sku: (
                        (current_row := new_inventory_row(d, current))
                        and any(box.is_selected() for box in current_row.find_elements(
                            By.CSS_SELECTOR, "input[type='checkbox']"))
                    ),
                    f"新版库存页 SKU 未成功勾选：{sku}",
                )
                selected_skus.add(sku)
                debug(f"新版库存SKU已勾选：{len(selected_skus)}/{len(skus)}，SKU={sku}")

        while True:
            entries = wait_until(results_ready, "批量 SKU 筛选无商品结果或仍在加载",
                                 timeout=first_inventory_search_timeout)
            if catalog_mode:
                parents = [entry["sku"] for entry in entries if entry["row"].find_elements(
                    By.CSS_SELECTOR, "button[aria-label='展开'][aria-expanded='false'], "
                    "button[aria-label='Expand'][aria-expanded='false']"
                )]
                # Prioritize obvious SKU families, then check differently named
                # parent listings as well; parent and child SKUs need not match.
                parents.sort(key=lambda parent: not any(sku.startswith(parent + "-") for sku in skus))
                for index, parent in enumerate(parents):
                    row = new_inventory_row(driver, parent)
                    if not row:
                        continue
                    buttons = row.find_elements(
                        By.CSS_SELECTOR, "button[aria-label='展开'][aria-expanded='false'], "
                        "button[aria-label='Expand'][aria-expanded='false']",
                    )
                    if not buttons:
                        continue
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'}); arguments[0].click();", buttons[0]
                    )
                    wait_until(
                        lambda d, current=parent: (
                            (parent_row := new_inventory_row(d, current))
                            and parent_row.find_elements(
                                By.CSS_SELECTOR, "button[aria-expanded='true'][aria-label='折叠'], "
                                "button[aria-expanded='true'][aria-label='Collapse']",
                            )
                        ),
                        f"目录父体变体未展开：{parent}",
                    )
                    def parent_children_loaded(d, current=parent):
                        parent_row = new_inventory_row(d, current)
                        if not parent_row:
                            return False
                        return d.execute_script(
                            """
                            const row = arguments[0], parent = arguments[1];
                            const loading = [...document.querySelectorAll('[data-parentrow]')]
                                .some(element => element.getAttribute('data-parentrow') === parent);
                            const next = row.nextElementSibling;
                            return !loading && next && next.getAttribute('aria-level') === '2';
                            """,
                            parent_row, current,
                        )
                    wait_until(parent_children_loaded, f"目录父体的子 SKU 未加载完成：{parent}")
                    if (index + 1) % 10 == 0:
                        debug(f"目录父体展开进度：{index + 1}/{len(parents)}")
                    entries = wait_until(results_ready, "目录变体仍在加载")
                    select_matching_rows(entries)
                    parent_row = new_inventory_row(driver, parent)
                    collapse = parent_row.find_elements(
                        By.CSS_SELECTOR, "button[aria-label='折叠'][aria-expanded='true'], "
                        "button[aria-label='Collapse'][aria-expanded='true']",
                    ) if parent_row else []
                    if collapse:
                        driver.execute_script("arguments[0].click();", collapse[0])
                        wait_until(
                            lambda d, current=parent: (
                                (parent_row := new_inventory_row(d, current))
                                and parent_row.find_elements(
                                    By.CSS_SELECTOR, "button[aria-label='展开'][aria-expanded='false'], "
                                    "button[aria-label='Expand'][aria-expanded='false']",
                                )
                            ),
                            f"目录父体未收起：{parent}",
                        )
                    driver.execute_script("window.scrollTo(0, 0);")
                    wait_until(
                        lambda d: new_inventory_selected_count(d) == len(selected_skus),
                        "收起目录父体后已选 SKU 数量与预期不符",
                    )
                    if selected_skus == wanted:
                        break
                entries = wait_until(results_ready, "目录变体仍在加载")
            fingerprint = tuple(entry["sku"] for entry in entries)
            if fingerprint in seen_pages:
                pause("新版库存页分页重复，已停止以避免漏选 SKU")
            seen_pages.add(fingerprint)
            unexpected = set(fingerprint) - wanted
            if unexpected and not catalog_mode:
                pause(f"批量 SKU 筛选返回了未请求的 SKU：{sorted(unexpected)}")
            select_matching_rows(entries)
            driver.execute_script("window.scrollTo(0, 0);")
            wait_until(
                lambda d: new_inventory_selected_count(d) == len(selected_skus),
                "新版库存页已选总数与预期不符，可能在分页时丢失了之前的选择",
            )
            if selected_skus == wanted:
                break
            next_button = inventory_text_control(driver, "button", ("下一页", "next page"))
            if not next_button or not control_ready(next_button):
                pause(f"新版库存页找不到以下 SKU：{sorted(wanted - selected_skus)}")
            driver.execute_script(
                "arguments[0].scrollIntoView({block:'center'}); arguments[0].click();", next_button
            )
            wait_until(
                lambda d: (
                    entries if (entries := results_ready(d))
                    and tuple(entry["sku"] for entry in entries) != fingerprint else False
                ),
                "新版库存页点击下一页后结果未更新",
            )
        return skus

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

    def inventory_search_value(driver_instance):
        return str(driver_instance.execute_script(
            """
            const host = [...document.querySelectorAll("kat-input[placeholder*='SKU']")]
                .find(element => element.getClientRects().length > 0);
            if (!host) return "";
            const field = host.shadowRoot && host.shadowRoot.querySelector("input, textarea");
            return (field && field.value) || host.getAttribute("value") || host.value || "";
            """
        ) or "")

    def wait_search_result(sku, timeout=None):
        stable_ready = {"count": 0}
        trace_state = {"next_report": 0.0, "last_status": None}

        def report_search_state(d, status, force=False):
            now = time.monotonic()
            if (
                not force
                and status == trace_state["last_status"]
                and now < trace_state["next_report"]
            ):
                return
            try:
                visible_skus = inventory_result_fingerprint(d)
                debug(
                    f"库存搜索状态：目标SKU={sku}，状态={status}，"
                    f"搜索框值={inventory_search_value(d)!r}，"
                    f"稳定计数={stable_ready['count']}/{stable_polls}，"
                    f"可见结果SKU={list(visible_skus)}"
                )
            except Exception as error:
                debug(
                    f"库存搜索状态读取失败：目标SKU={sku}，状态={status}，"
                    f"异常={type(error).__name__}: {error}"
                )
            trace_state["last_status"] = status
            trace_state["next_report"] = now + 2

        def loaded(d):
            if inventory_search_value(d) != sku:
                report_search_state(d, "等待搜索框值更新")
                return False
            row = d.execute_script("return document.getElementById(arguments[0]);", sku)
            if not row or not row.is_displayed() or row.get_attribute("data-sku") != sku:
                stable_ready["count"] = 0
                report_search_state(d, "等待目标结果行")
                return False
            checkboxes = row.find_elements(By.CSS_SELECTOR, "kat-checkbox")
            if not checkboxes:
                stable_ready["count"] = 0
                report_search_state(d, "等待结果行复选框")
                return False
            if not control_ready(
                checkboxes[0],
                "div[role='checkbox'], input[type='checkbox']",
            ):
                stable_ready["count"] = 0
                report_search_state(d, "等待复选框启用")
                return False
            stable_ready["count"] += 1
            report_search_state(d, "结果行和复选框已就绪", force=True)
            return row if stable_ready["count"] >= stable_polls else False

        debug(
            f"开始等待库存搜索结果：SKU={sku}，"
            f"专用超时={(timeout if timeout is not None else wait_timeout):g}秒"
        )
        return wait_until(
            loaded,
            f"inventory search did not finish loading SKU: {sku}",
            timeout=timeout,
        )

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
        # Keep exact data-testid matching and the existing text fallback, but
        # scan in one browser call instead of hundreds of WebDriver round trips
        # for each SKU which belongs to another pagination page.
        row = driver_instance.execute_script(
            """
            const sku = arguments[0];
            const rows = [...document.querySelectorAll("div[data-testid^='sku-row-']")]
                .filter(row => row.getClientRects().length > 0);
            return rows.find(row => row.getAttribute('data-testid') === 'sku-row-' + sku)
                || rows.find(row => (row.innerText || row.textContent || '').includes(sku))
                || null;
            """, sku,
        )
        return row if row and row.is_displayed() else None

    def visible_shipment_skus(driver_instance):
        result = []
        for row in visible_elements(
            driver_instance, "div[data-testid^='sku-row-']"
        ):
            try:
                test_id = row.get_attribute("data-testid") or ""
                value = test_id.removeprefix("sku-row-").strip()
                if value and value not in result:
                    result.append(value)
            except StaleElementReferenceException:
                continue
        return result

    def shipment_page_info(driver_instance):
        info = driver_instance.execute_script(
            """
            const pager = document.querySelector("kat-pagination[data-testid='sku-paging']");
            if (!pager) return {page: 1, totalPages: 1};
            const page = parseInt(pager.getAttribute("page") || pager.page || "1", 10) || 1;
            const totalItems = parseInt(
                pager.getAttribute("total-items") || pager.totalItems || "0",
                10
            ) || 0;
            const itemsPerPage = parseInt(
                pager.getAttribute("items-per-page") || pager.itemsPerPage || "25",
                10
            ) || 25;
            return {
                page,
                totalPages: Math.max(1, Math.ceil(totalItems / itemsPerPage)),
            };
            """
        )
        return int(info.get("page", 1)), int(info.get("totalPages", 1))

    def click_shipment_pager(driver_instance, direction):
        before_page, before_total_pages = shipment_page_info(driver_instance)
        before_skus = visible_shipment_skus(driver_instance)
        debug(
            f"准备执行分页点击：方向={direction}，"
            f"当前页={before_page}/{before_total_pages}，"
            f"可见SKU数={len(before_skus)}，可见SKU={before_skus}"
        )
        clicked = bool(driver_instance.execute_script(
            """
            const direction = arguments[0];
            const visible = element => {
                if (!element) return false;
                const style = getComputedStyle(element);
                return style.display !== "none"
                    && style.visibility !== "hidden"
                    && element.getClientRects().length > 0;
            };
            const enabled = element =>
                visible(element)
                && !element.disabled
                && element.getAttribute("disabled") === null
                && element.getAttribute("aria-disabled") !== "true";
            const matches = element => {
                const text = [
                    element.textContent,
                    element.getAttribute("label"),
                    element.getAttribute("aria-label"),
                    element.getAttribute("title"),
                    element.getAttribute("name"),
                    element.getAttribute("part"),
                    element.getAttribute("data-testid"),
                ].filter(Boolean).join(" ").toLowerCase();
                if (direction === "next") {
                    return text.includes("next")
                        || text.includes("下一")
                        || text.includes("下页")
                        || text.includes("chevron-right")
                        || text.includes("angle-right");
                }
                if (direction === "previous") {
                    return text.includes("previous")
                        || text.includes("prev")
                        || text.includes("上一")
                        || text.includes("上页")
                        || text.includes("chevron-left")
                        || text.includes("angle-left");
                }
                return text.includes("first")
                    || text.includes("第一页")
                    || text.includes("第一步")
                    || text.includes("首页")
                    || text.includes("chevron-double-left")
                    || text.includes("angle-double-left");
            };
            const clickIn = root => {
                if (!root) return false;
                const partByDirection = {
                    next: "pagination-nav-right",
                    previous: "pagination-nav-left",
                    first: "pagination-nav-first",
                };
                const directTarget = root.querySelector(
                    `[part="${partByDirection[direction]}"]`
                );
                if (enabled(directTarget)) {
                    directTarget.click();
                    return true;
                }
                const controls = [...root.querySelectorAll(
                    "button,a,[role='button'],kat-button,kat-link,[part]"
                )].filter(enabled);
                let target = controls.find(matches);
                // Katal pagination commonly renders arrow-only controls whose
                // accessible text is not exposed on the host element.
                if (!target && controls.length) {
                    target = direction === "next"
                        ? controls[controls.length - 1]
                        : controls[0];
                }
                if (!target) return false;
                target.click();
                return true;
            };
            const pager = document.querySelector("kat-pagination[data-testid='sku-paging']");
            if (pager && (clickIn(pager.shadowRoot) || clickIn(pager))) {
                return true;
            }
            const oldPager = document.querySelector("[data-testid='sku-old-paging']");
            const oldTarget = oldPager && [...oldPager.querySelectorAll("a")]
                .find(anchor => matches(anchor));
            if (oldTarget) {
                oldTarget.click();
                return true;
            }
            return false;
            """,
            direction,
        ))
        debug(
            f"分页点击命令执行结果：方向={direction}，成功={clicked}，"
            f"翻页前={before_page}/{before_total_pages}"
        )
        return clicked

    def wait_shipment_page_change(before_page, first_visible_row, description):
        def changed(d):
            page, _ = shipment_page_info(d)
            if page != before_page:
                return True
            if not first_visible_row:
                return False
            try:
                return not d.execute_script(
                    "return arguments[0].isConnected;", first_visible_row
                )
            except StaleElementReferenceException:
                return True

        result = wait_until(changed, description, timeout=30)
        current_page, total_pages = shipment_page_info(driver)
        current_skus = visible_shipment_skus(driver)
        debug(
            f"分页变化校验完成：翻页前={before_page}，"
            f"当前页={current_page}/{total_pages}，可见SKU数={len(current_skus)}，"
            f"可见SKU={current_skus}"
        )
        return result

    def reset_shipment_sku_page():
        page, total_pages = shipment_page_info(driver)
        debug(
            f"请求回到第1页：当前页={page}/{total_pages}，"
            f"可见SKU={visible_shipment_skus(driver)}"
        )
        if page <= 1:
            debug("当前已经是第1页，不执行分页点击")
            # 到这里之后 要卡一分钟
            return
        first_visible_row = next(
            iter(visible_elements(driver, "div[data-testid^='sku-row-']")),
            None,
        )
        if click_shipment_pager(driver, "first"):
            wait_shipment_page_change(
                page,
                first_visible_row,
                "shipment SKU page did not return to the first page",
            )
            page, _ = shipment_page_info(driver)
            if page <= 1:
                debug("已回到第1页")
                return
        while page > 1:
            first_visible_row = next(
                iter(visible_elements(driver, "div[data-testid^='sku-row-']")),
                None,
            )
            if not click_shipment_pager(driver, "previous"):
                return
            wait_shipment_page_change(
                page,
                first_visible_row,
                "shipment SKU page did not move to the previous page",
            )
            page, _ = shipment_page_info(driver)
            debug(f"点击上一页后：当前页={page}")

    first_shipment_page_grace_deadline = 0.0
    first_shipment_page_grace_used = False

    def find_shipment_row_across_pages(sku):
        nonlocal first_shipment_page_grace_deadline, first_shipment_page_grace_used
        debug(f"开始跨页查找发货SKU：{sku}")

        def locate(d):
            nonlocal first_shipment_page_grace_deadline, first_shipment_page_grace_used
            row = shipment_row_locator(d, sku)
            if row:
                first_shipment_page_grace_used = True
                page, total_pages = shipment_page_info(d)
                debug(f"找到发货SKU：{sku}，当前页={page}/{total_pages}")
                d.execute_script("arguments[0].scrollIntoView({block: 'center'});", row)
                return row

            # During the first render the pager can report total-items before
            # any SKU rows exist. Never advance to page 2 from that transient
            # state, or the first SKU can be stranded on page 1 forever.
            visible_rows = visible_elements(d, "div[data-testid^='sku-row-']")
            if not visible_rows:
                debug(f"等待发货SKU行加载：{sku}")
                return False

            page, total_pages = shipment_page_info(d)
            if page == 1 and not first_shipment_page_grace_used:
                if not first_shipment_page_grace_deadline:
                    first_shipment_page_grace_deadline = time.monotonic() + 8
                    debug(f"首个SKU页面尚未稳定，等待8秒后再判断是否翻页：{sku}")
                    return False
                if time.monotonic() < first_shipment_page_grace_deadline:
                    return False
                first_shipment_page_grace_used = True
                debug(f"首个SKU页面等待结束，准备判断是否翻页：{sku}")
            if page >= total_pages:
                debug(
                    f"当前页找不到SKU：{sku}，当前页={page}/{total_pages}，"
                    f"可见行数={len(visible_rows)}"
                )
                return False

            first_visible_row = next(
                iter(visible_elements(d, "div[data-testid^='sku-row-']")),
                None,
            )
            if not click_shipment_pager(d, "next"):
                debug(f"点击下一页失败，正在查找SKU：{sku}")
                return False
            debug(f"已点击下一页，查找SKU：{sku}，翻页前={page}")
            wait_shipment_page_change(
                page,
                first_visible_row,
                f"shipment SKU page did not advance while looking for {sku}",
            )
            new_page, _ = shipment_page_info(d)
            debug(f"翻页完成，查找SKU：{sku}，当前页={new_page}")
            return False

        return wait_until(
            locate,
            f"shipment SKU row was not found across pages: {sku}",
        )

    def shipment_quantity_input_in_row(row):
        inputs = row.find_elements(
            By.CSS_SELECTOR,
            "kat-input[data-testid='sku-readiness-number-of-units-input']",
        )
        return inputs[0] if inputs else None

    def shipment_quantity_input_on_current_page(driver_instance, sku):
        row = shipment_row_locator(driver_instance, sku)
        return shipment_quantity_input_in_row(row) if row else None

    def wait_sku_ready_on_current_page(sku, expected_total):
        def ready(d):
            row = shipment_row_locator(d, sku)
            if not row:
                return False
            indicators = visible_elements(row, "[data-testid='ready-to-send-text']")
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
        trace_state = {"next_report": 0.0}

        def report_render_state(status, input_count=None):
            now = time.monotonic()
            if now < trace_state["next_report"]:
                return
            try:
                page, total_pages = shipment_page_info(driver)
                debug(
                    f"装箱行渲染状态：SKU={sku}，状态={status}，"
                    f"当前页={page}/{total_pages}，输入框数={input_count!r}，"
                    f"期望输入框数={expected_inputs!r}，"
                    f"页面可见SKU={visible_shipment_skus(driver)}"
                )
            except Exception as error:
                debug(
                    f"装箱行渲染诊断读取失败：SKU={sku}，状态={status}，"
                    f"异常={type(error).__name__}: {error}"
                )
            trace_state["next_report"] = now + 2

        def locate(d):
            # Locate by SKU first. Scroll only after the page index snapshot,
            # so virtualized rows cannot reorder that snapshot.
            row = workflow_row_on_current_page(d, sku)
            if not row:
                report_render_state("尚未找到当前SKU行")
                return False
            d.execute_script(
                "arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});",
                row,
            )
            if expected_inputs is None:
                return row
            inputs = visible_elements(row, "kat-input")
            if len(inputs) != expected_inputs:
                report_render_state("输入框仍在渲染", len(inputs))
            return row if len(inputs) == expected_inputs else False

        return wait_until(
            locate,
            f"packing row did not finish loading for SKU {sku}",
        )

    def packing_rows(driver_instance):
        # Packing rows use generated IDs. Read the displayed MSKU in UI order.
        return driver_instance.execute_script(
            r"""
            const rows = document.querySelectorAll(
                "[data-testid='sku-quantity-inputs'] [data-testid='input-row']"
            );
            return [...rows].flatMap(row => {
                if (!row.getClientRects().length || getComputedStyle(row).visibility !== 'visible') {
                    return [];
                }
                const cell = row.querySelector("[data-testid='msku']");
                const sku = cell?.querySelector('span')?.textContent.trim()
                    || cell?.textContent.replace(/^\s*SKU\s*[:：]\s*/i, '').trim();
                return sku ? [[sku, row]] : [];
            });
            """,
        )

    def workflow_row_on_current_page(driver_instance, sku, expected_inputs=None):
        matches = [row for value, row in packing_rows(driver_instance) if value == sku]
        if len(matches) > 1:
            pause(f"装箱表单中同一 SKU 出现多次：{sku}")
        if not matches:
            return False
        row = matches[0]
        if expected_inputs is not None:
            inputs = visible_elements(row, "kat-input")
            if len(inputs) != expected_inputs:
                return False
        return row

    def workflow_row_for_sku_across_pages(sku, expected_inputs=None):
        """Find a packing row even when the packing form is paginated."""
        debug(f"开始跨页查找装箱SKU：{sku}")

        def locate(d):
            row = workflow_row_on_current_page(d, sku, expected_inputs)
            if row:
                page, total_pages = shipment_page_info(d)
                debug(f"找到装箱SKU：{sku}，当前页={page}/{total_pages}")
                d.execute_script(
                    "arguments[0].scrollIntoView({block: 'center'});", row
                )
                return row

            visible_rows = visible_elements(d, "div[data-testid^='sku-row-']")
            if not visible_rows:
                debug(f"等待装箱SKU行加载：{sku}")
                return False

            page, total_pages = shipment_page_info(d)
            if page >= total_pages:
                debug(
                    f"当前页找不到装箱SKU：{sku}，当前页={page}/{total_pages}，"
                    f"可见行数={len(visible_rows)}"
                )
                return False
            first_visible_row = next(
                iter(visible_elements(d, "div[data-testid^='sku-row-']")),
                None,
            )
            if not click_shipment_pager(d, "next"):
                debug(f"点击装箱页下一页失败，SKU：{sku}")
                return False
            debug(f"已点击装箱页下一页，SKU：{sku}，翻页前={page}")
            wait_shipment_page_change(
                page,
                first_visible_row,
                f"packing page did not advance while looking for {sku}",
            )
            new_page, _ = shipment_page_info(d)
            debug(f"装箱页翻页完成，SKU：{sku}，当前页={new_page}")
            return False

        return wait_until(
            locate,
            f"packing SKU row was not found across pages: {sku}",
        )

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

    def confirm_web_packing():
        modal = "kat-modal[data-testid='modal-overlay'][visible='true']"
        confirm = f"{modal} kat-button[data-testid='modal-confirm-button']"
        warning = f"{modal} kat-alert[data-testid='pack-group-cli-warning-results']"
        ignore_button = f"{confirm}[label*='忽略警告'], {confirm}[label*='ignore warning' i]"

        def confirmation_state(d):
            alerts = visible_elements(d, warning)
            if alerts or visible_elements(d, ignore_button):
                return "warning", "\n".join(text_of(alert) for alert in alerts)
            if not visible_elements(d, modal):
                return "closed", ""
            return None

        wait_css(confirm)
        state = confirmation_state(driver)
        if state is None:
            kat_click(f"{confirm}:not([label*='忽略警告']):not([label*='ignore warning' i])")
            state = wait_until(confirmation_state, "Amazon 未返回装箱确认结果")
        if state[0] == "closed":
            return True

        print(f"亚马逊装箱警告：\n{state[1] or '请查看装箱表单内的警告详情。'}", flush=True)
        if qt_event is not None:
            qt_event("packing_warning", message=state[1] or "请查看亚马逊装箱警告。")
            try:
                input("请在浏览器核对装箱警告。按 Enter 结束自动化并保留浏览器：")
            except EOFError:
                pass
            return False
        try:
            decision = input(
                "核对实际箱规后，输入 y 忽略警告并确认；直接回车保留表单："
            ).strip().lower()
        except EOFError:
            decision = ""
        if decision != "y":
            print("已保留装箱表单，可在浏览器核对箱规后继续。")
            return False
        kat_click(ignore_button)
        wait_until(lambda d: not visible_elements(d, modal), "接受警告后装箱表单未关闭")
        return True

    def wait_packing_saved(*expected_text):
        """Wait until Amazon has rendered and persisted the packing summary."""
        spinner_selector = (
            "#confirm-pack-groups-button "
            "kat-progress[data-testid='pack-later-operation-started-spinner']"
            "[state='working']"
        )
        continue_selector = "kat-button[data-testid='confirm-and-continue']"
        trace_state = {"next_report": 0.0}

        def saved(d):
            spinners = visible_elements(d, spinner_selector)
            now = time.monotonic()
            if spinners:
                if now >= trace_state["next_report"]:
                    debug(
                        f"装箱保存状态：加载指示器={len(spinners)}，"
                        f"仍在等待 Amazon 保存，期望文本={expected_text}"
                    )
                    trace_state["next_report"] = now + 2
                return False
            results = visible_elements(d, "[data-testid='pack-group-success-results']")
            result_text = " ".join(text_of(result) for result in results)
            if not results or not all(fragment in result_text for fragment in expected_text):
                if now >= trace_state["next_report"]:
                    debug(
                        f"装箱保存状态：结果区域={len(results)}，"
                        f"期望文本={expected_text}，结果文本={result_text[:300]!r}"
                    )
                    trace_state["next_report"] = now + 2
                return False
            for button in d.find_elements(By.CSS_SELECTOR, continue_selector):
                if not control_ready(button):
                    continue
                debug(
                    f"装箱保存完成：结果区域={len(results)}，"
                    f"期望文本={expected_text}，继续按钮已启用"
                )
                return button
            if now >= trace_state["next_report"]:
                debug(
                    f"装箱结果已出现但继续按钮尚未启用：期望文本={expected_text}，"
                    f"结果文本={result_text[:300]!r}"
                )
                trace_state["next_report"] = now + 2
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

    def wait_excel_upload_saved(expected_boxes):
        trace_state = {"next_report": 0.0}
        box_pattern = re.compile(
            rf"{re.escape(str(expected_boxes))}\s*(?:个)?\s*(?:包装)?箱"
        )

        def uploaded(d):
            error_alerts = visible_elements(d, "kat-alert[variant='error']")
            error_text = " | ".join(
                text_of(alert) for alert in error_alerts if text_of(alert)
            )
            if error_text:
                pause(f"Amazon Excel 装箱文件验证失败：{error_text}")

            spinners = visible_elements(
                d,
                "[data-testid='pack-group-cli-file-upload'] "
                "kat-progress[state='working']",
            )
            results = visible_elements(d, "[data-testid='pack-group-success-results']")
            result_text = " ".join(text_of(result) for result in results)
            continue_button = next(
                (
                    button
                    for button in d.find_elements(
                        By.CSS_SELECTOR,
                        "kat-button[data-testid='confirm-and-continue']",
                    )
                    if control_ready(button)
                ),
                None,
            )
            now = time.monotonic()
            if now >= trace_state["next_report"]:
                debug(
                    f"Excel 上传验证状态：加载指示器={len(spinners)}，"
                    f"结果区域={len(results)}，继续按钮已启用={bool(continue_button)}，"
                    f"结果文本={result_text[:400]!r}"
                )
                trace_state["next_report"] = now + 2
            if spinners or not results or not box_pattern.search(result_text):
                return False
            return continue_button or False

        result = wait_until(
            uploaded,
            f"Amazon did not finish validating the Excel file for {expected_boxes} boxes",
        )
        debug(f"Amazon Excel 装箱文件验证通过：箱数={expected_boxes}")
        return result

    def wait_for_placement_review(timeout=None):
        """Wait for the West minimum-split row or an already confirmed shipment."""

        def locate(d):
            try:
                shipments = read_confirmed_shipments(d)
                if shipments:
                    return None, shipments
                placement = read_west_minimum_split(d)
                if placement:
                    return placement, []
            except StaleElementReferenceException:
                return None
            return None

        return wait_until(
            locate,
            "West minimum-split placement or confirmed FBA shipments did not load",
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
        def current_workflow_id(d):
            for element in d.find_elements(By.CSS_SELECTOR, STA_WORKFLOW_ID_SELECTOR):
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

    def finish_after_packing():
        nonlocal step
        draft_sta = ""

        def export_confirmed(shipments):
            nonlocal step
            step = "export-confirmed-shipments"
            for shipment_id, name, address in shipments:
                print(f"{shipment_id} | {name} | {address}")

            def sta_for_this_confirmation(d):
                if read_confirmed_shipments(d) == shipments:
                    return read_sta_workflow_id(d)
                return ""

            def record_result(path):
                if batch is not None and batch["result"] is None:
                    from shipment_ide import bind_result
                    try:
                        bind_result(batch, path)
                    except (OSError, ValueError) as error:
                        print(f"货件已导出，本票关联暂未保存：{error}")

            try:
                sta_workflow_id = WebDriverWait(
                    driver,
                    min(wait_timeout, 10),
                    poll_frequency=poll_interval,
                    ignored_exceptions=(StaleElementReferenceException,),
                ).until(sta_for_this_confirmation)
            except TimeoutException:
                sta_workflow_id = None
                print("确认页未读到唯一的 STA 任务号，将导出已确认的 FBA 货件。")
            else:
                print(f"STA 任务号：{sta_workflow_id}")

            fbas = [shipment[0] for shipment in shipments]
            try:
                if qt_event is not None and draft_sta and sta_workflow_id and draft_sta != sta_workflow_id:
                    raise ValueError("确认页 STA 与本次草稿不同，请在浏览器核对。")
                path = save_confirmed_shipments(
                    shipments, sta_workflow_id=sta_workflow_id, overwrite=qt_event is None,
                )
            except (OSError, ValueError) as error:
                print(f"货件已确认，结果表保存失败：{error}。浏览器保持打开，可核对上方货件信息。")
                if qt_event is not None:
                    qt_event("confirmed_unlinked", fbas=fbas, message=str(error))
                    return "keep_open"
            else:
                print(f"已导出 {len(shipments)} 票确认货件：{path}")
                record_result(path)
                if qt_event is not None:
                    if batch is not None and batch["result"] == str(path.resolve()):
                        qt_event("result", path=batch["result"], batch_id=batch["id"], fbas=fbas,
                                 sta=sta_workflow_id or "")
                    else:
                        qt_event("confirmed_unlinked", fbas=fbas, path=str(path.resolve()),
                                 message="货件已确认并导出，结果表未关联到本次批次。")

            step = "download-amazon-box-labels"
            for shipment_id, _, _ in shipments:
                try:
                    labels = download_amazon_box_labels(driver, shipment_id, store_name=store_name)
                except Exception as error:
                    print(f"{shipment_id} 的箱标下载未完成：{error}")
                else:
                    print(f"已下载箱子标签：{labels}")

            if sta_workflow_id and qt_event is None:
                step = "wait-for-shipment-tracking-numbers"
                try:
                    wait_for_tracking_numbers(driver, shipments, sta_workflow_id, on_saved=record_result)
                    input("追踪编号已保存。按 Enter 结束程序，紫鸟浏览器保持打开：")
                except (KeyboardInterrupt, EOFError):
                    print("\n结束等待，紫鸟浏览器保持打开。")
                except Exception as error:
                    print(f"追踪编号监控暂停：{error}")
            return "keep_open"

        step = "confirm-and-continue"
        kat_click("kat-button[data-testid='confirm-and-continue']")

        step = "wait-placement-options"
        placement, shipments = wait_for_placement_review()
        if shipments:
            return export_confirmed(shipments)
        draft_path = record_sta_draft(driver, placement)
        if qt_event is not None:
            draft_sta = draft_path.stem.removeprefix("STA草稿_") if draft_path else read_sta_workflow_id(driver)
        warehouse_codes = placement["warehouse_codes"]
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
            shipments = read_confirmed_shipments(driver)
            if shipments:
                return export_confirmed(shipments)
            if qt_event is not None:
                qt_event("await_confirmation", destination=placement["destination"],
                         shipment_count=placement["shipment_count"], sta=draft_sta)
            decision = input(
                "输入 C 等待浏览器确认发货并导出，Y 重新创建，N 结束并保留浏览器："
            ).strip().lower()
            shipments = read_confirmed_shipments(driver)
            if shipments:
                return export_confirmed(shipments)
            if decision == "c":
                step = "wait-for-confirmed-shipments"
                print("请在浏览器选择发货方案，并按页面提示确认发货。进入打印箱子标签后会自动导出。")
                try:
                    shipments = WebDriverWait(
                        driver,
                        wait_timeout,
                        poll_frequency=poll_interval,
                        ignored_exceptions=(StaleElementReferenceException,),
                    ).until(read_confirmed_shipments)
                except TimeoutException:
                    print("还未读到完整的确认货件信息。完成浏览器操作后，可再次输入 C。")
                    continue
                return export_confirmed(shipments)
            if decision == "n":
                print("程序结束；紫鸟店铺浏览器保持打开。")
                return "keep_open"
            if decision == "y" and qt_event is None:
                click_restart_and_wait()
                print("当前货件已重新开始，准备返回库存页重新创建。")
                return "restart"
            print("输入无效，请输入 C、Y 或 N。")

    def open_quantity_workflow():
        nonlocal step
        step = "select-skus"
        inventory_mode, _ = first_available([
            ("new", "input[role='combobox'][aria-label='筛选商品'], "
                    "input[role='combobox'][aria-label='Filter products']"),
            ("legacy", "kat-input[placeholder*='SKU']"),
        ], timeout=first_inventory_search_timeout)
        if inventory_mode == "new":
            debug("检测到新版管理商品页面，使用批量 SKU 筛选")
            select_new_inventory_skus()
        else:
            for index, item in enumerate(shipment_data):
                sku = item["SKU"]
                debug(
                    f"开始选择库存SKU：进度={index + 1}/{len(shipment_data)}，SKU={sku}"
                )
                if index == 0 and first_inventory_page_ready_delay:
                    time.sleep(first_inventory_page_ready_delay)
                kat_fill_selector("kat-input[placeholder*='SKU']", sku)
                search_button = wait_css("div[class*='SearchBox-module__searchButton']")
                search_button.click()
                if index == 0 and first_inventory_search_delay:
                    time.sleep(first_inventory_search_delay)
                wait_search_result(
                    sku,
                    timeout=first_inventory_search_timeout if index == 0 else None,
                )
                kat_click_in(
                    lambda d, current_sku=sku: d.execute_script(
                        "return document.getElementById(arguments[0]);", current_sku
                    ),
                    "kat-checkbox",
                    "div[role='checkbox']",
                )
                wait_sku_selected(sku)
                debug(
                    f"库存SKU选择完成：进度={index + 1}/{len(shipment_data)}，SKU={sku}"
                )

        step = "open-restock-workflow"
        debug(f"全部库存SKU已勾选：数量={len(shipment_data)}，准备打开补货流程")
        debug_page_state("打开补货流程前")
        if inventory_mode == "new":
            driver.execute_script("window.scrollTo(0, 0);")
            bulk_button = wait_until(
                lambda d: inventory_text_control(d, "button", ("批量操作", "bulk actions"), prefix=True),
                "新版库存页未找到批量操作按钮",
            )
            bulk_button.click()
            menu_item = wait_until(
                lambda d: inventory_text_control(
                    d, "[role='menuitem']",
                    ("发送库存", "send inventory", "send/replenish inventory"),
                ),
                "新版批量操作菜单未找到发送库存入口",
            )
        else:
            kat_click("kat-dropdown-button[variant='primary']", "button[part*='toggle']")
            menu_item = deep_element("button[role='menuitem'][data-action='9']")
        existing_windows = set(driver.window_handles)
        inventory_url_before = driver.current_url
        inventory_window_before = driver.current_window_handle
        driver.execute_script("arguments[0].click();", menu_item)
        def restock_window(d):
            new_window = next((handle for handle in d.window_handles
                               if handle not in existing_windows), None)
            if new_window:
                return new_window
            path = urlsplit(d.current_url).path
            if (d.current_url != inventory_url_before
                    and path not in {"/amazonsell/manage-products", "/myinventory/inventory"}):
                return inventory_window_before
            return False

        workflow_window = wait_until(
            restock_window,
            "发送库存后没有打开补货页面（已检查新标签页和当前标签页）",
        )
        driver.switch_to.window(workflow_window)
        debug(f"已进入补货标签页：窗口={workflow_window}")
        wait_document_ready()
        wait_css("body")
        selected_skus = [str(item["SKU"]) for item in shipment_data]

        def restock_landing_state(d):
            page = urlsplit(d.current_url)
            body = d.find_element(By.CSS_SELECTOR, "body").text
            if page.path == RESTOCK_BRIDGE_PATH and (
                len(d.current_url) > 7000
                or "request could not be satisfied" in (d.title + " " + body).lower()
            ):
                return "long-bridge"
            if re.search(r"不支援的操作|不支持的操作|unsupported operation", body, re.IGNORECASE):
                return "unsupported"
            if page.path.startswith("/fba/sendtoamazon/") or shipment_row_locator(d, selected_skus[0]):
                return "workflow"
            return None

        landing = wait_until(restock_landing_state, "亚马逊未进入补货页面，请检查店铺和商城状态", timeout=60)
        if (
            landing == "unsupported"
            and urlsplit(driver.current_url).path == "/mons-selections"
        ):
            try:
                bridge_url = _checked_restock_bridge(driver.current_url, selected_skus)
            except ValueError as error:
                pause(str(error))
            debug(f"亚马逊跳转页返回不支援的操作，按原补货地址重试一次：SKU 数量={len(selected_skus)}")
            driver.get(bridge_url)
            wait_document_ready()
            landing = wait_until(restock_landing_state, "重试后亚马逊未进入补货页面", timeout=60)

        if landing == "long-bridge":
            # The new UI generates an overlong GET for large selections. The
            # same Amazon bridge accepts form POST with those observed fields.
            try:
                bridge_url = _checked_restock_bridge(driver.current_url, selected_skus)
            except ValueError as error:
                pause(str(error))
            bridge = urlsplit(bridge_url)
            parameters = parse_qsl(bridge.query, keep_blank_values=True)
            debug(f"发送库存网址过长（{len(bridge_url)} 字符），保留原参数改用同一入口的表单提交")
            driver.execute_script(
                """
                const [action, entries] = arguments;
                const form = document.createElement('form');
                form.method = 'POST'; form.action = action;
                for (const [name, value] of entries) {
                    const input = document.createElement('input');
                    input.type = 'hidden'; input.name = name; input.value = value;
                    form.appendChild(input);
                }
                document.body.appendChild(form); form.submit();
                """,
                bridge.scheme + "://" + bridge.netloc + bridge.path,
                parameters,
            )
            wait_until(lambda d: d.current_url != bridge_url, "发送库存表单提交后页面未跳转")
            wait_document_ready()
            landing = wait_until(restock_landing_state, "发送库存后亚马逊未进入补货页面", timeout=60)
        if landing != "workflow":
            pause(f"亚马逊未打开补货页面：{urlsplit(driver.current_url).path}，结果={landing}")
        debug_page_state("补货流程新标签页已加载")

    try:
        debug(
            f"工作流启动：SKU总数={len(shipment_data)}，箱数={box_count}，"
            f"SKU列表={[item['SKU'] for item in shipment_data]}"
        )
        debug(
            f"等待参数：通用超时={wait_timeout:g}秒，装箱刷新超时="
            f"{packing_refresh_timeout:g}秒，首次搜索超时="
            f"{first_inventory_search_timeout:g}秒，进入库存页首次等待="
            f"{first_inventory_page_ready_delay:g}秒，轮询间隔={poll_interval:g}秒"
        )
        debug_page_state("工作流开始")
        items_by_sku = {item["SKU"]: item for item in shipment_data}
        if resume_sta_id is None:
            open_quantity_workflow()
        else:
            step = "verify-existing-draft"
            page_url = urlsplit(driver.current_url)
            if (
                page_url.scheme != "https"
                or page_url.hostname != "sellercentral.amazon.com"
                or page_url.path != "/fba/sendtoamazon/confirm_content_step"
                or parse_qs(page_url.query).get("wf") != [resume_sta_id]
            ):
                pause(f"当前标签页不是指定的 STA 数量草稿：{resume_sta_id}")
            def matching_quantity_page(d):
                # The footer can be collapsed while editing quantities.
                footer_ids = {
                    match.lower()
                    for element in d.find_elements(By.CSS_SELECTOR, STA_WORKFLOW_ID_SELECTOR)
                    for match in STA_WORKFLOW_ID_PATTERN.findall(
                        element.get_attribute("textContent") or ""
                    )
                }
                sku_ids = {
                    row.get_attribute("data-testid").removeprefix("sku-row-")
                    for row in visible_elements(
                        d, "[data-testid='all-sku-body-sku-items'] > div[data-testid^='sku-row-']"
                    )
                }
                return (
                    footer_ids == {resume_sta_id}
                    and shipment_page_info(d) == (1, 1)
                    and sku_ids == set(items_by_sku)
                )

            wait_until(
                matching_quantity_page,
                f"未能核实 STA {resume_sta_id} 的单页 SKU 与装箱表完全一致",
                timeout=20,
            )
            debug(f"继续已有 STA 草稿：{resume_sta_id}，已核对 {len(items_by_sku)} 个 SKU")

        def ensure_sku_prep(sku):
            nonlocal step
            step = "acknowledge-prep-instructions"
            link_selector = "kat-link[data-testid='prep-modal-link']"
            ack_selector = "kat-button[data-testid='prep-instruction-ack-btn']"
            save_selector = "kat-button[data-testid='packing-template-save-button']"

            def quantity_ready(d):
                row = shipment_row_locator(d, sku)
                if row is None or row.get_attribute("data-testid") != f"sku-row-{sku}":
                    return False
                host = shipment_quantity_input_in_row(row)
                return host is not None and control_ready(host, "input, textarea")

            def packing_template_modal(d):
                for modal in visible_elements(d, "kat-modal[data-testid='modal-overlay']"):
                    for label in visible_elements(
                        modal, "[data-testid='packing-template-modal-body'] [data-testid='msku']"
                    ):
                        if re.sub(r"^SKU\s*[:：]\s*", "", text_of(label)) == sku:
                            return modal
                return None

            def prep_state(d):
                if modal := packing_template_modal(d):
                    return "save", modal
                if quantity_ready(d):
                    return "ready", None
                row = shipment_row_locator(d, sku)
                if row is None or row.get_attribute("data-testid") != f"sku-row-{sku}":
                    return False
                link = next(iter(visible_elements(row, link_selector)), None)
                return ("prep", link) if link else False

            state, target = wait_until(
                prep_state,
                f"SKU {sku} 的数量框未启用，也未找到预处理入口",
            )
            link_clicked = state == "prep"
            if link_clicked:
                link = target
                debug(f"打开 SKU {sku} 的预处理要求：{safe_attribute(link, 'label')}")
                target = shadow_query(link, "a, button, [role='link']") or link
                driver.execute_script(
                    "arguments[0].scrollIntoView({block: 'center'}); arguments[0].click();",
                    target,
                )
                ack_host = wait_css(ack_selector, timeout=30)
                ack_modal = closest_element(ack_host, "kat-modal")
                kat_click_in(lambda d: ack_modal, ack_selector)
                # The confirmation dialog can be replaced by a separate packing
                # template dialog. Read the SKU in that dialog before saving.
                state, target = wait_until(
                    lambda d: (
                        result if (result := prep_state(d)) and result[0] != "prep" else False
                    ),
                    f"SKU {sku} 确认预处理后未启用数量框，也未出现保存按钮",
                    timeout=45,
                )

            if state == "save":
                kat_click_in(packing_template_modal, save_selector)
                wait_element_gone(target, f"SKU {sku} 的包装详情弹窗保存后未关闭")
                wait_until(quantity_ready, f"SKU {sku} 保存预处理后数量框仍不可填")
            if state == "save" or link_clicked:
                debug(f"SKU {sku} 的预处理已确认，数量框已启用")
            step = "enter-sku-quantities"

        step = "enter-sku-quantities"
        debug_page_state("进入SKU数量填写步骤")
        debug("数量页等待 SKU 行加载完成，暂不读取分页")
        wait_many(
            "div[data-testid^='sku-row-']",
            minimum=1,
            timeout=wait_timeout,
        )
        debug("数量页 SKU 行已加载，开始读取分页并批量填写")
        reset_shipment_sku_page()
        completed_skus = set()
        page, total_pages = 1, 1
        while len(completed_skus) < len(items_by_sku):
            page, total_pages = shipment_page_info(driver)
            visible_skus = visible_shipment_skus(driver)
            # Follow the visible UI rows from top to bottom; use SKU only to
            # look up the spreadsheet data, never to determine row order.
            page_items = [
                items_by_sku[sku]
                for sku in visible_skus
                if sku in items_by_sku and sku not in completed_skus
            ]
            debug(
                f"数量页批处理：当前页={page}/{total_pages}，"
                f"当前页SKU数={len(page_items)}，已完成={len(completed_skus)}/"
                f"{len(items_by_sku)}，页面可见SKU={visible_skus}，"
                f"本页待填SKU={[item['SKU'] for item in page_items]}，"
                f"全部剩余SKU={sorted(set(items_by_sku) - completed_skus)}"
            )
            if not page_items:
                if page >= total_pages:
                    missing = sorted(set(items_by_sku) - completed_skus)
                    pause(f"数量页最后一页仍未找到 SKU：{missing}")
                first_visible_row = next(
                    iter(visible_elements(driver, "div[data-testid^='sku-row-']")),
                    None,
                )
                if not click_shipment_pager(driver, "next"):
                    pause(f"数量页无法点击下一页，当前页={page}/{total_pages}")
                debug(f"数量页点击下一页：翻页前={page}")
                wait_shipment_page_change(page, first_visible_row, "数量页未完成翻页")
                continue

            # 当前页全部 SKU 完成后，才进入下一页。
            for item in page_items:
                sku = item["SKU"]
                current_row = shipment_row_locator(driver, sku)
                ready_indicators = visible_elements(current_row, "[data-testid='ready-to-send-text']")
                if ready_indicators:
                    quantity_pattern = rf"商品数量\s*[：:]\s*{re.escape(str(item['total']))}(?!\d)"
                    if not re.search(quantity_pattern, text_of(ready_indicators[0])):
                        pause(f"SKU 已确认的数量与发货表不一致：{sku}")
                    completed_skus.add(sku)
                    debug(f"SKU 数量已确认且与发货表一致，跳过重复填写：{sku}")
                    continue
                templates = current_row.find_elements(
                    By.CSS_SELECTOR, "kat-dropdown[data-testid='packing-template-dropdown']"
                )
                if templates:
                    mixed_options = [option for option in templates[0].find_elements(By.CSS_SELECTOR, "kat-option")
                                     if (option.get_attribute("textContent") or "").strip() == "混装商品"]
                    if mixed_options:
                        mixed_value = mixed_options[0].get_attribute("value")
                        if templates[0].get_attribute("value") != mixed_value:
                            escaped_sku = sku.replace("\\", "\\\\").replace("'", "\\'")
                            kat_select_dropdown(
                                f"div[data-testid='sku-row-{escaped_sku}'] "
                                "kat-dropdown[data-testid='packing-template-dropdown']",
                                mixed_value,
                                f"SKU {sku} 的混装商品模板",
                            )
                ensure_sku_prep(sku)
                quantity_host = shipment_quantity_input_on_current_page(driver, sku)
                quantity_field = diagnostic_shadow_query(
                    quantity_host, "input, textarea"
                )
                debug(
                    f"填写当前页SKU：{sku}，数量={item['total']}，"
                    f"数量框={describe_element(quantity_host)}，"
                    f"disabled={safe_attribute(quantity_host, 'disabled')!r}，"
                    f"aria-disabled={safe_attribute(quantity_host, 'aria-disabled')!r}，"
                    f"当前内部值={safe_attribute(quantity_field, 'value')!r}"
                )
                kat_fill(
                    lambda d, current_sku=sku: shipment_quantity_input_on_current_page(
                        d, current_sku
                    ),
                    item["total"],
                    f"quantity for SKU {sku}",
                )
                kat_click_in(
                    lambda d, current_sku=sku: shipment_row_locator(d, current_sku),
                    "kat-button[data-testid='skureadiness-confirm-button']",
                )
                wait_sku_ready_on_current_page(sku, item["total"])
                completed_skus.add(sku)
                debug(
                    f"当前页SKU已完成：{sku}，"
                    f"已完成列表={sorted(completed_skus)}，"
                    f"剩余列表={sorted(set(items_by_sku) - completed_skus)}"
                )

            if len(completed_skus) < len(items_by_sku) and page < total_pages:
                first_visible_row = next(
                    iter(visible_elements(driver, "div[data-testid^='sku-row-']")),
                    None,
                )
                if not click_shipment_pager(driver, "next"):
                    pause(f"数量页批处理后无法翻到下一页：当前页={page}/{total_pages}")
                debug(f"数量页批处理完成，准备翻页：翻页前={page}")
                wait_shipment_page_change(page, first_visible_row, "数量页批处理翻页失败")

        debug(
            f"数量页最终校验：已完成={len(completed_skus)}/{len(items_by_sku)}，"
            f"已完成SKU={sorted(completed_skus)}，"
            f"缺失SKU={sorted(set(items_by_sku) - completed_skus)}"
        )
        if completed_skus != set(items_by_sku):
            pause("数量页最终校验失败，仍有 SKU 未完成")

        # 保留旧的逐 SKU实现作参考，但不再执行。
        for item in []:
            sku = item["SKU"]
            find_shipment_row_across_pages(sku)
            debug(f"开始填写商品数量：SKU={sku}，数量={item['total']}")
            kat_fill(
                lambda d, current_sku=sku: shipment_quantity_input_on_current_page(
                    d, current_sku
                ),
                item["total"],
                f"quantity for SKU {sku}",
            )
            kat_click_in(
                lambda d, current_sku=sku: shipment_row_locator(d, current_sku),
                "kat-button[data-testid='skureadiness-confirm-button']",
            )
            wait_sku_ready_on_current_page(sku, item["total"])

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
            mode_dropdown = next(
                iter(
                    visible_elements(
                        d,
                        "kat-dropdown[data-testid='pack-group-cli-multi-box-dropdown']",
                    )
                ),
                None,
            )
            if mode_dropdown and control_ready(mode_dropdown):
                return mode_dropdown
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
            debug_page_state("装箱方式加载超时，刷新前")
            driver.refresh()
            debug("页面刷新命令已执行，等待文档和装箱方式重新加载")
            rebuild_state["transition_seen"] = True
            wait_document_ready()
            wait_css("body")
        wait_until(
            rebuilt_multi_box_ready,
            "the multiple-box packing method did not finish rebuilding",
        )
        mode_dropdown_selector = (
            "kat-dropdown[data-testid='pack-group-cli-multi-box-dropdown']"
        )
        if not visible_elements(driver, mode_dropdown_selector):
            kat_click(
                "kat-radiobutton[value='MULTI_BOX_WEBFORM']",
                "input[role='radio']",
            )
            wait_shadow_state(
                "kat-radiobutton[value='MULTI_BOX_WEBFORM']",
                "input[role='radio']",
            )
            kat_click("kat-button[data-testid='cli-input-method-verify-button']")
        else:
            debug("多箱输入模式下拉框已经出现，跳过重复选择多箱方式")

        if box_count > 10 or getattr(shipment_data, "carton_measurements", {}):
            step = "prepare-excel-box-template"
            debug(f"使用 Excel 上传装箱信息：箱数={box_count}，箱规={_amazon_box_details(shipment_data, box_count)}")
            kat_select_dropdown(
                mode_dropdown_selector,
                "FILE_UPLOAD",
                "多箱装箱信息输入方式",
            )
            wait_css("[data-testid='pack-group-cli-file-upload']")

            download_dir = amazon_download_directory(store_name)
            if not download_dir.is_dir():
                pause(f"紫鸟店铺下载目录不存在：{download_dir}")
            before_files = {}
            for existing_file in download_dir.glob("*.xlsx"):
                try:
                    before_files[existing_file.name] = (
                        existing_file.stat().st_mtime_ns,
                        existing_file.stat().st_size,
                    )
                except OSError:
                    continue
            debug(
                f"准备处理 Amazon Excel 模板：箱数={box_count}，"
                f"下载目录={download_dir}，目录内已有xlsx={len(before_files)}"
            )
            box_count_inputs = visible_elements(
                driver, "kat-input[data-testid='box-count-input']"
            )
            existing_download_rows = visible_elements(
                driver, "[data-testid='download-link-row']"
            )
            if box_count_inputs:
                kat_fill_selector("kat-input[data-testid='box-count-input']", box_count)
                kat_click("kat-button[data-testid='generate-excel-button']")
                download_row = wait_css("[data-testid='download-link-row']")
            elif existing_download_rows:
                download_row = existing_download_rows[0]
                debug(
                    "检测到 Amazon Excel 模板已经生成，跳过箱数填写和重复生成"
                )
            else:
                pause("Excel 模式下既没有箱数输入框，也没有已生成的下载链接")
            filename_element = wait_css("[data-testid='download-link-filename']")
            expected_filename = text_of(filename_element)
            if (
                not expected_filename
                or Path(expected_filename).name != expected_filename
                or Path(expected_filename).suffix.lower() != ".xlsx"
            ):
                pause(f"Amazon 生成的 Excel 文件名无效：{expected_filename!r}")
            download_links = download_row.find_elements(By.CSS_SELECTOR, "a")
            if len(download_links) != 1:
                pause(
                    f"Amazon Excel 下载链接数量异常：{len(download_links)}，"
                    f"文件名={expected_filename}"
                )
            reusable_templates = []
            expected_stem = Path(expected_filename).stem
            for candidate in download_dir.glob(f"{expected_stem}*.xlsx"):
                if "_filled" in candidate.stem:
                    continue
                try:
                    if candidate.stat().st_size > 0:
                        reusable_templates.append(candidate)
                except OSError:
                    continue
            if reusable_templates:
                template_path = max(
                    reusable_templates,
                    key=lambda path: path.stat().st_mtime_ns,
                )
                debug(
                    f"复用已下载的同名 Amazon Excel 模板：{template_path}"
                )
            else:
                debug(f"Amazon Excel 模板已生成：文件名={expected_filename}")
                driver.execute_script(
                    "arguments[0].scrollIntoView({block: 'center'}); arguments[0].click();",
                    download_links[0],
                )
                debug(
                    f"Amazon Excel 模板下载命令已执行：文件名={expected_filename}"
                )
                template_path = wait_for_new_download(
                    download_dir,
                    expected_filename,
                    before_files,
                )

            try:
                template_result = fill_amazon_packing_template(
                    template_path,
                    shipment_data,
                    box_count,
                )
            except Exception as error:
                pause("填写 Amazon Excel 装箱模板失败", error)
            filled_path = Path(template_result["path"]).resolve()
            debug(
                f"Amazon Excel 装箱模板填写完成：路径={filled_path}，"
                f"工作表={template_result['sheet']}，SKU数="
                f"{template_result['sku_count']}，箱数={template_result['box_count']}，"
                f"箱数量列={template_result['first_box_column']}:"
                f"{template_result['last_box_column']}，"
                f"文件大小={filled_path.stat().st_size} 字节"
            )

            step = "upload-excel-box-template"
            wait_css("kat-button[data-testid='upload-excel-button']")
            file_input = deep_file_input(
                "[data-testid='pack-group-cli-file-upload']"
            )
            debug(f"准备上传并验证 Amazon Excel 文件：{filled_path}")
            file_input.send_keys(str(filled_path))
            debug("Excel 文件路径已发送给文件输入框，等待 Amazon 上传和验证")
            wait_excel_upload_saved(box_count)
            if stop_before_submit:
                pause(
                    "Excel box information has been uploaded successfully. Review the "
                    "page; the next '确认并继续' button has not been clicked."
                )
            return finish_after_packing()

        kat_select_dropdown(
            mode_dropdown_selector,
            "MULTI_BOX_WEBFORM",
            "多箱装箱信息输入方式",
        )
        debug(f"装箱箱数为 {box_count}，不超过 10 箱，继续使用 Web 表单")
        kat_fill_selector(
            "kat-input[data-testid='cli-multi-box-webform-intial-container-quantity-input']",
            box_count,
        )
        kat_click("kat-button[data-testid='cli-multi-box-open-webform-btn']")

        step = "allocate-sku-box-quantities"
        debug_page_state("进入装箱数量填写步骤")
        wait_until(lambda d: packing_rows(d) or False, "装箱表单的 SKU 行尚未加载")
        reset_shipment_sku_page()
        pack_items_by_sku = {item["SKU"]: item for item in shipment_data}
        packed_skus = set()
        page, total_pages = 1, 1
        while len(packed_skus) < len(pack_items_by_sku):
            current_rows = wait_until(
                lambda d: packing_rows(d) or False, "装箱表单的 SKU 行尚未加载"
            )
            page, total_pages = shipment_page_info(driver)
            visible_skus = [sku for sku, _ in current_rows]
            page_items = [
                pack_items_by_sku[sku]
                for sku in visible_skus
                if sku in pack_items_by_sku and sku not in packed_skus
            ]
            debug(
                f"装箱数量页批处理：当前页={page}/{total_pages}，"
                f"当前页SKU数={len(page_items)}，已完成={len(packed_skus)}/"
                f"{len(pack_items_by_sku)}，页面可见SKU={visible_skus}，"
                f"本页待填SKU={[item['SKU'] for item in page_items]}，"
                f"全部剩余SKU={sorted(set(pack_items_by_sku) - packed_skus)}"
            )
            if not page_items:
                if page >= total_pages:
                    missing = sorted(set(pack_items_by_sku) - packed_skus)
                    pause(f"装箱数量页最后一页仍未找到 SKU：{missing}")
                first_visible_row = current_rows[0][1]
                if not click_shipment_pager(driver, "next"):
                    pause(f"装箱数量页无法点击下一页，当前页={page}/{total_pages}")
                wait_shipment_page_change(page, first_visible_row, "装箱数量页翻页失败")
                continue

            for item in page_items:
                quantities = [
                    item["packing"].get(
                        str(box_number), item["packing"].get(box_number, 0)
                    )
                    for box_number in range(1, box_count + 1)
                ]
                debug(
                    f"按 SKU 索引重新定位装箱行并滚动：SKU={item['SKU']}，"
                    f"等待 {box_count} 个输入框渲染"
                )
                # Filling one row can trigger an Amazon table rerender. Re-read
                # the same-page row with a wait instead of using a transient
                # False result as if it were a Selenium element.
                row = workflow_row_for_sku(
                    item["SKU"], expected_inputs=box_count
                )
                if not row:
                    pause(
                        f"装箱数量页重新渲染后未找到当前页 SKU 行：{item['SKU']}"
                    )
                inputs = visible_elements(row, "kat-input")
                debug(
                    f"装箱输入框已渲染：SKU={item['SKU']}，"
                    f"输入框数量={len(inputs)}"
                )
                debug(
                    f"填写当前页装箱数量：SKU={item['SKU']}，"
                    f"输入框数量={len(inputs)}，各箱数量={quantities}"
                )
                inputs_by_box = {}
                for input_host in inputs:
                    input_test_id = input_host.get_attribute("data-testid")
                    if not input_test_id:
                        pause(f"box quantity input has no data-testid for SKU {item['SKU']}")
                    box_match = re.search(r"-(\d+)$", input_test_id)
                    if not box_match:
                        pause(
                            f"box quantity input data-testid has no box number for SKU "
                            f"{item['SKU']}: {input_test_id}"
                        )
                    box_number = int(box_match.group(1))
                    if box_number in inputs_by_box:
                        pause(
                            f"duplicate box quantity input for SKU {item['SKU']}: "
                            f"box {box_number}"
                        )
                    inputs_by_box[box_number] = input_host
                debug(
                    f"装箱输入框箱号映射：SKU={item['SKU']}，映射="
                    f"{dict(sorted((number, safe_attribute(host, 'data-testid')) for number, host in inputs_by_box.items()))}"
                )
                expected_box_numbers = set(range(1, box_count + 1))
                if set(inputs_by_box) != expected_box_numbers:
                    pause(
                        f"box quantity inputs are incomplete or out of order for SKU "
                        f"{item['SKU']}: found {sorted(inputs_by_box)}, "
                        f"expected {sorted(expected_box_numbers)}"
                    )
                for box_number in sorted(inputs_by_box):
                    input_host = inputs_by_box[box_number]
                    amount = quantities[box_number - 1]
                    input_test_id = input_host.get_attribute("data-testid")
                    input_field = diagnostic_shadow_query(
                        input_host, "input, textarea"
                    )
                    debug(
                        f"准备填写单个箱格：SKU={item['SKU']}，箱号={box_number}，"
                        f"data-testid={input_test_id!r}，目标数量={amount}，"
                        f"填写前内部值={safe_attribute(input_field, 'value')!r}，"
                        f"填写前宿主值={safe_attribute(input_host, 'value')!r}"
                    )
                    kat_fill_selector(
                        f"kat-input[data-testid='{input_test_id}']",
                        amount,
                    )
                packed_skus.add(item["SKU"])
                debug(
                    f"装箱SKU填写完成：SKU={item['SKU']}，"
                    f"已完成列表={sorted(packed_skus)}，"
                    f"剩余列表={sorted(set(pack_items_by_sku) - packed_skus)}"
                )

            if len(packed_skus) < len(pack_items_by_sku) and page < total_pages:
                first_visible_row = current_rows[0][1]
                if not click_shipment_pager(driver, "next"):
                    pause(f"装箱数量页批处理后无法翻页：当前页={page}/{total_pages}")
                wait_shipment_page_change(page, first_visible_row, "装箱数量页批处理翻页失败")

        debug(
            f"装箱数量最终校验：已完成={len(packed_skus)}/{len(pack_items_by_sku)}，"
            f"已完成SKU={sorted(packed_skus)}，"
            f"缺失SKU={sorted(set(pack_items_by_sku) - packed_skus)}"
        )
        if packed_skus != set(pack_items_by_sku):
            pause("装箱数量最终校验失败，仍有 SKU 未完成")

        # Keep the former per-SKU implementation as a reference only.
        for item in []:
            quantities = [
                item["packing"].get(
                    str(box_number), item["packing"].get(box_number, 0)
                )
                for box_number in range(1, box_count + 1)
            ]
            row = workflow_row_for_sku_across_pages(
                item["SKU"], expected_inputs=box_count
            )
            inputs = visible_elements(row, "kat-input")
            debug(
                f"开始填写装箱数量：SKU={item['SKU']}，"
                f"输入框数量={len(inputs)}，预计箱数={box_count}，各箱数量={quantities}"
            )
            for input_host, amount in zip(inputs, quantities):
                input_test_id = input_host.get_attribute("data-testid")
                if not input_test_id:
                    pause(f"box quantity input has no data-testid for SKU {item['SKU']}")
                kat_fill_selector(
                    f"kat-input[data-testid='{input_test_id}']",
                    amount,
                )

        step = "enter-box-measurements"
        debug(
            f"开始填写箱规：箱数={box_count}，尺寸=24x16x16，"
            f"每箱重量=44"
        )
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
            debug(
                f"箱规复选框状态：总数={len(current_states)}，"
                f"已选={sum(checked for _, checked in current_states)}，"
                f"未选={len(unchecked)}"
            )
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
                    debug(
                        f"点击下一个箱规复选框：点击前已选={checked_before}/"
                        f"{len(states)}"
                    )
                    d.execute_script("arguments[0].click();", current_unchecked[0])
                    click_state["clicked"] = True
                return False

            wait_until(
                click_and_wait_for_dimension,
                "a box-dimension checkbox did not become selected",
            )

        step = "confirm-box-information"
        debug("全部箱规复选框已选中，准备确认装箱信息")
        if not confirm_web_packing():
            return "keep_open"
        step = "review-after-box-confirmation"
        wait_packing_saved(f"{box_count} 箱", "Web 表单")
        if stop_before_submit:
            pause(
                "Box information has been confirmed successfully. Review the page; "
                "the next '确认并继续' button has not been clicked."
            )
        return finish_after_packing()
    except WorkflowPaused:
        raise
    except Exception as error:
        pause("unexpected browser or page-state error", error)




if __name__ == "__main__":
    from shipment_ide import no_arguments, start_batch

    parser = argparse.ArgumentParser(description="按发货表或扫码装箱导出表创建亚马逊货件")
    parser.add_argument("--workbook", type=Path, default=SHIPMENT_WORKBOOK_FILE, help="输入 XLSX 路径")
    parser.add_argument("--mode", choices=SHIPMENT_MODES, help="air 为空运，sea 为海运")
    parser.add_argument("--validate-only", action="store_true", help="只校验并显示装箱数据")
    parser.add_argument("--qt-events", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--expected-store", help="启动前核对已经确认的紫鸟店铺名称")
    args = parser.parse_args()
    if args.qt_events and args.mode is None:
        parser.error("Qt 启动 001 时必须指定运输方式")

    def emit_qt_event(event, **details):
        print("\n@@qt001 " + json.dumps({"event": event, **details}, ensure_ascii=False), flush=True)

    qt_event = emit_qt_event if args.qt_events else None
    ide_run = no_arguments()
    try:
        source_sha = hashlib.sha256(args.workbook.read_bytes()).hexdigest()
        mode_key, selected_shipment_data, preview = _select_shipment(
            args.workbook, mode=args.mode, offer_preview=ide_run,
        )
        shipment_label = SHIPMENT_MODES[mode_key]["label"]
        if args.validate_only or preview:
            print("装箱数据校验通过。")
            raise SystemExit(0)
        client_config = load_config(Path(__file__).with_name("config.yaml"))
        if any(not value.strip() or value.strip().startswith("YOUR_") for value in (
            client_config.company, client_config.username, client_config.password,
        )):
            raise ValueError("请先在工作环境填写紫鸟企业、账号和密码。")
        if client_config.version not in {"v5", "v6"} or not 1 <= client_config.socket_port <= 65535:
            raise ValueError("请在工作环境核对紫鸟客户端版本和服务端口。")
        if not client_config.client_path or not Path(client_config.client_path).is_file():
            raise ValueError("请在工作环境选择有效的紫鸟客户端路径。")
        target_store_name = (
            os.getenv("ZINIAO_STORE_NAME", "").strip() or client_config.store_name or DEFAULT_ZINIAO_STORE_NAME
        )
        if args.expected_store is not None and args.expected_store != target_store_name:
            raise ValueError("紫鸟目标店铺设置已经变化，请重新核对店铺后启动 001。")
        batch = start_batch(args.workbook, mode_key, expected_sha256=source_sha)
        if qt_event is not None:
            qt_event("batch", batch_id=batch["id"], workbook=batch["workbook"])
    except (OSError, RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from error

    client = None
    opened = None
    driver = None
    client_started = False
    keep_browser_open = False
    inventory_handle = None
    try:
        lifecycle_debug(f"运行脚本：{Path(__file__).resolve()}；库存页面支持新旧 UI 自动识别")
        lifecycle_debug(
            f"已读取发货数据：方式={shipment_label}，SKU数="
            f"{len(selected_shipment_data)}，"
            f"SKU列表={[item['SKU'] for item in selected_shipment_data]}"
        )
        client = ZiNiaoClient(client_config)
        client.kill_process()
        client.start()
        client_started = True
        lifecycle_debug("紫鸟客户端启动阶段完成，准备读取店铺列表")
        browser_list_timeout = float(
            os.getenv("ZINIAO_BROWSER_LIST_TIMEOUT", "60")
        )
        poll_interval = float(os.getenv("AMAZON_RPA_POLL_INTERVAL", "0.25"))
        if browser_list_timeout <= 0 or poll_interval <= 0:
            raise ValueError(
                "ZINIAO_BROWSER_LIST_TIMEOUT and AMAZON_RPA_POLL_INTERVAL "
                "must be positive"
            )
        stores = []
        browser_list_deadline = time.monotonic() + browser_list_timeout
        browser_list_attempt = 0
        while time.monotonic() < browser_list_deadline:
            browser_list_attempt += 1
            try:
                stores = client.get_browser_list()
            except (requests.RequestException, RuntimeError) as error:
                if qt_event is not None and isinstance(error, ZiNiaoAuthorizationRequired):
                    raise
                print(
                    f"[调试] 第 {browser_list_attempt} 次读取紫鸟店铺列表失败：{error}",
                    flush=True,
                )
                stores = []
            store_names = [
                str(store.get("browserName", ""))
                for store in stores
                if store.get("browserName")
            ]
            print(
                f"[调试] 第 {browser_list_attempt} 次读取紫鸟店铺列表："
                f"{len(stores)} 个店铺；目标店铺={'已出现' if target_store_name in store_names else '未出现'}",
                flush=True,
            )
            if any(name == target_store_name for name in store_names):
                break
            remaining = browser_list_deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_interval, remaining))
        selected = next(
            (store for store in stores if store.get("browserName") == target_store_name),
            None,
        )
        if not selected:
            available = ", ".join(str(store.get("browserName", "(unnamed)")) for store in stores)
            raise RuntimeError(f"Store '{target_store_name}' was not found. Available: {available}")
        lifecycle_debug(
            f"目标店铺已定位：名称={target_store_name}，"
            f"店铺列表总数={len(stores)}"
        )
        store_key = selected.get("browserOauth") or selected.get("browserId")
        if not store_key:
            raise RuntimeError("Selected store has no browserOauth or browserId.")

        def open_store_with_restarts():
            attempts = int(os.getenv("ZINIAO_OPEN_STORE_ATTEMPTS", "3"))
            if attempts <= 0:
                raise ValueError("ZINIAO_OPEN_STORE_ATTEMPTS must be positive")
            last_error = None
            for attempt in range(1, attempts + 1):
                try:
                    print(
                        f"[调试] 正在打开店铺："
                        f"{selected.get('browserName', '目标店铺')}，"
                        f"第 {attempt}/{attempts} 次",
                        flush=True,
                    )
                    open_result = client.open_store(store_key)
                    lifecycle_debug(
                        f"店铺打开接口成功：第 {attempt} 次，"
                        f"调试端口={open_result.get('debuggingPort')!r}，"
                        f"包含浏览器路径={bool(open_result.get('browserPath'))}"
                    )
                    return open_result
                except (requests.RequestException, RuntimeError) as error:
                    last_error = error
                    if (qt_event is not None and isinstance(error, ZiNiaoAuthorizationRequired)) or attempt >= attempts:
                        raise
                    print(
                        f"[调试] 第 {attempt} 次打开紫鸟店铺失败，"
                        f"异常={type(error).__name__}: {error}；"
                        "将重启紫鸟后重试。",
                        flush=True,
                    )
                    try:
                        client.kill_process()
                    except Exception:
                        pass
                    time.sleep(5)
                    client.start()
            raise RuntimeError("ZiNiao store did not open") from last_error

        opened = open_store_with_restarts()
        inventory_url = (
            "https://sellercentral.amazon.com/amazonsell/manage-products?view=all"
            "&pageSize=250&pageIndex=0&orderBy=CREATE_DATE&isOrderAscending=false&ref=myi"
        )
        driver, inventory_handle = client.open_url_with_reconnect(opened, inventory_url)
        lifecycle_debug(
            f"库存管理页 Selenium 已连接：窗口={inventory_handle}，"
            f"标签页数={len(driver.window_handles)}，标题={driver.title!r}"
        )
        print(
            f"{target_store_name}已打开，并已跳转到库存管理页；"
            f"准备创建{shipment_label}货件。"
        )
        while True:
            lifecycle_debug("开始执行 Amazon 发货工作流")
            result = Work_Module(
                driver,
                shipment_data=selected_shipment_data,
                stop_before_submit=False,
                batch=batch,
                qt_event=qt_event,
                store_name=target_store_name,
            )
            if result == "keep_open":
                lifecycle_debug("工作流返回 keep_open，将保留浏览器")
                keep_browser_open = True
                break
            if result != "restart":
                raise RuntimeError(f"Unexpected workflow result: {result!r}")

            # The STA workflow opens in a separate tab. Close only that tab,
            # return to the original inventory tab, refresh it, and run again.
            current_handle = driver.current_window_handle
            current_handles = driver.window_handles
            lifecycle_debug(
                f"准备返回库存标签页：当前窗口={current_handle}，"
                f"库存窗口={inventory_handle}，全部窗口={current_handles}"
            )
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
        if qt_event is not None:
            keep_browser_open = bool(opened)
            qt_event("await_exit", message="001 已暂停，请在浏览器核对本次流程并查看日志。")
            input("按 Enter 结束自动化。")
            raise SystemExit(1) from None
        if os.getenv("KEEP_BROWSER_OPEN") == "1":
            print("浏览器将保持打开，等待人工验证。")
            while True:
                time.sleep(60)
        input("流程已暂停。检查浏览器和 debug_artifacts 后，按 Enter 关闭。")
    except Exception as error:
        if qt_event is not None and isinstance(error, ZiNiaoAuthorizationRequired):
            qt_event("auth_required", message="紫鸟要求在 PC 客户端完成新网络登录验证。",
                     client_path=client.config.client_path)
            raise SystemExit(1) from None
        print(traceback.format_exc())
        if qt_event is not None:
            keep_browser_open = bool(opened)
            qt_event("await_exit", message="001 处理失败，请查看日志和浏览器中的本次流程。")
            input("按 Enter 结束自动化。")
            raise SystemExit(1) from None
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
