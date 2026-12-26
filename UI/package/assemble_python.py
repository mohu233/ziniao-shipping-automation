"""Assemble the private x64 Python runtime for the Windows workbench."""

import argparse
import hashlib
from importlib.metadata import distribution
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
from zipfile import ZipFile


EMBED_SHA256 = "ad4961a479dedbeb7c7d113253f8db1b1935586b73c27488712beec4f2c894e6"
EMBED_FILES = {"LICENSE.txt", "python.exe", "python314.zip"}
DISTRIBUTIONS = (
    "attrs",
    "certifi",
    "cffi",
    "charset-normalizer",
    "et-xmlfile",
    "greenlet",
    "h11",
    "idna",
    "openpyxl",
    "outcome",
    "playwright",
    "pycparser",
    "pyee",
    "pypdf",
    "PySocks",
    "PyYAML",
    "requests",
    "selenium",
    "sniffio",
    "sortedcontainers",
    "trio",
    "trio-websocket",
    "typing-extensions",
    "urllib3",
    "websocket-client",
    "wsproto",
    "xlrd",
    "xlutils",
    "xlwt",
)


def extract_embedded_python(archive, runtime):
    with archive.open("rb") as handle:
        checksum = hashlib.file_digest(handle, "sha256").hexdigest()
    if checksum != EMBED_SHA256:
        raise ValueError("Expected the official CPython 3.14.3 Windows x64 embeddable ZIP.")

    with ZipFile(archive) as package:
        for entry in package.infolist():
            name = entry.filename
            path = PureWindowsPath(name)
            if (
                len(path.parts) == 1
                and not path.drive
                and (name in EMBED_FILES or path.suffix.lower() in {".dll", ".pyd"})
            ):
                package.extract(entry, runtime)

    (runtime / "python314._pth").write_text(
        "python314.zip\n.\nLib/site-packages\n", encoding="ascii"
    )


def include_package_file(path):
    parts = path.parts
    if path.is_absolute() or ".." in parts or "__pycache__" in parts:
        return False
    if len(parts) > 1 and parts[1] in {"tests", "test"}:
        return False
    if path.name in {"selenium-manager", "selenium-manager.exe"}:
        # 001 attaches with the installed ZiNiao client's WebDriver.
        return False
    return path.suffix.lower() not in {".pyc", ".pyo"}


def copy_dependencies(runtime):
    site_packages = runtime / "Lib" / "site-packages"
    for name in DISTRIBUTIONS:
        package = distribution(name)
        if not package.files:
            raise RuntimeError(f"Installed package {name} has no file inventory.")
        for entry in package.files:
            if not include_package_file(entry):
                continue
            target = site_packages / entry
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(package.locate_file(entry), target)


def assemble(archive, destination):
    if sys.version_info[:2] != (3, 14) or sysconfig.get_platform() != "win-amd64":
        raise RuntimeError("Run this assembler with a Windows x64 Python 3.14 host.")
    if destination.exists():
        raise FileExistsError(f"Runtime staging destination already exists: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="python-runtime-", dir=destination.parent) as temp_dir:
        runtime = Path(temp_dir) / "python"
        runtime.mkdir()
        extract_embedded_python(archive, runtime)
        copy_dependencies(runtime)
        subprocess.run(
            [
                str(runtime / "python.exe"),
                "-B",
                "-X",
                "utf8",
                "-c",
                "import os, requests, selenium.webdriver, yaml, openpyxl, xlrd, xlwt, "
                "xlutils.filter, pypdf\n"
                "from playwright.sync_api import sync_playwright\n"
                "os.environ.pop('PLAYWRIGHT_NODEJS_PATH', None)\n"
                "with sync_playwright() as playwright:\n"
                "    assert playwright.chromium.name == 'chromium'\n",
            ],
            cwd=runtime,
            check=True,
        )
        runtime.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--embed-zip", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        assemble(args.embed_zip.resolve(strict=True), args.output.resolve())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Assembled the Windows x64 Python runtime at {args.output.resolve()}")


if __name__ == "__main__":
    main()
