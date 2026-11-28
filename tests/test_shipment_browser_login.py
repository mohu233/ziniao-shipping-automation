import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright
import yaml

from shipment_browser_login import load_login_config, require_login
from ziniao_login import load_config as load_ziniao_config


TARGET = "https://ctp.kjtong.com/#/SKUManage"
FAKE_LOGIN = ("fixture-account", "fixture-password")
FORM = """<!doctype html><meta charset=utf-8><main></main>
<script>
const panel = document.querySelector('main');
function render() {
  if (sessionStorage.signed) {
    panel.innerHTML = location.hash === '#/SKUManage' ? '<button>批量导入</button>' : '首页';
    return;
  }
  history.replaceState(null, '', LOGIN_HASH);
  setTimeout(() => {
    panel.innerHTML = `<h1>账号密码登录</h1><input id="user" placeholder="请输入用户名/手机号">
      <input id="secret" type="password" placeholder="请输入密码">
      <input id="code" placeholder="请输入验证码"><button id="submit">登录</button>`;
    document.querySelector('#submit').onclick = () => {
      sessionStorage.signed = 'yes';
      panel.textContent = '首页';
      location.hash = '/';
    };
    // Simulate the operator only after observing how the form was left for them.
    function operator() {
      if (!document.getElementById('code')) return;
      const user = document.getElementById('user'), secret = document.getElementById('secret');
      const code = document.getElementById('code');
      sessionStorage.handoff = JSON.stringify([user.value, secret.value, code.value, document.activeElement.id]);
      if (!user.value) user.value = 'manual-user';
      if (!secret.value) secret.value = 'manual-password';
      code.value = 'manual';
      document.querySelector('#submit').click();
    }
    document.getElementById('code').onfocus = () => setTimeout(operator, 25);
    setTimeout(operator, 3000);
  }, 75);
}
addEventListener('hashchange', render);
render();
</script>"""


class KjtongLoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime = sync_playwright().start()
        cls.addClassCleanup(runtime.stop)
        cls.browser = runtime.chromium.launch(channel="chrome", headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_path = Path(directory.name) / "config.yaml"
        self.settings = {
            "ziniao": {"user_info": {"username": "fixture-ziniao", "password": "fake-ziniao-password"}},
            "lingxing": {"username": "fixture-lingxing", "password": "fake-lingxing-password"},
            "kjtong": {"username": FAKE_LOGIN[0], "password": FAKE_LOGIN[1]},
        }
        self.write_config()

    def write_config(self):
        self.config_path.write_text(yaml.safe_dump(self.settings), encoding="utf-8")

    def make_page(self, html):
        context = self.browser.new_context(service_workers="block")
        self.addCleanup(context.close)
        context.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
        page = context.new_page()
        return page, page.get_by_role("button", name="批量导入")

    def test_login_routes_fill_delayed_form_and_wait_for_operator(self):
        for route in ("#/", "#/login"):
            with self.subTest(route=route):
                page, ready = self.make_page(FORM.replace("LOGIN_HASH", json.dumps(route)))
                with patch("builtins.input", side_effect=AssertionError("unexpected console prompt")):
                    require_login(page, TARGET, ready, "kjtong", config_path=self.config_path)
                self.assertEqual(page.evaluate("JSON.parse(sessionStorage.handoff)"), [*FAKE_LOGIN, "", "code"])
                self.assertEqual(page.url, TARGET)
                self.assertTrue(ready.is_visible())

    def test_signed_in_session_needs_no_credentials(self):
        page, ready = self.make_page("<meta charset=utf-8><button>批量导入</button>")
        with patch("shipment_browser_login.load_login_config", side_effect=AssertionError("unexpected config read")):
            require_login(page, TARGET, ready, "kjtong", config_path=self.config_path)
        self.assertTrue(ready.is_visible())

    def test_each_site_reads_its_own_credentials(self):
        ziniao = load_ziniao_config(self.config_path)
        self.assertEqual((ziniao.username, ziniao.password), ("fixture-ziniao", "fake-ziniao-password"))
        self.assertEqual(load_login_config(self.config_path), {
            "lingxing": ("fixture-lingxing", "fake-lingxing-password"), "kjtong": FAKE_LOGIN,
        })

    def test_empty_kjtong_credentials_allow_manual_login(self):
        self.settings["kjtong"] = {"username": "", "password": ""}
        self.write_config()
        original = self.config_path.read_bytes()
        page, ready = self.make_page(FORM.replace("LOGIN_HASH", "'#/login'"))
        with patch("builtins.input", side_effect=AssertionError("unexpected console prompt")):
            require_login(page, TARGET, ready, "kjtong", config_path=self.config_path)
        self.assertEqual(page.evaluate("JSON.parse(sessionStorage.handoff)")[:3], ["", "", ""])
        self.assertTrue(ready.is_visible())
        self.assertEqual(self.config_path.read_bytes(), original)

    def test_lookalike_host_does_not_receive_credentials(self):
        page, ready = self.make_page(FORM.replace("LOGIN_HASH", "'#/login'"))
        with self.assertRaisesRegex(ValueError, "跨境通登录页"):
            require_login(page, "https://ctp.kjtong.com.example.invalid/#/login", ready, "kjtong",
                          config_path=self.config_path)
        self.assertEqual(page.locator("#user").input_value(), "")
        self.assertEqual(page.locator("#secret").input_value(), "")


if __name__ == "__main__":
    unittest.main()
