"""生成跨境通 SKU 批量导入文件。"""

from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    script = Path(__file__).parent / "推送文件" / "001.py"
    run_path(str(script), run_name="__main__")
