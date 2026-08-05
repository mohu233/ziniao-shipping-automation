# ZiNiao Shipping Automation

紫鸟 WebDriver 自动化脚本，用于连接紫鸟客户端、打开店铺浏览器，并根据发货 Excel 表执行发货流程。

## 项目文件

- `ziniao_login.py`：主程序和紫鸟 WebDriver 客户端。
- `western_remote_warehouses.json`：西部远程仓库编码配置。
- `requirements.txt`：Python 依赖。
- `config.example.yaml`：配置模板，上传 GitHub 时不要提交真实 `config.yaml`。
- `发货/`：发货表目录，运行时放入 `发货.xlsx`。
- `tests/`：单元测试。

## 使用方法

1. 安装依赖：

```powershell
pip install -r requirements.txt
```

2. 复制配置模板并填写本机紫鸟路径和账号信息：

```powershell
Copy-Item config.example.yaml config.yaml
```

3. 将发货表放到：

```text
发货/发货.xlsx
```

4. 运行：

```powershell
python ziniao_login.py
```

紫鸟客户端需要提前开启 WebDriver 权限。

## 发货表格式

程序读取 `发货/发货.xlsx`，并在运行时提示选择：

- `1`：空运，读取 B 列 SKU、F 列实际装箱、G 列箱子编号。
- `2`：海运，读取 B 列 SKU、I 列实际装箱、J 列箱子编号。

装箱数量和箱号按位置一一对应。例如：

```text
F = 44 15
G = 1 2
```

会转换为：

```python
packing = {"1": 44, "2": 15}
```

## 测试

```powershell
python -m unittest discover -s tests
```

## 上传 GitHub 前检查

`.gitignore` 已排除以下本地文件：

- `config.yaml`
- `发货/*.xlsx`
- `debug_artifacts/`
- `__pycache__/`

不要把真实账号密码、客户数据或调试截图提交到仓库。
