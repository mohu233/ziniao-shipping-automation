from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from playwright.sync_api import sync_playwright

from lingxing_fixture import run_lingxing_fixture


class LingxingDownloadTests(unittest.TestCase):
    def test_exports_after_opening_or_reusing_the_labels_panel(self):
        workflow = "wf00000000-0000-4000-8000-000000000001"
        shipments = [("FBATEST001", "Example shipment", "Example destination")]
        rows = [
            {"SKU": "TEST-A-S", "FNSKU": "FIXTURE001", "total": 3, "packing": {"1": 1, "2": 2}},
            {"SKU": "TEST-A-M", "FNSKU": "FIXTURE002", "total": 2, "packing": {"1": 2}},
        ]
        with TemporaryDirectory() as directory, sync_playwright() as runtime:
            browser = runtime.chromium.launch(channel="chrome", headless=True)
            try:
                for already_open in (False, True):
                    with self.subTest(already_open=already_open):
                        page = browser.new_page(accept_downloads=True)
                        try:
                            paths = run_lingxing_fixture(
                                page, workflow, shipments, rows, Path(directory) / str(already_open),
                                labels_already_open=already_open,
                            )
                            self.assertEqual([p.name for p in paths], ["FBATEST001_装箱清单.xlsx"])
                            self.assertTrue(paths[0].is_file())
                        finally:
                            page.close()
            finally:
                browser.close()
