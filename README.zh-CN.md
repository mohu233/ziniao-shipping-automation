# ZiNiao 仓库刷新助手

**中文** | [English](README.md)

紫鸟 WebDriver 自动化脚本，主要用于 Amazon 发货流程中的"刷仓库"：连接紫鸟客户端、打开店铺浏览器，并根据发货 Excel 表推进发货流程。在遇到偏远仓库时智能避开。

## 本次更新

- 支持超过 10 个箱子的货件：自动下载 Amazon 装箱模板、按 SKU 和箱号填写数量及箱规，并上传填写后的 Excel。
- 上传前校验模板 SKU、预计数量、箱数和逐箱数量，避免错填或错传装箱数据。
- 增强多页 SKU、紫鸟 Selenium 会话重连、页面等待和流程恢复能力。

## 项目文件

- `ziniao_login.py`：主程序、紫鸟 WebDriver 客户端和刷仓库流程。
- `shipping_documents.py`：根据同一份发货表输出报关单和跨境通 SKU 推送文件。
- `western_remote_warehouses.json`：需要避开的偏远仓库编码配置。
- `requirements.txt`：Python 依赖。
- `config.example.yaml`：配置模板，上传 GitHub 时不要提交真实 `config.yaml`。
- `发货/`：发货表目录，运行时放入 `发货.xlsx`。
- `tests/`：单元测试。

## 快速开始

### 1. 安装依赖

```powershell
pip install -r requirements.txt
```

### 2. 配置

复制配置模板并填写本机紫鸟路径和账号信息：

```powershell
Copy-Item config.example.yaml config.yaml
```

### 3. 准备发货数据

将发货表放到：

```
发货/发货.xlsx
```

### 4. 运行

```powershell
python ziniao_login.py
```

紫鸟客户端需要提前开启 WebDriver 权限。脚本会根据 `western_remote_warehouses.json` 判断是否命中需要避开的偏远仓库，并在流程中尝试重新刷新仓库分配。

当货件超过 10 箱时，程序会使用 Amazon 提供的装箱模板完成批量填写与上传；可填写箱数取决于 Amazon 下载模板中实际提供的箱子列。

## 发货表格式

程序读取 `发货/发货.xlsx`，并在运行时提示选择：

- `1`：空运，读取 B 列 SKU、F 列实际装箱、G 列箱子编号。
- `2`：海运，读取 B 列 SKU、I 列实际装箱、J 列箱子编号。

装箱数量和箱号按位置一一对应。例如：

```
F = 44 15
G = 1 2
```

会转换为：

```python
packing = {"1": 44, "2": 15}
```

## 输出报关单

将本地四联报关模板放到 `报关文件/原件.xls`，发货表的 L-Q 列需依次填写重量、材质、成本、毛重、品名和工艺。以海运为例：

```powershell
python shipping_documents.py customs --mode sea
```

默认输出到 `报关文件/输出报关单.xls`，包含报关单、发票、箱单和合同。空运使用 `--mode air`；模板、输出路径以及 HSCode、品牌、电商企业等字段均可通过命令选项自定义。

查看所有选项：

```powershell
python shipping_documents.py customs --help
```

## 输出推送文件

将跨境通 SKU 导入模板放到 `推送文件/原件.xlsx`，并准备 `推送文件/索引表.xlsx`。索引表第一、二列分别为 SKU 和 FNSKU，首行为表头。以海运为例：

```powershell
python shipping_documents.py push --mode sea
```

默认输出到 `推送文件/output.xlsx`。程序会先检查本次货件的每个 SKU 都存在对应 FNSKU，再填写母 SKU、申报要素、重量、成本、企业和站点信息。

查看所有选项：

```powershell
python shipping_documents.py push --help
```

## 测试

```powershell
python -m unittest discover -s tests
```

## 上传 GitHub 前检查

`.gitignore` 已排除以下本地文件：

- `config.yaml`
- `发货/*.xlsx`
- `报关文件/*.xls*`
- `推送文件/*.xls*`
- `debug_artifacts/`
- `__pycache__/`

不要把真实账号密码、客户数据或调试截图提交到仓库。

---

**语言版本：** [中文](README.zh-CN.md) | [English](README.md)
