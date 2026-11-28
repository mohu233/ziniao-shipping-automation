"""Console prompts for starting a shipment step from the IDE."""

import hashlib
import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4


PROJECT_DIR = Path(__file__).resolve().parent
BATCH_ROOT = PROJECT_DIR / "发货" / "批次"


def _write_atomic(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
    try:
        temp.write_bytes(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def batch_folder(batch):
    return BATCH_ROOT / batch["id"]


def _save_batch(batch):
    path = batch_folder(batch) / "批次.json"
    _write_atomic(path, json.dumps(batch, ensure_ascii=False, indent=2).encode("utf-8"))


def start_batch(workbook, mode, *, expected_sha256=None):
    if mode not in ("air", "sea"):
        raise ValueError(f"无法识别本票运输方式：{mode}")
    source = Path(workbook).resolve()
    content = source.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("扫码表在选择期间已修改，请重新运行 001。")
    batch_id = uuid4().hex
    snapshot = BATCH_ROOT / batch_id / "扫码" / source.name
    snapshot.parent.mkdir(parents=True)
    _write_atomic(snapshot, content)
    batch = {
        "id": batch_id, "mode": mode, "source": str(source), "workbook": str(snapshot),
        "sha256": digest, "result": None,
    }
    _save_batch(batch)
    # Publish only after both the frozen workbook and its record are ready.
    _write_atomic(BATCH_ROOT / "当前批次.txt", batch_id.encode("ascii"))
    return batch


def current_batch():
    pointer = BATCH_ROOT / "当前批次.txt"
    if not pointer.is_file():
        raise ValueError("当前没有发货批次，请先运行 001 读取发货/发货.xlsx。")
    batch_id = pointer.read_text(encoding="ascii").strip()
    if len(batch_id) != 32 or any(c not in "0123456789abcdef" for c in batch_id):
        raise ValueError("当前发货批次记录无效，请检查发货目录中的批次记录。")
    try:
        batch = json.loads((BATCH_ROOT / batch_id / "批次.json").read_text(encoding="utf-8"))
        if (batch["id"] != batch_id or batch["mode"] not in ("air", "sea")
                or hashlib.sha256(Path(batch["workbook"]).read_bytes()).hexdigest() != batch["sha256"]):
            raise ValueError("本票扫码表与 001 的记录不一致，请检查归档文件。")
    except (OSError, KeyError, json.JSONDecodeError) as error:
        raise ValueError("无法读取本票的扫码表或批次记录，请检查发货目录中的批次文件。") from error
    return batch


def bind_result(batch, path):
    result = str(Path(path).resolve(strict=True))
    record = batch_folder(batch) / "批次.json"
    saved = json.loads(record.read_text(encoding="utf-8"))
    if saved["result"] not in (None, result):
        raise ValueError("本批已关联另一份亚马逊货件结果。")
    saved["result"] = result
    _save_batch(saved)
    batch["result"] = result


def no_arguments(argv=None):
    return not (sys.argv[1:] if argv is None else argv)


def read_input(prompt):
    try:
        value = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已退出。")
        raise SystemExit(0) from None
    if value.lower() == "q":
        print("已退出。")
        raise SystemExit(0)
    return value


def _path_from_input(value):
    path = Path(value.strip().strip('"').strip("'")).expanduser()
    return (PROJECT_DIR / path).resolve()


def choose_file(label, suffix, *, default=None):
    if default is not None and not default.is_file():
        default = None
    default_hint = f"（回车使用 {default}）" if default else ""
    while True:
        value = read_input(f"{label}{default_hint}，输入 Q 退出：")
        path = _path_from_input(value) if value else default
        if path is not None and path.suffix.lower() == suffix and path.is_file():
            return path
        print(f"请填写存在的 {suffix} 文件路径。相对路径以项目目录为准。")


def choose_scan_workbook(default):
    if sys.platform == "win32" and (sys.stdin.isatty() or os.getenv("PYCHARM_HOSTED") or os.getenv("VSCODE_PID")):
        try:
            import tkinter as tk
            from tkinter import filedialog
        except ImportError:
            pass
        else:
            try:
                window = tk.Tk()
                try:
                    window.withdraw()
                    window.attributes("-topmost", True)
                    value = filedialog.askopenfilename(
                        parent=window, title="选择本票的扫码装箱表", initialdir=str(default.parent),
                        filetypes=[("Excel 装箱表", "*.xlsx")],
                    )
                finally:
                    window.destroy()
            except tk.TclError:
                pass
            else:
                if not value:
                    print("已取消选择，本次运行结束。")
                    raise SystemExit(0)
                return Path(value)
    return choose_file("请选择扫码装箱表或发货表", ".xlsx", default=default)
