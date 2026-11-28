"""从扫码装箱表创建亚马逊货件。"""

from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    run_path(str(Path(__file__).with_name("ziniao_login.py")), run_name="__main__")
