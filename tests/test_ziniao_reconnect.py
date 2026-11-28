import unittest
from unittest.mock import Mock, patch

from selenium.common.exceptions import InvalidSessionIdException, WebDriverException

from ziniao_login import ZiNiaoClient, ZiNiaoConfig


class FakeDriver:
    def __init__(self, failure=None):
        self.failure = failure
        self.urls = []
        self.quit_called = False

    def get(self, url):
        self.urls.append(url)
        if self.failure:
            raise self.failure

    @property
    def current_window_handle(self):
        return "inventory-tab"

    @property
    def window_handles(self):
        return [self.current_window_handle]

    def execute_script(self, script):
        return "complete"

    def quit(self):
        self.quit_called = True


class ZiNiaoReconnectTests(unittest.TestCase):
    def make_client(self):
        return ZiNiaoClient(
            ZiNiaoConfig(
                company="test",
                username="test",
                password="test",
                client_path="test",
                webdriver_path="test",
            )
        )

    def test_reconnects_after_ziniao_replaces_browser_session(self):
        client = self.make_client()
        stale_driver = FakeDriver(
            InvalidSessionIdException(
                "session deleted as the browser has closed the connection"
            )
        )
        recovered_driver = FakeDriver()
        client.wait_for_debugger = Mock()
        client.attach_driver = Mock(side_effect=[stale_driver, recovered_driver])

        with patch("ziniao_login.time.sleep"):
            driver, handle = client.open_url_with_reconnect(
                {"debuggingPort": 12345},
                "https://sellercentral.amazon.com/myinventory/inventory",
            )

        self.assertIs(recovered_driver, driver)
        self.assertEqual("inventory-tab", handle)
        self.assertTrue(stale_driver.quit_called)
        self.assertEqual(2, client.attach_driver.call_count)
        self.assertEqual(
            ["https://sellercentral.amazon.com/myinventory/inventory"],
            recovered_driver.urls,
        )

    def test_non_session_webdriver_error_is_not_retried(self):
        client = self.make_client()
        failed_driver = FakeDriver(WebDriverException("net::ERR_NAME_NOT_RESOLVED"))
        client.wait_for_debugger = Mock()
        client.attach_driver = Mock(return_value=failed_driver)

        with self.assertRaisesRegex(WebDriverException, "ERR_NAME_NOT_RESOLVED"):
            client.open_url_with_reconnect(
                {"debuggingPort": 12345},
                "https://sellercentral.amazon.com/myinventory/inventory",
            )

        self.assertEqual(1, client.attach_driver.call_count)
        self.assertTrue(failed_driver.quit_called)

    def test_reconnect_attempt_limit_prevents_an_infinite_loop(self):
        client = self.make_client()
        failed_drivers = [
            FakeDriver(InvalidSessionIdException("session deleted")),
            FakeDriver(InvalidSessionIdException("session deleted")),
        ]
        client.wait_for_debugger = Mock()
        client.attach_driver = Mock(side_effect=failed_drivers)

        with patch.dict("os.environ", {"ZINIAO_DRIVER_CONNECT_ATTEMPTS": "2"}):
            with patch("ziniao_login.time.sleep"):
                with self.assertRaisesRegex(RuntimeError, "已尝试 2 次"):
                    client.open_url_with_reconnect(
                        {"debuggingPort": 12345},
                        "https://sellercentral.amazon.com/myinventory/inventory",
                    )

        self.assertEqual(2, client.attach_driver.call_count)
        self.assertTrue(all(driver.quit_called for driver in failed_drivers))


if __name__ == "__main__":
    unittest.main()
