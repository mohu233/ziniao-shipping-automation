"""生成报关单或核对正式报关项号。"""

from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    script = Path(__file__).parent / "报关文件" / "001.py"
    run_path(str(script), run_name="__main__")
