# ZiNiao Warehouse Refresher

[中文](README.zh-CN.md) | **English**

**Version 11.28.14**

ZiNiao WebDriver automation script designed to streamline Amazon shipping workflows. The script connects to the ZiNiao client, opens store browsers, and automates the shipping process based on shipping Excel spreadsheets. It intelligently handles cases where remote/isolated warehouses need to be avoided.

## Latest Updates

- Support for shipments with more than 10 boxes: automatically downloads Amazon packing templates, fills quantities and box specifications by SKU and box number, and uploads the completed Excel.
- Pre-upload validation of template SKUs, expected quantities, total boxes, and per-box quantities to prevent data entry errors.
- Enhanced multi-page SKU handling, ZiNiao Selenium session reconnection, page wait strategies, and process recovery capabilities.

## Batch workflow 001–006

Run each numbered script directly in your IDE. `001刷仓库.py` reads `发货/发货.xlsx` and asks for the shipping mode. The following steps use the current batch and its saved Amazon result.

| Step | Output or action |
| --- | --- |
| `001刷仓库.py` | Create the Amazon FBA shipment and record the FBA and STA IDs, destination, carton labels, and tracking reference when available. |
| `002输出报关单.py` | Generate the customs workbook with one line item per parent SKU and write the serial mapping. |
| `003输出上传文件.py` | Build the SKU import workbook for the current batch. |
| `004获取领星装箱单.py` | Synchronize the STA in Lingxing and download and verify the carton list. |
| `005跨境通.py` | Import SKUs, align declaration items to the customs order, and save and reopen the KJTong shipment for verification. The arrival port is optional. |
| `006物流下单.py` | Fill the carrier's sea freight workbook with the PO, receiving address, and carton-level data for local review and upload. |

Supply your own `索引表.xlsx`, `报关文件/原件.xls`, `推送文件/原件.xlsx`, and `物流下单/原件.xlsx`. The logistics workbook expects the carrier template with its address book and original WPS cell image. The generated `物流下单_<FBA>.xlsx` is saved in the current batch directory. If the Amazon result lacks the PO, record the verified reference in the batch's `物流下单资料.json` as `{"FBAEXAMPLE": {"reference_id": "REF12345"}}`, using the actual FBA number and reference.

Steps 004 and 005 use installed Google Chrome. Put your optional Lingxing and KJTong credentials in your local `config.yaml`. Set `LINGXING_STORE_NAME` to the exact shop name when STA synchronization is needed. `ZINIAO_STORE_NAME` and `ZINIAO_STORE_DOWNLOAD_DIR` can override the ZiNiao shop and its download directory.

## Project Files

- `ziniao_login.py` – Main program, ZiNiao WebDriver client, and warehouse refresh workflow.
- `shipping_documents.py` – Generates customs declarations and cross-border SKU push files from the same shipping spreadsheet.
- `western_remote_warehouses.json` – Configuration for remote warehouse codes to avoid.
- `requirements.txt` – Python dependencies.
- `config.example.yaml` – Configuration template (do not commit `config.yaml` with real credentials).
- `发货/` – Shipping documents directory; place `发货.xlsx` here at runtime.
- `tests/` – Unit tests.

## Quick Start

### 1. Install Dependencies

```powershell
pip install -r requirements.txt
```

### 2. Configure

Copy the example config and add your ZiNiao path and account credentials:

```powershell
Copy-Item config.example.yaml config.yaml
```

### 3. Prepare Shipping Data

Place the shipping spreadsheet at:

```
发货/发货.xlsx
```

### 4. Run

```powershell
python ziniao_login.py
```

The ZiNiao client must have WebDriver permissions enabled beforehand. The script checks `western_remote_warehouses.json` to determine if a remote warehouse should be avoided, and attempts to refresh warehouse assignments during the workflow if necessary.

When a shipment exceeds 10 boxes, the program uses the Amazon packing template to perform batch filling and uploading. The number of fillable boxes depends on the actual box columns provided in the template downloaded from Amazon.

## Shipping Spreadsheet Format

The program reads `发货/发货.xlsx` and prompts you to select:

- `1` – Air Shipping: reads SKU from column B, actual packing from column F, box numbers from column G.
- `2` – Sea Shipping: reads SKU from column B, actual packing from column I, box numbers from column J.

Packing quantities and box numbers correspond by position. For example:

```
F = 44 15
G = 1 2
```

Converts to:

```python
packing = {"1": 44, "2": 15}
```

## Generate Customs Declarations

Place your local four-part customs template at `报关文件/原件.xls`. Columns L–Q of the shipping spreadsheet must contain, in order: weight, material, cost, gross weight, product name, and craft. Example for sea shipping:

```powershell
python shipping_documents.py customs --mode sea
```

Outputs to `报关文件/输出报关单.xls` by default, including declarations, invoices, packing lists, and contracts. Use `--mode air` for air shipping. Templates, output paths, and fields like HS Code, brand, and cross-border enterprise can be customized via command options.

For all options:

```powershell
python shipping_documents.py customs --help
```

## Generate Push Files

Place your cross-border SKU import template at `推送文件/原件.xlsx` and prepare the index file at `推送文件/索引表.xlsx`. The first two columns of the index file should be SKU and FNSKU, with headers in the first row. Example for sea shipping:

```powershell
python shipping_documents.py push --mode sea
```

Outputs to `推送文件/output.xlsx` by default. The program first validates that each SKU in the shipment has a corresponding FNSKU, then fills in parent SKU, declaration elements, weight, cost, enterprise, and site information.

For all options:

```powershell
python shipping_documents.py push --help
```

## Testing

```powershell
python -m unittest discover -s tests
```

## Pre-Commit Checklist

`.gitignore` already excludes the following local files:

- `config.yaml`
- `发货/*.xlsx`
- `报关文件/*.xls*`
- `推送文件/*.xls*`
- `debug_artifacts/`
- `__pycache__/`

Do not commit real credentials, customer data, or debug screenshots to the repository.

---

**Language Versions:** [中文](README.zh-CN.md) | [English](README.md)
